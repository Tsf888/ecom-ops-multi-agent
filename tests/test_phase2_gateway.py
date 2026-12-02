import asyncio
import hashlib
import json
import os
import secrets
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from ecom_ops.api import create_app
from ecom_ops.inference import ORDER_READ
from ecom_ops.settings import Settings
from ecom_ops.upstream import Upstream

ROOT = Path(__file__).resolve().parents[1]
TICKET = "核实 ORD-1001 的签收延误，按普通订单标准补偿。"
TRACE = "gateway-contract-41"


@contextmanager
def real_peer(state, token):
    checkout = Path(os.getenv("ECOM_GATEWAY_CHECKOUT", ROOT.parent / "ai-gateway-mcp"))
    runtime = checkout / ".venv/bin/python"
    if not runtime.exists():
        pytest.skip("实际网关进程用例需要同级网关锁定的 Python 环境，独立传输契约用例始终执行。")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        fd = sock.fileno()
        proc = subprocess.Popen(
            [runtime, ROOT / "tests/support/gateway_peer.py", str(fd), str(state)],
            cwd=state,
            env={**os.environ, "PEER_TENANT_TOKEN": token},
            pass_fds=(fd,),
        )
    url = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=url, timeout=2, trust_env=False) as wire:
            for _ in range(100):
                assert proc.poll() is None
                try:
                    if wire.get("/health").is_success:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.05)
            else:
                raise AssertionError("网关启动超时")
            yield url, wire
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def test_independent_gateway_process_auth_chat_mcp_replay_and_conflict(tmp_path):
    token = secrets.token_urlsafe(32)
    headers = {"Authorization": "Bearer " + token, "X-Trace-Id": TRACE}
    with real_peer(tmp_path, token) as (url, wire):
        cfg = Settings(upstream_mode="gateway", gateway_base_url=url, gateway_managed_actions=True)
        state = tmp_path / "ops"
        with TestClient(create_app(state, settings=cfg)) as client:
            t = client.post("/api/tickets", json={"ticket_text": TICKET}, headers=headers).json()
            assert t["status"] == "completed" and t["gateway_result"]["status"] == "issued"
            assert t["receipts"][0]["gateway"]["receipt_id"] == t["gateway_result"]["receipt_id"]
            assert [r["agent"] for r in t["model_calls"]] == ["data", "data_repair", "policy"]
            assert all(r["gateway_trace_id"] and r["gateway_trace_id"] != TRACE for r in t["model_calls"])
            assert (
                client.get(
                    "/api/tickets/" + t["thread_id"], headers={"Authorization": "Bearer another-principal"}
                ).status_code
                == 404
            )
            assert (
                client.get("/api/overview", headers={"Authorization": "Bearer another-principal"}).json()[
                    "metrics"
                ]["actions"]
                == 0
            )
            assert "owner" not in t and token not in json.dumps(t)

        # Replay the exact typed action through the production adapter and peer, independently of the local ledger.
        async def replay():
            token_cfg = Settings(upstream_mode="gateway", gateway_base_url=url, gateway_api_key=token)
            async with httpx.AsyncClient(trust_env=False) as http:
                gw = Upstream(token_cfg, http)
                coupon = t["proposal"]["actions"][0]
                same = await gw.coupon(t["thread_id"], TRACE, coupon)
                changed = await gw.coupon(t["thread_id"], TRACE, {**coupon, "amount_cents": 3900})
                assert same["receipt_id"] == t["gateway_result"]["receipt_id"]
                assert changed["status"] == "unconfirmed" and changed["error"] == "idempotency_conflict"

        asyncio.run(replay())
        assert wire.get("/api/metrics", headers=headers).json()["coupons"] == {
            "issued": 1,
            "pending_approval": 0,
        }
        events = [json.loads(line) for line in (tmp_path / "peer.jsonl").read_text().splitlines()]
        upstream = [r for r in events if r["boundary"] == "provider"]
        ingress = [r for r in events if r["boundary"] == "gateway"]
        assert len(upstream) == 3 and all(
            r["model"] == "deepseek-flash"
            and r["thinking"] == {"type": "disabled"}
            and r["max_tokens"] == 512
            for r in upstream
        )
        assert all(r["trace"] == TRACE and r["authorized_header"] for r in ingress)
        assert len([r for r in ingress if r["path"] == "/v1/chat/completions"]) == 3
        writes = [r for r in ingress if r["path"] == "/mcp"]
        assert len(writes) == 3 and {r["key"] for r in writes} == {t["gateway_result"]["idempotency_key"]}
    assert all(token.encode() not in p.read_bytes() for p in state.glob("*.sqlite3*"))


def scripted_gateway(behavior, calls):
    seen = {}

    def handle(req):
        b = json.loads(req.content)
        assert req.headers["authorization"] == "Bearer test-tenant"
        calls.append((req.url.path, req.headers.get("idempotency-key")))
        if req.url.path == "/v1/chat/completions":
            assert (
                b["model"] == "gateway-auto" and "thinking" not in b and req.headers["x-route-tier"] == "fast"
            )
            ctx = json.loads(b["messages"][-1]["content"])
            output = (
                {
                    "kind": "compensate",
                    "target": "ORD-1001",
                    "amount_cents": 4000,
                    "refs": ["SOP-01#1.1"],
                    "reason": "按实付赔付",
                }
                if "candidate_clauses" in ctx
                else {"sql": ORDER_READ}
            )
            return httpx.Response(
                200,
                headers={"X-Upstream-Provider": "deepseek"},
                json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(output)}}]},
            )
        assert req.url.path == "/mcp" and req.headers["mcp-name"] == "issue_compensation_coupon"
        key = req.headers["idempotency-key"]
        first = key not in seen
        seen[key] = seen.get(key, 0) + 1
        if behavior == "lost" and first:
            raise httpx.ReadTimeout("response lost")
        result = {
            "status": "pending_approval" if behavior == "pending" else "issued",
            "order_id": "ORD-1001",
            "amount_cny": 35 if behavior == "wrong_amount" else 40,
            "receipt_id": hashlib.sha256(key.encode()).hexdigest(),
            "trace_id": "peer-coupon",
        }
        return httpx.Response(
            200, json={"id": key, "jsonrpc": "2.0", "result": {"structuredContent": result}}
        )

    return httpx.MockTransport(handle)


@pytest.mark.parametrize("behavior", ["lost", "pending", "wrong_amount"])
def test_unconfirmed_remote_write_never_sends_notice_and_retries_same_key(tmp_path, behavior):
    calls = []
    transport = scripted_gateway(behavior, calls)
    cfg = Settings(upstream_mode="gateway", gateway_api_key="test-tenant", gateway_managed_actions=True)
    with TestClient(create_app(tmp_path, settings=cfg, transport=transport)) as http:
        t = http.post("/api/tickets", json={"ticket_text": TICKET}).json()
        assert t["status"] == "awaiting_gateway" and not t["receipts"] and t["pending"]["kind"] == "gateway"
        assert (
            http.post("/api/tickets/" + t["thread_id"] + "/resume", json={"decision": "approve"}).status_code
            == 409
        )
    with TestClient(create_app(tmp_path, settings=cfg, transport=transport)) as restarted:
        done = restarted.post("/api/tickets/" + t["thread_id"] + "/retry").json()
        assert done["status"] == ("completed" if behavior == "lost" else "awaiting_gateway")
        assert len(done["receipts"]) == (2 if behavior == "lost" else 0)
        keys = [key for path, key in calls if path == "/mcp"]
        assert len(keys) == 2 and len(set(keys)) == 1
        assert sum(path == "/v1/chat/completions" for path, _ in calls) == 2


def test_gateway_optional_local_actions_and_tenant_resume_binding(tmp_path):
    calls = []
    cfg = Settings(upstream_mode="gateway", gateway_api_key="test-tenant", gateway_managed_actions=False)
    with TestClient(create_app(tmp_path, settings=cfg, transport=scripted_gateway("ok", calls))) as http:
        t = http.post("/api/tickets", json={"ticket_text": TICKET}).json()
        assert t["status"] == "completed" and t["gateway_result"] == {} and len(t["receipts"]) == 2
        assert all(path == "/v1/chat/completions" for path, _ in calls)
