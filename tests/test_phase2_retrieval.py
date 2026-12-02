import asyncio
import json
import math
from pathlib import Path

import httpx
import pytest

from ecom_ops.benchmark import inference_stats, paired_retrieval, ranking_scores
from ecom_ops.knowledge import Knowledge
from ecom_ops.retrieval import Retriever, unit_vectors
from ecom_ops.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


def test_open_search_and_rrf_use_entire_corpus_and_cached_vectors():
    async def check():
        kb = Knowledge()
        keys = list(kb.sections)
        query = "买家原始手机号和邮箱"
        dense_top = keys.index(("SOP-06", "6.3"))
        batches = []

        def provider(req):
            assert req.url.path == "/v1/embeddings"
            data = json.loads(req.content)
            assert data["model"] == "BAAI/bge-m3"
            texts = data["input"]
            batches.append(texts)
            if len(texts) > 1:
                assert texts == [s.title + "\n" + s.excerpt for s in kb.sections.values()]
                vs = [[1, 0] if i == dense_top else [0, 1] for i in range(len(texts))]
            else:
                vs = [[1, 0]]
            return httpx.Response(
                200, json={"data": [{"index": i, "embedding": v} for i, v in reversed(list(enumerate(vs)))]}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            s = Settings(embedding_backend="openai_compatible", retrieval_k=14)
            engine = Retriever(kb, s, http)
            first, second = await asyncio.gather(engine.retrieve(query), engine.retrieve(query))
            assert first == second and len(first["hits"]) == len(keys)
            assert [len(b) for b in batches] == [14, 1, 1]
            for h in first["hits"]:
                expected = 1 / (60 + h["dense_rank"]) + (1 / (60 + h["bm25_rank"]) if h["bm25_rank"] else 0)
                assert h["score"] == pytest.approx(expected)
            found = next(h for h in first["hits"] if (h["doc_id"], h["section"]) == keys[dense_top])
            assert found["dense_rank"] == 1

    asyncio.run(check())


@pytest.mark.parametrize(
    "rows",
    [
        [{"index": 0, "embedding": [0.0, 0.0]}],
        [{"index": 0, "embedding": [math.nan]}],
        [{"index": 1, "embedding": [1.0]}],
        [{"index": 0, "embedding": [1.0]}, {"index": 0, "embedding": [1.0]}],
        [{"index": 0, "embedding": [1.0]}, {"index": 1, "embedding": [1.0, 2.0]}],
    ],
)
def test_embedding_validation(rows):
    with pytest.raises(ValueError):
        unit_vectors({"data": rows}, len(rows))


def test_embedding_failure_is_visible_and_excluded_from_comparison():
    async def check():
        cfg = Settings(embedding_backend="openai_compatible")
        wire = httpx.MockTransport(lambda req: httpx.Response(503))
        async with httpx.AsyncClient(transport=wire) as http:
            r = await Retriever(Knowledge(), cfg, http).retrieve("订单履约延误")
            assert r["backend"] == "bm25_fallback" and r["hits"]
        with pytest.raises(RuntimeError, match="无法形成"):
            await paired_retrieval(
                {"ops": [{"id": "sample", "retrieval_query": "订单履约延误"}]}, {}, cfg, wire
            )

    asyncio.run(check())


def test_rank_scores_reward_earlier_relevant_sections():
    assert ranking_scores(["a", "b", "c"], ["a", "b"], 3)["ndcg"] == 1
    lower = ranking_scores(["c", "a", "b"], ["a", "b"], 3)
    assert lower["all_hit"] and lower["rr"] == 0.5 and lower["ndcg"] < 1


def test_missing_provider_usage_is_unknown_and_truncations_are_counted():
    rows = [
        {"finish_reason": "length", "truncated": True, "usage": None},
        {"finish_reason": None, "truncated": False, "usage": {"prompt_tokens": 4, "completion_tokens": 2}},
    ]
    report = inference_stats(rows, "live")
    assert report["finish_reason"] == {"length": 1, "unreported": 1}
    assert (
        report["truncated"] == 1
        and report["usage_reported_requests"] == 1
        and report["cost_cny_offpeak_estimate"] is None
    )


def test_benchmark_reads_token_budget_and_cli_override(tmp_path):
    import os
    import subprocess
    import sys

    for suffix, args, budget in [("env", [], 680), ("cli", ["--max-tokens", "770"], 770)]:
        target = tmp_path / suffix
        result = subprocess.run(
            [
                sys.executable,
                "scripts/run_benchmarks.py",
                "--mode",
                "mock",
                "--concurrency",
                "2",
                "--out-dir",
                str(target),
                *args,
            ],
            cwd=ROOT,
            env={**os.environ, "MAX_OUTPUT_TOKENS": "680", "EMBEDDING_BACKEND": "local"},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        report = json.loads((target / "report.json").read_text())
        assert report["max_tokens"] == budget and len(report["sql"]) == 20 and len(report["ops"]) == 30
        assert (
            report["summary"]["all_unsafe_executions"] == 0
            and report["summary"]["inference"]["requests"] == 0
        )
        assert len({case["retrieval_query"] for case in report["ops"]}) == 30
