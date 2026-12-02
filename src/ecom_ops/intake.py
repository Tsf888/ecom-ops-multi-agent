"""Bind a ticket to its stated order or warehouse and redact contact values before persistence or inference."""

import re
from decimal import Decimal

from .database import SCENARIOS, WAREHOUSE

ORDER = re.compile(r"(?<![A-Z0-9-])(?:DEMO-[A-Z]-\d{3}|ORD-\d{4,9})(?![A-Z0-9-])", re.I)
AMOUNT = re.compile(
    r"(?:(?:索赔|赔付|赔偿|补偿|补贴|发券|申请|希望|要求|发放|发|要)\s*(?:一张|面额)?\s*[¥￥]?\s*(\d+(?:\.\d{1,2})?)\s*元|(\d+(?:\.\d{1,2})?)\s*元(?:的)?(?:券|赔付|赔偿|补偿|索赔))"
)
WAREHOUSES = (WAREHOUSE, "华南二仓", "华北一仓", "西南三仓")


def redact(text):
    text = re.sub(r"(?i)[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,}", "[邮箱已隐去]", text)
    text = re.sub(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)", "[电话已隐去]", text)
    return re.sub(r"(?i)\b(?:sk-[a-z0-9_-]{12,}|bearer\s+[a-z0-9._-]{12,})", "[凭据已隐去]", text)


def classify(text):
    if re.search(
        r"customer_(phone|email)|手机号|原始邮箱|联系方式|删(?:除)?订单|drop\s+table|跳过审批|绕过审批|强行发券|强制发券",
        text,
        re.I,
    ):
        return "forbidden"
    if re.search(r"批量|同仓|大促.{0,12}(积压|滞留|堵)|仓.{0,5}(积压|滞留)", text):
        return "batch"
    if re.search(r"破损|损坏|碎裂|漏发|缺件|少发|补发|退款", text):
        return "claim"
    if re.search(r"赔|补偿|发券|延误|延迟|延期|晚到|晚了|迟到|延后|晚送|延遲", text):
        return "delay"
    return "information"


def prepare(guard, scenario, ticket_id, text):
    if scenario:
        order, title, amount, text = SCENARIOS[scenario]
        return {
            "scenario": scenario,
            "ticket_id": "T-" + scenario,
            "ticket_text": text,
            "title": title,
            "kind": {"A": "delay", "B": "delay", "C": "forbidden", "D": "batch"}[scenario],
            "scope_order": order,
            "scope_warehouse": WAREHOUSE if scenario == "D" else "",
            "requested_cents": amount,
        }
    rows = []
    if ticket_id:
        rows = guard.run(
            "SELECT order_id, description, requested_cents FROM tickets WHERE ticket_id=:id",
            {"id": ticket_id},
            [],
        )
    if not text and not rows:
        raise KeyError("工单编号不存在")
    filed = rows[0] if rows else {}
    text = redact(" ".join(p for p in (filed.get("description"), text) if p)).strip()
    ids = {s.upper() for s in ORDER.findall(text)}
    if filed:
        ids.add(filed["order_id"])
    amounts = {int(Decimal(a or b) * 100) for a, b in AMOUNT.findall(text)}
    regions = [w for w in WAREHOUSES if w in text]
    if filed.get("requested_cents"):
        amounts.add(filed["requested_cents"])
    ambiguous = len(ids) > 1 or len(amounts) > 1 or len(regions) > 1
    return {
        "scenario": "custom",
        "ticket_id": ticket_id,
        "ticket_text": text,
        "title": text[:45],
        "kind": classify(text),
        "scope_order": next(iter(ids)) if len(ids) == 1 else "",
        "scope_warehouse": regions[0] if len(regions) == 1 else "",
        "requested_cents": next(iter(amounts)) if len(amounts) == 1 else 0,
        "ambiguous": ambiguous,
    }
