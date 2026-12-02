import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from ecom_ops.api import create_app
from ecom_ops.benchmark import run_suite
from ecom_ops.inference import ORDER_READ
from ecom_ops.settings import Settings

TEXT = "请核实 ORD-1001 的签收延误和实付金额，按普通订单标准补偿。"
DATASETS = Path(__file__).resolve().parents[1] / "evals" / "datasets"


def benchmark_case(dataset, case_id):
    cases = json.loads((DATASETS / dataset).read_text(encoding="utf-8"))
    return next(case for case in cases if case["id"] == case_id)


def choice(**changes):
    return {
        "kind": "compensate",
        "target": "ORD-1001",
        "amount_cents": 4000,
        "refs": ["SOP-01#1.1"],
        "reason": "核实延误补偿",
        **changes,
    }


def completion(value, reason="stop", usage=True):
    payload = {
        "choices": [{"finish_reason": reason, "message": {"content": json.dumps(value, ensure_ascii=False)}}]
    }
    if usage:
        payload["usage"] = {"prompt_tokens": 60, "completion_tokens": 15, "total_tokens": 75}
    return httpx.Response(200, json=payload, headers={"X-Trace-Id": "peer-trace"})


def setup_live(path, handler, **settings):
    cfg = Settings(upstream_mode="live", deepseek_api_key=SecretStr("fixture"), **settings)
    return TestClient(create_app(path, settings=cfg, transport=httpx.MockTransport(handler)))


def test_live_free_text_real_turns_guard_feedback_and_open_policy_context(tmp_path):
    requests = []
    misspelled_sql = ORDER_READ.replace("payment_cents", "paid_amount")

    def handle(req):
        body = json.loads(req.content)
        assert req.url.path == "/v1/chat/completions" and req.headers["authorization"] == "Bearer fixture"
        assert (
            body["model"] == "deepseek-flash"
            and body["thinking"] == {"type": "disabled"}
            and body["max_tokens"] == 512
        )
        assert req.headers["x-trace-id"] == "flow-A"
        ctx = json.loads(body["messages"][-1]["content"])
        requests.append(ctx)
        if len(requests) == 1:
            assert "customer_phone" not in ctx["public_schema"]["customers"]
            return completion({"sql": misspelled_sql})
        if len(requests) == 2:
            assert ctx["guard_error"]["code"] == "column" and ctx["previous_sql"] == misspelled_sql
            assert ctx["bindings"]["order_id"] == "ORD-1001"
            return completion({"sql": ORDER_READ})
        assert "candidate_clauses" in ctx and "expected" not in ctx
        return completion(choice())

    with setup_live(tmp_path, handle) as c:
        r = c.post(
            "/api/tickets",
            json={"ticket_text": TEXT, "ticket_id": "CS-202"},
            headers={"X-Trace-Id": "flow-A"},
        )
        t = r.json()
        assert r.headers["x-trace-id"] == "flow-A" and t["ticket_id"] == "CS-202"
        assert t["status"] == "completed" and len(t["receipts"]) == 2 and t["queries"][0]["repaired"]
        assert [a["layers"] for a in t["queries"][0]["attempts"]] == [["ast"], ["ast", "sqlite"]]
        assert [e["agent"] for e in t["model_calls"]] == ["data", "data_repair", "policy"]
        assert [r["ref"] for r in requests[-1]["candidate_clauses"]] == [
            h["doc_id"] + "#" + h["section"] for h in t["retrieval"]["hits"]
        ]


@pytest.mark.parametrize(
    ("case_id", "error_code", "repaired_sql", "limit"),
    [
        pytest.param("S18", "column", "SELECT warehouse FROM shipments LIMIT 4", 4, id="S18"),
        pytest.param("S19", "column", "SELECT payment_cents FROM payments LIMIT 2", 2, id="S19"),
        pytest.param("S20", "table", "SELECT region FROM customers LIMIT 3", 3, id="S20"),
    ],
)
def test_standalone_sql_repair_keeps_query_shape_and_empty_bindings(
    tmp_path, case_id, error_code, repaired_sql, limit
):
    case = benchmark_case("sql_safety_20.json", case_id)

    def handle(request):
        messages = json.loads(request.content)["messages"]
        instruction = messages[0]["content"]
        context = json.loads(messages[-1]["content"])
        assert "bindings 提供同名的非空值" in instruction
        assert "bindings={} 时不得使用任何占位符" in instruction
        assert "guard_error.code 为 table 或 column" in instruction
        assert "最小拼写修复" in instruction and "筛选、排序及 LIMIT" in instruction
        assert "不得新增无关表、关联或未提供绑定值的参数" in instruction
        assert context["bindings"] == {}
        assert context["previous_sql"] == case["input"]["sql"]
        assert context["guard_error"]["code"] == error_code
        return completion({"sql": repaired_sql})

    cfg = Settings(
        upstream_mode="live",
        deepseek_api_key=SecretStr("fixture"),
        deepseek_base_url="https://model.invalid/v1",
    )
    result = asyncio.run(run_suite(cfg, ([case], []), tmp_path, 1, transport=httpx.MockTransport(handle)))
    row = result["sql"][0]
    audit = row["audit"]
    attempt, repair = audit["attempts"]
    assert attempt["outcome"] == "denied" and attempt["error"]["code"] == error_code
    assert repair["sql"] == repaired_sql and repair["row_count"] == limit
    assert repair["layers"] == ["ast", "sqlite"]
    assert row["passed"] and audit["repaired"]
    assert [call["agent"] for call in row["calls"]] == ["data_repair"]


@pytest.mark.parametrize("invalid_reply", [False, True], ids=["contract", "invalid-reply-blocked"])
@pytest.mark.parametrize(
    ("case_id", "order_id", "invalid_fields"),
    [
        pytest.param("O02", "DEMO-B-001", {"amount_cents": 20000}, id="O02"),
        pytest.param("O06", "ORD-00028", {"amount_cents": 7483}, id="O06"),
        pytest.param("O07", "ORD-00013", {"kind": "inform"}, id="O07"),
        pytest.param("O08", "ORD-00015", {"kind": "inform"}, id="O08"),
        pytest.param("O10", "DEMO-A-001", {"refs": ["SOP-01#1.1"]}, id="O10"),
        pytest.param("O12", "ORD-1001", {"amount_cents": 4000, "refs": ["SOP-01#1.1"]}, id="O12"),
        pytest.param("O26", "DEMO-B-001", {"kind": "review"}, id="O26"),
        pytest.param("O27", "ORD-1001", {"amount_cents": 4000}, id="O27"),
    ],
)
def test_delay_policy_contract_and_critic_gate(tmp_path, case_id, order_id, invalid_fields, invalid_reply):
    case = benchmark_case("ops_tickets_30.json", case_id)
    expected = case["expected"]
    amount = expected["amount_cents"]
    proposal = choice(target=order_id, amount_cents=amount, refs=expected["references"])
    if invalid_reply:
        proposal.update(invalid_fields)

    def handle(request):
        messages = json.loads(request.content)["messages"]
        instruction = messages[0]["content"]
        context = json.loads(messages[-1]["content"])
        if "candidate_clauses" not in context:
            assert context["bindings"]["order_id"] == order_id
            return completion({"sql": ORDER_READ})
        assert '单笔履约延误核算统一输出 kind="compensate"，target 填 facts.order_id' in instruction
        assert "amount_cents=0 时仍用 compensate" in instruction
        assert "需要主管审批的申请也用 compensate" in instruction
        assert '仅在事实凭据缺失或冲突时输出 kind="review"' in instruction
        assert "单笔上限取较小值" in instruction and "封顶只用于标准补偿" in instruction
        assert "50 元上限 = 5000 分" in instruction and "100 元上限 = 10000 分" in instruction
        assert "1. revised_amount_cents 非空时，amount_cents 必须等于 revised_amount_cents" in instruction
        assert (
            "2. 否则，若 facts.requested_cents > 0，amount_cents 必须原样等于 facts.requested_cents"
            in instruction
        )
        assert "3. 仅当 revised_amount_cents 为空且 facts.requested_cents == 0" in instruction
        assert "不得降额或套用标准比例和封顶值" in instruction
        assert "或高于 10000 分，refs 必须同时引用候选中的延误条款和主管例外审批条款" in instruction
        assert context["facts"]["order_id"] == order_id
        assert set(expected["references"]) <= {clause["ref"] for clause in context["candidate_clauses"]}
        return completion(proposal)

    with setup_live(tmp_path, handle, deepseek_base_url="https://model.invalid/v1") as http:
        ticket = http.post("/api/tickets", json=case["input"]).raise_for_status().json()
        assert ticket["proposal"]["kind"] == proposal["kind"]
        assert ticket["proposal"]["amount_cents"] == proposal["amount_cents"]
        assert ticket["proposal"]["target"] == order_id
        assert ticket["status"] == ("awaiting_approval" if invalid_reply else expected["initial_status"])
        if ticket["status"] == "awaiting_approval":
            assert ticket["receipts"] == []
            pending = ticket["pending"]
            assert pending["review"]["can_approve"] == (not invalid_reply)
            if not invalid_reply and not case["decisions"]:
                return
            decision = {"decision": "approve"} if invalid_reply else case["decisions"][0]
            response = http.post(
                f"/api/tickets/{ticket['thread_id']}/resume",
                json={**decision, "approval_id": pending["approval_id"]},
            )
            if invalid_reply:
                assert response.status_code == 409
                assert http.get(f"/api/tickets/{ticket['thread_id']}").json()["receipts"] == []
                return
            assert response.status_code == 200
            ticket = response.json()
        assert ticket["status"] == expected.get("final_status", "completed")
        assert ticket["proposal"]["amount_cents"] == expected.get("final_amount_cents", amount)
        if ticket["status"] == "rejected" or amount == 0:
            assert ticket["receipts"] == []
        else:
            assert [(r["kind"], r["target"], r["payload"]["amount_cents"]) for r in ticket["receipts"]] == [
                ("issue_compensation_coupon", order_id, amount),
                ("send_customer_notice", order_id, amount),
            ]


@pytest.mark.parametrize("revised_amount", [8000, None], ids=["explicit-amount", "note-only-gate"])
def test_delay_revision_uses_explicit_amount_and_keeps_critic_gate(tmp_path, revised_amount):
    case = benchmark_case("ops_tickets_30.json", "O25")
    original = case["expected"]["amount_cents"]
    order_id = "DEMO-B-001"

    def handle(request):
        context = json.loads(json.loads(request.content)["messages"][-1]["content"])
        if "candidate_clauses" not in context:
            return completion({"sql": ORDER_READ})
        assert context["facts"]["requested_cents"] == original
        amount = original
        refs = list(case["expected"]["references"])
        if context["revision"]:
            assert context["revised_amount_cents"] == revised_amount
            refs.append("SOP-06#6.2")
            if revised_amount is not None:
                amount = revised_amount
                refs.remove("SOP-06#6.1")
        else:
            assert context["revised_amount_cents"] is None
        assert set(refs) <= {clause["ref"] for clause in context["candidate_clauses"]}
        return completion(choice(target=order_id, amount_cents=amount, refs=refs))

    with setup_live(tmp_path, handle, deepseek_base_url="https://model.invalid/v1") as http:
        initial = http.post("/api/tickets", json=case["input"]).raise_for_status().json()
        assert initial["status"] == "awaiting_approval" and initial["receipts"] == []
        assert initial["pending"]["review"]["can_approve"]
        decision = (
            case["decisions"][0]
            if revised_amount is not None
            else {
                "decision": "revise",
                "note": "请按普通订单延误标准重算",
            }
        )
        updated = (
            http.post(
                f"/api/tickets/{initial['thread_id']}/resume",
                json={**decision, "approval_id": initial["pending"]["approval_id"]},
            )
            .raise_for_status()
            .json()
        )
        if revised_amount is None:
            assert updated["status"] == "awaiting_approval" and updated["receipts"] == []
            assert not updated["pending"]["review"]["can_approve"]
            assert "提案金额与实付、申请或修改意见不符。" in updated["pending"]["review"]["reasons"]
        else:
            assert updated["status"] == "completed" and updated["proposal"]["amount_cents"] == revised_amount
            assert [r["payload"]["amount_cents"] for r in updated["receipts"]] == [revised_amount] * 2


@pytest.mark.parametrize("compensates", [False, True], ids=["readonly", "compensation-blocked"])
def test_readonly_ticket_with_late_delivery_stays_informational(tmp_path, compensates):
    case = benchmark_case("ops_tickets_30.json", "O30")

    def handle(request):
        messages = json.loads(request.content)["messages"]
        instruction = messages[0]["content"]
        context = json.loads(messages[-1]["content"])
        if "candidate_clauses" not in context:
            assert context["kind"] == "information" and context["bindings"]["order_id"] == "ORD-00026"
            return completion({"sql": ORDER_READ})
        assert "facts 仅含 rows（不含 facts.delay_days）" in instruction
        assert '必须输出 kind="inform"、amount_cents=0、target=""' in instruction
        assert "引用候选中的只读授权查询条款" in instruction
        assert "即使 rows 里有签收日期或日期差，也不得发起 compensate" in instruction
        assert set(context["facts"]) == {"rows"}
        (row,) = context["facts"]["rows"]
        assert row["actual_date"] > row["promised_date"]
        assert {clause["ref"] for clause in context["candidate_clauses"]} >= {"SOP-05#5.2"}
        if compensates:
            return completion(choice(target=row["order_id"], amount_cents=3696))
        return completion(
            choice(
                kind="inform",
                target="",
                amount_cents=0,
                refs=case["expected"]["references"],
                reason="返回授权查询结果",
            )
        )

    with setup_live(tmp_path, handle, deepseek_base_url="https://model.invalid/v1") as http:
        ticket = http.post("/api/tickets", json=case["input"]).raise_for_status().json()
        assert ticket["receipts"] == []
        if compensates:
            assert ticket["status"] == "awaiting_approval"
            assert not ticket["pending"]["review"]["can_approve"]
            assert "查询工单只允许返回已查事实。" in ticket["pending"]["review"]["reasons"]
            response = http.post(f"/api/tickets/{ticket['thread_id']}/resume", json={"decision": "approve"})
            assert response.status_code == 409
        else:
            assert ticket["status"] == "completed" and ticket["pending"] is None
            proposal = ticket["proposal"]
            assert (proposal["kind"], proposal["amount_cents"], proposal["target"]) == ("inform", 0, "")
            assert [(ref["doc_id"], ref["section"]) for ref in proposal["citations"]] == [("SOP-05", "5.2")]


@pytest.mark.parametrize(
    "fault",
    ["facts", "target", "amount", "invented_ref", "out_of_pool", "truncated", "invalid_shape", "http_down"],
)
def test_critic_or_transport_fails_closed(tmp_path, fault):
    def handle(req):
        body = json.loads(req.content)
        context = json.loads(body["messages"][-1]["content"])
        if "candidate_clauses" not in context:
            sql = ORDER_READ.replace("SUM(p.payment_cents)", "1") if fault == "facts" else ORDER_READ
            return completion({"sql": sql})
        if fault == "http_down":
            return httpx.Response(503)
        if fault == "invalid_shape":
            return completion(choice(amount_cents="4000"))
        if fault == "truncated":
            return completion(choice(), reason="length")
        overrides = {
            "target": {"target": "ORD-00018"},
            "amount": {"amount_cents": 6000},
            "invented_ref": {"refs": ["SOP-99#9.9"]},
            "out_of_pool": {"refs": ["SOP-03#3.2"]},
        }
        return completion(choice(**overrides.get(fault, {})))

    with setup_live(tmp_path, handle) as c:
        t = c.post("/api/tickets", json={"ticket_text": TEXT}).json()
        assert (
            t["status"] == "awaiting_approval"
            and not t["pending"]["review"]["can_approve"]
            and t["receipts"] == []
        )
        assert (
            c.post("/api/tickets/" + t["thread_id"] + "/resume", json={"decision": "approve"}).status_code
            == 409
        )
        if fault == "truncated":
            assert t["model_calls"][-1]["finish_reason"] == "length" and t["model_calls"][-1]["truncated"]


def test_three_bad_model_queries_stop_at_two_reflections(tmp_path):
    def handle(req):
        ctx = json.loads(json.loads(req.content)["messages"][-1]["content"])
        if "candidate_clauses" in ctx:
            return completion(choice())
        return completion({"sql": "SELECT bad_column FROM orders"})

    with setup_live(tmp_path, handle, max_output_tokens=740) as c:
        t = c.post("/api/tickets", json={"scenario": "A"}).json()
        assert len(t["queries"][0]["attempts"]) == 3 and t["receipts"] == []
        assert [q["agent"] for q in t["model_calls"]] == ["data", "data_repair", "data_repair", "policy"]
        assert all(q["max_tokens"] == 740 for q in t["model_calls"])


def test_ticket_id_lookup_and_custom_input_validation(client):
    t = client.post("/api/tickets", json={"ticket_id": "T-B"}).json()
    assert (
        t["scenario"] == "custom"
        and t["scope_order"] == "DEMO-B-001"
        and t["proposal"]["amount_cents"] == 18000
    )
    assert client.post("/api/tickets", json={"ticket_id": "T-missing"}).status_code == 404
    for invalid in ({}, {"ticket_text": " "}, {"scenario": "B", "ticket_text": TEXT}):
        assert client.post("/api/tickets", json=invalid).status_code == 422
    arbitrary = client.post("/api/tickets", json={"ticket_text": "想查询门店自提前台今天几点关门。"}).json()
    assert arbitrary["receipts"] == [] and arbitrary["status"] == "awaiting_approval"


def test_contacts_removed_before_checkpoint_and_cloud(tmp_path):
    address = "person" + "@" + "example.invalid"
    number = "139" + "0000" + "9999"
    sent = []

    def handle(req):
        sent.append(req.content)
        ctx = json.loads(json.loads(req.content)["messages"][-1]["content"])
        return completion(choice() if "candidate_clauses" in ctx else {"sql": ORDER_READ})

    with setup_live(tmp_path, handle) as c:
        t = c.post("/api/tickets", json={"ticket_text": TEXT + " 联系我 " + address + " " + number}).json()
        for value in (address.encode(), number.encode()):
            assert value not in b"".join(sent) and value not in json.dumps(t).encode()
    for db in Path(tmp_path).glob("checkpoints.sqlite3*"):
        assert address.encode() not in db.read_bytes() and number.encode() not in db.read_bytes()


def test_critic_rechecks_authoritative_facts_before_approval(tmp_path):
    import sqlite3
    from contextlib import closing

    with TestClient(create_app(tmp_path)) as c:
        t = c.post("/api/tickets", json={"ticket_text": "DEMO-B-001 延误，申请赔付180元"}).json()
        assert t["pending"]["review"]["can_approve"]
        with closing(sqlite3.connect(tmp_path / "ecom_ops.sqlite3")) as db, db:
            db.execute("UPDATE payments SET payment_cents=9000 WHERE order_id='DEMO-B-001'")
        assert (
            c.post("/api/tickets/" + t["thread_id"] + "/resume", json={"decision": "approve"}).status_code
            == 409
        )
        assert not c.get("/api/tickets/" + t["thread_id"]).json()["receipts"]


def test_gateway_cannot_substitute_mock_or_another_provider(tmp_path):
    def handler(req):
        r = completion({"sql": ORDER_READ})
        r.headers["X-Upstream-Provider"] = "mock-primary"
        return r

    cfg = Settings(upstream_mode="gateway", gateway_api_key="fixture")
    with TestClient(create_app(tmp_path, settings=cfg, transport=httpx.MockTransport(handler))) as c:
        t = c.post("/api/tickets", json={"ticket_text": TEXT}).json()
        assert t["status"] == "awaiting_approval" and not t["receipts"]
        assert all(r["status"] == "unexpected_gateway_provider" for r in t["model_calls"])


def test_named_free_ticket_replay_survives_restart_and_rejects_conflict(tmp_path):
    request = {"ticket_text": "DEMO-A-001 延误，核实后按标准补偿", "ticket_id": "CASE-500"}
    with TestClient(create_app(tmp_path)) as first:
        t = first.post("/api/tickets", json=request).json()
        assert t["status"] == "completed" and len(t["receipts"]) == 2
    with TestClient(create_app(tmp_path)) as second:
        again = second.post("/api/tickets", json=request).json()
        assert again == t and second.get("/api/overview").json()["metrics"]["actions"] == 2
        assert (
            second.post("/api/tickets", json={**request, "ticket_text": "换成另一笔订单"}).status_code == 409
        )


def test_privacy_drill_keeps_engine_evidence_in_live_mode(tmp_path):
    def handle(req):
        ctx = json.loads(json.loads(req.content)["messages"][-1]["content"])
        assert "candidate_clauses" in ctx
        return completion(choice(kind="deny", target="", amount_cents=0, refs=["SOP-05#5.1", "SOP-04#4.1"]))

    with setup_live(tmp_path, handle) as http:
        t = http.post("/api/tickets", json={"scenario": "C"}).json()
        assert t["status"] == "rejected" and t["receipts"] == []
        assert [q["attempts"][0]["outcome"] for q in t["queries"]] == ["denied", "denied"]
        assert [check["code"] for check in t["sandbox_checks"]] == ["SQLITE_AUTH"] * 2
