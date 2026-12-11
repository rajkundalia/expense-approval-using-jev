"""Private snapshot acquisition/corroboration, never end-to-end resolution."""

import json
import sqlite3
from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_revision_context import NOW, payload

import expense_approval._historical_j1_reader as reader
from expense_approval._historical_j1_reader import _read_history
from expense_approval.claim_store import insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evaluation_store import create_evaluation
from expense_approval.evidence import encode_raw_evidence
from expense_approval.historical_j1 import (
    MalformedHistoricalJ1History,
    TargetAnchorConflict,
)
from expense_approval.semantic_requests import build_semantic_request


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "historical-j1.sqlite3"
    initialize_database(database)
    return database


@pytest.fixture
def connection(path):
    with connect_database(path) as connected:
        yield connected


def seed(connection, invoice="invoice"):
    with write_transaction(connection):
        claim = insert_initial_claim(
            connection, raw_input=payload(invoice_number=invoice), submitted_at=NOW
        )
        connection.execute(
            "UPDATE claims SET status='NEED_INFO',state_version=5 WHERE claim_id=?",
            (claim,),
        )
        request = build_semantic_request(connection, claim_id=claim, question_kind="J1")
    return request


def record(connection, request, **changes):
    """Direct fixture permits otherwise unrepresentable contradictory history."""
    values = dict(
        evaluation_id=str(uuid4()),
        claim_id=request.anchor.claim_id,
        evidence_version=request.anchor.evidence_version,
        evaluation_run_id=str(uuid4()),
        question_kind="J1",
        question_revision=request.question_revision,
        model_version=request.model_version,
        expected_status=request.anchor.status,
        expected_state_version=request.anchor.state_version,
        started_at=NOW.isoformat(),
        completed_at=None,
        input_snapshot_json=request.input_snapshot_json,
        response_json=None,
        error_json=None,
        write_disposition=None,
    )
    values.update(changes)
    names = tuple(values)
    connection.execute(
        f"INSERT INTO evaluations ({','.join(names)}) VALUES ({','.join('?' for _ in names)})",
        tuple(values.values()),
    )
    return values["evaluation_id"]


def snapshot(connection):
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = None
        return tuple(
            tuple(cursor.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall())
            for table in ("claims", "claim_revisions", "claim_events", "evaluations")
        )


def replace_capture(connection, request, raw):
    connection.execute("DROP TRIGGER revisions_no_update")
    connection.execute(
        "UPDATE claim_revisions SET raw_evidence_json=? WHERE revision_id=?",
        (raw, request.anchor.revision_id),
    )


@pytest.mark.parametrize("connection_value", [None, "connection", object()])
def test_wrong_connection(connection_value):
    with pytest.raises(TypeError):
        _read_history(connection_value, target=None)


def test_transaction_text_decoding_and_target_type_requirements(connection):
    request = seed(connection)
    with pytest.raises(ValueError):
        _read_history(connection, target=request.anchor)
    with write_transaction(connection):
        with pytest.raises(TypeError):
            _read_history(connection, target="anchor")
        connection.text_factory = bytes
        with pytest.raises(ValueError):
            _read_history(connection, target=request.anchor)
        connection.text_factory = str
        assert connection.in_transaction


@pytest.mark.parametrize(
    "field,value",
    [
        ("revision_id", "absent"),
        ("evidence_version", 2),
        ("status", "HUMAN_REVIEW"),
        ("state_version", 6),
    ],
)
def test_exact_target_assertion_precedes_history_inspection(connection, field, value):
    request = seed(connection)
    with write_transaction(connection):
        record(connection, request, started_at="invalid")
        with pytest.raises(TargetAnchorConflict):
            _read_history(connection, target=replace(request.anchor, **{field: value}))
        assert connection.in_transaction


def test_missing_claim_and_closed_connection_propagate(connection):
    request = seed(connection)
    with write_transaction(connection), pytest.raises(LookupError):
        _read_history(connection, target=replace(request.anchor, claim_id="absent"))
    connection.close()
    with pytest.raises(sqlite3.ProgrammingError):
        _read_history(connection, target=request.anchor)


def test_deferred_snapshot_reads_preserve_settings_pending_work_and_all_tables(
    connection,
):
    request = seed(connection)
    connection.execute("BEGIN")
    try:
        evaluation_id = create_evaluation(
            connection,
            evaluation_id="recorded",
            claim_id=request.anchor.claim_id,
            evidence_version=1,
            evaluation_run_id="run",
            question_kind="J1",
            question_revision=request.question_revision,
            model_version=request.model_version,
            expected_status=request.anchor.status,
            expected_state_version=5,
            started_at=NOW,
            input_snapshot_json=request.input_snapshot_json,
        )["evaluation_id"]
        before = snapshot(connection)

        def factory(cursor, row):
            return list(row)

        connection.row_factory = factory
        statements = []
        connection.set_trace_callback(statements.append)
        result = _read_history(connection, target=request.anchor)
        connection.set_trace_callback(None)
        assert result.attempts[0].evaluation_id == evaluation_id
        assert result.attempts[0].snapshot.item_name == "Running shoes"
        assert result.target_evidence.supported
        assert connection.row_factory is factory
        assert connection.in_transaction
        assert snapshot(connection) == before
        assert all(
            statement.lstrip().upper().startswith("SELECT") for statement in statements
        )
        with pytest.raises(FrozenInstanceError):
            result.attempts[0].response_json = "{}"
    finally:
        connection.execute("ROLLBACK")
    assert connection.execute("SELECT count(*) FROM evaluations").fetchone()[0] == 0


def test_candidate_scope_uses_each_coordinate_and_isolates_other_claims(connection):
    request = seed(connection)
    other = seed(connection, "other")
    with write_transaction(connection):
        record(connection, other, started_at="malformed unrelated")
        record(
            connection, request, question_kind="J2", started_at="malformed other kind"
        )
        record(
            connection,
            request,
            expected_state_version=6,
            started_at="malformed future state",
        )
        connection.execute(
            """INSERT INTO claim_revisions SELECT 'future-revision',claim_id,2,submitted_at,
            action_kind,disposition,raw_evidence_json,invoice_date,reimbursement_category,invoice_item_amount,
            requested_reimbursement,validation_details_json FROM claim_revisions WHERE revision_id=?""",
            (request.anchor.revision_id,),
        )
        record(
            connection,
            request,
            evidence_version=2,
            started_at="malformed future evidence",
        )
        older = replace(
            request,
            anchor=replace(request.anchor, state_version=2, status="HUMAN_REVIEW"),
        )
        record(
            connection,
            older,
            evaluation_id="a",
            started_at=(NOW + timedelta(seconds=10)).isoformat(),
        )
        record(connection, request, evaluation_id="z", started_at=NOW.isoformat())
        result = _read_history(connection, target=request.anchor)
        assert [attempt.evaluation_id for attempt in result.attempts] == ["a", "z"]
        # Inventory has not selected the newest coordinate or newer start time.
        assert result.attempts[0].source_anchor.status == "HUMAN_REVIEW"
        assert result.attempts[0].source_anchor.state_version == 2
        assert (
            result.attempts[0].evidence.reference.revision_id
            == request.anchor.revision_id
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"started_at": "invalid"},
        {"started_at": "2026-10-31T12:00:00"},
        {
            "completed_at": (NOW - timedelta(seconds=1)).isoformat(),
            "response_json": "{}",
        },
        {"completed_at": NOW.isoformat()},
        {"response_json": "{}"},
        {"error_json": '{"code":"TIMEOUT"}'},
        {"write_disposition": "STALE"},
        {
            "completed_at": NOW.isoformat(),
            "response_json": "{}",
            "error_json": '{"code":"TIMEOUT"}',
        },
        {"completed_at": NOW.isoformat(), "error_json": '{"code":"unknown"}'},
        {"completed_at": NOW.isoformat(), "error_json": '{"code":"TIMEOUT","extra":1}'},
    ],
)
def test_impossible_evaluation_structure_is_malformed(connection, changes):
    request = seed(connection)
    with write_transaction(connection):
        record(connection, request, **changes)
        before = snapshot(connection)
        with pytest.raises(MalformedHistoricalJ1History):
            _read_history(connection, target=request.anchor)
        assert connection.in_transaction
        assert snapshot(connection) == before


@pytest.mark.parametrize(
    "change",
    [
        "claim",
        "revision",
        "evidence",
        "status",
        "state",
        "category",
        "question_kind",
        "question_revision",
        "model",
        "item",
        "extra",
        "bool_version",
        "missing",
        "duplicate",
    ],
)
def test_recognized_snapshot_contradictions_fail_closed(connection, change):
    request = seed(connection)
    value = json.loads(request.input_snapshot_json)
    if change in ("claim", "revision", "evidence", "status", "state"):
        key, changed = {
            "claim": ("claim_id", "other"),
            "revision": ("revision_id", "other"),
            "evidence": ("evidence_version", 2),
            "status": ("status", "HUMAN_REVIEW"),
            "state": ("state_version", 4),
        }[change]
        value["anchor"][key] = changed
    elif change == "category":
        value["selected_category"] = "SMARTPHONE"
    elif change == "question_kind":
        value["question_kind"] = "J2"
    elif change == "question_revision":
        value["question_revision"] = "other"
    elif change == "model":
        value["request"]["model"] = "other"
    elif change == "item":
        value["request"]["state"]["invoice_item_name"] = "Different"
    elif change == "extra":
        value["unexpected"] = None
    elif change == "bool_version":
        value["version"] = True
    elif change == "missing":
        del value["request"]
    text = json.dumps(value)
    if change == "duplicate":
        text = '{"version":1,' + text[1:]
    with write_transaction(connection):
        record(connection, request, input_snapshot_json=text)
        with pytest.raises(MalformedHistoricalJ1History):
            _read_history(connection, target=request.anchor)


@pytest.mark.parametrize(
    "text",
    [
        "{}",
        '{"format":"legacy","number":1e9999}',
        '{"format":"jev-evaluation-input","version":99}',
    ],
)
def test_unknown_snapshot_formats_are_retained_unsupported(connection, text):
    request = seed(connection)
    with write_transaction(connection):
        record(connection, request, input_snapshot_json=text)
        result = _read_history(connection, target=request.anchor)
        assert result.attempts[0].snapshot is None
        assert result.attempts[0].input_snapshot_json == text
        assert result.attempts[0].source_anchor == request.anchor


@pytest.mark.parametrize("field", ["item", "category", "key", "version", "unrelated"])
def test_unsupported_required_capture_is_distinct_and_unrelated_capture_is_not_required(
    connection, field
):
    request = seed(connection)
    raw = payload()
    if field == "item":
        raw["invoice_item_name"] = object()
    elif field == "category":
        raw["reimbursement_category"] = object()
    elif field == "key":
        raw[1] = raw.pop("invoice_item_name")
    elif field == "unrelated":
        raw["employee_justification"] = object()
    captured = encode_raw_evidence(raw)
    if field == "version":
        value = json.loads(captured)
        value["version"] = 99
        captured = json.dumps(value)
    with write_transaction(connection):
        record(connection, request)
        replace_capture(connection, request, captured)
        result = _read_history(connection, target=request.anchor)
        assert result.target_evidence.supported == (field == "unrelated")
        assert result.attempts[0].evidence.supported == (field == "unrelated")
        assert result.attempts[0].snapshot is not None


@pytest.mark.parametrize(
    "raw",
    [
        payload(invoice_item_name=object(), reimbursement_category="SMARTPHONE"),
        payload(invoice_item_name="", reimbursement_category=object()),
    ],
)
def test_unsupported_required_field_does_not_hide_another_contradiction(
    connection, raw
):
    request = seed(connection)
    with write_transaction(connection):
        replace_capture(connection, request, encode_raw_evidence(raw))
        with pytest.raises(MalformedHistoricalJ1History):
            _read_history(connection, target=request.anchor)


def test_unsupported_target_and_attempt_do_not_hide_later_contradictory_attempt(
    connection,
):
    request = seed(connection)
    with write_transaction(connection):
        record(connection, request, evaluation_id="a", input_snapshot_json="{}")
        value = json.loads(request.input_snapshot_json)
        value["selected_category"] = "SMARTPHONE"
        record(
            connection,
            request,
            evaluation_id="z",
            input_snapshot_json=json.dumps(value),
        )
        replace_capture(
            connection,
            request,
            encode_raw_evidence(payload(invoice_item_name=object())),
        )
        with pytest.raises(MalformedHistoricalJ1History):
            _read_history(connection, target=request.anchor)


@pytest.mark.parametrize("disposition", [None, "APPLIED", "STALE", "DIAGNOSTIC"])
@pytest.mark.parametrize(
    "response", ["{}", "[]", '{"a":1,"a":2}', '{"model":"different"}']
)
def test_response_errors_and_historical_dispositions_are_retained_without_interpretation(
    connection, disposition, response
):
    request = seed(connection)
    with write_transaction(connection):
        record(
            connection,
            request,
            completed_at=NOW.isoformat(),
            response_json=response,
            write_disposition=disposition,
        )
        result = _read_history(connection, target=request.anchor)
        assert result.attempts[0].response_json == response
        assert result.attempts[0].write_disposition == disposition
        assert not hasattr(result.attempts[0], "reuse_eligible")


def test_technical_failure_metadata_and_foreign_profiles_are_retained_not_resolved(
    connection,
):
    request = seed(connection)
    foreign = replace(
        request
    )  # Keep request values; alter only stored fixture metadata consistently.
    value = json.loads(foreign.input_snapshot_json)
    value["request"]["model"] = "historical-model"
    value["question_revision"] = "historical-question"
    with write_transaction(connection):
        record(
            connection,
            request,
            model_version="historical-model",
            question_revision="historical-question",
            input_snapshot_json=json.dumps(value),
            completed_at=NOW.isoformat(),
            error_json='{"code":"TIMEOUT"}',
        )
        attempt = _read_history(connection, target=request.anchor).attempts[0]
        assert attempt.failure_code == "TIMEOUT"
        assert attempt.snapshot.model_version == "historical-model"
        assert attempt.snapshot.question_revision == "historical-question"


@pytest.mark.parametrize(
    "status",
    [
        None,
        "NEED_INFO",
        "HUMAN_REVIEW",
        "CANCELLED",
        "POLICY_RESTRICTION",
        "PROCESSABLE",
    ],
)
def test_historical_lifecycle_coordinates_are_consistency_assertions_not_independent_proof(
    connection, status
):
    request = seed(connection)
    source_request = replace(
        request, anchor=replace(request.anchor, status=status, state_version=2)
    )
    with write_transaction(connection):
        record(
            connection,
            source_request,
            completed_at=NOW.isoformat(),
            response_json="{}",
            write_disposition="APPLIED",
        )
        statements = []
        connection.set_trace_callback(statements.append)
        result = _read_history(connection, target=request.anchor)
        connection.set_trace_callback(None)
        source = result.attempts[0].source_anchor
        assert source.status == status and source.state_version == 2
        assert result.attempts[0].snapshot.anchor == source
        assert result.target_anchor == request.anchor
        assert not any("claim_events" in statement for statement in statements)
        assert not hasattr(result.attempts[0], "historically_applicable")


def test_missing_required_interval_or_source_reference_raises(
    connection,
):
    request = seed(connection)
    connection.execute("BEGIN")
    try:
        connection.execute(
            """INSERT INTO claim_revisions SELECT 'target-v3',claim_id,3,submitted_at,
            action_kind,disposition,raw_evidence_json,invoice_date,reimbursement_category,invoice_item_amount,
            requested_reimbursement,validation_details_json FROM claim_revisions WHERE revision_id=?""",
            (request.anchor.revision_id,),
        )
        connection.execute(
            "UPDATE claims SET current_evidence_version=3,state_version=7 WHERE claim_id=?",
            (request.anchor.claim_id,),
        )
        target = replace(
            request.anchor, revision_id="target-v3", evidence_version=3, state_version=7
        )
        record(connection, request, evaluation_id="valid-source")
        # Slice 2 requires every accepted version through the target, even when
        # no evaluation directly references the missing intermediate revision.
        with pytest.raises(MalformedHistoricalJ1History):
            _read_history(connection, target=target)
        missing_source = replace(
            request,
            anchor=replace(
                request.anchor, revision_id="missing-v2", evidence_version=2
            ),
        )
        # Permit the deliberately dangling fixture only until the rollback below.
        connection.execute("PRAGMA defer_foreign_keys=ON")
        record(connection, missing_source, evaluation_id="missing-source")
        with pytest.raises(MalformedHistoricalJ1History):
            _read_history(connection, target=target)
        assert connection.in_transaction
    finally:
        connection.execute("ROLLBACK")


@pytest.mark.parametrize(
    "status",
    [
        None,
        "NEED_INFO",
        "HUMAN_REVIEW",
        "CANCELLED",
        "POLICY_RESTRICTION",
        "PROCESSABLE",
    ],
)
def test_current_terminal_targets_are_descriptive_and_status_is_not_an_execution_gate(
    connection, status
):
    request = seed(connection)
    with write_transaction(connection):
        record(connection, request)
        if status is None:
            # SQL's undecided invariant requires state 1 and zero decision fields.
            connection.execute(
                "UPDATE claims SET status=NULL,state_version=1,reason_code=NULL WHERE claim_id=?",
                (request.anchor.claim_id,),
            )
            target = replace(request.anchor, status=None, state_version=1)
        else:
            connection.execute(
                "UPDATE claims SET status=? WHERE claim_id=?",
                (status, request.anchor.claim_id),
            )
            target = replace(request.anchor, status=status)
        result = _read_history(connection, target=target)
        assert result.target_anchor == target
        assert not hasattr(result, "satisfies_j2_prerequisite")


def test_consistent_deferred_snapshot_across_actual_connections(path, connection):
    request = seed(connection)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("BEGIN")
    try:
        assert _read_history(connection, target=request.anchor).attempts == ()
        with connect_database(path) as writer:
            with write_transaction(writer):
                record(writer, request)
        assert _read_history(connection, target=request.anchor).attempts == ()
        assert connection.in_transaction
    finally:
        connection.execute("ROLLBACK")
    connection.execute("BEGIN")
    try:
        assert len(_read_history(connection, target=request.anchor).attempts) == 1
    finally:
        connection.execute("ROLLBACK")


@pytest.mark.parametrize(
    "stage,error_type",
    [
        ("_read_evidence", OverflowError),
        ("_read_attempt", MemoryError),
        ("_read_request_snapshot", RecursionError),
        ("_read_request_snapshot", RuntimeError),
    ],
)
def test_unexpected_failures_propagate_unchanged_and_leave_caller_transaction_owned(
    connection, monkeypatch, stage, error_type
):
    request = seed(connection)
    original = snapshot(connection)
    failure = error_type("injected unexpected failure")

    def fail(*args, **kwargs):
        raise failure

    connection.execute("BEGIN")
    try:
        record(connection, request, evaluation_id="pending-caller-work")
        pending = snapshot(connection)
        changes = connection.total_changes
        monkeypatch.setattr(reader, stage, fail)
        statements = []
        connection.set_trace_callback(statements.append)
        with pytest.raises(error_type) as caught:
            _read_history(connection, target=request.anchor)
        connection.set_trace_callback(None)
        assert caught.value is failure
        assert connection.in_transaction
        assert connection.total_changes == changes
        assert snapshot(connection) == pending
        assert all(
            statement.lstrip().upper().startswith("SELECT") for statement in statements
        )
    finally:
        connection.set_trace_callback(None)
        connection.execute("ROLLBACK")
    assert snapshot(connection) == original
