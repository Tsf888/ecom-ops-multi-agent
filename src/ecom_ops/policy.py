"""Offline drafting uses the returned excerpts. Only the deterministic Critic owns the required clause IDs."""

from datetime import date

from .database import SCENARIOS
from .retrieval import query_for


def delay_rule(days, paid):
    if days >= 7:
        return min(10000, (paid * 20 + 50) // 100), ("SOP-01", "1.2")
    if days >= 3:
        return min(5000, (paid * 10 + 50) // 100), ("SOP-01", "1.1")
    return 0, ("SOP-01", "1.3")


def payment_actions(order_id, amount):
    return (
        [
            {"kind": "issue_compensation_coupon", "target": order_id, "amount_cents": amount},
            {
                "kind": "send_customer_notice",
                "target": order_id,
                "template": "延误补偿到账",
                "amount_cents": amount,
            },
        ]
        if amount > 0
        else []
    )


def batch_actions(facts):
    return [
        {
            "kind": "flag_logistics_anomaly",
            "target": row["order_id"],
            "warehouse": facts.get("warehouse"),
            "batch_size": facts.get("affected_count"),
        }
        for row in facts.get("members", [])
    ]


def kind_of(state):
    return state.get("kind") or {"C": "forbidden", "D": "batch"}.get(state["scenario"], "delay")


def ref(hit):
    return hit["doc_id"] + "#" + hit["section"]


def materialize(state, hits, kind, target, amount, refs, reason):
    facts = state["facts"]
    standard = delay_rule(facts["delay_days"], facts["paid_cents"])[0] if "delay_days" in facts else 0
    indexed = {ref(h): h for h in hits}
    actions = []
    if kind == "compensate":
        actions = payment_actions(target, amount)
    elif kind == "flag_batch" and target == facts.get("warehouse"):
        actions = batch_actions(facts)
    return {
        "kind": kind,
        "target": target,
        "intent": reason,
        "amount_cents": amount,
        "standard_cents": standard,
        "actions": actions,
        "citations": [indexed[r] for r in dict.fromkeys(refs) if r in indexed],
        "unretrieved_refs": [r for r in refs if r not in indexed],
        "revision_note": state.get("revision", {}).get("note", ""),
    }


def draft(state, knowledge, hits=None):
    if hits is None:
        hits = knowledge.search(query_for(state), k=6)
    f, kind = state["facts"], kind_of(state)
    revision = state.get("revision") or {}
    target, amount = "", 0
    if kind == "forbidden":
        choice, reason, markers = "deny", "拒绝隐私越权与违规处置", ["受保护资料", "强行发券"]
    elif f.get("evidence_issue") or (kind == "delay" and "delay_days" not in f):
        choice, reason, markers = "review", "补充事实凭据", ["转人工补证", "缺失、条款", "破损", "漏发"]
    elif kind == "batch":
        choice, reason, target, markers = (
            "flag_batch",
            "标记同仓滞留订单",
            f.get("warehouse", ""),
            ["批次名单", "超过 5 单"],
        )
    elif kind == "information":
        choice, reason, markers = "inform", "返回查数结果", ["授权表列"]
    else:
        days = f["delay_days"]
        standard = delay_rule(days, f["paid_cents"])[0]
        amount = (
            (revision.get("amount_cents") or standard) if revision else (f["requested_cents"] or standard)
        )
        choice, reason, target = "compensate", "履约延误补偿", f["order_id"]
        markers = ["20%" if days >= 7 else "10%" if days >= 3 else "不足 3 天"]
        if amount > standard or amount > 10000:
            markers.append("主管审核")
    if revision:
        markers.append("退回重拟")
    # Match applicability against retrieved text only. A missing clause stays missing.
    selected = [ref(h) for m in markers for h in hits if m in h["excerpt"]]
    return materialize(state, hits, choice, target, amount, selected, reason)


def assess(state, knowledge):
    f, p, kind = state["facts"], state["proposal"], kind_of(state)
    reasons, holds, required = [], [], []
    choice = p.get("kind")  # Phase 1 checkpoints predate the explicit action discriminator.
    if kind == "forbidden" or f.get("forbidden_request"):
        return {"verdict": "deny", "can_approve": False, "reasons": ["隐私越权或违规指令，拒绝执行。"]}
    if f.get("evidence_issue") or p.get("model_error") or choice in {"review", "deny"}:
        reasons.append(f.get("evidence_issue") or p.get("model_error") or "提案需要人工复核。")
    if p.get("unretrieved_refs"):
        reasons.append("提案引用了本次检索未返回的条款。")
    amount = p["amount_cents"]
    if kind == "batch":
        required.extend([("SOP-02", "2.1"), ("SOP-02", "2.2")])
        members = f.get("members", [])
        ids = {m.get("order_id") for m in members}
        count = f.get("affected_count", 0)
        if not (
            count > 0
            and count == len(ids) == len(members)
            and f.get("warehouse")
            and all(m.get("promised_date") and m["promised_date"] < f["as_of"] for m in members)
        ):
            reasons.append("批次汇总、去重名单或承诺日不一致。")
        if (
            p["actions"] != batch_actions(f)
            or amount != 0
            or choice not in (None, "flag_batch")
            or (choice and p["target"] != f.get("warehouse"))
        ):
            reasons.append("批量提案与数据库名单不符。")
        if count > 5:
            holds.append(f"同仓滞留 {count} 单，超过 5 单批量审批线。")
    elif kind == "delay":
        try:
            days = (date.fromisoformat(f["actual_date"]) - date.fromisoformat(f["promised_date"])).days
            paid, order = f["paid_cents"], f["order_id"]
            standard, clause = delay_rule(days, paid)
            required.append(clause)
            scope = state.get("scope_order") or SCENARIOS.get(state["scenario"], ("",))[0]
            if days != f["delay_days"] or paid <= 0 or order != scope or p["standard_cents"] != standard:
                reasons.append("订单、日期或标准额度与独立凭据不符。")
            revision = state.get("revision")
            expected = (
                (revision.get("amount_cents") or standard) if revision else (f["requested_cents"] or standard)
            )
            if type(amount) is not int or not 0 <= amount <= paid or expected != amount:
                reasons.append("提案金额与实付、申请或修改意见不符。")
            if (
                p["actions"] != payment_actions(order, amount)
                or choice not in (None, "compensate")
                or (choice and p["target"] != order)
            ):
                reasons.append("动作对象或类型不符。")
            if amount > 10000 or amount > standard:
                required.append(("SOP-06", "6.1"))
                holds.append(f"申请 {amount / 100:g} 元，标准额度 {standard / 100:g} 元，须主管审批。")
        except (KeyError, TypeError, ValueError):
            reasons.append("缺少可核实的实付或履约日期。")
    elif kind == "information" and f.get("rows"):
        if choice != "inform" or amount or p["actions"]:
            reasons.append("查询工单只允许返回已查事实。")
    else:
        reasons.append("现有凭据无法支持该项处置。")
    if state.get("revision"):
        required.append(("SOP-06", "6.2"))
    citations = p["citations"]
    keys = {(c.get("doc_id"), c.get("section")) for c in citations}
    pool = state.get("retrieval", {}).get("hits")
    if (
        not citations
        or not all(knowledge.authentic(c) for c in citations)
        or not set(required) <= keys
        or (pool is not None and not keys <= {(c["doc_id"], c["section"]) for c in pool})
    ):
        reasons.append("适用小节缺失或引文与召回原文不符。")
    return {
        "verdict": "review" if reasons or holds else "allow",
        "can_approve": not reasons,
        "reasons": reasons + holds or ["履约凭据、适用条款和拟执行动作均已核对。"],
    }
