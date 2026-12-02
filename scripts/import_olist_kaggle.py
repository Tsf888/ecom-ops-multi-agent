#!/usr/bin/env python3
"""Import the local Olist CSV distribution into a separate fact database."""
import argparse
import csv
import sqlite3
from decimal import Decimal
from pathlib import Path

from ecom_ops.database import publish_database


def rows(source, name):
    with (source / f"olist_{name}_dataset.csv").open(encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def cents(value):
    return int((Decimal(value) * 100).to_integral_exact())


def import_olist(source: Path, target: Path) -> None:
    def populate(db: sqlite3.Connection):
        db.executemany("INSERT INTO customers VALUES (?,?,NULL,NULL)", (
            (r["customer_id"], r["customer_state"]) for r in rows(source, "customers")
        ))
        for r in rows(source, "orders"):
            db.execute("INSERT INTO orders VALUES (?,?,?,?)", (
                r["order_id"], r["customer_id"], r["order_status"], r["order_purchase_timestamp"][:10]
            ))
            delivered = r["order_delivered_customer_date"][:10] or None
            db.execute("INSERT INTO shipments VALUES (?,NULL,NULL,?,?,?)", (
                r["order_id"], r["order_status"], r["order_estimated_delivery_date"][:10] or None, delivered
            ))
        db.executemany("INSERT INTO order_items VALUES (?,?,?,?,?,?)", (
            (r["order_id"], int(r["order_item_id"]), r["product_id"], r["seller_id"],
             cents(r["price"]), cents(r["freight_value"])) for r in rows(source, "order_items")
        ))
        db.executemany("INSERT INTO payments VALUES (?,?,?,?)", (
            (r["order_id"], int(r["payment_sequential"]), r["payment_type"], cents(r["payment_value"]))
            for r in rows(source, "order_payments")
        ))

    if not publish_database(target, populate):
        raise FileExistsError("目标库已存在，请为导入结果选择新文件。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="从本地 Kaggle Olist CSV 导入同构库，金额保留源数据币种")
    parser.add_argument("csv_dir", type=Path)
    parser.add_argument("--db", type=Path, default=Path(".state/olist_import.sqlite3"))
    args = parser.parse_args()
    try:
        import_olist(args.csv_dir, args.db)
    except (OSError, KeyError, ArithmeticError, sqlite3.Error) as exc:
        parser.exit(1, f"导入失败：{exc}\n")
    print("已导入订单、明细、支付、客户和配送记录。来源未提供的仓库、承运商与联系方式留空。")
