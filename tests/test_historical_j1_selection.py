"""Persisted continuity/selection fixtures do not assert historical admission."""

from dataclasses import FrozenInstanceError, replace
from datetime import timedelta, timezone
from uuid import uuid4

import pytest
from test_historical_j1_reader import (
    record,
    seed,
    snapshot,
)
from test_revision_context import NOW, payload

import expense_approval._historical_j1_reader as reader
from expense_approval._historical_j1_reader import _read_history
from expense_approval._historical_j1_selection import (
    _J1Continuity,
    _select_candidate,
)
from expense_approval.claim_changes import correct_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evidence import encode_raw_evidence
from expense_approval.historical_j1 import MalformedHistoricalJ1History
from expense_approval.semantic_requests import build_semantic_request


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "historical-j1-selection.sqlite3"
    initialize_database(database)
    return database


@pytest.fixture
def connection(path):
    with connect_database(path) as connected:
        yield connected


def revise(connection, request, *, action="ORDINARY_CORRECTION", **changes):
    result = correct_claim(
        connection,
        claim_id=request.anchor.claim_id,
        operation_id=str(uuid4()),
        action_kind="ORDINARY_CORRECTION",
        expected_status=request.anchor.status,
        expected_evidence_version=request.anchor.evidence_version,
        expected_state_version=request.anchor.state_version,
        raw_input=payload(**changes),
        occurred_at=NOW,
    )
    assert result.evidence_version_after == request.anchor.evidence_version + 1
    revised = build_semantic_request(
        connection, claim_id=request.anchor.claim_id, question_kind="J1"
    )
    if action != "ORDINARY_CORRECTION":
        # Direct immutable-history fixture for accepted response action records.
        # The reader corroborates these records, not admission receipts.
        connection.execute("DROP TRIGGER IF EXISTS revisions_no_update")
        connection.execute(
            "UPDATE claim_revisions SET action_kind=? WHERE revision_id=?",
            (action, revised.anchor.revision_id),
        )
    return revised


def select(connection, target):
    return _select_candidate(_read_history(connection, target=target.anchor))


def opaque(connection, request, field="invoice_item_name"):
    raw = payload(**{field: object()})
    connection.execute("DROP TRIGGER IF EXISTS revisions_no_update")
    connection.execute(
        "UPDATE claim_revisions SET raw_evidence_json=? WHERE revision_id=?",
        (encode_raw_evidence(raw), request.anchor.revision_id),
    )


def test_empty_inventory_and_all_excluded_are_distinguishable(connection):
    source = seed(connection)
    with write_transaction(connection):
        empty = select(connection, source)
        assert empty.selected is None and empty.candidates == ()
        record(connection, source)
        target = revise(connection, source, invoice_item_name="Phone")
        excluded = select(connection, target)
        assert excluded.selected is None
        assert len(excluded.candidates) == 1
        assert excluded.candidates[0].continuity is _J1Continuity.EXCLUDED


@pytest.mark.parametrize(
    "changes",
    [
        {"invoice_item_name": "Phone"},
        {"invoice_item_name": "running shoes"},
        {"invoice_item_name": "Running  shoes"},
        {"invoice_item_name": " Running shoes "},
        {"reimbursement_category": "SMARTPHONE"},
    ],
)
def test_exact_changes_and_change_away_back_exclude(connection, changes):
    source = seed(connection)
    with write_transaction(connection):
        record(connection, source)
        middle = revise(connection, source, **changes)
        target = revise(connection, middle)
        result = select(connection, target)
        assert result.selected is None
        candidate = result.candidates[0]
        assert candidate.continuity is _J1Continuity.EXCLUDED
        assert [ref.evidence_version for ref in candidate.evidence_interval] == [
            1,
            2,
            3,
        ]
        assert candidate.evidence_interval[0].revision_id == source.anchor.revision_id
        assert candidate.evidence_interval[-1].revision_id == target.anchor.revision_id
        assert candidate.attempt.source_anchor == source.anchor


@pytest.mark.parametrize(
    "action,expected",
    [
        ("UNCERTAIN_ITEM_RESPONSE", _J1Continuity.EXCLUDED),
        ("RELIABLE_ITEM_RESPONSE", _J1Continuity.EXCLUDED),
        ("CATEGORY_RESPONSE", _J1Continuity.EXCLUDED),
        ("SEMANTIC_RESPONSE", _J1Continuity.ESTABLISHED),
        ("ORDINARY_CORRECTION", _J1Continuity.ESTABLISHED),
    ],
)
def test_unchanged_responses_barrier_only_after_source(connection, action, expected):
    source = seed(connection)
    with write_transaction(connection):
        record(connection, source, evaluation_id="old")
        response = revise(connection, source, action=action)
        record(connection, response, evaluation_id="response")
        target = revise(connection, response)
        result = select(connection, target)
        by_id = {c.attempt.evaluation_id: c for c in result.candidates}
        assert by_id["old"].continuity is expected
        assert by_id["response"].continuity is _J1Continuity.ESTABLISHED
        assert result.selected is by_id["response"]
        assert result.selected.attempt.source_anchor == response.anchor


def test_unrelated_changes_and_failed_unversioned_attempt_preserve_continuity(
    connection,
):
    source = seed(connection)
    with write_transaction(connection):
        record(connection, source)
        # This failed correction is stored without an accepted evidence version.
        correct_claim(
            connection,
            claim_id=source.anchor.claim_id,
            operation_id=str(uuid4()),
            action_kind="ORDINARY_CORRECTION",
            expected_status=source.anchor.status,
            expected_evidence_version=1,
            expected_state_version=source.anchor.state_version,
            raw_input=payload(invoice_item_name="Phone", requested_reimbursement="bad"),
            occurred_at=NOW,
        )
        target = revise(
            connection,
            source,
            employee_justification="Changed purpose",
            invoice_number="different",
            invoice_date="2026-10-02",
            invoice_item_amount="1400",
            requested_reimbursement="900",
        )
        result = select(connection, target)
        assert result.selected.continuity is _J1Continuity.ESTABLISHED
        assert len(result.selected.evidence_interval) == 2


@pytest.mark.parametrize("position", ["source", "middle", "target"])
@pytest.mark.parametrize("field", ["invoice_item_name", "reimbursement_category"])
def test_unsupported_required_fields_remain_selected_unproven(
    connection, position, field
):
    source = seed(connection)
    with write_transaction(connection):
        record(connection, source, evaluation_id="selected")
        middle = revise(connection, source)
        target = revise(connection, middle)
        opaque(
            connection,
            {"source": source, "middle": middle, "target": target}[position],
            field,
        )
        result = select(connection, target)
        assert result.selected.continuity is _J1Continuity.UNPROVEN
        assert len(result.selected.evidence_interval) == 3


@pytest.mark.parametrize("cause", ["item", "category", "barrier"])
@pytest.mark.parametrize("opaque_first", [True, False])
def test_conclusive_exclusion_precedes_unsupported_across_complete_interval(
    connection, cause, opaque_first
):
    source = seed(connection)
    with write_transaction(connection):
        record(connection, source)
        changes = (
            {"invoice_item_name": "Phone"}
            if cause == "item"
            else {"reimbursement_category": "SMARTPHONE"}
            if cause == "category"
            else {}
        )
        action = "CATEGORY_RESPONSE" if cause == "barrier" else "ORDINARY_CORRECTION"
        middle = revise(
            connection,
            source,
            **({} if opaque_first else changes),
            action="ORDINARY_CORRECTION" if opaque_first else action,
        )
        later = revise(
            connection,
            middle,
            **(changes if opaque_first else {}),
            action=action if opaque_first else "ORDINARY_CORRECTION",
        )
        target = revise(connection, later)
        opaque(connection, middle if opaque_first else later)
        result = select(connection, target)
        assert result.selected is None
        assert result.candidates[0].continuity is _J1Continuity.EXCLUDED
        assert len(result.candidates[0].evidence_interval) == 4


@pytest.mark.parametrize("corruption", ["missing", "contradiction"])
@pytest.mark.parametrize("known_change", [False, True])
def test_malformed_interval_raises_even_after_unsupported_or_discontinuity(
    connection, corruption, known_change
):
    source = seed(connection)
    connection.execute("BEGIN")
    try:
        record(connection, source)
        middle = revise(
            connection,
            source,
            invoice_item_name="Phone" if known_change else "Running shoes",
        )
        later = revise(connection, middle)
        target = revise(connection, later)
        record(connection, target, evaluation_id="otherwise-selectable")
        opaque(connection, source if known_change else middle)
        if corruption == "missing":
            # Deliberately violate the immutable evidence association until the
            # unconditional rollback; the reader must detect the interval gap.
            connection.execute("PRAGMA defer_foreign_keys=ON")
            connection.execute(
                "UPDATE claim_revisions SET evidence_version=99 WHERE revision_id=?",
                (later.anchor.revision_id,),
            )
        else:
            connection.execute(
                "UPDATE claim_revisions SET raw_evidence_json=? WHERE revision_id=?",
                (
                    encode_raw_evidence(payload(reimbursement_category="SMARTPHONE")),
                    later.anchor.revision_id,
                ),
            )
        with pytest.raises(MalformedHistoricalJ1History):
            select(connection, target)
    finally:
        connection.execute("ROLLBACK")


def test_higher_evidence_precedes_state_and_time_and_preserves_distinct_anchors(
    connection,
):
    source = seed(connection)
    with write_transaction(connection):
        target = revise(connection, source)
        high_state = replace(
            source,
            anchor=replace(source.anchor, state_version=target.anchor.state_version),
        )
        record(
            connection,
            high_state,
            evaluation_id="old",
            started_at=(NOW + timedelta(days=1)).isoformat(),
        )
        lower_state = replace(
            target,
            anchor=replace(target.anchor, state_version=1, status="HUMAN_REVIEW"),
        )
        record(connection, lower_state, evaluation_id="new")
        result = select(connection, target)
        assert result.selected.attempt.evaluation_id == "new"
        assert result.selected.attempt.source_anchor == lower_state.anchor
        assert result.history.target_anchor == target.anchor


def test_higher_state_precedes_start_time(connection):
    source = seed(connection)
    with write_transaction(connection):
        older = replace(source, anchor=replace(source.anchor, state_version=2))
        record(
            connection,
            older,
            evaluation_id="later-start",
            started_at=(NOW + timedelta(days=1)).isoformat(),
        )
        record(connection, source, evaluation_id="higher-state")
        assert (
            select(connection, source).selected.attempt.evaluation_id == "higher-state"
        )


@pytest.mark.parametrize("reverse", [False, True])
def test_normalized_start_microseconds_and_ascending_id_ties(connection, reverse):
    source = seed(connection)
    rows = [
        ("z", NOW.isoformat()),
        ("b", (NOW + timedelta(microseconds=1)).isoformat()),
        (
            "a",
            (NOW + timedelta(microseconds=1))
            .astimezone(timezone(timedelta(hours=5, minutes=30)))
            .isoformat(),
        ),
    ]
    with write_transaction(connection):
        for identifier, started in reversed(rows) if reverse else rows:
            record(connection, source, evaluation_id=identifier, started_at=started)
        assert select(connection, source).selected.attempt.evaluation_id == "a"


@pytest.mark.parametrize(
    "newer",
    [
        {},
        {"completed_at": NOW.isoformat(), "error_json": '{"code":"TIMEOUT"}'},
        {
            "completed_at": NOW.isoformat(),
            "response_json": "{}",
            "write_disposition": "STALE",
        },
        {
            "completed_at": NOW.isoformat(),
            "response_json": "{}",
            "write_disposition": "DIAGNOSTIC",
        },
        {"completed_at": NOW.isoformat(), "response_json": '{"unusable":true}'},
        {"input_snapshot_json": '{"format":"future"}'},
    ],
)
def test_selection_never_falls_back_based_on_completion_response_or_snapshot(
    connection, newer
):
    source = seed(connection)
    with write_transaction(connection):
        record(
            connection,
            source,
            evaluation_id="older",
            completed_at=(NOW + timedelta(days=2)).isoformat(),
            response_json='{"untouched":"older response"}',
            write_disposition="APPLIED",
        )
        record(
            connection,
            source,
            evaluation_id="selected",
            started_at=(NOW + timedelta(seconds=1)).isoformat(),
            **(
                {**newer, "completed_at": (NOW + timedelta(seconds=2)).isoformat()}
                if "completed_at" in newer
                else newer
            ),
        )
        result = select(connection, source)
        assert result.selected.attempt.evaluation_id == "selected"
        assert len(result.candidates) == 2


def test_unsupported_latest_source_does_not_allow_older_fallback(connection):
    source = seed(connection)
    with write_transaction(connection):
        record(connection, source, evaluation_id="older")
        target = revise(connection, source)
        record(connection, target, evaluation_id="newer")
        opaque(connection, target)
        result = select(connection, target)
        assert result.selected.attempt.evaluation_id == "newer"
        assert result.selected.continuity is _J1Continuity.UNPROVEN


def test_read_only_pending_work_settings_and_immutable_selection(connection):
    source = seed(connection)
    connection.execute("BEGIN")
    try:
        target = revise(connection, source)
        record(connection, source)
        pending = snapshot(connection)
        changes = connection.total_changes
        factory = connection.row_factory
        statements = []
        connection.set_trace_callback(statements.append)
        result = select(connection, target)
        connection.set_trace_callback(None)
        assert connection.in_transaction and connection.total_changes == changes
        assert connection.row_factory is factory and connection.text_factory is str
        assert snapshot(connection) == pending
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
        with pytest.raises(FrozenInstanceError):
            result.selected.continuity = _J1Continuity.EXCLUDED
    finally:
        connection.set_trace_callback(None)
        connection.execute("ROLLBACK")


def test_interval_snapshot_is_consistent_across_wal_connections(path, connection):
    source = seed(connection)
    with write_transaction(connection):
        record(connection, source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("BEGIN")
    try:
        before = select(connection, source)
        with connect_database(path) as writer, write_transaction(writer):
            target = revise(writer, source, invoice_item_name="Phone")
        during = select(connection, source)
        assert before.selected.evidence_interval == during.selected.evidence_interval
        assert during.selected.continuity is _J1Continuity.ESTABLISHED
    finally:
        connection.execute("ROLLBACK")
    connection.execute("BEGIN")
    try:
        assert select(connection, target).selected is None
    finally:
        connection.execute("ROLLBACK")


@pytest.mark.parametrize(
    "error_type", [OverflowError, RecursionError, MemoryError, RuntimeError]
)
def test_interval_resource_failure_propagates_original_exception(
    connection, monkeypatch, error_type
):
    source = seed(connection)
    with write_transaction(connection):
        record(connection, source)
        middle = revise(connection, source)
        target = revise(connection, middle)
        original = reader._read_evidence
        failure = error_type("interval failure")

        def read(connection, claim_id, version):
            if version == 2:
                raise failure
            return original(connection, claim_id, version)

        monkeypatch.setattr(reader, "_read_evidence", read)
        pending = snapshot(connection)
        with pytest.raises(error_type) as caught:
            select(connection, target)
        assert caught.value is failure
        assert connection.in_transaction and snapshot(connection) == pending
