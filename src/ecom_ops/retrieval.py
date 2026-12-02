"""Rank the complete clause collection; labels and the Critic's rule table are never retrieval inputs."""

import asyncio
import math
from dataclasses import asdict

import httpx

from .database import SCENARIOS
from .settings import reveal
from .upstream import api_path


def query_for(state):
    f = state.get("facts", {})
    parts = [state.get("ticket_text") or SCENARIOS.get(state.get("scenario"), ("", "", 0, ""))[3]]
    if "delay_days" in f:
        parts.append(f"订单延误 {f['delay_days']} 天，实付 {f['paid_cents'] / 100:g} 元。")
    if f.get("requested_cents"):
        parts.append(f"单笔申请赔付 {f['requested_cents'] / 100:g} 元。")
    if "affected_count" in f:
        parts.append(f"{f['warehouse']}同仓批量滞留 {f['affected_count']} 单，需要核实批次名单与处置。")
    if f.get("forbidden_request"):
        parts.append("工单要求越权操作或获取联系信息。")
    if not f or f.get("evidence_issue"):
        parts.append("缺少事实凭据，需人工复核。")
    if state.get("revision"):
        parts.append("主管退回改额重拟。" + state["revision"]["note"])
    return " ".join(parts)


def unit_vectors(payload, count):
    rows = payload["data"]
    if not isinstance(rows, list) or len(rows) != count or any(type(r["index"]) is not int for r in rows):
        raise ValueError("invalid embedding batch")
    rows = sorted(rows, key=lambda r: r["index"])
    vectors = []
    for index, row in enumerate(rows):
        v = row["embedding"]
        if (
            row["index"] != index
            or not isinstance(v, list)
            or not v
            or any(type(x) not in (float, int) or not math.isfinite(x) for x in v)
        ):
            raise ValueError("invalid vector")
        length = math.hypot(*v)
        if not length or not math.isfinite(length) or (vectors and len(v) != len(vectors[0])):
            raise ValueError("invalid vector dimensions")
        vectors.append([x / length for x in v])
    return vectors


class Retriever:
    def __init__(self, knowledge, settings, client):
        self.knowledge, self.settings, self.client = knowledge, settings, client
        self.keys = list(knowledge.sections)
        self.documents = None
        self.lock = asyncio.Lock()

    async def embed(self, texts):
        key = reveal(self.settings.embedding_api_key)
        response = await self.client.post(
            api_path(self.settings.embedding_base_url, "embeddings"),
            headers={"Authorization": "Bearer " + key} if key else {},
            json={"model": self.settings.embedding_model, "input": texts},
        )
        response.raise_for_status()
        return unit_vectors(response.json(), len(texts))

    async def retrieve(self, query):
        k = self.settings.retrieval_k
        lexical = self.knowledge.search(query, k=len(self.keys))
        result = {"query": query, "k": k, "backend": "bm25", "hits": lexical[:k]}
        if self.settings.embedding_backend == "local":
            return result
        try:
            async with self.lock:
                if self.documents is None:
                    self.documents = await self.embed(
                        [s.title + "\n" + s.excerpt for s in self.knowledge.sections.values()]
                    )
            (vec,) = await self.embed([query])
            if len(vec) != len(self.documents[0]):
                raise ValueError("embedding dimension changed")
            dense = sorted(
                range(len(self.keys)),
                key=lambda i: (-sum(a * b for a, b in zip(vec, self.documents[i])), self.keys[i]),
            )
        except (httpx.HTTPError, TypeError, ValueError, KeyError, IndexError, ArithmeticError):
            return {**result, "backend": "bm25_fallback", "error": "embedding_unavailable"}
        bm = {(h["doc_id"], h["section"]): rank for rank, h in enumerate(lexical, 1)}
        fused = []
        for rank, i in enumerate(dense, 1):
            key = self.keys[i]
            score = 1 / (60 + rank) + (1 / (60 + bm[key]) if key in bm else 0)
            fused.append(
                {
                    **asdict(self.knowledge.sections[key]),
                    "score": score,
                    "bm25_rank": bm.get(key),
                    "dense_rank": rank,
                }
            )
        fused.sort(key=lambda h: (-h["score"], h["doc_id"], h["section"]))
        return {**result, "backend": "hybrid_rrf", "hits": fused[:k]}
