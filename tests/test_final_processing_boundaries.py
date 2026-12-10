"""Terminal-reader dependency bounds and independently detectable corruption."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_final_processing import connection as _connection_fixture
from test_final_processing import finalize, handoff, read
from test_final_processing import path as _path_fixture
from test_j2_application import apply, captured, respond
from test_revision_context import NOW
from test_semantic_prerequisite_reader import snapshot

from expense_approval import _final_processing_history as history
from expense_approval import final_processing as app
from expense_approval import j2_application as j2
from expense_approval.claim_changes import cancel_claim
from expense_approval.database import write_transaction
from expense_approval.revision_admission import RevisionAction, admit_claim_revision
from expense_approval.revision_context import (
    CONTEXT_ESTABLISHED,
    read_active_revision_context,
)
from expense_approval.semantic_prerequisites import assess_semantic_prerequisites
from expense_approval.settings import Settings

connection = _connection_fixture
path = _path_fixture


def awaiting(connection):
    source = captured(connection)
    with write_transaction(connection):
        question = apply(connection, source)
        respond(connection, question)
    return handoff(
        connection, claim_id=source.assessment.target_anchor.claim_id, seconds=40
    )


def test_terminal_adapter_never_calls_full_final_reader(connection, monkeypatch):
    h = awaiting(connection)
    r = finalize(connection, h).record

    def forbidden(*a, **k):
        pytest.fail("Terminal adapter entered full final history")

    monkeypatch.setattr(history, "_read", forbidden)
    monkeypatch.setattr(history, "_full", forbidden)
    with write_transaction(connection):
        lookup = read_active_revision_context(
            connection,
            claim_id=h.after.anchor.claim_id,
            context_event_id=h.context_after.event_id,
        )
        assert lookup.context is None
        assessment = assess_semantic_prerequisites(
            connection, target=r.after.anchor, question_kind="J2", settings=Settings()
        )
        assert assessment.reason_code.value == "CURRENT_STATE_INELIGIBLE"


@pytest.mark.parametrize("contradiction", [False, True])
def test_after_state_context_is_not_silently_retired(connection, contradiction):
    h = awaiting(connection)
    r = finalize(connection, h).record
    envelope = {
        "context_after": {
            "format": "revision-admission-context",
            "version": 99,
            "anchor": {"state_version": r.after.anchor.state_version},
        }
    }
    with write_transaction(connection):
        connection.execute(
            "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,revision_id,evidence_version,from_status,to_status,details_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                str(uuid4()),
                h.after.anchor.claim_id,
                (NOW + timedelta(seconds=101)).isoformat(),
                CONTEXT_ESTABLISHED,
                r.after.anchor.revision_id,
                r.after.anchor.evidence_version,
                r.after.anchor.status,
                "HUMAN_REVIEW" if contradiction else r.after.anchor.status,
                json.dumps(envelope),
            ),
        )
    if contradiction:
        with pytest.raises(app.MalformedFinalProcessingHistory):
            read(connection, r)
    else:
        with pytest.raises(app.UnsupportedFinalProcessingHistory):
            read(connection, r)
        with write_transaction(connection):
            lookup = read_active_revision_context(
                connection,
                claim_id=h.after.anchor.claim_id,
                context_event_id=h.context_after.event_id,
            )
            assert lookup.reason_code.value == "CONTEXT_UNVERIFIABLE"


def test_unsupported_handoff_audit_is_durable_without_fabricated_source(connection):
    h = handoff(connection)
    with write_transaction(connection), corruption(connection):
        body = json.loads(j2.encode_j2_application(h))
        body["version"] = 99
        connection.execute(
            "UPDATE claim_events SET details_json=? WHERE event_id=?",
            (json.dumps(body), h.command.operation_id),
        )
    r = finalize(connection, h).record
    assert r.reason == "HANDOFF_UNSUPPORTED"
    assert r.handoff is r.authority is r.source_inventory is None
    assert read(connection, r) == r
    assert (
        finalize(connection, h, operation_id=r.command.operation_id).kind
        is app.FinalReturnKind.EXACT_REPLAY
    )


def test_canonical_return_accepts_owned_stale_coordinate_assertion(connection):
    h = handoff(connection)
    r = finalize(connection, h).record
    result = finalize(
        connection,
        h,
        target=replace(h.after.anchor, state_version=h.after.anchor.state_version + 20),
    )
    assert result.kind is app.FinalReturnKind.CANONICAL_RETURN
    assert result.record == r


def test_outer_kind_contradiction_is_not_wrong_kind_caller_input(connection):
    h = handoff(connection)
    with write_transaction(connection), corruption(connection):
        connection.execute(
            "UPDATE claim_events SET event_kind='OTHER' WHERE event_id=?",
            (h.command.operation_id,),
        )
    saved = snapshot(connection)
    with pytest.raises(app.MalformedFinalProcessingHistory):
        finalize(connection, h)
    assert snapshot(connection) == saved


def test_current_terminal_projection_corruption_cannot_return_existing_fallback(
    connection,
):
    h = handoff(connection)
    r = finalize(connection, h).record
    with write_transaction(connection):
        connection.execute(
            "UPDATE claims SET state_version=state_version+1 WHERE claim_id=?",
            (h.after.anchor.claim_id,),
        )
    with pytest.raises(app.MalformedFinalProcessingHistory):
        finalize(connection, h)
    with pytest.raises(app.MalformedFinalProcessingHistory):
        read(connection, r)


@pytest.mark.parametrize("selector", ["handoff", "retirement"])
def test_cross_owner_final_claims_are_discovered_independently(connection, selector):
    h = awaiting(connection)
    other = handoff(connection)
    finalize(connection, h)
    other_result = finalize(connection, other)
    with write_transaction(connection), corruption(connection):
        body = json.loads(app.encode_final_processing(other_result.record))
        body["version"] = 99
        fields = body["record"]["fields"]
        if selector == "handoff":
            fields["command"]["fields"]["handoff_operation_id"] = h.command.operation_id
        else:
            fields["retired_context_event_id"] = h.context_after.event_id
        connection.execute(
            "UPDATE claim_events SET details_json=? WHERE event_id=?",
            (json.dumps(body), other_result.command.operation_id),
        )
    with pytest.raises(app.MalformedFinalProcessingHistory):
        finalize(connection, h)


def test_processable_is_terminal_for_revision_and_cancellation(connection):
    from test_revision_context import payload

    h = handoff(connection)
    r = finalize(connection, h).record
    a = r.after.anchor
    with write_transaction(connection):
        revision = admit_claim_revision(
            connection,
            operation_id=str(uuid4()),
            claim_id=a.claim_id,
            action=RevisionAction.ORDINARY_CORRECTION,
            expected_status=a.status,
            expected_evidence_version=a.evidence_version,
            expected_state_version=a.state_version,
            context_event_id="no-active-context",
            raw_input=payload(),
            occurred_at=NOW + timedelta(seconds=110),
        )
        cancellation = cancel_claim(
            connection,
            operation_id=str(uuid4()),
            claim_id=a.claim_id,
            expected_status=a.status,
            expected_evidence_version=a.evidence_version,
            expected_state_version=a.state_version,
            occurred_at=NOW + timedelta(seconds=111),
        )
    assert revision.outcome.value == "NOT_EDITABLE"
    assert cancellation.outcome == "NOT_EDITABLE"
    assert read(connection, r) == r
