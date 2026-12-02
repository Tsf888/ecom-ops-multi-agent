"""Start the sibling gateway, including its real auth, router, MCP server and SQLite coupon ledger.
The HTTP transport at the provider boundary is the only test double.
"""

import json
import os
import sys
from pathlib import Path

import httpx
import uvicorn
from gateway.app import create_app
from gateway.config import Settings

state = Path(sys.argv[2])
token = os.environ["PEER_TENANT_TOKEN"]


def observe(event):
    with (state / "peer.jsonl").open("a") as stream:
        stream.write(json.dumps(event) + "\n")


def provider(req):
    body = json.loads(req.content)
    context = json.loads(body["messages"][-1]["content"])
    observe(
        {
            "boundary": "provider",
            "model": body["model"],
            "thinking": body.get("thinking"),
            "max_tokens": body["max_tokens"],
        }
    )
    if "candidate_clauses" in context:
        output = {
            "kind": "compensate",
            "target": "ORD-1001",
            "amount_cents": 4000,
            "refs": ["SOP-01#1.1"],
            "reason": "按实付及延误凭证补偿",
        }
    elif "guard_error" in context:
        output = {
            "sql": "SELECT s.order_id,s.promised_date,s.actual_date,SUM(p.payment_cents) AS paid_cents "
            "FROM shipments s JOIN payments p ON p.order_id=s.order_id "
            "WHERE s.order_id=:order_id GROUP BY s.order_id,s.promised_date,s.actual_date"
        }
    else:
        output = {"sql": "SELECT unavailable_column FROM orders"}
    return httpx.Response(
        200,
        json={
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": json.dumps(output)},
                }
            ],
            "usage": {"prompt_tokens": 25, "completion_tokens": 10, "total_tokens": 35},
        },
    )


cfg = Settings(
    _env_file=None,
    upstream_mode="live",
    deepseek_api_key="fixture",
    ledger_path=state / "coupons.sqlite3",
    api_keys={token: {"tenant_id": "ecom-test", "role": "operator"}},
    max_output_tokens=512,
    tenant_rpm=400,
    tenant_tpm=1000000,
)
app = create_app(cfg, http_transport=httpx.MockTransport(provider))


@app.middleware("http")
async def capture(request, call_next):
    path = request.url.path
    if path in {"/v1/chat/completions", "/mcp"}:
        observe(
            {
                "boundary": "gateway",
                "path": path,
                "authorized_header": request.headers.get("authorization") == "Bearer " + token,
                "trace": request.headers.get("x-trace-id"),
                "key": request.headers.get("idempotency-key"),
            }
        )
    return await call_next(request)


uvicorn.run(app, fd=int(sys.argv[1]), log_level="error")
