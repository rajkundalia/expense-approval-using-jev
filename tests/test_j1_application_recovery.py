"""Production technical referral, named retry and historical recovery integration."""

import json
import sqlite3
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_j1_application import captured, command, save
from test_j1_application_execution import apply, consume, respond
from test_revision_admission_execution import attempt
from test_revision_context import NOW, payload
from test_semantic_prerequisite_reader import snapshot

from expense_approval import _j1_application_assessment as assessment_module
from expense_approval import _j1_application_history as history
from expense_approval import _j1_application_store as store
from expense_approval import j1_application as app
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.historical_j1 import resolve_historical_j1
from expense_approval.revision_admission import admit_claim_revision
from expense_approval.revision_context import ContextMode, read_active_revision_context
from expense_approval.semantic_execution import (
    ExecutionAdmissionOutcome,
    ExecutionProvenanceStatus,
    UnsupportedExecutionProvenance,
    admit_semantic_execution,
    decode_execution_capture,
    encode_execution_capture,
    read_execution_provenance,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteAnchorConflict,
    PrerequisiteOutcome,
    assess_semantic_prerequisites,
)
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "j1-recovery.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as c:
        yield c


def revision_history(c):
    initial = captured(c, label="MIXED_ITEMS")
    with write_transaction(c):
        issued = apply(c, initial, occurred_at=NOW + timedelta(seconds=20))
        accepted = respond(c, issued)
    return issued, accepted


def production_recovery(c, *, revised=False, repeated=False):
    revision = revision_history(c) if revised else None
    source = captured(
        c,
        existing_claim_id=revision[1].claim_id if revision else None,
        failure="TIMEOUT",
        admitted_at=NOW + timedelta(seconds=30),
    )
    with write_transaction(c):
        first = apply(c, source, occurred_at=NOW + timedelta(seconds=40))
    referrals = [first]
    witness = source
    if repeated:
        witness = captured(
            c,
            existing_claim_id=source.assessment.target_anchor.claim_id,
            failure="CONNECTION_ERROR",
            retry_evaluation_id=source.evaluation_id,
            admitted_at=NOW + timedelta(seconds=50),
        )
        with write_transaction(c):
            referrals.append(apply(c, witness, occurred_at=NOW + timedelta(seconds=60)))
    retry = captured(
        c,
        existing_claim_id=source.assessment.target_anchor.claim_id,
        retry_evaluation_id=witness.evaluation_id,
        admitted_at=NOW + timedelta(seconds=70),
    )
    with write_transaction(c):
        recovery = apply(c, retry, occurred_at=NOW + timedelta(seconds=80))
    return source, tuple(referrals), retry, recovery, revision


@pytest.mark.parametrize(
    "failure,body",
    [
        ("TIMEOUT", None),
        ("CONNECTION_ERROR", None),
        ("PROVIDER_ERROR", None),
        ("INVALID_RESPONSE", None),
        ("REMOTE_OUTCOME_UNKNOWN", None),
        (None, "{}"),
        (None, '{"error":"provider diagnostic"}'),
        (None, '{"model":"unsupported-model","answers":{}}'),
    ],
)
@pytest.mark.parametrize("deficit", [False, True])
def test_failure_channels_refer_under_changed_thresholds(
    connection, failure, body, deficit
):
    c = connection
    source = captured(c, failure=failure, body=body)
    if deficit:
        consume(c)
    with write_transaction(c):
        before = snapshot(c)
        provenance = read_execution_provenance(c, evaluation_id=source.evaluation_id)
        result = apply(c, source, settings=Settings(jev_min_confidence=0.95))
        record = result.record
        assert record.outcome is app.ApplicationOutcome.APPLIED
        assert record.reason == "TECHNICAL_FAILURE" and record.recommendation is None
        if failure is not None:
            assert record.failure == app.J1ApplicationFailure(
                "RECORDED_FAILURE", failure
            )
        else:
            interpretation = json.loads(provenance.capture.interpretation_json)
            assert interpretation["status"] == "INTERPRETATION_ERROR"
            assert record.failure == app.J1ApplicationFailure(
                interpretation["kind"], interpretation["reason"]
            )
        assert record.assessment.financial.assessment.outcome.value == (
            "EXCEEDS_ALLOWANCE" if deficit else "WITHIN_ALLOWANCE"
        )
        context = record.context_after.context
        assert context.mode is ContextMode.NO_EMPLOYEE_ACTION
        assert context.obligation is context.consumption is None
        assert context.last_semantic_decision_event_id is None
        assert record.before.counters == record.after.counters
        assert (
            record.after.anchor.state_version == record.before.anchor.state_version + 1
        )
        event = c.execute(
            "SELECT evaluation_id FROM claim_events WHERE event_id=?",
            (record.issued_context_event_id,),
        ).fetchone()
        assert event[0] == source.evaluation_id
        assert snapshot(c)[1] == before[1] and snapshot(c)[3] == before[3]
        assert (
            read_execution_provenance(c, evaluation_id=source.evaluation_id)
            == provenance
        )
        assert (
            app.read_j1_application(c, operation_id=record.command.operation_id)
            == record
        )
        assert apply(
            c,
            source,
            operation_id=record.command.operation_id,
            settings=Settings(jev_min_confidence=0.95),
        ).replayed


@pytest.mark.parametrize("revised", [False, True])
@pytest.mark.parametrize("repeated", [False, True])
def test_committed_reopened_full_recovery_to_j2(path, revised, repeated):
    # Every phase commits and closes its connection before the next phase.
    with connect_database(path) as c:
        revision = revision_history(c) if revised else None
        source = captured(
            c,
            existing_claim_id=revision[1].claim_id if revision else None,
            failure="TIMEOUT",
            admitted_at=NOW + timedelta(seconds=30),
        )
        original_revisions = snapshot(c)[1]
    with connect_database(path) as c, write_transaction(c):
        referral = apply(c, source, occurred_at=NOW + timedelta(seconds=40))
        assert (
            referral.record.context_after.context.last_semantic_decision_event_id
            == (revision[0].record.issued_context_event_id if revision else None)
        )
        if revision:
            assert referral.record.context_before.context.consumption is not None
    witness = source
    if repeated:
        with connect_database(path) as c:
            witness = captured(
                c,
                existing_claim_id=source.assessment.target_anchor.claim_id,
                failure="PROVIDER_ERROR",
                retry_evaluation_id=source.evaluation_id,
                admitted_at=NOW + timedelta(seconds=50),
            )
        with connect_database(path) as c, write_transaction(c):
            again = apply(c, witness, occurred_at=NOW + timedelta(seconds=60))
            assert (
                again.record.prior_semantic_decision_event_id
                == referral.record.prior_semantic_decision_event_id
            )
    with connect_database(path) as c:
        retry = captured(
            c,
            existing_claim_id=source.assessment.target_anchor.claim_id,
            retry_evaluation_id=witness.evaluation_id,
            admitted_at=NOW + timedelta(seconds=70),
        )
    with connect_database(path) as c, write_transaction(c):
        recovery = apply(c, retry, occurred_at=NOW + timedelta(seconds=80))
        record = recovery.record
        assert record.outcome is app.ApplicationOutcome.HANDOFF
        assert (
            record.after.anchor.status == record.before.anchor.status == "HUMAN_REVIEW"
        )
        assert (
            record.after.anchor.state_version == record.before.anchor.state_version + 1
        )
        assert record.before.counters == record.after.counters
        assert record.before.anchor.revision_id == record.after.anchor.revision_id
        assert (
            record.before.anchor.evidence_version
            == record.after.anchor.evidence_version
        )
        assert record.context_after.context.mode is ContextMode.AWAITING_EVALUATION
        assert (
            record.context_after.context.obligation
            is record.context_after.context.consumption
            is None
        )
        assert (
            record.context_after.context.previous_context_event_id
            == record.context_before.event_id
        )
        assert (
            record.context_after.context.last_semantic_decision_event_id
            == record.issued_context_event_id
        )
        assert recovery.next_step_anchor == record.after.anchor
        assert snapshot(c)[1] == original_revisions
    with connect_database(path) as c, write_transaction(c):
        before = snapshot(c)
        active = read_active_revision_context(
            c,
            claim_id=record.command.target.claim_id,
            context_event_id=record.issued_context_event_id,
        )
        assert active.context == record.context_after.context
        resolved = resolve_historical_j1(
            c, target=record.after.anchor, settings=Settings()
        )
        assert (
            resolved.selected_evaluation_id == retry.evaluation_id
            and resolved.satisfies_j2_prerequisite
        )
        assessed = assess_semantic_prerequisites(
            c, target=record.after.anchor, question_kind="J2", settings=Settings()
        )
        assert assessed.outcome is PrerequisiteOutcome.ELIGIBLE
        if revision:
            issued, accepted = revision
            old = issued.record.after.anchor
            invoice = c.execute(
                "SELECT normalized_invoice_number FROM claims WHERE claim_id=?",
                (accepted.claim_id,),
            ).fetchone()[0]
            replay = admit_claim_revision(
                c,
                operation_id=accepted.operation_id,
                claim_id=accepted.claim_id,
                action=accepted.action,
                expected_status=old.status,
                expected_evidence_version=old.evidence_version,
                expected_state_version=old.state_version,
                context_event_id=issued.record.issued_context_event_id,
                raw_input=payload(invoice_number=invoice),
                occurred_at=NOW + timedelta(seconds=21),
            )
            assert replay.replayed and replay.after == accepted.after
        assert snapshot(c) == before
        admitted = admit_semantic_execution(
            c,
            evaluation_id=str(uuid4()),
            evaluation_run_id="recovered-j2",
            target=record.after.anchor,
            question_kind="J2",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=90),
        )
        assert admitted.outcome is ExecutionAdmissionOutcome.ADMITTED
    with connect_database(path) as c, write_transaction(c):
        assert (
            read_execution_provenance(
                c, evaluation_id=admitted.admission.evaluation_id
            ).admission
            == admitted.admission
        )
        assert (
            app.read_j1_application(c, operation_id=record.command.operation_id)
            == record
        )
        replay = apply(
            c,
            retry,
            operation_id=record.command.operation_id,
            occurred_at=NOW + timedelta(seconds=80),
        )
        assert replay.replayed and replay.next_step_anchor is None


def test_threshold_change_blocks_semantic_recovery_and_reconsideration_requires_new_id(
    connection,
):
    c = connection
    source = captured(c, failure="TIMEOUT")
    with write_transaction(c):
        apply(c, source, occurred_at=NOW + timedelta(seconds=20))
    retry = captured(
        c,
        existing_claim_id=source.assessment.target_anchor.claim_id,
        retry_evaluation_id=source.evaluation_id,
        admitted_at=NOW + timedelta(seconds=30),
    )
    with write_transaction(c):
        blocked = apply(c, retry, settings=Settings(jev_min_confidence=0.95))
        assert blocked.record.reason == "THRESHOLDS_CHANGED"
        assert (
            blocked.record.before == blocked.record.after
            and blocked.next_step_anchor is None
        )
        assert apply(
            c,
            retry,
            settings=Settings(jev_min_confidence=0.95),
            operation_id=blocked.record.command.operation_id,
        ).replayed
        recovery = apply(c, retry)
        assert recovery.record.outcome is app.ApplicationOutcome.HANDOFF
        assert (
            app.read_j1_application(c, operation_id=blocked.record.command.operation_id)
            == blocked.record
        )


@pytest.mark.parametrize("kind", ["failure", "recovery"])
def test_slice2_historical_deferred_receipts_remain_blocked(connection, kind):
    c = connection
    source = captured(c, failure="TIMEOUT")
    if kind == "recovery":
        with write_transaction(c):
            apply(c, source, occurred_at=NOW + timedelta(seconds=20))
        source = captured(
            c,
            existing_claim_id=source.assessment.target_anchor.claim_id,
            retry_evaluation_id=source.evaluation_id,
            admitted_at=NOW + timedelta(seconds=30),
        )
    with write_transaction(c):
        a = source.assessment
        context = (
            app.ContextObservation(
                app.ObservationSupport.SUPPORTED, a.context.event_id, a.context.context
            )
            if a.context
            else app.ContextObservation(app.ObservationSupport.ABSENT)
        )
        before = (
            context.context.state
            if context.context
            else store._state(store.get_claim(c, a.target_anchor.claim_id))
        )
        original = app.J1ApplicationRecord(
            command(source, occurred_at=NOW + timedelta(seconds=40)),
            app.ApplicationOutcome.BLOCKED,
            "NO_APPLICATION_AUTHORITY",
            before,
            before,
            context,
            context,
            history._discover_candidates(c, target=a.target_anchor),
            app.J1ApplicationAssessment(
                a.target_anchor,
                app.AssessmentOutcome.BLOCKED,
                app.ApplicationBlocker.NO_APPLICATION_AUTHORITY,
                app.ExecutionProvenanceStatus.CAPTURED,
                app.FinancialObservation(app.ObservationSupport.NOT_ASSESSED),
                a.admission.event_id,
            ),
        )
        save(c, original)
        replay = apply(
            c,
            source,
            operation_id=original.command.operation_id,
            occurred_at=NOW + timedelta(seconds=40),
        )
        assert (
            replay.replayed
            and replay.record == original
            and replay.next_step_anchor is None
        )
        fresh = apply(c, source)
        assert fresh.record.outcome is (
            app.ApplicationOutcome.APPLIED
            if kind == "failure"
            else app.ApplicationOutcome.HANDOFF
        )
        assert (
            app.read_j1_application(c, operation_id=original.command.operation_id)
            == original
        )


def test_post_capture_deficit_allows_recovery_but_blocks_j2(connection):
    c = connection
    source = captured(c, failure="TIMEOUT")
    with write_transaction(c):
        apply(c, source, occurred_at=NOW + timedelta(seconds=20))
    retry = captured(
        c,
        existing_claim_id=source.assessment.target_anchor.claim_id,
        retry_evaluation_id=source.evaluation_id,
        admitted_at=NOW + timedelta(seconds=30),
    )
    consume(c)
    with write_transaction(c):
        recovery = apply(c, retry)
        assert recovery.record.outcome is app.ApplicationOutcome.HANDOFF
        assert (
            recovery.record.assessment.financial.assessment.outcome.value
            == "EXCEEDS_ALLOWANCE"
        )
        result = admit_semantic_execution(
            c,
            evaluation_id=str(uuid4()),
            evaluation_run_id="deficit-j2",
            target=recovery.next_step_anchor,
            question_kind="J2",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=70),
        )
        assert result.outcome is ExecutionAdmissionOutcome.BLOCKED
        assert result.assessment.reason_code.value == "ALLOWANCE_EXCEEDED"
        assert not c.execute(
            "SELECT 1 FROM claims WHERE status='PROCESSABLE' AND claim_id=?",
            (source.assessment.target_anchor.claim_id,),
        ).fetchone()


def pending_application(c, kind):
    source = captured(c, failure="TIMEOUT")
    if kind == "recovery":
        with write_transaction(c):
            apply(c, source, occurred_at=NOW + timedelta(seconds=20))
        source = captured(
            c,
            existing_claim_id=source.assessment.target_anchor.claim_id,
            retry_evaluation_id=source.evaluation_id,
            admitted_at=NOW + timedelta(seconds=30),
        )
    return source


@pytest.mark.parametrize("kind", ["failure", "recovery"])
@pytest.mark.parametrize("material", ["unsupported", "malformed"])
def test_financial_support_and_independent_integrity_for_new_paths(
    connection, kind, material
):
    c = connection
    source = pending_application(c, kind)
    other = consume(c)
    with write_transaction(c):
        c.execute("PRAGMA ignore_check_constraints=ON")
        with corruption(c):
            c.execute(
                "UPDATE claim_revisions SET requested_reimbursement=NULL WHERE revision_id=?",
                (other.revision_id,),
            )
            if material == "malformed":
                c.execute(
                    "UPDATE claim_revisions SET invoice_item_amount='0' WHERE revision_id=?",
                    (other.revision_id,),
                )
        c.execute("PRAGMA ignore_check_constraints=OFF")
        before = snapshot(c)
        if material == "malformed":
            with pytest.raises(app.MalformedJ1ApplicationHistory):
                apply(c, source)
            assert snapshot(c) == before
        else:
            result = apply(c, source)
            assert result.record.reason == "FINANCIAL_EVIDENCE_UNSUPPORTED"
            assert result.record.before == result.record.after
            assert result.record.failure is result.record.recommendation is None
            assert result.next_step_anchor is None


@pytest.mark.parametrize("kind", ["failure", "recovery"])
@pytest.mark.parametrize("stage", ["context", "receipt"])
def test_new_path_savepoint_failure_rolls_back_all_effects(
    connection, monkeypatch, kind, stage
):
    c = connection
    source = pending_application(c, kind)
    original = store._event
    error = RuntimeError("injected application persistence failure")

    def failing(connection, record, *, context=False):
        if context == (stage == "context"):
            raise error
        return original(connection, record, context=context)

    monkeypatch.setattr(store, "_event", failing)
    with write_transaction(c):
        c.execute("CREATE TEMP TABLE caller_work(value TEXT)")
        c.execute("INSERT INTO caller_work VALUES('preserved')")
        before = snapshot(c)
        with pytest.raises(RuntimeError) as caught:
            apply(c, source)
        assert caught.value is error and snapshot(c) == before
        assert c.execute("SELECT value FROM caller_work").fetchone()[0] == "preserved"


@pytest.mark.parametrize("damage", ["missing", "unsupported"])
def test_required_recovery_origin_loss_blocks_historical_j2_provenance(
    connection, damage
):
    c = connection
    _, _, _, recovery, _ = production_recovery(c)
    record = recovery.record
    evaluation_id = str(uuid4())
    with write_transaction(c):
        admitted = admit_semantic_execution(
            c,
            evaluation_id=evaluation_id,
            evaluation_run_id="historical-j2",
            target=record.after.anchor,
            question_kind="J2",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=90),
        )
        assert admitted.outcome is ExecutionAdmissionOutcome.ADMITTED
    with write_transaction(c):
        with corruption(c):
            if damage == "missing":
                c.execute(
                    "DELETE FROM claim_events WHERE event_id=?",
                    (record.command.operation_id,),
                )
            else:
                c.execute(
                    "UPDATE claim_events SET details_json=? WHERE event_id=?",
                    (
                        json.dumps({"format": "future", "version": 2}),
                        record.command.operation_id,
                    ),
                )
        before = snapshot(c)
        result = read_execution_provenance(c, evaluation_id=evaluation_id)
        assert result.status is ExecutionProvenanceStatus.UNSUPPORTED
        with pytest.raises(UnsupportedExecutionProvenance):
            admit_semantic_execution(
                c,
                evaluation_id=evaluation_id,
                evaluation_run_id="historical-j2",
                target=record.after.anchor,
                question_kind="J2",
                settings=Settings(),
                admitted_at=NOW + timedelta(seconds=90),
            )
        assert snapshot(c) == before


def test_recovery_replay_after_later_revision_retains_only_historical_authority(
    connection,
):
    c = connection
    _, _, retry, recovery, _ = production_recovery(c)
    record = recovery.record
    with write_transaction(c):
        context = read_active_revision_context(
            c,
            claim_id=record.after.anchor.claim_id,
            context_event_id=record.issued_context_event_id,
        ).context
        invoice = c.execute(
            "SELECT normalized_invoice_number FROM claims WHERE claim_id=?",
            (record.after.anchor.claim_id,),
        ).fetchone()[0]
        revision = attempt(
            c,
            record.issued_context_event_id,
            context,
            raw_input=payload(invoice_number=invoice),
            occurred_at=NOW + timedelta(seconds=91),
        )
        assert revision.outcome.value == "ADMITTED"
        before = snapshot(c)
        assert (
            app.read_j1_application(c, operation_id=record.command.operation_id)
            == record
        )
        replay = apply(
            c,
            retry,
            operation_id=record.command.operation_id,
            occurred_at=NOW + timedelta(seconds=80),
        )
        assert replay.replayed and replay.next_step_anchor is None
        with pytest.raises(PrerequisiteAnchorConflict):
            assess_semantic_prerequisites(
                c, target=record.after.anchor, question_kind="J2", settings=Settings()
            )
        assert snapshot(c) == before


@pytest.mark.parametrize("kind", ["failure", "recovery"])
def test_new_path_transaction_abort_keeps_original_exception(connection, kind):
    c = connection
    source = pending_application(c, kind)
    before = snapshot(c)
    c.execute(
        "CREATE TEMP TRIGGER application_abort BEFORE UPDATE ON claims BEGIN SELECT RAISE(ROLLBACK,'application-abort'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="application-abort"):
        with write_transaction(c):
            apply(c, source)
    assert not c.in_transaction and snapshot(c) == before


@pytest.mark.parametrize("kind", ["failure", "recovery"])
def test_outer_commit_failure_invalidates_new_path_and_allows_fresh_retry(
    connection, kind
):
    c = connection
    source = pending_application(c, kind)
    before = snapshot(c)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
        with write_transaction(c):
            provisional = apply(c, source)
            assert provisional.record.outcome in (
                app.ApplicationOutcome.APPLIED,
                app.ApplicationOutcome.HANDOFF,
            )
            c.execute("PRAGMA defer_foreign_keys=ON")
            c.execute(
                "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,details_json) VALUES(?,?,?,?,?)",
                (
                    str(uuid4()),
                    "missing-claim",
                    NOW.isoformat(),
                    "TEST_COMMIT_FAILURE",
                    "{}",
                ),
            )
    assert not c.in_transaction and snapshot(c) == before
    with write_transaction(c):
        fresh = apply(c, source)
        assert (
            fresh.record.command.operation_id != provisional.record.command.operation_id
        )
        assert not fresh.replayed
        assert (
            app.read_j1_application(c, operation_id=fresh.record.command.operation_id)
            == fresh.record
        )


@pytest.mark.parametrize("error_type", [TypeError, ValueError, KeyError, RuntimeError])
def test_unexpected_interpretation_dependency_errors_are_not_technical_referrals(
    connection, monkeypatch, error_type
):
    c = connection
    source = captured(c, body="{}")
    error = error_type("unexpected interpreter dependency failure")

    def broken(**kwargs):
        raise error

    monkeypatch.setattr(assessment_module, "InterpretedChoice", broken)
    with write_transaction(c):
        before = snapshot(c)
        with pytest.raises(error_type) as caught:
            apply(c, source)
        assert caught.value is error and snapshot(c) == before


@pytest.mark.parametrize("document", ["admission", "capture", "interpretation"])
def test_unsupported_required_provenance_does_not_become_technical_referral(
    connection, document
):
    c = connection
    source = captured(c, body="{}")
    with write_transaction(c):
        with corruption(c):
            if document == "admission":
                c.execute(
                    "UPDATE semantic_execution_admissions SET admission_json=? WHERE evaluation_id=?",
                    (
                        json.dumps({"format": "future", "version": 2}),
                        source.evaluation_id,
                    ),
                )
            else:
                raw = c.execute(
                    "SELECT capture_json FROM semantic_execution_captures WHERE evaluation_id=?",
                    (source.evaluation_id,),
                ).fetchone()[0]
                text = (
                    encode_execution_capture(
                        replace(
                            decode_execution_capture(raw),
                            interpretation_revision="future-choice-v2",
                        )
                    )
                    if document == "interpretation"
                    else json.dumps({"format": "future", "version": 2})
                )
                c.execute(
                    "UPDATE semantic_execution_captures SET capture_json=? WHERE evaluation_id=?",
                    (text, source.evaluation_id),
                )
        result = apply(c, source)
        assert result.record.reason == "SOURCE_UNSUPPORTED"
        assert result.record.before == result.record.after
        assert result.record.failure is result.record.recommendation is None
        assert apply(
            c, source, operation_id=result.record.command.operation_id
        ).replayed
