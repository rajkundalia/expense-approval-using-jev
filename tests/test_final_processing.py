"""Normal final processing through real admission, capture and J2 handoff."""

import json
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_j1_application_execution import consume
from test_j2_application import apply, captured, respond
from test_revision_context import NOW
from test_semantic_prerequisite_reader import snapshot

from expense_approval import final_processing as app
from expense_approval import j2_application as j2
from expense_approval.allowance_policy import get_allowance_period
from expense_approval.allowance_store import read_consumed_allowance
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_context import read_active_revision_context
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "final.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as connection:
        yield connection


def handoff(connection, **changes):
    source = captured(connection, label="SUPPORTED", **changes)
    with write_transaction(connection):
        return apply(connection, source).record


def finalize(connection, h, **changes):
    args = dict(
        operation_id=str(uuid4()),
        handoff_operation_id=h.command.operation_id,
        target=h.after.anchor,
        settings=Settings(),
        occurred_at=NOW + timedelta(seconds=100),
    )
    args.update(changes)
    return app.finalize_claim(connection, **args)


def balance(connection):
    return read_consumed_allowance(
        connection,
        employee_id="emp-1",
        category=ReimbursementCategory.WELLNESS,
        period=get_allowance_period(ReimbursementCategory.WELLNESS, NOW.date()),
    )


def read(connection, record):
    connection.execute("BEGIN")
    try:
        return app.read_final_processing(
            connection, operation_id=record.command.operation_id
        )
    finally:
        connection.rollback()


def test_process_exact_consumption_replay_and_canonical(connection):
    h = handoff(connection)
    before = snapshot(connection)
    result = finalize(connection, h)
    r = result.record
    assert r.outcome is app.FinalOutcome.PROCESSABLE
    assert balance(connection) == Decimal("1000")
    assert r.after.anchor.state_version == r.before.anchor.state_version + 1
    assert r.after.counters == r.before.counters
    assert snapshot(connection)[1] == before[1]
    assert app.decode_final_processing(app.encode_final_processing(r)) == r
    assert read(connection, r) == r
    saved = snapshot(connection)
    assert (
        finalize(connection, h, operation_id=r.command.operation_id).kind
        is app.FinalReturnKind.EXACT_REPLAY
    )
    assert finalize(connection, h).kind is app.FinalReturnKind.CANONICAL_RETURN
    assert snapshot(connection) == saved
    with pytest.raises(app.FinalProcessingConflict):
        finalize(
            connection,
            h,
            operation_id=r.command.operation_id,
            occurred_at=NOW + timedelta(seconds=101),
        )
    assert not connection.in_transaction


def test_post_handoff_deficit_restricts_and_is_canonical(connection):
    h = handoff(connection)
    consume(connection)
    result = finalize(connection, h)
    assert result.record.reason == "FINAL_ALLOWANCE_EXCEEDED"
    assert result.record.outcome is app.FinalOutcome.POLICY_RESTRICTION
    assert balance(connection) == Decimal("30000")
    assert finalize(connection, h).kind is app.FinalReturnKind.CANONICAL_RETURN
    assert read(connection, result.record) == result.record


def test_awaiting_retirement_preserves_all_historical_origins(connection):
    first = captured(connection)
    with write_transaction(connection):
        question = apply(connection, first)
        accepted = respond(connection, question)
    h = handoff(
        connection, claim_id=first.assessment.target_anchor.claim_id, seconds=40
    )
    result = finalize(connection, h)
    assert result.record.retired_context_event_id == accepted.context_after_event_id
    with write_transaction(connection):
        lookup = read_active_revision_context(
            connection,
            claim_id=h.after.anchor.claim_id,
            context_event_id=h.context_after.event_id,
        )
        assert lookup.context is None
        assert (
            j2.read_j2_application(
                connection, operation_id=question.record.command.operation_id
            )
            == question.record
        )
        assert (
            j2.read_j2_application(connection, operation_id=h.command.operation_id) == h
        )
    assert read(connection, result.record) == result.record


@pytest.mark.parametrize("damage", ["missing", "family", "owner", "unsupported"])
def test_canonical_return_checks_requested_handoff(connection, damage):
    h = handoff(connection)
    other = handoff(connection)
    finalize(connection, h)
    bad_id = str(uuid4())
    expected = LookupError
    if damage == "owner":
        bad_id, expected = other.command.operation_id, ValueError
    elif damage == "family":
        bad_id = connection.execute(
            "SELECT event_id FROM claim_events WHERE event_kind='INITIAL_CLAIM_STORED' LIMIT 1"
        ).fetchone()[0]
        expected = ValueError
    elif damage == "unsupported":
        bad_id, expected = h.command.operation_id, app.UnsupportedFinalProcessingHistory
        with write_transaction(connection), corruption(connection):
            envelope = json.loads(j2.encode_j2_application(h))
            envelope["version"] = 99
            connection.execute(
                "UPDATE claim_events SET details_json=? WHERE event_id=?",
                (json.dumps(envelope), bad_id),
            )
    saved = snapshot(connection)
    with pytest.raises(expected):
        finalize(connection, h, handoff_operation_id=bad_id)
    assert snapshot(connection) == saved


@pytest.mark.parametrize("unsupported", [False, True])
def test_existing_processable_observation_without_fabrication(
    connection, unsupported, monkeypatch
):
    h = handoff(connection)
    if unsupported:
        result = finalize(connection, h)
        with write_transaction(connection), corruption(connection):
            envelope = json.loads(app.encode_final_processing(result.record))
            envelope["version"] = 99
            connection.execute(
                "UPDATE claim_events SET details_json=? WHERE event_id=?",
                (json.dumps(envelope), result.command.operation_id),
            )
    else:
        with write_transaction(connection):
            connection.execute(
                "UPDATE claims SET status='PROCESSABLE',state_version=state_version+1 WHERE claim_id=?",
                (h.after.anchor.claim_id,),
            )
    from expense_approval import _final_processing_store as store

    monkeypatch.setattr(
        store,
        "_observe_financial",
        lambda *a, **k: pytest.fail("Existing claim was financially reassessed"),
    )
    saved = snapshot(connection)
    result = finalize(connection, h)
    assert result.kind is app.FinalReturnKind.EXISTING_PROCESSABLE
    assert result.record is None
    assert result.existing.provenance.value == (
        "UNSUPPORTED" if unsupported else "UNPROVEN"
    )
    assert snapshot(connection) == saved
    assert balance(connection) == Decimal("1000")


def test_stale_cross_revision_outer_associations_and_replay(connection):
    from test_revision_context import payload

    from expense_approval.revision_admission import RevisionAction, admit_claim_revision

    first = captured(connection)
    with write_transaction(connection):
        issued = apply(connection, first)
        accepted = respond(connection, issued)
    h = handoff(
        connection, claim_id=first.assessment.target_anchor.claim_id, seconds=40
    )
    with write_transaction(connection):
        changed = admit_claim_revision(
            connection,
            operation_id=str(uuid4()),
            action=RevisionAction.ORDINARY_CORRECTION,
            claim_id=h.after.anchor.claim_id,
            expected_status=h.after.anchor.status,
            expected_evidence_version=h.after.anchor.evidence_version,
            expected_state_version=h.after.anchor.state_version,
            context_event_id=accepted.context_after_event_id,
            raw_input=payload(
                invoice_number=connection.execute(
                    "SELECT normalized_invoice_number FROM claims WHERE claim_id=?",
                    (h.after.anchor.claim_id,),
                ).fetchone()[0],
                requested_reimbursement="999",
            ),
            occurred_at=NOW + timedelta(seconds=60),
        )
        assert changed.outcome.value == "ADMITTED", changed.reason_code
    result = finalize(connection, h)
    assert result.record.outcome is app.FinalOutcome.STALE
    row = connection.execute(
        "SELECT revision_id,evidence_version,evaluation_id FROM claim_events WHERE event_id=?",
        (result.command.operation_id,),
    ).fetchone()
    assert tuple(row) == (
        changed.after.anchor.revision_id,
        changed.after.anchor.evidence_version,
        None,
    )
    assert read(connection, result.record) == result.record


@pytest.mark.parametrize(
    "mutation", ["extra", "boolean_version", "wrong_outcome", "effect", "enum"]
)
def test_strict_codec_rejects_impossible_receipts(connection, mutation):
    r = finalize(connection, handoff(connection)).record
    data = json.loads(app.encode_final_processing(r))
    fields = data["record"]["fields"]
    if mutation == "extra":
        data["extra"] = 1
    elif mutation == "boolean_version":
        data["version"] = True
    elif mutation == "wrong_outcome":
        fields["outcome"]["value"] = "BLOCKED"
    elif mutation == "effect":
        fields["terminal_decision_event_id"] = None
    else:
        fields["outcome"]["value"] = "UNKNOWN"
    with pytest.raises(app.MalformedFinalProcessingHistory):
        app.decode_final_processing(json.dumps(data))
    with pytest.raises(FrozenInstanceError):
        r.reason = "changed"
    with pytest.raises(ValueError):
        replace(r, after=r.before)
