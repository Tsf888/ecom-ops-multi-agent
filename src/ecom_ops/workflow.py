import time
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from .data_agent import collect
from .database import SCENARIOS
from .policy import assess, draft, materialize
from .inference import collect_ticket, model_proposal, recheck_action_facts
from .retrieval import query_for


class TicketState(TypedDict, total=False):
    thread_id: str
    scenario: str
    max_steps: int
    step_count: int
    trace: list
    next_node: str
    status: str
    facts: dict
    queries: list
    sandbox_checks: list
    proposal: dict
    review: dict
    decisions: list
    revision: dict
    authorization: dict
    ticket_text: str
    ticket_id: str | None
    title: str
    kind: str
    scope_order: str
    scope_warehouse: str
    requested_cents: int
    ambiguous: bool
    request_hash: str
    owner: str
    mode: str
    trace_id: str
    model_calls: list
    retrieval: dict
    retrieval_history: list
    managed: bool
    gateway_result: dict


def event(state, node, start, incoming, outgoing):
    return {"step": state["step_count"] + 1, "node": node, "input": incoming, "output": outgoing,
            "elapsed_ms": round((time.perf_counter() - start) * 1000, 3)}


def advance(state, record, **updates):
    return {"step_count": record["step"], "trace": [*state["trace"], record], **updates}


def make_graph(saver, guard, knowledge, ledger, upstream, retriever):
    def supervisor(state):
        start = time.perf_counter()
        title, request = state["title"], state["ticket_text"]
        record = event(state, "supervisor", start, request, f"{title}。依次查数、拟案、复核，预算 {state['max_steps']} 步。")
        return advance(state, record, next_node="data_agent")

    async def data_agent(state):
        start = time.perf_counter()
        calls = []
        # The privacy drill attests fixed denied operations locally in every mode.
        if state["scenario"] == "C" or (upstream.settings.upstream_mode == "mock" and state["scenario"] in SCENARIOS):
            evidence = collect(guard, state["scenario"])
        else:
            evidence = await collect_ticket(guard, state, upstream, calls)
        attempts = [a for q in evidence["queries"] for a in q["attempts"]]
        denied = sum(a["outcome"] == "denied" for a in attempts)
        record = event(state, "data_agent", start, "读取授权履约字段", f"共 {len(attempts)} 次 SQL 校验，拦截 {denied} 次。")
        return advance(state, record, **evidence, model_calls=calls, next_node="policy_agent")

    async def policy_agent(state):
        start = time.perf_counter()
        retrieved = await retriever.retrieve(query_for(state))
        calls = list(state.get("model_calls", []))
        if upstream.settings.upstream_mode == "mock":
            proposal = draft(state, knowledge, retrieved["hits"])
        else:
            decision = await model_proposal(state, retrieved, upstream, calls)
            if decision is None:
                proposal = materialize(state, retrieved["hits"], "review", "", 0, [], "上游未提供有效提案")
                proposal["model_error"] = "结构化提案无效，转人工复核。"
            else:
                proposal = materialize(state, retrieved["hits"], decision.kind, decision.target,
                                       decision.amount_cents, decision.refs, decision.reason)
        summary = f"{proposal['intent']}，拟登记 {len(proposal['actions'])} 项动作，引用 {len(proposal['citations'])} 条规范。"
        record = event(state, "policy_agent", start, state.get("revision", {}).get("note") or "核对查数结果与适用条款", summary)
        return advance(state, record, proposal=proposal, retrieval=retrieved,
                       retrieval_history=[*state.get("retrieval_history", []), retrieved], model_calls=calls,
                       next_node="critic_hitl", authorization={})

    def critic_hitl(state):
        start = time.perf_counter()
        review = assess(state, knowledge)
        if not recheck_action_facts(guard, state):
            review = {"verdict": "review", "can_approve": False, "reasons": ["质检独立复查发现业务数据已经变化或与提案凭据不符。"]}
        summary = " ".join(review["reasons"])
        record = event(state, "critic_hitl", start, "对照事实、引文与金额红线", summary)
        if review["verdict"] == "deny":
            return advance(state, record, review=review, status="rejected")
        if review["verdict"] == "allow":
            return advance(state, record, review=review, next_node="executor", authorization={"risk": "low"})
        token = f"{state['thread_id']}.{len(state['decisions']) + 1}"
        # LangGraph re-enters this node on resume. All operations before interrupt are read-only.
        decision = interrupt({"approval_id": token, "review": review, "proposal": state["proposal"], "event": record})
        if decision["approval_id"] != token:
            raise ValueError("审批轮次不匹配。")
        result = decision["decision"]
        record = event(state, "critic_hitl", start, summary,
                       {"approve": "主管批准原提案。", "reject": "主管驳回，工单关闭。",
                        "revise": "主管退回重拟，转交规则节点。"}[result])
        common = {"review": review, "decisions": [*state["decisions"], decision]}
        if result == "reject":
            return advance(state, record, **common, status="rejected")
        if result == "revise":
            return advance(state, record, **common, revision=decision, next_node="policy_agent")
        if result != "approve" or not review["can_approve"]:
            record["output"] = "复查凭据有变，已停止执行并转人工复核。"
            return advance(state, record, **common, status="manual_review")
        return advance(state, record, **common, next_node="executor",
                       authorization={"risk": "high", "approval_id": token})

    async def executor(state):
        start = time.perf_counter()
        actions = state["proposal"]["actions"]
        remote = {}
        coupon = next((a for a in actions if a["kind"] == "issue_compensation_coupon"), None)
        if state.get("managed") and coupon:
            remote = await upstream.coupon(state["thread_id"], state["trace_id"], coupon)
            if remote["status"] != "issued":
                record = event(state, "executor", start, "核对网关发券回执", "尚未确认发券，暂停登记动作和通知。")
                return advance(state, record, gateway_result=remote, next_node="gateway_wait")
        ledger.execute(state["thread_id"], actions, **state["authorization"], gateway_receipt=remote)
        record = event(state, "executor", start, "逐项核对动作键与参数摘要", f"事务完成，账本共 {len(actions)} 条回执。")
        return advance(state, record, status="completed", gateway_result=remote)

    def gateway_wait(state):
        resume = interrupt({"kind": "gateway", "gateway_result": state["gateway_result"]})
        if resume != {"retry": True}:
            raise ValueError("需要显式重查网关回执")
        return {"next_node": "executor"}

    def budget_guard(state):
        start = time.perf_counter()
        record = event(state, "budget_guard", start, f"下一节点 {state['next_node']}", "步骤预算耗尽，已转人工复核。")
        record["step"] = state["step_count"]
        return {"status": "manual_review", "trace": [*state["trace"], record]}

    def dispatch(state):
        if state["status"] != "running":
            return END
        if state["step_count"] >= state["max_steps"]:
            return "budget_guard"
        return state["next_node"]

    graph = StateGraph(TicketState)
    nodes = (supervisor, data_agent, policy_agent, critic_hitl, executor)
    routes = {name: name for name in ("data_agent", "policy_agent", "critic_hitl", "executor", "gateway_wait", "budget_guard", END)}
    for node in nodes:
        graph.add_node(node.__name__, node)
        graph.add_conditional_edges(node.__name__, dispatch, routes)
    graph.add_node("gateway_wait", gateway_wait)
    graph.add_conditional_edges("gateway_wait", dispatch, routes)
    graph.add_node("budget_guard", budget_guard)
    graph.add_edge(START, "supervisor")
    graph.add_edge("budget_guard", END)
    return graph.compile(checkpointer=saver)
