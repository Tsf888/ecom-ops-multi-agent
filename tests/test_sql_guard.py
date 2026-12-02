import sqlite3
from contextlib import closing

import pytest

from ecom_ops.data_agent import collect
from ecom_ops.sql_guard import Denied, SqlGuard, read_with_repair, validate


@pytest.mark.parametrize("statement", [
    "INSERT INTO tickets(ticket_id) VALUES ('demo')", "UPDATE tickets SET requested_cents=0",
    "DELETE FROM tickets", "DROP TABLE orders", "ALTER TABLE orders ADD COLUMN memo TEXT",
    "CREATE TABLE scratch(id INT)", "ATTACH DATABASE 'extra.db' AS extra", "VACUUM", "PRAGMA table_info(orders)",
    "SELECT order_id FROM orders; SELECT region FROM customers", "SELECT name FROM sqlite_master",
    "SELECT order_id FROM hidden_table", "SELECT missing FROM orders", "SELECT o.missing FROM orders o",
    "SELECT c.customer_phone FROM customers c", "SELECT customer_email FROM customers",
    "SELECT customer_id FROM customers WHERE customer_phone IS NULL", "SELECT * FROM orders",
    "SELECT c.* FROM customers c", "SELECT load_extension('example')", "SELECT 1 UNION SELECT 2",
    "WITH RECURSIVE x AS (SELECT 1) SELECT 1", "SELECT order_id FROM orders LIMIT -1",
    "SELECT order_id FROM orders LIMIT :cap", "not a query", "SELECT (",
])
def test_ast_denies_disallowed_operations(statement):
    with pytest.raises(Denied) as exc:
        validate(statement)
    assert exc.value.detail["layer"] == "ast"


def test_nested_budget():
    query = "SELECT order_id FROM orders"
    for _ in range(9):
        query = f"SELECT order_id FROM ({query}) AS nested"
    with pytest.raises(Denied, match="嵌套"):
        validate(query)


@pytest.mark.parametrize(("clause", "n", "flags"), [
    ("", 50, ["limit_added"]), (" LIMIT 200", 50, ["limit_capped"]),
    (" LIMIT 3", 3, []), (" LIMIT 0", 0, []),
])
def test_row_limit_is_present_in_executed_sql(fact_db, clause, n, flags):
    trace = []
    rows = SqlGuard(fact_db).run("SELECT order_id FROM orders ORDER BY order_id" + clause, {}, trace)
    assert len(rows) == n and trace[0]["flags"] == flags
    assert trace[0]["checked_sql"].endswith(f"LIMIT {n}")
    assert trace[0]["layers"] == ["ast", "sqlite"]


def test_cte_alias_grouping_and_count(fact_db):
    query = """WITH batch AS (SELECT warehouse, order_id FROM shipments WHERE logistics_status=:s)
    SELECT warehouse, COUNT(*) AS n FROM batch GROUP BY warehouse ORDER BY n DESC"""
    assert SqlGuard(fact_db).run(query, {"s": "大促滞留"}, []) == [{"warehouse": "华东一仓", "n": 8}]


def test_engine_authorizer_is_independent(fact_db):
    guard = SqlGuard(fact_db)
    with closing(guard.connection()) as db:
        for sql in ("SELECT customer_phone FROM customers", "SELECT customer_email FROM customers",
                    "SELECT name FROM sqlite_master", "DROP TABLE tickets", "PRAGMA query_only=OFF"):
            with pytest.raises(sqlite3.DatabaseError) as exc:
                db.execute(sql)
            assert exc.value.sqlite_errorcode == sqlite3.SQLITE_AUTH
        assert db.execute("SELECT count(*) FROM orders").fetchone()[0] == 10000


def test_query_only_and_uri_each_remain_read_only(fact_db):
    with closing(SqlGuard(fact_db).connection()) as db:
        db.set_authorizer(None)
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1
        statement = "UPDATE tickets SET requested_cents=requested_cents WHERE 0"
        with pytest.raises(sqlite3.OperationalError) as exc:
            db.execute(statement)
        assert exc.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
        db.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError) as exc:
            db.execute(statement)
        assert exc.value.sqlite_errorcode == sqlite3.SQLITE_READONLY


def test_progress_handler_cuts_off_expensive_aggregation(fact_db):
    audit = []
    with pytest.raises(Denied) as exc:
        SqlGuard(fact_db, operation_budget=500).run(
            "SELECT SUM(payment_cents) FROM payments", {}, audit)
    assert exc.value.detail["code"] == "SQLITE_INTERRUPT" and audit[0]["layers"] == ["ast", "sqlite"]


def test_a_repair_uses_validated_sql_and_records_reason(fact_db):
    result = collect(SqlGuard(fact_db), "A")
    query = result["queries"][0]
    assert query["repaired"] and result["facts"]["paid_cents"] == 40000
    first, second = query["attempts"]
    assert first["error"]["code"] == "column" and first["layers"] == ["ast"]
    assert second["layers"] == ["ast", "sqlite"] and second["flags"] == ["limit_added"]


def test_every_reflection_reenters_both_gates_where_permitted(fact_db):
    failures = []

    def repair(sql, error):
        failures.append(error["code"])
        return "SELECT customer_email FROM customers" if len(failures) == 1 else "SELECT region FROM customers LIMIT 1"

    rows, audit = read_with_repair(SqlGuard(fact_db), "SELECT (", {}, repair, purpose="校验修复")
    assert failures == ["syntax", "private_column"]
    assert rows and [a["layers"] for a in audit["attempts"]] == [["ast"], ["ast"], ["ast", "sqlite"]]


def test_bad_reflection_exhausts_two_retries(fact_db):
    rows, audit = read_with_repair(SqlGuard(fact_db), "SELECT missing FROM orders", {},
                                   lambda sql, reason: sql, purpose="修复预算")
    assert rows == [] and len(audit["attempts"]) == 3 and not audit["repaired"]


def test_engine_error_can_be_repaired(fact_db):
    rows, audit = read_with_repair(SqlGuard(fact_db), "SELECT region FROM customers WHERE customer_id=:id", {},
                                   lambda sql, reason: "SELECT region FROM customers LIMIT 1", purpose="缺失绑定值")
    assert rows and audit["attempts"][0]["error"]["layer"] == "sqlite" and audit["repaired"]
