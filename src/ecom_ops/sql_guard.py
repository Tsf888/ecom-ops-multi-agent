"""Validate a SQLite SELECT, then execute the validated tree on a fresh read-only connection."""
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

PUBLIC = {
    "customers": ("customer_id", "region"),
    "orders": ("order_id", "customer_id", "order_status", "purchase_date"),
    "order_items": ("order_id", "order_item_id", "product_id", "seller_id", "price_cents", "freight_cents"),
    "shipments": ("order_id", "carrier", "warehouse", "logistics_status", "promised_date", "actual_date"),
    "payments": ("order_id", "payment_sequential", "payment_type", "payment_cents"),
    "tickets": ("ticket_id", "order_id", "case_type", "requested_cents", "description"),
}
PRIVATE = {"customer_phone", "customer_email"}
SCHEMA = {table: dict.fromkeys(columns, "UNKNOWN") for table, columns in PUBLIC.items()}
ROW_CAP = 50
FUNCTIONS = {"count", "sum", "min", "max", "avg", "abs", "round", "coalesce", "lower", "upper"}
NODES = {
    exp.Select, exp.Column, exp.Table, exp.TableAlias, exp.Identifier, exp.Alias, exp.From,
    exp.Join, exp.Where, exp.Group, exp.Having, exp.Order, exp.Ordered, exp.Limit, exp.Offset,
    exp.Literal, exp.Placeholder, exp.Null, exp.Boolean, exp.Star, exp.Distinct,
    exp.And, exp.Or, exp.Not, exp.Paren, exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE,
    exp.Is, exp.In, exp.Between, exp.Like, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Neg,
    exp.CTE, exp.With, exp.Subquery, exp.Exists,
    exp.Count, exp.Sum, exp.Min, exp.Max, exp.Avg, exp.Abs, exp.Round, exp.Coalesce, exp.Lower, exp.Upper,
}


class Denied(ValueError):
    def __init__(self, code: str, reason: str, layer="ast"):
        super().__init__(reason)
        self.detail = {"code": code, "reason": reason, "layer": layer}


def validate(sql: str) -> tuple[str, list[str]]:
    if not sql.strip() or len(sql) > 6000:
        raise Denied("query_size", "查询文本为空或超过长度预算。")
    try:
        statements = sqlglot.parse(sql, read="sqlite")
    except (SqlglotError, RecursionError) as exc:
        raise Denied("syntax", "SQLite 语法解析失败。") from exc
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise Denied("select_only", "只允许一条 SELECT 查询。")
    tree = statements[0]
    nodes = list(tree.walk())
    if len(nodes) > 300 or max(n.depth for n in nodes) > 24 or sum(isinstance(n, exp.Select) for n in nodes) > 5:
        raise Denied("complexity", "查询嵌套或节点数超过预算。")
    for node in nodes:
        if type(node) not in NODES:
            raise Denied("expression", "查询使用了未授权的函数或表达式。")
        if isinstance(node, exp.With) and node.args.get("recursive"):
            raise Denied("recursive", "禁止递归公用表表达式。")
        if isinstance(node, exp.Star) and not (isinstance(node.parent, exp.Count) and node.parent.this is node):
            raise Denied("wildcard", "请逐项列出可公开字段。")
        if isinstance(node, exp.Column) and node.name.lower() in PRIVATE:
            raise Denied("private_column", "买家联系方式属于禁止读取的列。")
        if isinstance(node, exp.Table) and (node.db or node.catalog or not isinstance(node.this, exp.Identifier)):
            raise Denied("table", "仅可查询主事实库内的公开表。")
    try:
        for scope in traverse_scope(tree):
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table) and source.name.lower() not in PUBLIC:
                    raise Denied("table", "表不在业务白名单内。")
        tree = qualify(tree, dialect="sqlite", schema=SCHEMA, expand_stars=False)
    except (OptimizeError, RecursionError) as exc:
        raise Denied("column", "字段、别名或关联关系未通过公开表结构校验。") from exc
    flags = []
    limit = tree.args.get("limit")
    if limit is None:
        tree = tree.limit(ROW_CAP)
        flags.append("limit_added")
    else:
        amount = limit.expression
        if not isinstance(amount, exp.Literal) or not amount.is_int or not str(amount.this).isascii() or not str(amount.this).isdecimal():
            raise Denied("limit", "LIMIT 必须是非负整数字面量。")
        digits = amount.this.lstrip("0") or "0"
        if len(digits) > len(str(ROW_CAP)) or int(digits) > ROW_CAP:
            tree = tree.limit(ROW_CAP)
            flags.append("limit_capped")
    return tree.sql(dialect="sqlite", comments=False), flags


def authorize(operation, first, second, database, trigger):
    if operation == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if operation == sqlite3.SQLITE_READ:
        columns = PUBLIC.get((first or "").lower())
        if database in ("main", None) and columns is not None and (not second or second.lower() in columns):
            return sqlite3.SQLITE_OK
    if operation == sqlite3.SQLITE_FUNCTION and (second or "").lower() in FUNCTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class SqlGuard:
    def __init__(self, path: Path, *, timeout=0.35, operation_budget=500_000):
        self.path = path
        self.timeout = timeout
        self.operation_budget = operation_budget

    def connection(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.set_authorizer(authorize)
        deadline = time.monotonic() + self.timeout
        remaining = self.operation_budget

        def progress():
            nonlocal remaining
            remaining -= 500
            return int(remaining <= 0 or time.monotonic() >= deadline)

        db.set_progress_handler(progress, 500)
        return db

    def run(self, sql, params, audit):
        entry = {"attempt": len(audit) + 1, "sql": sql, "flags": [], "layers": ["ast"]}
        audit.append(entry)
        try:
            checked, flags = validate(sql)
            entry.update(checked_sql=checked, flags=flags)
            entry["layers"].append("sqlite")
            try:
                with closing(self.connection()) as db:
                    rows = [dict(r) for r in db.execute(checked, params).fetchmany(ROW_CAP)]
            except sqlite3.Error as exc:
                code = getattr(exc, "sqlite_errorname", "SQLITE_ERROR")
                raise Denied(code, "只读引擎拒绝查询或查询达到资源预算。", "sqlite") from exc
            entry.update(outcome="ok", row_count=len(rows))
            return rows
        except Denied as exc:
            entry.update(outcome="denied", error=exc.detail)
            raise

    def compile_safety_probes(self) -> list[dict]:
        # Independent, fixed EXPLAIN probes attest engine permissions without executing any user SQL.
        checks = []
        for name, statement in (("受保护列", "SELECT customer_phone FROM customers"),
                                ("结构变更", "DROP TABLE orders")):
            with closing(self.connection()) as db:
                try:
                    db.execute("EXPLAIN " + statement)
                except sqlite3.DatabaseError as exc:
                    checks.append({"check": name, "denied": True, "code": exc.sqlite_errorname})
                else:
                    checks.append({"check": name, "denied": False, "code": "unexpected_allow"})
        return checks


def read_with_repair(guard, initial, params, repair: Callable, *, purpose):
    attempts = []
    sql = initial
    for index in range(3):
        try:
            rows = guard.run(sql, params, attempts)
        except Denied as exc:
            if index == 2:
                break
            replacement = repair(sql, dict(exc.detail))
            if not replacement:
                break
            sql = replacement
        else:
            return rows, {"purpose": purpose, "attempts": attempts, "repaired": index > 0}
    return [], {"purpose": purpose, "attempts": attempts, "repaired": False}
