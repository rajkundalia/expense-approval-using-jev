"""Production named J2 recovery, response accounting and historical authority."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_j1_application_execution import consume
from test_j2_application import apply, captured, respond
from test_j2_application import connection as _connection_fixture
from test_semantic_prerequisite_reader import snapshot

from expense_approval import _j2_application_history as history
from expense_approval import _j2_application_store as store
from expense_approval import j2_application as app
from expense_approval._application_origin import _EXECUTIONS, _FRAMES
from expense_approval.database import write_transaction
from expense_approval.revision_context import ContextMode, read_active_revision_context
from expense_approval.semantic_execution import (
    ExecutionProvenanceStatus,
    MalformedExecutionProvenance,
    read_execution_provenance,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteOutcome,
    assess_semantic_prerequisites,
)
from expense_approval.settings import Settings

connection = _connection_fixture


def pending_recovery(
    c, *, label="SUPPORTED", reliable=True, failure=None, body=None, responses=0
):
    claim_id = None
    questions = []
    for index in range(responses):
        source = captured(c, claim_id=claim_id, seconds=20 + index * 20)
        claim_id = source.assessment.target_anchor.claim_id
        with write_transaction(c):
            question = apply(c, source)
            accepted = respond(c, question)
            assert accepted.after.counters.semantic_responses == index + 1
        questions.append(question)
    seconds = 20 + responses * 20
    failed = captured(c, claim_id=claim_id, seconds=seconds, failure="TIMEOUT")
    with write_transaction(c):
        referral = apply(c, failed)
    retry = captured(
        c,
        claim_id=failed.assessment.target_anchor.claim_id,
        seconds=seconds + 20,
        retry=failed.evaluation_id,
        label=label,
        reliable=reliable,
        failure=failure,
        body=body,
    )
    return failed, referral, retry, questions


@pytest.mark.parametrize("label", ["SUPPORTED", "UNRELATED", "INCONSISTENT", "UNCLEAR"])
@pytest.mark.parametrize("deficit", [False, True])
def test_named_retry_semantic_routes_preserve_evidence_and_all_counters(
    connection, label, deficit
):
    c = connection
    _, referral, retry, _ = pending_recovery(c, label=label)
    if deficit:
        consume(c)
    with write_transaction(c):
        before = snapshot(c)
        record = apply(c, retry).record
        assert record.reason == "J2_" + label
        assert record.before == referral.record.after
        assert record.before.counters == record.after.counters
        assert record.before.anchor.revision_id == record.after.anchor.revision_id
        assert (
            record.before.anchor.evidence_version
            == record.after.anchor.evidence_version
        )
        assert (
            record.after.anchor.state_version == record.before.anchor.state_version + 1
        )
        assert snapshot(c)[1] == before[1]  # accepted revisions
        assert snapshot(c)[3] == before[3]  # captures/evaluations
        assert record.assessment.financial.assessment.outcome.value == (
            "EXCEEDS_ALLOWANCE" if deficit else "WITHIN_ALLOWANCE"
        )
        if label == "SUPPORTED":
            assert record.outcome is app.ApplicationOutcome.HANDOFF
            assert record.after.anchor.status == "HUMAN_REVIEW"
            assert record.after.reason_code == "REVISION_ADMITTED_PENDING_EVALUATION"
            context = record.context_after.context
            assert context.mode is ContextMode.AWAITING_EVALUATION
            assert (
                context.previous_context_event_id
                == referral.record.issued_context_event_id
            )
            assert context.obligation is context.consumption is None
            assert record.issued_question is None
        elif label == "UNRELATED":
            assert record.after.anchor.status == "POLICY_RESTRICTION"
            assert record.context_after.context is None
        elif label == "UNCLEAR":
            assert record.context_after.context.mode is ContextMode.OPEN_EMPLOYEE_ACTION
        else:
            assert record.context_after.context.mode is ContextMode.NO_EMPLOYEE_ACTION
        assert (
            app.read_j2_application(c, operation_id=record.command.operation_id)
            == record
        )
        assert app.decode_j2_application(app.encode_j2_application(record)) == record
        assert (
            apply(c, retry, operation_id=record.command.operation_id).next_step_anchor
            is None
        )
    assert not _FRAMES.get() and not _EXECUTIONS.get()


@pytest.mark.parametrize("label", ["UNCLEAR", "SUPPORTED"])
def test_recovery_after_second_accepted_response_preserves_question_history(
    connection, label
):
    c = connection
    _, referral, retry, questions = pending_recovery(c, label=label, responses=2)
    with write_transaction(c):
        result = apply(c, retry)
        record = result.record
        assert record.after.counters.semantic_responses == 2
        assert record.issued_question is None
        assert record.reason == (
            "J2_SEMANTIC_LIMIT_REACHED" if label == "UNCLEAR" else "J2_SUPPORTED"
        )
        assert (
            record.prior_semantic_decision_event_id
            == questions[-1].record.issued_context_event_id
        )
        assert (
            referral.record.context_before.context.consumption.obligation.question_event_id
            == questions[-1].record.issued_question.event_id
        )
        for question in questions:
            assert (
                app.read_j2_application(
                    c, operation_id=question.record.command.operation_id
                )
                == question.record
            )
        assert (
            app.read_j2_application(c, operation_id=record.command.operation_id)
            == record
        )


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
    ],
)
def test_repeated_failure_uses_exact_latest_witness(connection, failure, body):
    c = connection
    _, referral, retry, _ = pending_recovery(c, failure=failure, body=body)
    with write_transaction(c):
        again = apply(c, retry, settings=Settings(jev_min_confidence=0.95))
        assert again.record.reason == "TECHNICAL_FAILURE"
        assert again.record.assessment.current_j1 is None
        assert (
            again.record.prior_semantic_decision_event_id
            == referral.record.prior_semantic_decision_event_id
        )
        assert (
            c.execute(
                "SELECT evaluation_id FROM claim_events WHERE event_id=?",
                (again.record.issued_context_event_id,),
            ).fetchone()[0]
            == retry.evaluation_id
        )
        assert (
            app.read_j2_application(c, operation_id=again.record.command.operation_id)
            == again.record
        )
    success = captured(
        c,
        claim_id=retry.assessment.target_anchor.claim_id,
        retry=retry.evaluation_id,
        label="SUPPORTED",
        seconds=60,
    )
    with write_transaction(c):
        recovery = apply(c, success)
        assert (
            recovery.record.context_before.event_id
            == again.record.issued_context_event_id
        )
        assert recovery.record.outcome is app.ApplicationOutcome.HANDOFF


def test_threshold_block_and_saved_slice1_block_remain_immutable(connection):
    c = connection
    _, _, retry, _ = pending_recovery(c)
    with write_transaction(c):
        blocked = apply(c, retry, settings=Settings(jev_min_confidence=0.95))
        assert blocked.record.reason == "THRESHOLDS_CHANGED"
        # Model the exact pre-Slice-2 receipt through its closed constructor.
        old = replace(
            blocked.record,
            command=replace(blocked.record.command, operation_id=str(uuid4())),
            reason="NO_APPLICATION_AUTHORITY",
            assessment=replace(
                blocked.record.assessment,
                blocker=app.ApplicationBlocker.NO_APPLICATION_AUTHORITY,
            ),
        )
        store._persist(c, old)
        for record, settings in [
            (blocked.record, Settings(jev_min_confidence=0.95)),
            (old, Settings(jev_min_confidence=0.95)),
        ]:
            replay = apply(
                c, retry, operation_id=record.command.operation_id, settings=settings
            )
            assert replay.replayed and replay.record == record
        assert apply(c, retry).record.outcome is app.ApplicationOutcome.HANDOFF
        assert app.read_j2_application(c, operation_id=old.command.operation_id) == old


@pytest.mark.parametrize(
    "damage",
    [
        "missing_issuer",
        "unsupported_issuer",
        "wrong_witness",
        "unsupported_admission",
        "missing_capture",
    ],
)
def test_recovery_origin_loss_never_falls_back(connection, damage):
    c = connection
    failed, _, retry, _ = pending_recovery(c)
    with write_transaction(c):
        recovery = apply(c, retry)
    record = recovery.record
    with write_transaction(c):
        with corruption(c):
            if damage == "missing_issuer":
                c.execute(
                    "DELETE FROM claim_events WHERE event_id=?",
                    (record.command.operation_id,),
                )
            elif damage == "unsupported_issuer":
                value = json.loads(app.encode_j2_application(record))
                value["version"] = 999
                c.execute(
                    "UPDATE claim_events SET details_json=? WHERE event_id=?",
                    (json.dumps(value), record.command.operation_id),
                )
            elif damage == "wrong_witness":
                # Contradiction is independently visible even with opaque JSON.
                c.execute(
                    "UPDATE semantic_execution_admissions SET retry_evaluation_id=?,admission_json=? WHERE evaluation_id=?",
                    (
                        retry.selected_j1_evaluation_id,
                        '{"format":"execution-admission","version":999}',
                        retry.evaluation_id,
                    ),
                )
            elif damage == "unsupported_admission":
                value = json.loads(
                    c.execute(
                        "SELECT admission_json FROM semantic_execution_admissions WHERE evaluation_id=?",
                        (retry.evaluation_id,),
                    ).fetchone()[0]
                )
                value["version"] = 999
                c.execute(
                    "UPDATE semantic_execution_admissions SET admission_json=? WHERE evaluation_id=?",
                    (json.dumps(value), retry.evaluation_id),
                )
            else:
                c.execute(
                    "DELETE FROM semantic_execution_captures WHERE evaluation_id=?",
                    (retry.evaluation_id,),
                )
        if damage in ("wrong_witness", "missing_capture"):
            with pytest.raises(
                (
                    app.MalformedJ2ApplicationHistory,
                    MalformedExecutionProvenance,
                    ValueError,
                )
            ):
                read_active_revision_context(
                    c,
                    claim_id=record.after.anchor.claim_id,
                    context_event_id=record.issued_context_event_id,
                )
        else:
            assessed = assess_semantic_prerequisites(
                c, target=record.after.anchor, question_kind="J2", settings=Settings()
            )
            assert assessed.outcome is PrerequisiteOutcome.UNSUPPORTED_EVIDENCE
            assert assessed.context is None
        assert failed.evaluation_id != retry.evaluation_id
    assert not _FRAMES.get() and not _EXECUTIONS.get()


def test_origin_proves_history_without_current_selection_finances_or_full_reader(
    connection, monkeypatch
):
    c = connection
    _, _, retry, _ = pending_recovery(c)
    with write_transaction(c):
        recovery = apply(c, retry)
        from expense_approval import _j2_application_assessment as assessment
        from expense_approval._j2_application_origin import _verify_origin

        def forbidden(*args, **kwargs):
            raise AssertionError(
                "Historical origin invoked present authority or full history"
            )

        monkeypatch.setattr(history, "_read_application", forbidden)
        monkeypatch.setattr(history, "_discover_candidates", forbidden)
        monkeypatch.setattr(assessment, "resolve_historical_j1", forbidden)
        monkeypatch.setattr(assessment, "_observe_financial", forbidden)
        _verify_origin(c, recovery.record.issued_context_event_id)
        assert (
            read_execution_provenance(c, evaluation_id=retry.evaluation_id).status
            is ExecutionProvenanceStatus.CAPTURED
        )


def test_unreliable_named_retry_requests_clarification(connection):
    c = connection
    _, _, retry, _ = pending_recovery(c, reliable=False)
    with write_transaction(c):
        record = apply(c, retry).record
        assert record.reason == "J2_UNRELIABLE"
        assert record.context_after.context.mode is ContextMode.OPEN_EMPLOYEE_ACTION
        assert record.after.counters.semantic_responses == 0


@pytest.mark.parametrize("malformed", [False, True])
def test_recovery_financial_evidence_support_and_integrity(connection, malformed):
    c = connection
    _, _, retry, _ = pending_recovery(c)
    other = consume(c)
    with write_transaction(c):
        c.execute("PRAGMA ignore_check_constraints=ON")
        with corruption(c):
            c.execute(
                "UPDATE claim_revisions SET requested_reimbursement=NULL WHERE revision_id=?",
                (other.revision_id,),
            )
            if malformed:
                c.execute(
                    "UPDATE claim_revisions SET invoice_item_amount='0' WHERE revision_id=?",
                    (other.revision_id,),
                )
        c.execute("PRAGMA ignore_check_constraints=OFF")
        before = snapshot(c)
        if malformed:
            from expense_approval.j1_application import MalformedJ1ApplicationHistory

            with pytest.raises(MalformedJ1ApplicationHistory):
                apply(c, retry)
            assert snapshot(c) == before
        else:
            record = apply(c, retry).record
            assert record.reason == "FINANCIAL_EVIDENCE_UNSUPPORTED"
            assert (
                record.assessment.financial.support
                is app.ObservationSupport.UNSUPPORTED
            )
            assert record.before == record.after
