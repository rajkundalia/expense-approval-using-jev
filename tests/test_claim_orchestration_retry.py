"""Explicit retry wiring and remaining orchestration interruption boundaries."""

from datetime import timedelta
from uuid import uuid4

import pytest
import test_claim_orchestration as fixtures
import test_j1_application as j1_fixtures
import test_j2_application as j2_fixtures
from test_j1_application_execution import apply as apply_j1
from test_j1_application_execution import consume
from test_revision_context import NOW
from test_semantic_prerequisite_reader import admit, anchor
from test_semantic_prerequisite_retry import response

from expense_approval import claim_orchestration as app
from expense_approval.claim_store import get_claim
from expense_approval.database import connect_database, write_transaction
from expense_approval.final_processing import read_final_processing
from expense_approval.semantic_execution import (
    ExecutionAdmissionConflict,
    ExecutionProvenanceStatus,
    admit_semantic_execution,
    read_execution_provenance,
)
from expense_approval.semantic_provider import ProviderResult

path = fixtures.path
connection = fixtures.connection
clock = fixtures.clock
provider = fixtures.provider
semantic_provider = fixtures.semantic_provider
SETTINGS = fixtures.SETTINGS


def failed_context(c, kind):
    # Reuse a real accepted semantic response to make recounting observable.
    _, accepted = fixtures.semantic_response(
        c, **({"invoice_item_name": "Gym shoes"} if kind == "J1" else {})
    )
    if kind == "J1":
        failed = j1_fixtures.captured(
            c,
            existing_claim_id=accepted.claim_id,
            failure="TIMEOUT",
            admitted_at=NOW + timedelta(seconds=100),
        )
        with write_transaction(c):
            referral = apply_j1(c, failed, occurred_at=NOW + timedelta(seconds=110))
    else:
        failed = j2_fixtures.captured(
            c, claim_id=accepted.claim_id, failure="TIMEOUT", seconds=100
        )
        with write_transaction(c):
            referral = j2_fixtures.apply(c, failed)
    return failed, referral, accepted.operation_id


def retry_args(failed, referral, admission_id, kind, clock, plan=None):
    return dict(
        target=referral.record.after.anchor,
        admission_operation_id=admission_id,
        plan=plan or fixtures.plan(),
        settings=SETTINGS,
        clock=clock,
        retry=app.RetrySelection(kind, failed.evaluation_id),
    )


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_named_retry_recovers_through_finalization_and_historical_replay(
    path, connection, provider, clock, kind
):
    failed, referral, admission_id = failed_context(connection, kind)
    args = retry_args(failed, referral, admission_id, kind, clock)
    result = app.progress_claim(connection, **args)
    assert result.reason == "FINAL_CHECKS_PASSED"
    assert [r.question_kind for r in provider.calls] == (
        ["J1", "J2"] if kind == "J1" else ["J2"]
    )
    assert (
        result.stages[
            0
        ].attempt.admission_result.admission.assessment.retry_evaluation_id
        == failed.evaluation_id
    )
    assert result.stages[0].attempt.capture.evaluation_id != failed.evaluation_id
    if kind == "J1":
        assert (
            result.stages[
                1
            ].attempt.admission_result.admission.assessment.retry_evaluation_id
            is None
        )
    bridge = result.stages[0].application.record
    assert bridge.before.anchor != bridge.after.anchor
    assert result.finalization.record.after.counters == referral.record.after.counters
    assert result.finalization.record.after.counters.semantic_responses == 1
    assert [r.question_kind for r in provider.diagnostic_calls] == ["J3"]
    diagnostic = result.diagnostics[0].record.request.provenance
    assert diagnostic.j2_evaluation_id == args["plan"].j2.evaluation_id
    assert diagnostic.j2_evaluation_id != failed.evaluation_id
    assert diagnostic.j1_evaluation_id == (
        args["plan"].j1.evaluation_id
        if kind == "J1"
        else result.stages[0].application.record.assessment.saved_j1_evaluation_id
    )
    assert (
        result.finalization.record.after.anchor.revision_id
        == args["target"].revision_id
    )
    with connect_database(path) as reader, write_transaction(reader):
        assert (
            read_final_processing(reader, operation_id=args["plan"].final_operation_id)
            == result.finalization.record
        )
    calls = len(provider.calls)
    replay = app.progress_claim(connection, **args)
    assert replay.stop is app.ProgressStop.HISTORICAL_REPLAY
    for changed in (
        app.RetrySelection(kind, str(uuid4())),
        app.RetrySelection("J2" if kind == "J1" else "J1", failed.evaluation_id),
    ):
        with pytest.raises(ExecutionAdmissionConflict):
            app.progress_claim(connection, **(args | {"retry": changed}))
    assert len(provider.calls) == calls
    assert len(provider.diagnostic_calls) == 1


@pytest.mark.parametrize("authority", ["missing_witness", "wrong_question"])
def test_invalid_named_retry_authority_never_dispatches(
    connection, provider, clock, authority
):
    failed, referral, admission_id = failed_context(connection, "J2")
    args = retry_args(failed, referral, admission_id, "J2", clock)
    args["retry"] = (
        app.RetrySelection("J2", str(uuid4()))
        if authority == "missing_witness"
        else app.RetrySelection("J1", failed.evaluation_id)
    )
    result = app.progress_claim(connection, **args)
    assert result.stop is app.ProgressStop.BLOCKED
    assert result.reason == (
        "RETRY_WITNESS_NOT_FOUND"
        if authority == "missing_witness"
        else "RETRY_TARGET_MISMATCH"
    )
    assert provider.calls == []
    assert result.stages == () and result.finalization is None


def test_named_retry_pre_execution_deficit_preserves_witness_in_restriction(
    connection, provider, clock
):
    failed, referral, admission_id = failed_context(connection, "J2")
    consume(connection)
    args = retry_args(failed, referral, admission_id, "J2", clock)
    result = app.progress_claim(connection, **args)
    assert result.reason == "PRE_EXECUTION_ALLOWANCE_EXCEEDED"
    assert result.restriction.record.command.retry_evaluation_id == failed.evaluation_id
    assert (
        result.restriction.record.command.operation_id
        == args["plan"].j2.allowance_restriction_operation_id
    )
    assert result.restriction.record.after.counters == referral.record.after.counters
    assert provider.calls == []
    assert (
        app.progress_claim(connection, **args).stop
        is app.ProgressStop.HISTORICAL_REPLAY
    )
    with pytest.raises(app.allowance.PreExecutionRestrictionConflict):
        app.progress_claim(
            connection, **(args | {"retry": app.RetrySelection("J2", str(uuid4()))})
        )


def test_retry_failure_is_applied_once_and_stops(connection, provider, clock):
    failed, referral, admission_id = failed_context(connection, "J1")
    provider.respond = staticmethod(
        lambda _: ProviderResult(failure_code="CONNECTION_ERROR")
    )
    result = app.progress_claim(
        connection, **retry_args(failed, referral, admission_id, "J1", clock)
    )
    assert result.stop is app.ProgressStop.TECHNICAL_FAILURE
    assert len(provider.calls) == 1 and result.finalization is None
    assert (
        result.stages[0].application.record.after.counters
        == referral.record.after.counters
    )
    assert (
        get_claim(connection, failed.assessment.target_anchor.claim_id)["status"]
        == "HUMAN_REVIEW"
    )


def test_admission_only_execution_is_not_a_failure_or_dispatch_permission(
    connection, provider, clock
):
    accepted = admit(connection)
    target = anchor(connection, accepted.claim_id)
    plan = fixtures.plan()
    with write_transaction(connection):
        admit_semantic_execution(
            connection,
            evaluation_id=plan.j1.evaluation_id,
            evaluation_run_id=plan.evaluation_run_id,
            target=target,
            question_kind="J1",
            settings=SETTINGS,
            admitted_at=NOW + timedelta(seconds=10),
        )
    result = app.progress_claim(
        connection,
        target=target,
        admission_operation_id=accepted.operation_id,
        plan=plan,
        settings=SETTINGS,
        clock=clock,
    )
    assert result.stop is app.ProgressStop.INCOMPLETE_ATTEMPT
    assert result.history.capture is None
    assert get_claim(connection, accepted.claim_id)["status"] is None
    assert provider.calls == [] and result.stages == ()


def test_pending_downstream_execution_after_j1_recovery_is_not_hidden_by_capture(
    connection, provider, clock
):
    failed, referral, admission_id = failed_context(connection, "J1")
    args = retry_args(failed, referral, admission_id, "J1", clock)
    error = RuntimeError("interrupted provider")

    def respond(request):
        if request.question_kind == "J2":
            raise error
        return ProviderResult(response_json=response(request))

    provider.respond = staticmethod(respond)
    with pytest.raises(RuntimeError) as caught:
        app.progress_claim(connection, **args)
    assert caught.value is error
    claim = dict(get_claim(connection, args["target"].claim_id))
    assert claim["reason_code"] == "REVISION_ADMITTED_PENDING_EVALUATION"
    replay = app.progress_claim(connection, **args)
    assert replay.stop is app.ProgressStop.INCOMPLETE_ATTEMPT
    assert replay.history.evaluation_id == args["plan"].j2.evaluation_id
    assert replay.history.status is ExecutionProvenanceStatus.ADMITTED_ONLY
    assert dict(get_claim(connection, args["target"].claim_id)) == claim
    assert len(provider.calls) == 2


def test_application_failure_rolls_back_application_but_keeps_capture_for_history_only(
    connection, provider, clock, monkeypatch
):
    plan = fixtures.plan()
    admission_id = str(uuid4())
    apply = app.j1.apply_j1_outcome
    error = RuntimeError("application interrupted")

    def fail(*args, **kwargs):
        apply(*args, **kwargs)
        raise error

    monkeypatch.setattr(app.j1, "apply_j1_outcome", fail)
    with pytest.raises(RuntimeError) as caught:
        fixtures.submit(
            connection, clock, plan=plan, admission_operation_id=admission_id
        )
    assert caught.value is error
    target = provider.calls[0].anchor
    assert not connection.in_transaction
    assert get_claim(connection, target.claim_id)["status"] is None
    assert not connection.execute(
        "SELECT 1 FROM claim_events WHERE event_id=?",
        (plan.j1.application_operation_id,),
    ).fetchone()
    with write_transaction(connection):
        assert (
            read_execution_provenance(
                connection, evaluation_id=plan.j1.evaluation_id
            ).status
            is ExecutionProvenanceStatus.CAPTURED
        )
    replay = app.progress_claim(
        connection,
        target=target,
        admission_operation_id=admission_id,
        plan=plan,
        settings=SETTINGS,
        clock=clock,
    )
    assert replay.stop is app.ProgressStop.HISTORICAL_REPLAY
    assert replay.stages == () and len(provider.calls) == 1
