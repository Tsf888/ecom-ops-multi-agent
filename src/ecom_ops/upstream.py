"""OpenAI-compatible inference and gateway MCP transport. Credentials stay in request context."""

import hashlib
import json
import time
from contextvars import ContextVar
from decimal import Decimal

import httpx
from pydantic import BaseModel, ValidationError

from .settings import reveal

bearer = ContextVar("gateway_bearer", default="")
MODEL = "deepseek-flash"
PROTOCOL = "2026-07-28"


class UpstreamFailure(Exception):
    pass


def tenant_scope(settings):
    if settings.upstream_mode != "gateway":
        return ""
    key = bearer.get() or reveal(settings.gateway_api_key)
    return hashlib.sha256((settings.gateway_base_url + "\0" + key).encode()).hexdigest()


def api_path(base, resource):
    return base + ("" if base.endswith("/v1") else "/v1") + "/" + resource


class Upstream:
    def __init__(self, settings, client):
        self.settings, self.client = settings, client

    def gateway_headers(self, trace):
        key = bearer.get() or reveal(self.settings.gateway_api_key)
        return {"X-Trace-Id": trace, **({"Authorization": "Bearer " + key} if key else {})}

    async def generate(
        self, role: str, instruction: str, context: dict, schema: type[BaseModel], trace: str, calls: list
    ):
        s = self.settings
        gateway = s.upstream_mode == "gateway"
        if s.upstream_mode == "mock":
            raise RuntimeError("Mock 模式不调用上游")
        base = s.gateway_base_url if gateway else s.deepseek_base_url
        model = "gateway-auto" if gateway else MODEL
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False, separators=(",", ":"))},
            ],
            "temperature": 0,
            "max_tokens": s.max_output_tokens,
            "stream": False,
        }
        if gateway:
            headers = {**self.gateway_headers(trace), "X-Route-Tier": "fast", "X-Cache-Control": "no-cache"}
        else:
            headers = {"Authorization": "Bearer " + reveal(s.deepseek_api_key), "X-Trace-Id": trace}
            body.update(thinking={"type": "disabled"}, response_format={"type": "json_object"})
        rec = {
            "agent": role,
            "mode": s.upstream_mode,
            "model": model,
            "trace_id": trace,
            "max_tokens": s.max_output_tokens,
            "finish_reason": None,
            "truncated": False,
            "usage": None,
        }
        calls.append(rec)
        start = time.perf_counter()
        try:
            if not gateway and not reveal(s.deepseek_api_key):
                raise UpstreamFailure("missing_live_key")
            response = await self.client.post(api_path(base, "chat/completions"), headers=headers, json=body)
            rec["http_status"] = response.status_code
            rec["gateway_trace_id"] = response.headers.get("X-Trace-Id") if gateway else None
            rec["provider"] = response.headers.get("X-Upstream-Provider") if gateway else MODEL
            response.raise_for_status()
            payload = response.json()
            rec["returned_model"] = payload.get("model")
            choice = payload["choices"][0]
            reason = choice.get("finish_reason")
            rec.update(finish_reason=reason, truncated=reason == "length")
            usage = payload.get("usage")
            if isinstance(usage, dict) and all(
                type(usage.get(k)) is int and usage[k] >= 0 for k in ("prompt_tokens", "completion_tokens")
            ):
                rec["usage"] = {
                    k: usage[k]
                    for k in (
                        "prompt_tokens",
                        "completion_tokens",
                        "prompt_cache_hit_tokens",
                        "prompt_cache_miss_tokens",
                        "total_tokens",
                    )
                    if type(usage.get(k)) is int
                }
            if gateway and rec["provider"] != "deepseek":
                raise UpstreamFailure("unexpected_gateway_provider")
            if reason != "stop":
                raise UpstreamFailure("truncated" if reason == "length" else "unfinished")
            value = schema.model_validate_json(choice["message"]["content"], strict=True)
            rec["status"] = "ok"
            return value
        except (
            httpx.HTTPError,
            ValueError,
            TypeError,
            IndexError,
            KeyError,
            ValidationError,
            UpstreamFailure,
        ) as exc:
            category = (
                str(exc)
                if isinstance(exc, UpstreamFailure)
                else ("http_error" if isinstance(exc, httpx.HTTPError) else "invalid_output")
            )
            rec["status"] = category
            raise UpstreamFailure(category) from None
        finally:
            rec["elapsed_ms"] = round((time.perf_counter() - start) * 1000, 3)

    async def coupon(self, thread, trace, action):
        name = "issue_compensation_coupon"
        key = hashlib.sha256(f"{thread}:{name}:{action['target']}".encode()).hexdigest()
        args = {
            "order_id": action["target"],
            "amount_cny": action["amount_cents"] / 100,
            "reason": "已核实履约延误补偿",
        }
        headers = {
            **self.gateway_headers(trace),
            "Idempotency-Key": key,
            "MCP-Protocol-Version": PROTOCOL,
            "Mcp-Method": "tools/call",
            "Mcp-Name": name,
            "Accept": "application/json, text/event-stream",
        }
        meta = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "ecom-ops", "version": "0.2.0"},
        }
        body = {
            "jsonrpc": "2.0",
            "id": key,
            "method": "tools/call",
            "params": {"name": name, "arguments": args, "_meta": meta},
        }
        url = self.settings.gateway_base_url.removesuffix("/v1") + "/mcp"
        result = {"idempotency_key": key, "order_id": action["target"], "status": "unconfirmed"}
        try:
            response = await self.client.post(url, headers=headers, json=body)
            result["http_status"] = response.status_code
            response.raise_for_status()
            envelope = response.json()
            if envelope.get("id") != key or envelope.get("jsonrpc") != "2.0":
                raise ValueError("envelope")
            tool = envelope["result"]
            data = tool["structuredContent"]
            result["gateway_trace_id"] = data.get("trace_id")
            if tool.get("isError"):
                result["error"] = str(data.get("error", "tool_refused"))[:80]
            elif (
                data["status"] in {"issued", "pending_approval"}
                and data["order_id"] == action["target"]
                and Decimal(str(data["amount_cny"])) * 100 == action["amount_cents"]
                and isinstance(data["receipt_id"], str)
                and data["receipt_id"]
            ):
                result.update(status=data["status"], receipt_id=data["receipt_id"])
            else:
                result["error"] = "receipt_mismatch"
        except (httpx.HTTPError, ValueError, TypeError, KeyError, ArithmeticError):
            result["error"] = "unconfirmed_gateway_receipt"
        return result
