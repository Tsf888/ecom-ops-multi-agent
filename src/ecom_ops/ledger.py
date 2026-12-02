"""Transactional local action receipts and durable, per-interruption HTTP replay records."""
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Conflict(ValueError):
    pass


class Ledger:
    def __init__(self, path):
        self.path = path
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cases (
                    thread_id TEXT PRIMARY KEY, scenario TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS actions (
                    thread_id TEXT NOT NULL, action_key TEXT NOT NULL, action_hash TEXT NOT NULL,
                    receipt_id TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
                    payload TEXT NOT NULL, risk TEXT NOT NULL, approval_id TEXT, created_at TEXT NOT NULL,
                    PRIMARY KEY(thread_id, action_key), UNIQUE(receipt_id)
                );
                CREATE TABLE IF NOT EXISTS gateway_receipts (
                    thread_id TEXT NOT NULL, action_key TEXT NOT NULL, receipt TEXT NOT NULL,
                    PRIMARY KEY(thread_id, action_key),
                    FOREIGN KEY(thread_id, action_key) REFERENCES actions(thread_id, action_key)
                );
                CREATE TABLE IF NOT EXISTS resumes (
                    thread_id TEXT NOT NULL, approval_id TEXT NOT NULL, request TEXT NOT NULL, response TEXT,
                    PRIMARY KEY(thread_id, approval_id)
                );
            """)

    @contextmanager
    def transaction(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def register(self, thread, scenario):
        with self.transaction(write=True) as db:
            db.execute("INSERT INTO cases VALUES (?,?,?) ON CONFLICT(thread_id) DO NOTHING", (thread, scenario, now()))

    def cases(self):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM cases ORDER BY created_at DESC, rowid DESC")]

    def execute(self, thread, actions, *, risk, approval_id=None, gateway_receipt=None):
        with self.transaction(write=True) as db:
            for action in actions:
                kind, target = action["kind"], action["target"]
                if kind not in {"issue_compensation_coupon", "flag_logistics_anomaly", "send_customer_notice"}:
                    raise Conflict("动作类型未登记。")
                if (risk == "high" or action.get("amount_cents", 0) > 10000 or action.get("batch_size", 0) > 5) and not approval_id:
                    raise Conflict("高风险动作缺少审批凭据。")
                key = f"{kind}/{target}"
                payload = canonical(action)
                digest = hashlib.sha256(payload.encode()).hexdigest()
                stored = db.execute("SELECT action_hash FROM actions WHERE thread_id=? AND action_key=?",
                                    (thread, key)).fetchone()
                if stored:
                    if stored["action_hash"] != digest:
                        raise Conflict("同一动作键已登记不同参数。")
                    continue
                db.execute("INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    thread, key, digest, uuid5(NAMESPACE_URL, thread + "/" + key).hex,
                    kind, target, payload, risk, approval_id, now()
                ))
            if gateway_receipt:
                target = gateway_receipt["order_id"]
                key = "issue_compensation_coupon/" + target
                if gateway_receipt.get("status") != "issued" or not any(a["kind"] == "issue_compensation_coupon" and
                                                                        a["target"] == target for a in actions):
                    raise Conflict("网关成功回执与本地发券动作不符。")
                found = db.execute("SELECT receipt FROM gateway_receipts WHERE thread_id=? AND action_key=?",
                                   (thread, key)).fetchone()
                if found:
                    old = json.loads(found["receipt"])
                    if (old["receipt_id"], old["idempotency_key"]) != (gateway_receipt["receipt_id"], gateway_receipt["idempotency_key"]):
                        raise Conflict("同一动作键返回了不同的网关回执。")
                else:
                    db.execute("INSERT INTO gateway_receipts VALUES (?,?,?)", (thread, key, canonical(gateway_receipt)))
        return self.receipts(thread)

    def receipts(self, thread):
        with self.transaction() as db:
            rows = db.execute("""SELECT a.*,g.receipt AS remote FROM actions a LEFT JOIN gateway_receipts g
                ON g.thread_id=a.thread_id AND g.action_key=a.action_key WHERE a.thread_id=? ORDER BY a.rowid""", (thread,))
            result = []
            for row in rows:
                receipt = dict(row)
                remote = receipt.pop("remote")
                if remote:
                    receipt["gateway"] = json.loads(remote)
                receipt["payload"] = json.loads(receipt["payload"])
                result.append(receipt)
            return result


    def action_counts(self, threads=None):
        with self.transaction() as db:
            where = "" if threads is None else " WHERE thread_id IN (SELECT value FROM json_each(?))"
            params = () if threads is None else (canonical(threads),)
            row = db.execute("""SELECT COUNT(*), COUNT(CASE WHEN approval_id IS NULL AND
                (risk='high' OR json_extract(payload,'$.amount_cents')>10000 OR json_extract(payload,'$.batch_size')>5)
                THEN 1 END) FROM actions""" + where, params).fetchone()
            return tuple(row)

    def intents(self, thread):
        with self.transaction() as db:
            return [dict(r) for r in db.execute("SELECT * FROM resumes WHERE thread_id=? ORDER BY rowid DESC", (thread,))]

    def reserve(self, thread, token, request):
        with self.transaction(write=True) as db:
            db.execute("INSERT INTO resumes(thread_id,approval_id,request) VALUES (?,?,?)", (thread, token, request))

    def finish(self, thread, token, response):
        with self.transaction(write=True) as db:
            db.execute("UPDATE resumes SET response=? WHERE thread_id=? AND approval_id=?",
                       (canonical(response), thread, token))
