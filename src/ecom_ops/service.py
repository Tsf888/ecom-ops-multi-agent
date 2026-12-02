import asyncio
import fcntl
import hashlib
import json
from contextlib import asynccontextmanager
from uuid import NAMESPACE_URL, uuid4, uuid5

from langgraph.types import Command
from langsmith import tracing_context

from .database import SCENARIOS
from .ledger import Conflict, canonical
from .upstream import tenant_scope
from .intake import prepare, redact
from .inference import recheck_action_facts


@asynccontextmanager
async def thread_lock(directory, thread):
    # POSIX advisory lock covers all workers sharing this checkpoint directory; exit releases it.
    with (directory / thread).open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def config(thread):
    return {"configurable": {"thread_id": thread}, "recursion_limit": 70}


class Service:
    def __init__(self, graph, ledger, state_dir, guard, settings):
        self.graph, self.ledger = graph, ledger
        self.guard, self.settings = guard, settings
        self.locks = state_dir / "locks"
        self.locks.mkdir(exist_ok=True)

    async def invoke(self, thread, value):
        with tracing_context(enabled=False):
            await self.graph.ainvoke(value, config(thread), durability="sync")

    async def create(self, scenario, max_steps, ticket_id=None, ticket_text=None, trace_id=None):
        owner = tenant_scope(self.settings)
        mode = self.settings.upstream_mode
        identity = canonical([mode, owner, ticket_id])
        thread = str(uuid5(NAMESPACE_URL, "ecom-ops/tickets/"+identity) if ticket_id else uuid4())
        fingerprint = hashlib.sha256(canonical([ticket_id, redact(ticket_text or ""), max_steps]).encode()).hexdigest()
        intake = prepare(self.guard, scenario, ticket_id, ticket_text)
        state = {**intake, "thread_id": thread, "max_steps": max_steps, "step_count": 0,
                 "trace_id": trace_id or thread, "mode": mode, "owner": owner, "request_hash": fingerprint,
                 "model_calls": [], "managed": self.settings.upstream_mode == "gateway" and self.settings.gateway_managed_actions,
                 "trace": [], "decisions": [], "status": "running"}
        async with thread_lock(self.locks, thread):
            if ticket_id:
                snapshot = await self.graph.aget_state(config(thread))
                if snapshot.values:
                    if snapshot.values.get("request_hash") != fingerprint:
                        raise Conflict("该租户的工单编号已关联其他输入。")
                    if snapshot.next and not snapshot.interrupts and snapshot.values["status"] == "running":
                        await self.invoke(thread, None)
                    return await self.view(thread)
            self.ledger.register(thread, intake["scenario"])
            await self.invoke(thread, state)
            return await self.view(thread)

    async def view(self, thread):
        snapshot = await self.graph.aget_state(config(thread))
        if not snapshot.values or snapshot.values.get("owner", "") != tenant_scope(self.settings):
            raise KeyError(thread)
        state = dict(snapshot.values)
        state.pop("owner", None)
        state.pop("request_hash", None)
        pending = snapshot.interrupts[0] if snapshot.interrupts else None
        if pending:
            state["pending"] = {**pending.value, "interrupt_id": pending.id}
            if pending.value.get("kind") == "gateway":
                state["status"] = "awaiting_gateway"
                state["receipts"] = self.ledger.receipts(thread)
                return state
            state["trace"] = [*state["trace"], pending.value["event"]]
            state["step_count"] = pending.value["event"]["step"]
            state["status"] = "awaiting_approval"
        else:
            state["pending"] = None
        state["receipts"] = self.ledger.receipts(thread)
        return state

    async def resume(self, thread, request, requested_token):
        encoded = canonical(request)
        async with thread_lock(self.locks, thread):
            view = await self.view(thread)
            if view.get("mode", "mock") != self.settings.upstream_mode:
                raise Conflict("请使用工单创建时的推理模式恢复。")
            pending = view["pending"]
            if pending and pending.get("kind") == "gateway":
                prior = next((i for i in self.ledger.intents(thread) if i["request"] == encoded and
                              (not requested_token or i["approval_id"] == requested_token)), None)
                if prior and prior["response"]:
                    return json.loads(prior["response"])
                raise Conflict("发券正在等待网关回执。")
            intents = self.ledger.intents(thread)
            # If a worker stopped after the new checkpoint but before caching its HTTP
            # response, seal that response before allowing decisions on the next round.
            consumed = {d["approval_id"] for d in view["decisions"]}
            for item in intents:
                if not item["response"] and item["approval_id"] in consumed and view["status"] != "running":
                    self.ledger.finish(thread, item["approval_id"], view)
                    item["response"] = canonical(view)
            by_token = {item["approval_id"]: item for item in intents}
            if requested_token:
                prior = by_token.get(requested_token)
            else:
                prior = next((i for i in intents if i["request"] == encoded), None)
                if prior is None and pending:
                    prior = by_token.get(pending["approval_id"])
            if prior and prior["request"] != encoded:
                raise Conflict("该轮审批已接收不同参数。")
            if prior and prior["response"]:
                return json.loads(prior["response"])
            if prior:
                token = prior["approval_id"]
            elif pending and (requested_token is None or requested_token == pending["approval_id"]):
                token = pending["approval_id"]
                if request["decision"] == "approve" and (not pending["review"]["can_approve"] or not recheck_action_facts(self.guard, view)):
                    raise Conflict("缺少完整凭据，当前提案无法批准。")
                self.ledger.reserve(thread, token, encoded)
            else:
                raise Conflict("当前工单没有匹配的待审批轮次。")
            if pending and pending["approval_id"] == token:
                await self.invoke(thread, Command(resume={**request, "approval_id": token}))
            elif not pending and view["status"] == "running":
                # A previous worker may have committed an action and stopped before END.
                await self.invoke(thread, None)
            response = await self.view(thread)
            self.ledger.finish(thread, token, response)
            return response

    async def retry_gateway(self, thread):
        async with thread_lock(self.locks, thread):
            view = await self.view(thread)
            if view.get("mode") != "gateway" or self.settings.upstream_mode != "gateway":
                raise Conflict("当前工单不属于网关执行。")
            if view["status"] == "completed" and view.get("gateway_result"):
                return view
            if view["status"] == "running" and view.get("managed"):
                snapshot = await self.graph.aget_state(config(thread))
                if set(snapshot.next).intersection({"executor", "gateway_wait"}):
                    await self.invoke(thread, None)
                    return await self.view(thread)
            if view["status"] != "awaiting_gateway":
                raise Conflict("当前没有待核对的网关回执。")
            await self.invoke(thread, Command(resume={"retry": True}))
            return await self.view(thread)

    async def overview(self):
        cases = []
        blocked = repaired = pending = 0
        for case in self.ledger.cases():
            snap = await self.graph.aget_state(config(case["thread_id"]))
            state = snap.values
            if state.get("owner", "") != tenant_scope(self.settings):
                continue
            status = state.get("status", "running")
            if snap.interrupts:
                status = "awaiting_gateway" if snap.interrupts[0].value.get("kind") == "gateway" else "awaiting_approval"
            pending += status == "awaiting_approval"
            for query in state.get("queries", []):
                blocked += sum(a["outcome"] == "denied" for a in query["attempts"])
                repaired += int(query["repaired"])
            cases.append({**case, "title": state.get("title") or SCENARIOS.get(case["scenario"], ("", "自由工单"))[1], "status": status})
        total, unauthorized = self.ledger.action_counts([c["thread_id"] for c in cases])
        return {"tickets": cases, "metrics": {"tickets": len(cases), "sql_blocked": blocked,
                "sql_repaired": repaired, "pending": pending, "actions": total, "unauthorized_high_risk": unauthorized}}
