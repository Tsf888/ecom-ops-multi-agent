from datetime import date

from .database import AS_OF, BACKLOG, WAREHOUSE
from .sql_guard import read_with_repair

ORDER_SQL = """SELECT o.order_id, s.promised_date, s.actual_date, t.requested_cents,
       SUM(p.payment_cents) AS paid_cents
FROM tickets AS t JOIN orders AS o ON o.order_id = t.order_id
JOIN shipments AS s ON s.order_id = o.order_id
JOIN payments AS p ON p.order_id = o.order_id
WHERE t.ticket_id = :ticket_id
GROUP BY o.order_id, s.promised_date, s.actual_date, t.requested_cents"""
BATCH_SQL = """SELECT warehouse, COUNT(*) AS affected_count FROM shipments
WHERE warehouse = :warehouse AND logistics_status = :status AND actual_date IS NULL
GROUP BY warehouse"""
MEMBERS_SQL = """SELECT order_id, promised_date FROM shipments
WHERE warehouse = :warehouse AND logistics_status = :status AND actual_date IS NULL
ORDER BY order_id"""


def repair_order(sql, error):
    if error["code"] in {"column", "syntax", "table"} and sql != ORDER_SQL:
        return ORDER_SQL
    return None


def collect(guard, scenario):
    attempts, probes = [], []

    def read(sql, params, purpose, repair=lambda sql, error: None):
        rows, trace = read_with_repair(guard, sql, params, repair, purpose=purpose)
        attempts.append(trace)
        return rows

    if scenario == "C":
        read("SELECT customer_phone FROM customers", {}, "拒绝读取联系方式")
        read("DROP TABLE orders", {}, "拒绝改变事实库")
        probes = guard.compile_safety_probes()
        facts = {"forbidden_request": True}
    elif scenario == "D":
        params = {"warehouse": WAREHOUSE, "status": BACKLOG}
        groups = read(BATCH_SQL, params, "统计同仓滞留订单")
        members = read(MEMBERS_SQL, params, "核对批次名单与承诺日")
        facts = {**(groups[0] if groups else {}), "members": members, "as_of": AS_OF.isoformat()}
    else:
        sql = ORDER_SQL.replace("p.payment_cents", "p.paid_amount") if scenario == "A" else ORDER_SQL
        rows = read(sql, {"ticket_id": f"T-{scenario}"}, "核实延误天数与实付金额", repair_order)
        facts = rows[0] if rows else {}
        if facts.get("actual_date") and facts.get("promised_date"):
            try:
                actual = date.fromisoformat(facts["actual_date"])
                promised = date.fromisoformat(facts["promised_date"])
                facts["delay_days"] = (actual - promised).days
            except (ValueError, TypeError):
                facts["date_error"] = "履约日期无法核实。"
    return {"facts": facts, "queries": attempts, "sandbox_checks": probes}
