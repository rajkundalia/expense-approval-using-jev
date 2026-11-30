"""Fresh initial admission, receipt production and operation-local atomicity."""

import json
import sqlite3
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from uuid import uuid4

import pytest
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from expense_approval import initial_admission as admission
from expense_approval.claim_changes import OperationIdConflict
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
    assert not hasattr(admission, "admit_initial_claim")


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
