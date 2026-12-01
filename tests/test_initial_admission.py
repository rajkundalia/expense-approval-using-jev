"""Initial admission, durable replay and operation-local atomicity."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from threading import Barrier
from uuid import uuid4

import pytest
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from expense_approval import initial_admission as admission
from expense_approval.claim_changes import (
    MalformedOperationReceipt,
    OperationIdConflict,
    UnverifiableReplayConflict,
)
from expense_approval.claim_input import ClaimInput, ReimbursementCategory
from expense_approval.claim_store import _InitialClaimInsertError, insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)

NOW = datetime(2026, 10, 31, 12, tzinfo=timezone.utc)


def payload(**changes):
    return {
        "employee_id": " Emp-1 ",
        "merchant_name": " Shop ",
        "invoice_number": "INV-1",
        "invoice_date": "2026-10-31",
        "invoice_item_name": "Running shoes",
        "invoice_item_amount": "1000.0000",
        "requested_reimbursement": "1000.00",
        "reimbursement_category": "WELLNESS",
        "employee_justification": "For running",
    } | changes


@pytest.fixture
def connection(tmp_path):
    path = tmp_path / "admission.sqlite3"
    initialize_database(path)
    with connect_database(path) as connection:
        with write_transaction(connection):
            yield connection


def fresh(connection, **changes):
    return admission._admit_fresh_initial_claim(
        connection,
        **{
            "operation_id": str(uuid4()),
            "raw_input": payload(),
            "submitted_at": NOW,
        }
        | changes,
    )


def snapshot(connection):
    return tuple(
        connection.execute(f"SELECT * FROM {table}").fetchall()
        for table in ("claims", "claim_revisions", "claim_events", "evaluations")
    )


def seed(connection, amount="29000", **changes):
    claim_id = insert_initial_claim(
        connection,
        raw_input=payload(
            invoice_number=str(uuid4()),
            invoice_item_amount=amount,
            requested_reimbursement=amount,
            **changes,
        ),
        submitted_at=NOW,
    )
    connection.execute(
        "UPDATE claims SET status='PROCESSABLE' WHERE claim_id=?", (claim_id,)
    )
    return claim_id


@pytest.mark.parametrize(
    "category,requested,restricted",
    [
        ("WELLNESS", "30000", False),
        ("WELLNESS", "30000.01", True),
        ("SMARTPHONE", "100000", False),
        ("SMARTPHONE", "100000.01", True),
        ("BROADBAND", "3000", False),
        ("BROADBAND", "3000.01", True),
        ("MOBILE_BILL", "750", False),
        ("MOBILE_BILL", "750.01", True),
        ("BUSINESS_HOTEL", "999999", False),
        ("BUSINESS_TRANSPORT", "999999", False),
    ],
)
def test_policy_boundaries_and_exact_receipt_contract(
    connection, category, requested, restricted
):
    raw = payload(
        reimbursement_category=category,
        invoice_item_amount=requested,
        requested_reimbursement=requested,
    )
    result = fresh(connection, raw_input=raw)
    assert result.outcome is (
        admission.AdmissionOutcome.POLICY_RESTRICTION
        if restricted
        else admission.AdmissionOutcome.ADMITTED
    )
    connection.row_factory = sqlite3.Row
    claim = connection.execute("SELECT * FROM claims").fetchone()
    revision = connection.execute("SELECT * FROM claim_revisions").fetchone()
    event = connection.execute(
        "SELECT * FROM claim_events WHERE event_id=?", (result.event_id,)
    ).fetchone()
    stored = connection.execute(
        "SELECT * FROM claim_events WHERE event_id=?",
        (result.initial_storage_event_id,),
    ).fetchone()
    assert (
        claim["status"],
        claim["state_version"],
        claim["current_evidence_version"],
    ) == ("POLICY_RESTRICTION" if restricted else None, 2 if restricted else 1, 1)
    assert claim["reason_code"] == result.claim_reason_code
    assert tuple(claim[name] for name in admission._COUNTERS) == (0, 0, 0, 0)
    assert claim["outstanding_question_event_id"] is None
    assert (
        revision["action_kind"],
        revision["disposition"],
        revision["evidence_version"],
    ) == ("INITIAL", "ACCEPTED", 1)
    assert event["event_kind"] == (
        "INITIAL_CLAIM_RESTRICTED" if restricted else "INITIAL_CLAIM_ADMITTED"
    )
    assert event["from_status"] is None and event["to_status"] == result.status_after
    assert event["evaluation_id"] is None
    assert event["revision_id"] == stored["revision_id"] == result.revision_id
    assert (
        event["claim_id"]
        == revision["claim_id"]
        == stored["claim_id"]
        == result.claim_id
    )
    assert (
        event["occurred_at"]
        == stored["occurred_at"]
        == revision["submitted_at"]
        == claim["submitted_at"]
    )
    assert stored["event_kind"] == "INITIAL_CLAIM_STORED"
    assert json.loads(stored["details_json"]) == {"state_version": 1}
    receipt = json.loads(event["details_json"])
    assert set(receipt) == {"format", "version", "request", "result"}
    assert (
        receipt["format"] == "initial-admission-receipt"
        and type(receipt["version"]) is int
    )
    assert receipt["version"] == 1
    assert receipt["request"] == {
        "action_kind": "INITIAL_ADMISSION",
        "raw_evidence_json": revision["raw_evidence_json"],
    }
    expected = {
        "operation_id": result.operation_id,
        "outcome": result.outcome.value,
        "reason_code": result.reason_code.value,
        "claim_id": result.claim_id,
        "revision_id": result.revision_id,
        "event_id": result.operation_id,
        "initial_storage_event_id": result.initial_storage_event_id,
        "submitted_at": "2026-10-31T12:00:00.000000+00:00",
        "original_submission_date": "2026-10-31",
        "status_after": result.status_after,
        "claim_reason_code": result.claim_reason_code,
        "evidence_version_after": 1,
        "state_version_after": 2 if restricted else 1,
        "counters": dict.fromkeys(admission._COUNTERS, 0),
        "outstanding_question_event_id": None,
        "validation_issues": [],
        "replayed": False,
    }
    data = receipt["result"]
    allowance = data.pop("allowance")
    assert data == expected
    assert set(allowance) == {
        "category",
        "period",
        "requested",
        "cap",
        "consumed",
        "remaining",
        "outcome",
    }
    assert allowance["category"] == category and allowance["requested"] == requested
    if category.startswith("BUSINESS"):
        assert allowance == dict(
            category=category,
            period=None,
            requested=requested,
            cap=None,
            consumed=None,
            remaining=None,
            outcome="UNCAPPED",
        )
    else:
        assert Decimal(allowance["remaining"]) == Decimal(allowance["cap"])
        assert allowance["consumed"] == "0.00"
        assert allowance["period"] == {
            "kind": "ANNUAL" if category in ("WELLNESS", "SMARTPHONE") else "MONTHLY",
            "year": 2026,
            "month": None if category in ("WELLNESS", "SMARTPHONE") else 10,
        }
        assert allowance["outcome"] == (
            "EXCEEDS_ALLOWANCE" if restricted else "WITHIN_ALLOWANCE"
        )
    assert connection.execute("SELECT * FROM evaluations").fetchall() == []
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"employee_id": ""}, "INVALID_FIELDS"),
        ({"invoice_item_amount": 1.2}, "INVALID_FIELDS"),
        ({"requested_reimbursement": "1000.01"}, "INVALID_FIELDS"),
        ({"extra": "secret"}, "INVALID_FIELDS"),
        ({"invoice_date": "2026-07-30"}, "INVALID_INVOICE_DATE"),
        ({"invoice_date": "2026-11-01"}, "INVALID_INVOICE_DATE"),
    ],
)
def test_controlled_rejections_leave_no_records(connection, changes, reason):
    before = snapshot(connection)
    result = fresh(connection, raw_input=payload(**changes))
    assert result.outcome is admission.AdmissionOutcome.INVALID
    assert result.reason_code == reason and result.validation_issues
    assert result.claim_id is None and result.allowance is None
    assert "secret" not in repr(result.validation_issues)
    assert snapshot(connection) == before


@pytest.mark.parametrize("status", [None, "NEED_INFO", "HUMAN_REVIEW", "PROCESSABLE"])
def test_duplicate_precedes_allowance_and_leaves_no_candidate(
    connection, monkeypatch, status
):
    owner = insert_initial_claim(connection, raw_input=payload(), submitted_at=NOW)
    connection.execute("UPDATE claims SET status=? WHERE claim_id=?", (status, owner))
    before = snapshot(connection)
    monkeypatch.setattr(
        admission,
        "assess_candidate_allowance",
        lambda *a, **k: pytest.fail("No allowance assessment for duplicate"),
    )
    result = fresh(
        connection,
        raw_input=payload(
            employee_id="emp-1",
            merchant_name="SHOP",
            invoice_number=" inv-1 ",
            invoice_item_amount="40000",
            requested_reimbursement="40000",
        ),
    )
    assert result.outcome is admission.AdmissionOutcome.DUPLICATE_CONFLICT
    assert result.reason_code is admission.AdmissionReason.IDENTITY_ALREADY_OWNED
    assert snapshot(connection) == before


def test_restriction_releases_key_and_admission_does_not_reserve_balance(connection):
    restricted = fresh(
        connection,
        raw_input=payload(invoice_item_amount="40000", requested_reimbursement="40000"),
    )
    first = fresh(connection)
    second = fresh(connection, raw_input=payload(invoice_line_number=2))
    assert restricted.status_after == "POLICY_RESTRICTION"
    assert first.outcome == second.outcome == admission.AdmissionOutcome.ADMITTED
    assert first.allowance.consumed == second.allowance.consumed == Decimal("0.00")


@pytest.mark.parametrize(
    "consumed,requested,outcome,remaining",
    [
        ("29000", "1000", "ADMITTED", "1000.00"),
        ("29000", "1000.01", "POLICY_RESTRICTION", "1000.00"),
        ("30001", "1", "POLICY_RESTRICTION", "-1.00"),
    ],
)
def test_existing_consumption_exactly_scoped_and_unclamped(
    connection, consumed, requested, outcome, remaining
):
    seed(connection, consumed)
    seed(connection, "20000", employee_id="other")
    with localcontext() as context:
        context.prec = 2
        result = fresh(
            connection,
            raw_input=payload(
                invoice_item_amount=requested, requested_reimbursement=requested
            ),
        )
    assert result.outcome == outcome
    assert str(result.allowance.remaining) == remaining
    assert result.allowance.consumed == Decimal(consumed)


@pytest.mark.parametrize("preproduced", [False, True])
def test_single_capture_validation_and_accepted_incomplete_input(
    connection, monkeypatch, preproduced
):
    raw = payload(reimbursement_category=ReimbursementCategory.WELLNESS)
    captured = admission.encode_raw_evidence(raw)
    calls = []
    validate = ClaimInput.model_validate

    def parse(cls, value):
        calls.append(value)
        return validate(value)

    monkeypatch.setattr(ClaimInput, "model_validate", classmethod(parse))
    captures = []

    def capture(value):
        assert not preproduced
        captures.append(value)
        return captured

    monkeypatch.setattr(admission, "encode_raw_evidence", capture)
    result = fresh(
        connection,
        raw_input=raw,
        raw_evidence_json=captured if preproduced else None,
    )
    assert calls == [raw]
    assert captures == ([] if preproduced else [raw])
    assert result.outcome is admission.AdmissionOutcome.ADMITTED
    receipt = json.loads(
        connection.execute(
            "SELECT details_json FROM claim_events WHERE event_id=?", (result.event_id,)
        ).fetchone()[0]
    )
    assert receipt["request"]["raw_evidence_json"] == captured
    assert (
        dict(json.loads(captured)["value"]["entries"])["reimbursement_category"]["type"]
        == "incomplete"
    )


@pytest.mark.parametrize(
    "changes,error",
    [
        ({"operation_id": "bad"}, ValueError),
        ({"operation_id": True}, TypeError),
        ({"raw_input": []}, TypeError),
        ({"submitted_at": "bad"}, TypeError),
        ({"submitted_at": datetime(2026, 10, 31)}, ValueError),
        ({"raw_evidence_json": 1}, TypeError),
    ],
)
def test_argument_errors_preserve_state(connection, changes, error):
    before = snapshot(connection)
    with pytest.raises(error):
        fresh(connection, **changes)
    assert snapshot(connection) == before


@pytest.mark.parametrize("storage_only", [False, True])
def test_occupied_operation_is_not_replayed_or_interpreted(connection, storage_only):
    first = fresh(connection)
    before = snapshot(connection)
    with pytest.raises(OperationIdConflict):
        fresh(
            connection,
            operation_id=first.initial_storage_event_id
            if storage_only
            else first.operation_id,
        )
    assert snapshot(connection) == before
    assert callable(admission.admit_initial_claim)


@pytest.mark.parametrize(
    "failure_point", ["capture", "prepare", "allowance", "receipt"]
)
def test_technical_errors_preserve_identity_and_prior_work(
    connection, monkeypatch, failure_point
):
    seed(connection)
    before = snapshot(connection)
    error = ValueError("technical failure")

    def fail(*args, **kwargs):
        raise error

    name = {
        "capture": "encode_raw_evidence",
        "prepare": "_prepare_initial_claim",
        "allowance": "assess_candidate_allowance",
        "receipt": "_receipt_json",
    }[failure_point]
    monkeypatch.setattr(admission, name, fail)
    with pytest.raises(ValueError) as caught:
        fresh(connection)
    assert caught.value is error and snapshot(connection) == before


@pytest.mark.parametrize("table", ["claims", "claim_revisions", "claim_events"])
def test_unrelated_integrity_failures_are_not_duplicates(connection, table):
    before = snapshot(connection)
    connection.execute(
        f"CREATE TEMP TRIGGER fail_insert BEFORE INSERT ON {table} BEGIN SELECT RAISE(FAIL,'technical insert failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="technical insert failure"):
        fresh(connection)
    assert snapshot(connection) == before


def public(connection, **changes):
    return admission.admit_initial_claim(
        connection,
        **{
            "operation_id": str(uuid4()),
            "raw_input": payload(),
            "submitted_at": NOW,
        }
        | changes,
    )


@pytest.mark.parametrize(
    "category,requested",
    [
        ("WELLNESS", "1000.0000"),
        ("WELLNESS", "40000"),
        ("BROADBAND", "3000"),
        ("BUSINESS_HOTEL", "900000"),
    ],
)
def test_public_producer_reader_correspondence_without_writes(
    connection, monkeypatch, category, requested
):
    raw = payload(
        reimbursement_category=category,
        invoice_item_amount=requested,
        requested_reimbursement=requested,
    )
    calls, encode, validate = (
        [],
        admission.encode_raw_evidence,
        ClaimInput.model_validate,
    )

    def capture(value):
        calls.append("capture")
        return encode(value)

    def parse(cls, value):
        calls.append("validate")
        return validate(value)

    monkeypatch.setattr(admission, "encode_raw_evidence", capture)
    monkeypatch.setattr(ClaimInput, "model_validate", classmethod(parse))
    first = public(connection, raw_input=raw)
    assert calls == ["capture", "validate"]
    before, changes = snapshot(connection), connection.total_changes
    calls.clear()
    statements = []
    connection.set_trace_callback(statements.append)
    replay = public(
        connection,
        operation_id=first.operation_id,
        raw_input=raw,
        submitted_at=datetime(2027, 8, 1, tzinfo=timezone.utc),
    )
    connection.set_trace_callback(None)
    assert replay == replace(first, replayed=True)
    assert calls == ["capture"]
    assert connection.total_changes == changes and snapshot(connection) == before
    assert all(
        statement.lstrip().upper().startswith("SELECT") for statement in statements
    )
    assert not any("FROM claims" in statement for statement in statements)


def test_replay_survives_later_evidence_state_and_balance_changes(
    connection, monkeypatch
):
    first = public(connection)
    connection.execute(
        "INSERT INTO claim_revisions (revision_id,claim_id,evidence_version,submitted_at,action_kind,disposition,raw_evidence_json,invoice_date,reimbursement_category,invoice_item_amount,requested_reimbursement,validation_details_json) SELECT ?,claim_id,2,submitted_at,'FIXTURE','ACCEPTED',raw_evidence_json,invoice_date,reimbursement_category,invoice_item_amount,requested_reimbursement,validation_details_json FROM claim_revisions WHERE revision_id=?",
        (str(uuid4()), first.revision_id),
    )
    connection.execute(
        "UPDATE claims SET status='CANCELLED',state_version=3,current_evidence_version=2 WHERE claim_id=?",
        (first.claim_id,),
    )
    seed(connection)
    owner = public(connection)
    before = snapshot(connection)

    def forbidden(*args, **kwargs):
        pytest.fail("Replay must not validate current evidence or reassess allowance")

    monkeypatch.setattr(admission, "assess_candidate_allowance", forbidden)
    monkeypatch.setattr(admission, "_prepare_initial_claim", forbidden)
    replay = public(connection, operation_id=first.operation_id)
    assert replay == replace(first, replayed=True)
    assert owner.claim_id != first.claim_id and snapshot(connection) == before


@pytest.mark.parametrize(
    "mutation",
    [
        "extra_root",
        "missing_result",
        "version_bool",
        "version_unknown",
        "wrong_format",
        "wrong_action",
        "result_extra",
        "result_missing",
        "replayed",
        "issues",
        "counter_bool",
        "counter_extra",
        "bad_id",
        "wrong_state",
        "wrong_status",
        "wrong_reason",
        "wrong_question",
        "bad_timestamp",
        "bad_date",
        "bad_amount_type",
        "bad_amount",
        "bad_cap",
        "bad_consumed",
        "bad_remaining",
        "bad_outcome",
        "period_extra",
        "period_bool",
        "period_year",
        "period_month",
        "raw_version",
        "raw_extra",
        "raw_node",
        "raw_bool",
        "raw_duplicate",
        "raw_missing",
        "raw_initial_shape",
    ],
)
def test_malformed_receipt_precedes_incoming_conflict(
    connection, monkeypatch, mutation
):
    producer = admission._receipt_json

    def altered(result, raw):
        receipt = json.loads(producer(result, raw))
        value, assessment = receipt["result"], receipt["result"]["allowance"]
        if mutation == "extra_root":
            receipt["extra"] = 0
        elif mutation == "missing_result":
            del receipt["result"]
        elif mutation == "version_bool":
            receipt["version"] = True
        elif mutation == "version_unknown":
            receipt["version"] = 2
        elif mutation == "wrong_format":
            receipt["format"] = "other"
        elif mutation == "wrong_action":
            receipt["request"]["action_kind"] = "OTHER"
        elif mutation == "result_extra":
            value["extra"] = 0
        elif mutation == "result_missing":
            del value["event_id"]
        elif mutation == "replayed":
            value["replayed"] = True
        elif mutation == "issues":
            value["validation_issues"] = [{}]
        elif mutation == "counter_bool":
            value["counters"]["semantic_responses"] = False
        elif mutation == "counter_extra":
            value["counters"]["other"] = 0
        elif mutation == "bad_id":
            value["claim_id"] = "bad"
        elif mutation == "wrong_state":
            value["state_version_after"] = 2
        elif mutation == "wrong_status":
            value["status_after"] = "PROCESSABLE"
        elif mutation == "wrong_reason":
            value["reason_code"] = "INVALID_FIELDS"
        elif mutation == "wrong_question":
            value["outstanding_question_event_id"] = str(uuid4())
        elif mutation == "bad_timestamp":
            value["submitted_at"] = "2026-10-31T12:00:00Z"
        elif mutation == "bad_date":
            value["original_submission_date"] = "2026-10-30"
        elif mutation == "bad_amount_type":
            assessment["requested"] = 1000
        elif mutation == "bad_amount":
            assessment["requested"] = "NaN"
        elif mutation == "bad_cap":
            assessment["cap"] = "30001"
        elif mutation == "bad_consumed":
            assessment["consumed"] = "-1"
        elif mutation == "bad_remaining":
            assessment["remaining"] = "1.001"
        elif mutation == "bad_outcome":
            assessment["outcome"] = "EXCEEDS_ALLOWANCE"
        elif mutation == "period_extra":
            assessment["period"]["extra"] = 0
        elif mutation == "period_bool":
            assessment["period"]["year"] = True
        elif mutation == "period_year":
            assessment["period"]["year"] = 2025
        elif mutation == "period_month":
            assessment["period"]["month"] = 10
        else:
            evidence = json.loads(raw)
            entries = evidence["value"]["entries"]
            if mutation == "raw_version":
                evidence["version"] = True
            elif mutation == "raw_extra":
                evidence["extra"] = 0
            elif mutation == "raw_node":
                entries[0][1]["type"] = "unknown"
            elif mutation == "raw_bool":
                entries[0][1] = {"type": "bool", "value": 1}
            elif mutation == "raw_duplicate":
                entries.append(entries[0])
            elif mutation == "raw_missing":
                del entries[0][1]["value"]
            elif mutation == "raw_initial_shape":
                entries.pop()
            receipt["request"]["raw_evidence_json"] = json.dumps(evidence)
        return json.dumps(receipt)

    monkeypatch.setattr(admission, "_receipt_json", altered)
    first = public(connection)
    before = snapshot(connection)
    with pytest.raises(MalformedOperationReceipt):
        public(
            connection,
            operation_id=first.operation_id,
            raw_input=payload(invoice_item_name="different"),
        )
    assert snapshot(connection) == before


@pytest.mark.parametrize(
    "target,field,value",
    [
        ("event", "claim_id", str(uuid4())),
        ("event", "revision_id", str(uuid4())),
        ("event", "from_status", "NEED_INFO"),
        ("event", "to_status", "PROCESSABLE"),
        ("event", "evidence_version", 2),
        ("event", "evaluation_id", "other"),
        ("event", "occurred_at", "2026-10-31T13:00:00.000000+00:00"),
        ("revision", "claim_id", str(uuid4())),
        ("revision", "action_kind", "CORRECTION"),
        ("revision", "disposition", "INVALID"),
        ("revision", "evidence_version", 2),
        ("revision", "raw_evidence_json", "{}"),
        ("revision", "validation_details_json", "[]"),
        ("revision", "submitted_at", "other"),
        ("revision", "invoice_date", "2025-10-31"),
        ("revision", "requested_reimbursement", "999"),
        ("revision", "invoice_item_amount", "1"),
        ("revision", "reimbursement_category", "BROADBAND"),
        ("stored", "event_kind", "OTHER"),
        ("stored", "from_status", "NEED_INFO"),
        ("stored", "to_status", "NEED_INFO"),
        ("stored", "evidence_version", 2),
        ("stored", "revision_id", str(uuid4())),
        ("stored", "claim_id", str(uuid4())),
        ("stored", "evaluation_id", "other"),
        ("stored", "occurred_at", "other"),
        ("stored", "details_json", '{"state_version":true}'),
        ("revision", None, None),
        ("stored", None, None),
    ],
)
def test_immutable_history_consistency(connection, monkeypatch, target, field, value):
    first = public(connection)
    query = admission._one

    def corrupt(connection, sql, parameters):
        row = query(connection, sql, parameters)
        match = (
            target == "event"
            and parameters == (first.event_id,)
            or target == "stored"
            and parameters == (first.initial_storage_event_id,)
            or target == "revision"
            and "FROM claim_revisions" in sql
        )
        if match:
            return None if field is None else dict(row) | {field: value}
        return row

    monkeypatch.setattr(admission, "_one", corrupt)
    before = snapshot(connection)
    with pytest.raises(MalformedOperationReceipt):
        public(connection, operation_id=first.operation_id)
    assert snapshot(connection) == before


@pytest.mark.parametrize("incoming_incomplete", [False, True])
def test_incomplete_precedes_raw_text_conflict(connection, incoming_incomplete):
    enum = ReimbursementCategory.WELLNESS
    raw = payload(reimbursement_category="WELLNESS" if incoming_incomplete else enum)
    first = public(connection, raw_input=raw)
    other = payload(
        invoice_item_name="different",
        reimbursement_category=enum if incoming_incomplete else "WELLNESS",
    )
    with pytest.raises(UnverifiableReplayConflict):
        public(connection, operation_id=first.operation_id, raw_input=other)


def test_unrelated_event_precedes_bad_details_and_complete_conflict(connection):
    first = public(connection)
    with pytest.raises(OperationIdConflict):
        public(connection, operation_id=first.initial_storage_event_id)
    for raw in (
        payload(invoice_item_name="different"),
        dict(reversed(list(payload().items()))),
    ):
        with pytest.raises(OperationIdConflict) as caught:
            public(connection, operation_id=first.operation_id, raw_input=raw)
        assert type(caught.value) is OperationIdConflict


@pytest.mark.parametrize(
    "malformed", ['{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}', "not json"]
)
def test_strict_json_rejects_duplicate_members_and_constants(malformed):
    with pytest.raises(ValueError):
        admission._strict_json(malformed)


def test_complete_capture_grammar_and_literal_incomplete_text():
    raw = {
        "values": [
            None,
            True,
            10**5000,
            -1,
            0.0,
            float("nan"),
            float("inf"),
            float("-inf"),
            Decimal("-0.0000"),
            Decimal("NaN12"),
            Decimal("sNaN"),
            Decimal("Infinity"),
            NOW.date(),
            {"nested": '{"type":"incomplete"}'},
        ]
    }
    assert admission._capture(admission.encode_raw_evidence(raw)) is False
    raw["values"].append(raw)
    assert admission._capture(admission.encode_raw_evidence(raw)) is True


@pytest.mark.parametrize(
    "node",
    [
        {"type": "int", "value": "01"},
        {"type": "float", "value": "1.0"},
        {"type": "float", "value": "nan", "bits": "0000000000000000"},
        {"type": "decimal", "sign": True, "digits": [1], "exponent": 0},
        {"type": "decimal", "sign": 0, "digits": [0, 1], "exponent": 0},
        {"type": "date", "value": "20260101"},
        {"type": "list", "items": {}},
        {"type": "incomplete", "reason": "other", "python_type": "object"},
        {"type": "incomplete", "reason": "unsupported_type", "python_type": " "},
    ],
)
def test_bad_raw_node_grammar(node):
    with pytest.raises((ValueError, TypeError)):
        admission._capture_node(node)


def test_unrecorded_rejections_can_be_retried(connection):
    operation = str(uuid4())
    assert (
        public(
            connection, operation_id=operation, raw_input=payload(employee_id="")
        ).outcome
        is admission.AdmissionOutcome.INVALID
    )
    owner = public(connection)
    assert (
        public(connection, operation_id=operation).outcome
        is admission.AdmissionOutcome.DUPLICATE_CONFLICT
    )
    connection.execute(
        "UPDATE claims SET status='CANCELLED' WHERE claim_id=?", (owner.claim_id,)
    )
    assert (
        public(connection, operation_id=operation).outcome
        is admission.AdmissionOutcome.ADMITTED
    )


def test_same_operation_two_connections_and_rollback(tmp_path):
    path = tmp_path / "replay-concurrency.sqlite3"
    initialize_database(path)
    barrier, operation = Barrier(2), str(uuid4())

    def submit(_):
        with connect_database(path) as connection:
            barrier.wait(timeout=5)
            with write_transaction(connection):
                return public(connection, operation_id=operation)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(submit, range(2)))
    assert first.claim_id == second.claim_id and first.replayed is not second.replayed
    with connect_database(path) as connection:
        assert tuple(len(rows) for rows in snapshot(connection)) == (1, 1, 2, 0)
        operation = str(uuid4())
        with pytest.raises(RuntimeError, match="rollback"):
            with write_transaction(connection):
                rolled = public(
                    connection,
                    operation_id=operation,
                    raw_input=payload(invoice_number="next"),
                )
                raise RuntimeError("rollback")
        with write_transaction(connection):
            retried = public(
                connection,
                operation_id=operation,
                raw_input=payload(invoice_number="next"),
            )
        assert not retried.replayed and retried.claim_id != rolled.claim_id


def test_accepted_incomplete_field_name_is_unverifiable_not_malformed(connection):
    class FieldName(str):
        pass

    raw = payload()
    item = raw.pop("invoice_item_name")
    raw[FieldName("invoice_item_name")] = item
    first = public(connection, raw_input=raw)
    before = snapshot(connection)
    with pytest.raises(UnverifiableReplayConflict):
        public(connection, operation_id=first.operation_id, raw_input=raw)
    assert snapshot(connection) == before


def test_negative_allowance_snapshot_replays_without_reassessment(
    connection, monkeypatch
):
    seed(connection, "30001")
    first = public(connection)
    assert first.allowance.remaining == Decimal("-1.00")
    monkeypatch.setattr(
        admission,
        "assess_candidate_allowance",
        lambda *a, **k: pytest.fail("No reassessment"),
    )
    assert public(connection, operation_id=first.operation_id) == replace(
        first, replayed=True
    )


@pytest.mark.parametrize("target", ["root", "result", "capture"])
def test_duplicate_json_member_in_recognized_receipt(connection, monkeypatch, target):
    producer = admission._receipt_json

    def duplicated(result, raw):
        if target == "capture":
            raw = raw[:-1] + ',"version":1}'
        text = producer(result, raw)
        if target == "root":
            text = text[:-1] + ',"version":1}'
        elif target == "result":
            text = text.replace('"replayed":false', '"replayed":false,"replayed":false')
        return text

    monkeypatch.setattr(admission, "_receipt_json", duplicated)
    first = public(connection)
    with pytest.raises(MalformedOperationReceipt):
        public(
            connection,
            operation_id=first.operation_id,
            raw_input=payload(reimbursement_category=ReimbursementCategory.WELLNESS),
        )


@pytest.mark.parametrize(
    "category,change",
    [
        ("BROADBAND", "month"),
        ("BUSINESS_HOTEL", "cap"),
        ("BUSINESS_HOTEL", "period"),
        ("WELLNESS", "version"),
    ],
)
def test_snapshot_relationships_and_malformed_before_stored_incomplete(
    connection, monkeypatch, category, change
):
    producer = admission._receipt_json
    raw = payload(reimbursement_category=ReimbursementCategory(category))

    def altered(result, evidence):
        receipt = json.loads(producer(result, evidence))
        allowance = receipt["result"]["allowance"]
        if change == "month":
            allowance["period"]["month"] = 9
        elif change == "cap":
            allowance["cap"] = "1"
        elif change == "period":
            allowance["period"] = {"kind": "ANNUAL", "year": 2026, "month": None}
        else:
            receipt["version"] = True
        return json.dumps(receipt)

    monkeypatch.setattr(admission, "_receipt_json", altered)
    first = public(connection, raw_input=raw)
    with pytest.raises(MalformedOperationReceipt):
        public(connection, operation_id=first.operation_id, raw_input=raw)


@pytest.mark.parametrize("action", ["FAIL", "ROLLBACK"])
def test_decision_event_failure_rolls_back_operation_or_transaction(tmp_path, action):
    path = tmp_path / "failure.sqlite3"
    initialize_database(path)
    with connect_database(path) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="decision failure"):
            with write_transaction(connection):
                seed(connection)
                before = snapshot(connection)
                connection.execute(
                    f"CREATE TEMP TRIGGER fail_decision BEFORE INSERT ON claim_events WHEN NEW.event_kind='INITIAL_CLAIM_RESTRICTED' BEGIN SELECT RAISE({action},'decision failure'); END"
                )
                try:
                    fresh(
                        connection,
                        raw_input=payload(
                            invoice_item_amount="40000", requested_reimbursement="40000"
                        ),
                    )
                except sqlite3.IntegrityError:
                    if action == "FAIL":
                        assert (
                            connection.in_transaction and snapshot(connection) == before
                        )
                    else:
                        assert not connection.in_transaction and snapshot(
                            connection
                        ) == ([], [], [], [])
                    raise
        assert snapshot(connection) == ([], [], [], [])


def test_results_are_immutable_and_validate_outcome_context(connection):
    result = fresh(connection)
    with pytest.raises(FrozenInstanceError):
        result.status_after = "PROCESSABLE"
    for changes in ({"outcome": "ADMITTED"}, {"operation_id": True}):
        with pytest.raises(TypeError):
            replace(result, **changes)
    for changes in (
        {"state_version_after": 2},
        {"counters": (False, 0, 0, 0)},
        {"reason_code": admission.AdmissionReason.INVALID_FIELDS},
        {"outstanding_question_event_id": str(uuid4())},
    ):
        with pytest.raises(ValueError):
            replace(result, **changes)


def test_admission_is_provisional_and_has_no_remote_execution(tmp_path):
    path = tmp_path / "visibility.sqlite3"
    initialize_database(path)
    with connect_database(path) as connection, connect_database(path) as observer:
        with pytest.raises(RuntimeError, match="outer rollback"):
            with write_transaction(connection):
                fresh(connection)
                assert observer.execute("SELECT * FROM claims").fetchall() == []
                raise RuntimeError("outer rollback")
        assert snapshot(connection) == ([], [], [], [])


@pytest.mark.parametrize(
    "stage,diagnostic,code",
    [
        ("CLAIM", admission._IDENTITY_ERROR, sqlite3.SQLITE_CONSTRAINT_UNIQUE),
        ("REVISION", admission._IDENTITY_ERROR, sqlite3.SQLITE_CONSTRAINT_UNIQUE),
        ("EVENT", admission._IDENTITY_ERROR, sqlite3.SQLITE_CONSTRAINT_UNIQUE),
        (
            "CLAIM",
            "UNIQUE constraint failed: claims.claim_id",
            sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY,
        ),
    ],
)
def test_uncorroborated_or_wrong_origin_integrity_error_propagates(
    connection, monkeypatch, stage, diagnostic, code
):
    error = sqlite3.IntegrityError(diagnostic)
    error.sqlite_errorcode = code
    before = snapshot(connection)

    def fail(*args):
        raise _InitialClaimInsertError(stage, error)

    monkeypatch.setattr(admission, "_insert_prepared_initial_claim", fail)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        fresh(connection)
    assert caught.value is error and snapshot(connection) == before


def test_malformed_consumed_money_is_technical_failure(connection):
    owner = seed(connection)
    # Immutable revisions prohibit mutation: the malformed money is a separate
    # schema-valid fixture inserted before this operation, not a public update.
    connection.execute(
        "UPDATE claims SET status='NEED_INFO' WHERE claim_id=?", (owner,)
    )
    bad = insert_initial_claim(
        connection, raw_input=payload(invoice_number="bad"), submitted_at=NOW
    )
    connection.execute(
        "INSERT INTO claim_revisions (revision_id,claim_id,evidence_version,submitted_at,action_kind,disposition,raw_evidence_json,invoice_date,reimbursement_category,invoice_item_amount,requested_reimbursement,validation_details_json) VALUES (?, ?, 2, ?, 'FIXTURE','ACCEPTED','{}','2026-10-31','WELLNESS','1000','bad','{}')",
        (str(uuid4()), bad, NOW.isoformat()),
    )
    connection.execute(
        "UPDATE claims SET current_evidence_version=2,status='PROCESSABLE' WHERE claim_id=?",
        (bad,),
    )
    before = snapshot(connection)
    with pytest.raises(ValueError):
        fresh(connection, raw_input=payload(invoice_number="candidate"))
    assert snapshot(connection) == before


def test_monthly_invoice_period_and_category_isolation(connection):
    seed(
        connection,
        "3000",
        reimbursement_category="BROADBAND",
        invoice_date="2026-07-31",
    )
    result = fresh(connection, raw_input=payload(reimbursement_category="BROADBAND"))
    assert result.allowance.consumed == Decimal("0.00")
    assert result.allowance.period.month == 10


def test_connection_preconditions_and_writer_serialization(tmp_path):
    with pytest.raises(TypeError):
        fresh(None)
    path = tmp_path / "concurrent.sqlite3"
    initialize_database(path)
    with connect_database(path) as first, connect_database(path) as second:
        with pytest.raises(ValueError, match="active caller-owned"):
            fresh(first)
        first.text_factory = bytes
        with pytest.raises(ValueError, match="text decoding"):
            fresh(first)
        first.text_factory = str
        second.execute("PRAGMA busy_timeout=0")
        with write_transaction(first):
            fresh(first)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                with write_transaction(second):
                    pytest.fail("Competing writer must not enter")
        with write_transaction(second):
            assert (
                fresh(second).outcome is admission.AdmissionOutcome.DUPLICATE_CONFLICT
            )


@pytest.mark.parametrize(
    "changes",
    [
        {"requested": Decimal("NaN")},
        {"consumed": Decimal("-1")},
        {"remaining": Decimal("0")},
        {"requested": Decimal("0.001")},
    ],
)
def test_result_rejects_invalid_assessment_values(connection, changes):
    result = fresh(connection)
    with pytest.raises(ValueError):
        replace(result, allowance=replace(result.allowance, **changes))


@pytest.mark.parametrize(
    "kind", ["extra_name", "invalid_key", "validator_message", "custom_code"]
)
def test_validation_diagnostics_isolate_submitted_content(connection, kind):
    marker = "EMPLOYEE_PRIVATE_SENTINEL"

    class EmployeeMoney(Decimal):
        def is_finite(self):
            if kind == "custom_code":
                raise PydanticCustomError(marker, marker)
            raise ValueError(marker)

    raw = payload()
    if kind == "extra_name":
        raw[marker] = marker
    elif kind == "invalid_key":
        raw[(marker,)] = marker
    else:
        # parse_money accepts Decimal subclasses and Pydantic renders exceptions
        # from their methods even when input/context members are excluded.
        raw["invoice_item_amount"] = EmployeeMoney("1000")
    before = snapshot(connection)
    with pytest.raises(ValidationError) as caught:
        ClaimInput.model_validate(raw)
    original = caught.value.errors(include_input=False, include_context=False)
    assert marker in repr(original)
    result = fresh(connection, raw_input=raw)
    assert result.outcome is admission.AdmissionOutcome.INVALID
    assert marker not in repr(result)
    assert snapshot(connection) == before
    if kind in ("extra_name", "invalid_key"):
        assert result.validation_issues[0].location == ()
    else:
        assert any(
            issue.location == ("invoice_item_amount",)
            for issue in result.validation_issues
        )
        expected = admission.ValidationIssue(
            ("invoice_item_amount",),
            "invalid_field" if kind == "custom_code" else "value_error",
            "Enter valid claim fields."
            if kind == "custom_code"
            else "Enter a positive INR amount representable in whole paise.",
        )
        assert result.validation_issues == (expected,)


@pytest.mark.parametrize(
    "changes,location,code,message",
    [
        (
            {"employee_id": ""},
            ("employee_id",),
            "value_error",
            "Enter a valid nonblank value for this field.",
        ),
        (
            {"invoice_date": "not-a-date"},
            ("invoice_date",),
            "value_error",
            "Enter an invoice date as a date or valid YYYY-MM-DD text.",
        ),
        (
            {"invoice_line_number": 0},
            ("invoice_line_number",),
            "greater_than",
            "Invoice line number must be greater than zero.",
        ),
        (
            {"requested_reimbursement": "1000.01"},
            (),
            "value_error",
            "Requested reimbursement must not exceed the item amount.",
        ),
    ],
)
def test_isolated_validation_messages_remain_useful(
    connection, changes, location, code, message
):
    result = fresh(connection, raw_input=payload(**changes))
    assert result.validation_issues == (
        admission.ValidationIssue(location, code, message),
    )


@pytest.mark.parametrize(
    "action,error_type,message",
    [
        ("FAIL", sqlite3.IntegrityError, "restriction update failed"),
        ("IGNORE", RuntimeError, "Initial restriction did not update one claim."),
    ],
)
def test_restriction_update_failure_preserves_earlier_caller_work(
    connection, action, error_type, message
):
    seed(connection)
    before = snapshot(connection)
    connection.execute("SAVEPOINT caller_scope")
    statement = (
        "RAISE(FAIL,'restriction update failed')"
        if action == "FAIL"
        else "RAISE(IGNORE)"
    )
    connection.execute(
        "CREATE TEMP TRIGGER fail_restriction BEFORE UPDATE OF status ON claims "
        "WHEN NEW.status='POLICY_RESTRICTION' BEGIN SELECT " + statement + "; END"
    )
    operation = str(uuid4())
    with pytest.raises(error_type, match=message) as caught:
        fresh(
            connection,
            operation_id=operation,
            raw_input=payload(
                invoice_item_amount="40000", requested_reimbursement="40000"
            ),
        )
    assert type(caught.value) is error_type
    if action == "FAIL":
        assert caught.value.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_TRIGGER
    assert connection.in_transaction and snapshot(connection) == before
    assert (
        connection.execute(
            "SELECT 1 FROM claim_events WHERE event_id=?", (operation,)
        ).fetchone()
        is None
    )
    # The failed candidate released its identity and never bound the operation ID.
    assert (
        fresh(connection, operation_id=operation).outcome
        is admission.AdmissionOutcome.ADMITTED
    )
    connection.execute("ROLLBACK TO SAVEPOINT caller_scope")
    connection.execute("RELEASE SAVEPOINT caller_scope")
    assert snapshot(connection) == before
