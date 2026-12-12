"""Representative normal progression through real persistence and policy services."""

import json
from dataclasses import replace
from datetime import timedelta
from itertools import count
from uuid import uuid4

import pytest
import test_j2_application as j2_fixtures
import test_semantic_runtime as runtime_fixtures
from test_diagnostic_responses import body as diagnostic_body
from test_j1_application_execution import consume
from test_revision_admission_execution import attempt
from test_revision_context import NOW, payload
from test_semantic_prerequisite_reader import admit
from test_semantic_prerequisite_retry import response

from expense_approval import claim_orchestration as app
from expense_approval import diagnostic_runtime, employee_actions
from expense_approval.claim_changes import cancel_claim
from expense_approval.claim_store import get_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.final_processing import read_final_processing
from expense_approval.revision_context import read_active_revision_context
from expense_approval.semantic_provider import ProviderResult
from expense_approval.settings import Settings

semantic_provider = runtime_fixtures.provider
SETTINGS = Settings(openrouter_api_key="synthetic-orchestration-key")


@pytest.fixture
def provider(semantic_provider, monkeypatch):
    """Keep critical-call assertions separate while executing real diagnostics."""

    class DiagnosticProvider(semantic_provider):
        calls = []

        @staticmethod
        def respond(request):
            return ProviderResult(response_json=json.dumps(diagnostic_body(request)))

    semantic_provider.diagnostic_calls = DiagnosticProvider.calls
    semantic_provider.diagnostic_provider = DiagnosticProvider
    monkeypatch.setattr(diagnostic_runtime, "JevProvider", DiagnosticProvider)
    return semantic_provider


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "orchestration.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as connection:
        yield connection


@pytest.fixture
def clock():
    seconds = count(200)
    return lambda: NOW + timedelta(seconds=next(seconds))


def plan():
    return app.ExecutionPlan(
        str(uuid4()),
        app.StageIdentifiers(*(str(uuid4()) for _ in range(3))),
        app.StageIdentifiers(*(str(uuid4()) for _ in range(3))),
        str(uuid4()),
    )


def submit(c, clock, **changes):
    return app.submit_and_progress(
        c,
        **(
            dict(
                admission_operation_id=str(uuid4()),
                raw_input=payload(),
                submitted_at=NOW,
                plan=plan(),
                settings=SETTINGS,
                clock=clock,
            )
            | changes
        ),
    )


def progress(c, admission, clock, **changes):
    return app.progress_claim(
        c,
        **(
            dict(
                target=admission.after.anchor,
                admission_operation_id=admission.operation_id,
                plan=plan(),
                settings=SETTINGS,
                clock=clock,
            )
            | changes
        ),
    )


def semantic_response(c, **changes):
    source = j2_fixtures.captured(c)
    with write_transaction(c):
        question = j2_fixtures.apply(c, source)
        admitted = j2_fixtures.respond(
            c, question, employee_justification="For daily running", **changes
        )
    return question, admitted


def label_response(request, label):
    body = json.loads(response(request))
    answer = body["answers"][request.question_name]
    answer["choice"] = label
    answer["confidence"] = 0.9
    other = next(name for name, _ in request.criteria if name != label)
    answer["probabilities"] = {
        name: 0.9 if name == label else 0.1 if name == other else 0
        for name, _ in request.criteria
    }
    return ProviderResult(response_json=json.dumps(body))


def test_submission_commits_before_dispatch_and_finishes_durably(
    path, connection, provider, clock
):
    c = connection

    def respond(request):
        assert not c.in_transaction
        with connect_database(path) as reader:
            assert get_claim(reader, request.anchor.claim_id) is not None
            assert reader.execute(
                "SELECT count(*) FROM semantic_execution_admissions"
            ).fetchone()[0] == len(provider.calls)
            assert (
                reader.execute(
                    "SELECT count(*) FROM semantic_execution_captures"
                ).fetchone()[0]
                == len(provider.calls) - 1
            )
        return ProviderResult(response_json=response(request))

    provider.respond = staticmethod(respond)
    args = dict(admission_operation_id=str(uuid4()), plan=plan(), raw_input=payload())
    result = submit(c, clock, **args)
    assert result.stop is app.ProgressStop.DECIDED
    assert result.reason == "FINAL_CHECKS_PASSED"
    assert [request.question_kind for request in provider.calls] == ["J1", "J2"]
    assert [stage.question_kind for stage in result.stages] == ["J1", "J2"]
    first, second = result.stages
    assert (
        first.attempt.capture.completed_at
        < first.application.record.command.occurred_at
        < second.attempt.admission_result.admission.admitted_at
        < second.attempt.capture.completed_at
        < second.application.record.command.occurred_at
        < result.finalization.command.occurred_at
    )
    assert not c.in_transaction
    with connect_database(path) as reader, write_transaction(reader):
        claim = get_claim(reader, result.target.claim_id)
        assert claim["status"] == "PROCESSABLE"
        assert (
            read_final_processing(reader, operation_id=args["plan"].final_operation_id)
            == result.finalization.record
        )
    replay = submit(c, clock, **args)
    assert replay.stop is app.ProgressStop.HISTORICAL_REPLAY
    assert len(provider.calls) == 2


@pytest.mark.parametrize("failure", ["invalid", "allowance"])
def test_failed_initial_admission_never_dispatches(
    connection, provider, clock, failure
):
    if failure == "allowance":
        consume(connection)
    raw = payload(requested_reimbursement="0") if failure == "invalid" else payload()
    result = submit(connection, clock, raw_input=raw)
    assert result.stop is app.ProgressStop.ADMISSION_REJECTED
    assert result.admission.outcome.value == (
        "INVALID" if failure == "invalid" else "POLICY_RESTRICTION"
    )
    assert provider.calls == [] and result.stages == ()
    assert result.diagnostics == () and provider.diagnostic_calls == []


@pytest.mark.parametrize("item_changed", [False, True])
def test_accepted_response_selects_j1_reuse_or_fresh_execution(
    connection, provider, clock, item_changed
):
    _, admitted = semantic_response(
        connection, **({"invoice_item_name": "Gym shoes"} if item_changed else {})
    )
    result = progress(connection, admitted, clock)
    assert result.reason == "FINAL_CHECKS_PASSED"
    assert [r.question_kind for r in provider.calls] == (
        ["J1", "J2"] if item_changed else ["J2"]
    )
    claim = get_claim(connection, admitted.claim_id)
    assert claim["semantic_responses"] == 1
    assert claim["current_evidence_version"] == admitted.after.anchor.evidence_version


def test_unrelated_accepted_edit_preserves_employee_obligation(
    connection, provider, clock
):
    source = j2_fixtures.captured(connection)
    with write_transaction(connection):
        question = j2_fixtures.apply(connection, source)
        record = question.record
        invoice = get_claim(connection, source.assessment.target_anchor.claim_id)[
            "normalized_invoice_number"
        ]
        admitted = attempt(
            connection,
            record.issued_context_event_id,
            record.context_after.context,
            raw_input=payload(invoice_number=invoice, requested_reimbursement="100"),
        )
    result = progress(connection, admitted, clock)
    assert result.stop is app.ProgressStop.EMPLOYEE_ACTION
    assert provider.calls == []
    claim = get_claim(connection, admitted.claim_id)
    assert claim["outstanding_question_event_id"] == record.issued_question.event_id
    assert claim["semantic_responses"] == 0


@pytest.mark.parametrize(
    "kind,label,calls", [("J1", "MIXED_ITEMS", 1), ("J2", "UNCLEAR", 2)]
)
def test_new_semantic_employee_action_stops_downstream_progression(
    connection, provider, clock, kind, label, calls
):
    provider.respond = staticmethod(
        lambda request: label_response(request, label)
        if request.question_kind == kind
        else ProviderResult(response_json=response(request))
    )
    result = submit(connection, clock)
    assert result.stop is app.ProgressStop.EMPLOYEE_ACTION
    assert len(provider.calls) == calls
    assert [r.question_kind for r in provider.diagnostic_calls] == (
        ["J3"] if kind == "J2" else []
    )
    assert result.finalization is None
    assert get_claim(connection, result.target.claim_id)["status"] == "NEED_INFO"


def test_renewed_deficit_after_j1_uses_restriction_instead_of_j2(
    path, connection, provider, clock
):
    def respond(request):
        assert request.question_kind == "J1"
        with connect_database(path) as other:
            consume(other)
        return ProviderResult(response_json=response(request))

    provider.respond = staticmethod(respond)
    result = submit(connection, clock)
    assert result.reason == "PRE_EXECUTION_ALLOWANCE_EXCEEDED"
    assert result.restriction.record.outcome.value == "RESTRICTED"
    assert len(provider.calls) == 1
    assert result.stages[-1].question_kind == "J2"
    assert result.stages[-1].attempt.admission_result.outcome.value == "BLOCKED"
    assert (
        get_claim(connection, result.target.claim_id)["status"] == "POLICY_RESTRICTION"
    )


def test_cancellation_during_j2_stales_application_without_finalization(
    path, connection, provider, clock
):
    _, admitted = semantic_response(connection)

    def respond(request):
        target = request.anchor
        with connect_database(path) as other, write_transaction(other):
            cancel_claim(
                other,
                claim_id=target.claim_id,
                operation_id=str(uuid4()),
                expected_status=target.status,
                expected_evidence_version=target.evidence_version,
                expected_state_version=target.state_version,
                occurred_at=NOW + timedelta(seconds=201),
            )
        return ProviderResult(response_json=response(request))

    provider.respond = staticmethod(respond)
    result = progress(connection, admitted, clock)
    assert result.stop is app.ProgressStop.STALE
    assert result.finalization is None and len(provider.calls) == 1
    assert result.stages[0].attempt.capture.disposition == "STALE"
    assert [r.question_kind for r in provider.diagnostic_calls] == ["J4"]
    assert get_claim(connection, admitted.claim_id)["status"] == "CANCELLED"


def test_captured_technical_failure_is_applied_without_retry(
    connection, provider, clock
):
    provider.respond = staticmethod(lambda _: ProviderResult(failure_code="TIMEOUT"))
    result = submit(connection, clock)
    assert result.stop is app.ProgressStop.TECHNICAL_FAILURE
    assert result.reason == "TECHNICAL_FAILURE"
    assert len(provider.calls) == 1 and result.finalization is None
    assert result.diagnostics == () and provider.diagnostic_calls == []
    assert get_claim(connection, result.target.claim_id)["status"] == "HUMAN_REVIEW"


def test_wrong_admission_assertion_cannot_dispatch(connection, provider, clock):
    _, admitted = semantic_response(connection)
    result = progress(connection, admitted, clock, admission_operation_id=str(uuid4()))
    assert result.stop is app.ProgressStop.BLOCKED
    assert result.reason == "ADMISSION_NOT_CORROBORATED"
    assert provider.calls == []


@pytest.mark.parametrize("occupied", ["j2_application", "final"])
def test_replay_checks_occupied_downstream_ids_after_earlier_history(
    connection, provider, clock, occupied
):
    original_plan = plan()
    original = submit(connection, clock, plan=original_plan)
    other_plan = plan()
    submit(
        connection,
        clock,
        plan=other_plan,
        raw_input=payload(invoice_number=str(uuid4())),
    )
    conflicting = (
        replace(
            original_plan,
            j2=replace(
                original_plan.j2,
                application_operation_id=other_plan.j2.application_operation_id,
            ),
        )
        if occupied == "j2_application"
        else replace(original_plan, final_operation_id=other_plan.final_operation_id)
    )
    calls = len(provider.calls)
    with pytest.raises(ValueError, match="Plan .* ID identifies another command"):
        app.progress_claim(
            connection,
            target=original.target,
            admission_operation_id=original.admission.operation_id,
            plan=conflicting,
            settings=SETTINGS,
            clock=clock,
        )
    assert len(provider.calls) == calls


def test_replay_corroborates_admission_without_requiring_current_anchor(
    connection, provider, clock
):
    original_plan = plan()
    original = submit(connection, clock, plan=original_plan)
    unrelated = admit(connection, invoice_number=str(uuid4()))
    args = dict(
        target=original.target, plan=original_plan, settings=SETTINGS, clock=clock
    )
    calls = len(provider.calls)
    events = connection.execute("SELECT count(*) FROM claim_events").fetchone()[0]
    rejected = app.progress_claim(
        connection, **args, admission_operation_id=unrelated.operation_id
    )
    assert rejected.stop is app.ProgressStop.BLOCKED
    assert rejected.reason == "ADMISSION_NOT_CORROBORATED"
    replay = app.progress_claim(
        connection, **args, admission_operation_id=original.admission.operation_id
    )
    assert replay.stop is app.ProgressStop.HISTORICAL_REPLAY
    assert get_claim(connection, original.target.claim_id)["status"] == "PROCESSABLE"
    assert len(provider.calls) == calls
    assert (
        connection.execute("SELECT count(*) FROM claim_events").fetchone()[0] == events
    )


def test_j2_only_replay_keeps_unoccupied_j1_slots_unused(connection, provider, clock):
    _, admitted = semantic_response(connection)
    original_plan = plan()
    progress(connection, admitted, clock, plan=original_plan)
    calls = len(provider.calls)
    replay = progress(
        connection, admitted, clock, plan=replace(original_plan, j1=plan().j1)
    )
    assert replay.stop is app.ProgressStop.HISTORICAL_REPLAY
    assert len(provider.calls) == calls == 1


def test_inability_referral_stops_progression_until_committed_superseding_correction(
    connection, provider, clock
):
    c = connection
    provider.respond = staticmethod(
        lambda request: label_response(request, "MIXED_ITEMS")
    )
    initial = submit(c, clock)
    issued = initial.stages[0].application.record
    with write_transaction(c):
        referral = employee_actions.report_component_inability(
            c,
            operation_id=str(uuid4()),
            target=issued.after.anchor,
            context_event_id=issued.issued_context_event_id,
            kind=employee_actions.ComponentInabilityKind.INSEPARABLE_BUNDLE,
            occurred_at=clock(),
        ).record
    executions = c.execute(
        "SELECT count(*) FROM semantic_execution_admissions"
    ).fetchone()[0]
    stopped = app.progress_claim(
        c,
        target=referral.after.anchor,
        admission_operation_id=initial.admission.operation_id,
        plan=plan(),
        settings=SETTINGS,
        clock=clock,
    )
    assert stopped.stop is app.ProgressStop.DECIDED
    assert stopped.reason == "NO_EVALUATION_OBLIGATION" and stopped.stages == ()
    assert (
        employee_actions.benefits_team_guidance(
            status=referral.after.anchor.status, reason_code=referral.after.reason_code
        )
        == "Please get in touch with the Benefits Team."
    )

    with write_transaction(c):
        insufficient = attempt(
            c,
            referral.issued_context_event_id,
            referral.context_after,
            raw_input=payload(invoice_item_amount="1100"),
            occurred_at=clock(),
        )
    still_stopped = progress(c, insufficient, clock)
    assert still_stopped.stop is app.ProgressStop.DECIDED
    assert still_stopped.reason == "NO_EVALUATION_OBLIGATION"
    assert still_stopped.stages == () and len(provider.calls) == 1
    assert (
        c.execute("SELECT count(*) FROM semantic_execution_admissions").fetchone()[0]
        == executions
    )

    with write_transaction(c):
        carried = read_active_revision_context(
            c, claim_id=insufficient.claim_id, context_event_id=insufficient.event_id
        ).context
        superseding = attempt(
            c,
            insufficient.event_id,
            carried,
            raw_input=payload(
                invoice_item_name="Gym shoes", invoice_item_amount="1100"
            ),
            occurred_at=clock(),
        )
    provider.respond = staticmethod(
        lambda request: ProviderResult(response_json=response(request))
    )
    completed = progress(c, superseding, clock)
    assert completed.reason == "FINAL_CHECKS_PASSED"
    assert completed.preflight.outcome.value == "ELIGIBLE"
    assert [request.question_kind for request in provider.calls] == ["J1", "J1", "J2"]
    assert get_claim(c, superseding.claim_id)["status"] == "PROCESSABLE"
    assert completed.finalization.record.after.counters == referral.after.counters
