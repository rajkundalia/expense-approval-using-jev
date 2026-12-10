"""Current authority, deterministic selection and evidence failure precedence."""

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_final_processing import balance, finalize, handoff, read
from test_final_processing import connection as _connection_fixture
from test_final_processing import path as _path_fixture
from test_j1_application import captured as captured_j1
from test_j1_application_execution import consume
from test_j2_application import apply, captured
from test_j2_application_recovery import pending_recovery
from test_revision_context import NOW
from test_semantic_prerequisite_reader import admit, snapshot

from expense_approval import final_processing as app
from expense_approval import j2_application as j2
from expense_approval.database import write_transaction
from expense_approval.evaluation_store import create_evaluation
from expense_approval.semantic_execution import (
    admit_semantic_execution,
    capture_semantic_completion,
)
from expense_approval.settings import Settings

connection = _connection_fixture
path = _path_fixture


@pytest.mark.parametrize("category", ["BUSINESS_HOTEL", "BUSINESS_TRANSPORT"])
def test_uncapped_finalization_never_reads_consumption(
    connection, category, monkeypatch
):
    initial = admit(
        connection, invoice_number=str(uuid4()), reimbursement_category=category
    )
    captured_j1(connection, existing_claim_id=initial.claim_id, label=category)
    h = handoff(connection, claim_id=initial.claim_id)
    from expense_approval import _j1_application_financial as financial

    monkeypatch.setattr(
        financial,
        "read_consumed_allowance",
        lambda *a, **k: pytest.fail("Uncapped consumption read"),
    )
    r = finalize(connection, h).record
    assert r.outcome is app.FinalOutcome.PROCESSABLE
    assert r.financial.assessment.outcome.value == "UNCAPPED"
    assert r.financial.assessment.consumed is None
    assert read(connection, r) == r


@pytest.mark.parametrize("kind", ["pending", "failed", "legacy", "unsupported"])
def test_new_candidates_supersede_before_favorability(connection, kind):
    h = handoff(connection)
    with write_transaction(connection):
        if kind == "legacy":
            create_evaluation(
                connection,
                evaluation_id="later-legacy",
                claim_id=h.after.anchor.claim_id,
                evidence_version=h.after.anchor.evidence_version,
                evaluation_run_id="legacy",
                question_kind="J2",
                question_revision=h.selection.candidates[0].question_revision,
                model_version=h.selection.candidates[0].model_version,
                expected_status=h.after.anchor.status,
                expected_state_version=h.after.anchor.state_version,
                started_at=NOW + timedelta(seconds=40),
                input_snapshot_json=h.selection.candidates[0].input_snapshot_json,
            )
        else:
            later = admit_semantic_execution(
                connection,
                evaluation_id="later",
                evaluation_run_id="later",
                target=h.after.anchor,
                question_kind="J2",
                settings=Settings(),
                admitted_at=NOW + timedelta(seconds=40),
            )
            if kind in ("failed", "unsupported"):
                capture_semantic_completion(
                    connection,
                    evaluation_id=later.admission.evaluation_id,
                    claim_id=h.after.anchor.claim_id,
                    completed_at=NOW + timedelta(seconds=41),
                    response_json=None,
                    failure_code="TIMEOUT",
                )
            if kind == "unsupported":
                with corruption(connection):
                    row = connection.execute(
                        "SELECT capture_json FROM semantic_execution_captures WHERE evaluation_id='later'"
                    ).fetchone()
                    body = json.loads(row[0])
                    body["version"] = 99
                    connection.execute(
                        "UPDATE semantic_execution_captures SET capture_json=? WHERE evaluation_id='later'",
                        (json.dumps(body),),
                    )
    result = finalize(connection, h)
    assert result.record.reason == "SOURCE_J2_SELECTION_CHANGED"
    assert result.record.financial.support is j2.ObservationSupport.NOT_ASSESSED
    assert balance(connection) == 0
    assert read(connection, result.record) == result.record


def test_threshold_mismatch_and_exact_blocked_replay(connection):
    h = handoff(connection)
    result = finalize(connection, h, settings=Settings(jev_min_confidence=0.8))
    assert result.record.reason == "THRESHOLDS_CHANGED"
    assert result.record.authority.current_j1 is None
    assert result.record.financial.support is j2.ObservationSupport.NOT_ASSESSED
    assert (
        finalize(
            connection,
            h,
            operation_id=result.command.operation_id,
            settings=Settings(jev_min_confidence=0.8),
        ).kind
        is app.FinalReturnKind.EXACT_REPLAY
    )
    assert finalize(connection, h).record.outcome is app.FinalOutcome.PROCESSABLE


@pytest.mark.parametrize("kind", ["pending", "failed", "matching"])
def test_exact_j1_source_is_never_substituted(connection, kind):
    h = handoff(connection)
    if kind == "matching":
        captured_j1(
            connection,
            existing_claim_id=h.after.anchor.claim_id,
            admitted_at=NOW + timedelta(seconds=50),
        )
    else:
        with write_transaction(connection):
            source = admit_semantic_execution(
                connection,
                evaluation_id="j1-later",
                evaluation_run_id="later",
                target=h.after.anchor,
                question_kind="J1",
                settings=Settings(),
                admitted_at=NOW + timedelta(seconds=50),
            )
            if kind == "failed":
                capture_semantic_completion(
                    connection,
                    evaluation_id=source.admission.evaluation_id,
                    claim_id=h.after.anchor.claim_id,
                    completed_at=NOW + timedelta(seconds=51),
                    response_json=None,
                    failure_code="TIMEOUT",
                )
    r = finalize(connection, h).record
    assert r.reason == "J1_SELECTION_CHANGED"
    assert (
        r.authority.current_j1.selected_evaluation_id
        != r.authority.saved_j1_evaluation_id
    )
    assert read(connection, r) == r


def test_arbitration_unsupported_is_not_supersession(connection, monkeypatch):
    h = handoff(connection)
    from expense_approval import _final_processing_authority as authority

    def unsupported(*a, **k):
        raise j2.UnsupportedJ2ApplicationHistory("Unknown required membership")

    monkeypatch.setattr(authority, "_discover_candidates", unsupported)
    r = finalize(connection, h).record
    assert r.reason == "CANDIDATE_ARBITRATION_UNSUPPORTED"
    assert r.source_inventory.selected_evaluation_id is None
    assert r.source_inventory.presence is app.PopulationPresence.UNESTABLISHED
    assert r.authority is None
    assert read(connection, r) == r


@pytest.mark.parametrize("malformed", [False, True])
def test_financial_unsupported_and_integrity_precedence(connection, malformed):
    from expense_approval.j1_application import MalformedJ1ApplicationHistory

    h = handoff(connection)
    other = consume(connection)
    with write_transaction(connection), corruption(connection):
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(
            "UPDATE claim_revisions SET requested_reimbursement=NULL WHERE revision_id=?",
            (other.revision_id,),
        )
        if malformed:
            connection.execute(
                "UPDATE claim_revisions SET invoice_item_amount='0' WHERE revision_id=?",
                (other.revision_id,),
            )
        connection.execute("PRAGMA ignore_check_constraints=OFF")
    if malformed:
        saved = snapshot(connection)
        with pytest.raises(MalformedJ1ApplicationHistory):
            finalize(connection, h)
        assert snapshot(connection) == saved
    else:
        r = finalize(connection, h).record
        assert r.reason == "FINANCIAL_EVIDENCE_UNSUPPORTED"
        assert r.financial.assessment is None
        assert read(connection, r) == r


def test_recovery_boundary_is_blocked_and_replayable(connection):
    _, _, retry, _ = pending_recovery(connection)
    with write_transaction(connection):
        h = apply(connection, retry).record
    # Persist the exact closed Slice 1 temporary-blocker shape. Slice 2 must
    # replay that immutable decision, while a new operation can reconsider it.
    from expense_approval._final_processing_history import _evidence
    from expense_approval._final_processing_store import _persist

    command = app.FinalProcessingCommand.from_settings(
        operation_id=str(uuid4()),
        handoff_operation_id=h.command.operation_id,
        target=h.after.anchor,
        settings=Settings(),
        occurred_at=NOW + timedelta(seconds=100),
    )
    r = app.FinalProcessingRecord(
        command,
        app.FinalOutcome.BLOCKED,
        "RECOVERY_NOT_ENABLED",
        h.after,
        h.after,
        h,
        h.context_after,
        h.context_after,
        _evidence(connection, h.after.anchor),
    )
    with write_transaction(connection):
        _persist(connection, r)
    encoded = app.encode_final_processing(r)
    assert r.source_inventory is r.authority is None
    assert balance(connection) == 0
    assert read(connection, r) == r
    assert finalize(connection, h, operation_id=command.operation_id).record == r
    assert finalize(connection, h).record.outcome is app.FinalOutcome.PROCESSABLE
    assert read(connection, r) == r
    assert app.encode_final_processing(read(connection, r)) == encoded


def test_supported_nonhandoff_has_no_final_authority(connection):
    source = captured(connection)
    with write_transaction(connection):
        issued = apply(connection, source).record
    r = finalize(connection, issued).record
    assert r.reason == "NOT_SUPPORTED_HANDOFF"
    assert r.outcome is app.FinalOutcome.BLOCKED
    assert balance(connection) == 0
