import csv
import importlib.util
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from ecom_ops.data_agent import collect
from ecom_ops.database import seed_database
from ecom_ops.knowledge import Knowledge
from ecom_ops.policy import assess, delay_rule, draft
from ecom_ops.sql_guard import SqlGuard

ROOT = Path(__file__).resolve().parents[1]


def test_seed_is_fast_complete_and_deterministic(tmp_path, fact_db):
    path = tmp_path / "another.sqlite3"
    start = time.perf_counter()
    assert seed_database(path) and time.perf_counter() - start < 2
    assert not seed_database(path)
    assert fact_db.read_bytes() == path.read_bytes()
    with closing(sqlite3.connect(path)) as db:
        assert [db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in
                ("orders", "order_items", "shipments", "payments", "customers", "tickets")] == [10000, 10000, 10000, 10000, 3000, 4]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_concurrent_seed_publishes_one_complete_file(tmp_path):
    path = tmp_path / "race.sqlite3"
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sum(pool.map(seed_database, [path] * 3)) == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 10000


def test_local_olist_import_and_atomic_failure(tmp_path):
    spec = importlib.util.spec_from_file_location("importer", ROOT / "scripts/import_olist_kaggle.py")
    importer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(importer)
    fixtures = {
        "customers": (["customer_id", "customer_state"], [["c1", "SP"]]),
        "orders": (["order_id", "customer_id", "order_status", "order_purchase_timestamp",
                    "order_delivered_customer_date", "order_estimated_delivery_date"],
                   [["o1", "c1", "delivered", "2018-01-01 09:00:00", "2018-01-07", "2018-01-05"]]),
        "order_items": (["order_id", "order_item_id", "product_id", "seller_id", "price", "freight_value"],
                        [["o1", "1", "p1", "s1", "10.20", "1.30"]]),
        "order_payments": (["order_id", "payment_sequential", "payment_type", "payment_value"],
                           [["o1", "1", "voucher", "5.20"], ["o1", "2", "credit_card", "6.30"]]),
    }
    target = tmp_path / "local.sqlite3"
    for name, (headers, values) in fixtures.items():
        with (tmp_path / f"olist_{name}_dataset.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(headers)
            writer.writerows(values)
    importer.import_olist(tmp_path, target)
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT SUM(payment_cents) FROM payments").fetchone() == (1150,)
        assert db.execute("SELECT price_cents,freight_cents FROM order_items").fetchone() == (1020, 130)
        assert db.execute("SELECT warehouse,carrier,actual_date FROM shipments").fetchone() == (None, None, "2018-01-07")
        assert db.execute("SELECT customer_phone,customer_email FROM customers").fetchone() == (None, None)
    with pytest.raises(FileExistsError):
        importer.import_olist(tmp_path, target)
    (tmp_path / "olist_order_items_dataset.csv").unlink()
    failed = tmp_path / "failed.sqlite3"
    with pytest.raises(FileNotFoundError):
        importer.import_olist(tmp_path, failed)
    assert not failed.exists() and not list(tmp_path.glob(".building-*"))


@pytest.mark.parametrize(("query", "doc", "number"), [
    ("买家原始手机号和邮箱", "SOP-05", "5.1"), ("包裹漏发补发", "SOP-03", "3.2"),
    ("大促仓库批量标记审批", "SOP-02", "2.2"), ("普通订单延误三至六天", "SOP-01", "1.1"),
])
def test_chinese_bm25_returns_authentic_sections(query, doc, number):
    knowledge = Knowledge()
    hit = knowledge.search(query)[0]
    assert (hit["doc_id"], hit["section"]) == (doc, number) and hit["score"] > 0
    assert knowledge.authentic(hit) and hit["excerpt"] in (ROOT / "knowledge/sops" / (doc + ".md")).read_text()
    assert len({key[0] for key in knowledge.sections}) == 6


@pytest.mark.parametrize(("days", "paid", "amount"), [(2, 99900, 0), (3, 105, 11), (6, 99900, 5000),
                                                      (7, 99900, 10000), (7, 505, 101)])
def test_money_boundaries_and_half_up(days, paid, amount):
    assert delay_rule(days, paid)[0] == amount


@pytest.mark.parametrize("change", ["amount", "action", "excerpt", "missing_clause", "dates"])
def test_critic_holds_conflicting_evidence(fact_db, change):
    k = Knowledge()
    state = {"scenario": "A", **collect(SqlGuard(fact_db), "A")}
    state["proposal"] = deepcopy(draft(state, k))
    p = state["proposal"]
    if change == "amount":
        p["amount_cents"] += 1
    elif change == "action":
        p["actions"][0]["target"] = "different"
    elif change == "excerpt":
        p["citations"][0]["excerpt"] = "错误引文"
    elif change == "missing_clause":
        p["citations"].clear()
    else:
        state["facts"]["delay_days"] += 1
    review = assess(state, k)
    assert review["verdict"] == "review" and not review["can_approve"]
