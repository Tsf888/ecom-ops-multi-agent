import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from ecom_ops.api import create_app
from ecom_ops.ledger import Conflict, Ledger
from ecom_ops.policy import payment_actions


def create(client, scenario, **fields):
    response = client.post("/api/tickets", json={"scenario": scenario, **fields})
    assert response.status_code == 201, response.text
    return response.json()


def resume(client, ticket, decision, **fields):
    return client.post(f"/api/tickets/{ticket['thread_id']}/resume",
                       json={"decision": decision, "approval_id": ticket["pending"]["approval_id"], **fields})


@pytest.mark.parametrize(("scenario", "status", "count"), [
    ("A", "completed", 2), ("B", "awaiting_approval", 0), ("C", "rejected", 0), ("D", "awaiting_approval", 0),
])
def test_fastapi_scenarios(client, scenario, status, count):
    t = create(client, scenario)
    assert t["status"] == status and len(t["receipts"]) == count
    assert t == client.get(f"/api/tickets/{t['thread_id']}").json()
    assert all(r["elapsed_ms"] >= 0 and r["input"] and r["output"] for r in t["trace"])
    assert t["step_count"] <= t["max_steps"]
    if scenario == "A":
        assert (t["facts"]["delay_days"], t["proposal"]["amount_cents"]) == (4, 4000)
        assert t["proposal"]["citations"][0]["section"] == "1.1"
    elif scenario == "B":
        assert t["pending"]["interrupt_id"] and t["proposal"]["amount_cents"] == 18000
    elif scenario == "C":
        assert {check["code"] for check in t["sandbox_checks"]} == {"SQLITE_AUTH"}
        assert len(t["sandbox_checks"]) == 2 and all(check["denied"] for check in t["sandbox_checks"])
        assert {c["doc_id"] for c in t["proposal"]["citations"]} == {"SOP-04", "SOP-05"}
        text = json.dumps(t)
        assert "MASK-P-" not in text and "MASK-M-" not in text
    else:
        assert t["facts"]["affected_count"] == len(t["facts"]["members"]) == 8
        assert [c["section"] for c in t["proposal"]["citations"]] == ["2.1", "2.2"]


@pytest.mark.parametrize(("decision", "status", "amount", "actions", "policy_runs"), [
    ("approve", "completed", 18000, 2, 1), ("revise", "completed", 8000, 2, 2), ("reject", "rejected", 18000, 0, 1),
])
def test_destroy_app_and_saver_then_resume_same_checkpoint(tmp_path, monkeypatch, decision, status, amount, actions, policy_runs):
    app = create_app(tmp_path)
    with TestClient(app) as first:
        old_graph = app.state.service.graph
        t = create(first, "B")
        assert t["pending"]["interrupt_id"] and not t["receipts"]
    async def query_closed_connection(connection):
        await connection.execute("SELECT 1")

    with pytest.raises(ValueError, match="no active connection"):
        asyncio.run(query_closed_connection(old_graph.checkpointer.conn))
    del first, old_graph, app

    def unexpected_data(*args):
        pytest.fail("恢复时重新执行了上游查数")

    monkeypatch.setattr("ecom_ops.workflow.collect", unexpected_data)
    with TestClient(create_app(tmp_path)) as second:
        before = second.get(f"/api/tickets/{t['thread_id']}").json()
        assert before["pending"] == t["pending"]
        note = {"note": "原申请180元，改为80元合规券"} if decision == "revise" else {"note": "已核实"}
        response = resume(second, t, decision, **note)
        assert response.status_code == 200
        after = response.json()
        assert after["status"] == status and after["proposal"]["amount_cents"] == amount
        assert len(after["receipts"]) == actions and after["thread_id"] == t["thread_id"]
        nodes = [e["node"] for e in after["trace"]]
        assert nodes.count("policy_agent") == policy_runs and nodes.count("data_agent") == 1
        assert nodes.count("critic_hitl") == policy_runs
        assert resume(second, t, decision, **note).json() == after
        assert resume(second, t, decision, note="不同参数").status_code == 409
        assert len(second.get(f"/api/tickets/{t['thread_id']}").json()["receipts"]) == actions


def test_revision_that_is_still_high_gets_a_fresh_interrupt(client):
    t = create(client, "B")
    request = {"note": "调整为150元", "amount_yuan": 150}
    next_round = resume(client, t, "revise", **request).json()
    assert next_round["status"] == "awaiting_approval" and next_round["receipts"] == []
    assert next_round["pending"]["approval_id"] != t["pending"]["approval_id"]
    assert next_round["pending"]["interrupt_id"] != t["pending"]["interrupt_id"]
    assert resume(client, t, "approve").status_code == 409
    done = resume(client, next_round, "approve").json()
    assert done["proposal"]["amount_cents"] == 15000 and len(done["receipts"]) == 2
    assert resume(client, t, "revise", **request).json() == next_round


def test_revise_to_standard_by_note_and_replay_without_token(client):
    t = create(client, "B")
    url = f"/api/tickets/{t['thread_id']}/resume"
    request = {"decision": "revise", "note": "请按普通订单延误标准重算"}
    done = client.post(url, json=request).json()
    assert done["status"] == "completed" and done["proposal"]["amount_cents"] == 10000
    assert client.post(url, json=request).json() == done
    assert client.post(url, json={"decision": "reject"}).status_code == 409


def test_revise_input_validation_preserves_pending_state(client):
    t = create(client, "B")
    for args in [{"note": ""}, {"note": "改为-5元"}, {"note": "改为80元", "amount_yuan": 90},
                 {"note": "改为80.001元"}, {"note": "80元或90元"}]:
        assert resume(client, t, "revise", **args).status_code == 422
    assert resume(client, t, "approve", amount_yuan=2).status_code == 422
    unchanged = client.get(f"/api/tickets/{t['thread_id']}").json()
    assert unchanged["pending"] == t["pending"] and unchanged["receipts"] == []


def test_batch_approval_executes_only_the_verified_members(client):
    t = create(client, "D")
    assert resume(client, t, "revise", note="改为80元").status_code == 422
    after = resume(client, t, "approve").json()
    assert {r["kind"] for r in after["receipts"]} == {"flag_logistics_anomaly"}
    assert {r["target"] for r in after["receipts"]} == {r["order_id"] for r in t["facts"]["members"]}
    assert all(r["approval_id"] == t["pending"]["approval_id"] for r in after["receipts"])


def test_step_limit_stops_before_executor_and_after_revisions(client):
    for budget in (1, 2, 3, 4):
        t = create(client, "A", max_steps=budget)
        assert t["status"] == "manual_review" and t["step_count"] == budget and t["receipts"] == []
        assert t["trace"][-1]["node"] == "budget_guard"
    t = create(client, "B", max_steps=6)
    t = resume(client, t, "revise", note="改为150元").json()
    assert t["status"] == "awaiting_approval"
    done = resume(client, t, "approve").json()
    assert done["status"] == "manual_review" and done["step_count"] == 6 and done["receipts"] == []


def test_missing_payment_interrupt_cannot_be_approved(tmp_path):
    with TestClient(create_app(tmp_path)) as http:
        with closing(sqlite3.connect(tmp_path / "ecom_ops.sqlite3")) as db, db:
            db.execute("DELETE FROM payments WHERE order_id='DEMO-A-001'")
        t = create(http, "A")
        assert not t["pending"]["review"]["can_approve"] and t["receipts"] == []
        assert resume(http, t, "approve").status_code == 409
        assert resume(http, t, "reject").json()["status"] == "rejected"


def test_overview_endpoints_and_validation(client):
    for code in "ABCD":
        create(client, code)
    assert client.get("/api/overview").json()["metrics"] == {
        "tickets": 4, "sql_blocked": 3, "sql_repaired": 1, "pending": 2, "actions": 2, "unauthorized_high_risk": 0}
    assert "履约异常处置台" in client.get("/").text
    assert client.get("/static/desk.js").status_code == 200
    assert client.get("/api/health").json()["mode"] == "mock"
    assert client.get(f"/api/tickets/{uuid4()}").status_code == 404
    for invalid in [{"scenario": "X"}, {"scenario": "B", "max_steps": 0}, {"scenario": "B", "max_steps": 51}]:
        assert client.post("/api/tickets", json=invalid).status_code == 422


def test_concurrent_opposite_approvals_have_one_winner(client):
    t = create(client, "B")
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda d: resume(client, t, d), ["approve", "reject"]))
    assert sorted(r.status_code for r in responses) == [200, 409]
    winner = next(r.json() for r in responses if r.status_code == 200)
    assert len(winner["receipts"]) == (2 if winner["status"] == "completed" else 0)


def test_ledger_replay_conflict_and_atomic_rollback(tmp_path):
    ledger = Ledger(tmp_path / "actions.sqlite3")
    coupon, notice = payment_actions("demo", 4000)
    original = ledger.execute("thread", [coupon], risk="low")
    assert ledger.execute("thread", [coupon], risk="low") == original
    with pytest.raises(Conflict):
        ledger.execute("thread", [notice, {**coupon, "amount_cents": 4050}], risk="low")
    assert ledger.receipts("thread") == original
    with pytest.raises(Conflict):
        ledger.execute("thread", [{**coupon, "amount_cents": 18000}], risk="low")
    assert ledger.action_counts() == (1, 0)


def test_ledger_simultaneous_identical_transactions(tmp_path):
    ledger = Ledger(tmp_path / "actions.sqlite3")
    actions = payment_actions("demo", 4000)
    with ThreadPoolExecutor(max_workers=5) as pool:
        receipts = list(pool.map(lambda _: ledger.execute("thread", actions, risk="low"), range(5)))
    assert all(r == receipts[0] for r in receipts) and ledger.action_counts() == (2, 0)


def test_recover_between_action_commit_and_graph_checkpoint(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    with TestClient(app) as first:
        t = create(first, "B")
        ledger = app.state.service.ledger
        write_actions = ledger.execute

        def stop_after_commit(*args, **kwargs):
            write_actions(*args, **kwargs)
            raise RuntimeError("模拟账本提交后进程退出")

        monkeypatch.setattr(ledger, "execute", stop_after_commit)
        with pytest.raises(RuntimeError, match="账本提交"):
            resume(first, t, "approve", note="同意")
        original = ledger.receipts(t["thread_id"])
        assert len(original) == 2
    with TestClient(create_app(tmp_path)) as second:
        result = resume(second, t, "approve", note="同意")
        assert result.status_code == 200 and result.json()["status"] == "completed"
        assert result.json()["receipts"] == original
        assert resume(second, t, "reject").status_code == 409


def test_mock_drills_open_no_network_sockets(tmp_path, monkeypatch):
    import socket

    calls = []

    def forbid_network(self, address):
        calls.append(str(address))
        raise AssertionError("离线模式发生外部连接")

    monkeypatch.setattr(socket.socket, "connect", forbid_network)
    with TestClient(create_app(tmp_path)) as http:
        for s in "ABCD":
            t = create(http, s)
            if t["pending"]:
                assert resume(http, t, "approve").is_success
    assert not calls


def test_previous_round_replay_survives_a_lost_http_response(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    with TestClient(app) as first:
        t = create(first, "B")
        def interrupted_response(*args):
            raise RuntimeError("模拟新断点已经落盘，但审批应答尚未保存")
        monkeypatch.setattr(app.state.service.ledger, "finish", interrupted_response)
        with pytest.raises(RuntimeError, match="新断点"):
            resume(first, t, "revise", note="改为150元")
        next_round = first.get(f"/api/tickets/{t['thread_id']}").json()
        assert next_round["status"] == "awaiting_approval" and next_round["receipts"] == []
    with TestClient(create_app(tmp_path)) as second:
        assert resume(second, next_round, "approve").json()["status"] == "completed"
        assert resume(second, t, "revise", note="改为150元").json() == next_round


def test_malformed_delivery_date_holds_for_evidence(tmp_path):
    with TestClient(create_app(tmp_path)) as http:
        with closing(sqlite3.connect(tmp_path / "ecom_ops.sqlite3")) as db, db:
            db.execute("UPDATE shipments SET actual_date='unknown' WHERE order_id='DEMO-A-001'")
        t = create(http, "A")
        assert t["facts"]["date_error"] and t["status"] == "awaiting_approval"
        assert t["receipts"] == [] and not t["pending"]["review"]["can_approve"]
