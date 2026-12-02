#!/usr/bin/env python3
import argparse
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from ecom_ops.database import seed_database

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成可复现的履约演练数据")
    parser.add_argument("--db", type=Path, default=Path(".state/ecom_ops.sqlite3"))
    path = parser.parse_args().db
    start = time.perf_counter()
    created = seed_database(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        count = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    print(f"{'已生成' if created else '已就绪'} {count:,} 笔订单，用时 {time.perf_counter() - start:.3f} 秒")
