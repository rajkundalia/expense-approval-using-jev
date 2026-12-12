"""Diagnostic triggers through real admission, applications and finalization."""

import json
from decimal import Decimal
from fractions import Fraction
from uuid import uuid4

import pytest
import test_claim_orchestration as fixtures
import test_j2_application as j2
from test_diagnostic_responses import body
from test_final_processing import balance
from test_j1_application_execution import consume
from test_revision_admission_execution import attempt
from test_revision_context import payload
from test_semantic_prerequisite_retry import response

from expense_approval import claim_orchestration as app
from expense_approval.claim_store import get_claim
from expense_approval.database import connect_database, write_transaction
from expense_approval.diagnostic_runtime import read_diagnostic
from expense_approval.revision_context import read_active_revision_context
from expense_approval.semantic_provider import ProviderResult

path = fixtures.path
connection = fixtures.connection
clock = fixtures.clock
provider = fixtures.provider
semantic_provider = fixtures.semantic_provider


@pytest.mark.parametrize(
    "label,reliable,reason",
    [
        ("UNCLEAR", True, "J2_UNCLEAR"),
        ("SUPPORTED", False, "J2_UNRELIABLE"),
        ("INCONSISTENT", True, "J2_INCONSISTENT"),
        ("UNRELATED", True, "J2_UNRELATED"),
    ],
)
def test_direct_j2_outcomes_bind_one_j3(
    connection, provider, clock, label, reliable, reason
):
    def respond(request):
        if request.question_kind == "J1":
            return ProviderResult(response_json=response(request))
        result = fixtures.label_response(request, label)
        if not reliable:
            data = json.loads(result.response_json)
            data["answers"][request.question_name]["confidence"] = 0.1
            return ProviderResult(response_json=json.dumps(data))
        return result

    provider.respond = staticmethod(respond)
    args = dict(admission_operation_id=str(uuid4()), plan=fixtures.plan())
    result = fixtures.submit(connection, clock, **args)
    assert result.reason == reason and result.finalization is None
    assert len(result.diagnostics) == len(provider.diagnostic_calls) == 1
    record = result.diagnostics[0].record
    source = record.request.provenance
    applied = result.stages[-1].application.record
    assert record.completion == "FINDING"
    assert source.outcome_kind == "J2_APPLICATION"
    assert source.outcome_event_id == applied.command.operation_id
    assert source.outcome_anchor == applied.after.anchor
    assert source.j2_evaluation_id == result.stages[-1].attempt.capture.evaluation_id
    assert source.j1_evaluation_id == result.stages[0].attempt.capture.evaluation_id
    assert fixtures.submit(connection, clock, **args).diagnostics == ()
    assert len(provider.diagnostic_calls) == 1


@pytest.mark.parametrize("restricted", [False, True])
def test_j3_runs_after_finalization_and_failure_preserves_consumption(
    path, connection, provider, clock, monkeypatch, restricted
):
    finalize = app.finalize_claim
    snapshots = []

    def final(*args, **kwargs):
        assert provider.diagnostic_calls == []  # No J3 at the handoff.
        if restricted:
            with connect_database(path) as other:
                consume(other)
        return finalize(*args, **kwargs)

    def diagnose(request):
        assert not connection.in_transaction
        with connect_database(path) as reader:
            claim = dict(get_claim(reader, request.anchor.claim_id))
            assert claim["status"] == (
                "POLICY_RESTRICTION" if restricted else "PROCESSABLE"
            )
            snapshots.append((claim, balance(reader)))
        return ProviderResult(failure_code="TIMEOUT")

    monkeypatch.setattr(app, "finalize_claim", final)
    provider.diagnostic_provider.respond = staticmethod(diagnose)
    result = fixtures.submit(connection, clock)
    final_record = result.finalization.record
    record = result.diagnostics[0].record
    assert record.display_status == "UNAVAILABLE"
    assert record.request.provenance.outcome_kind == "FINAL_PROCESSING"
    assert record.request.subject_event_id == final_record.command.operation_id
    assert record.request.anchor == final_record.after.anchor
    assert final_record.after.counters == final_record.before.counters
    assert snapshots == [
        (dict(get_claim(connection, result.target.claim_id)), balance(connection))
    ]
    assert balance(connection) == Decimal("30000" if restricted else "1000")
    assert len(provider.diagnostic_calls) == 1


def test_j4_precedes_critical_progression_and_high_score_does_not_override_exclusion(
    path, connection, provider, clock
):
    question, admitted = fixtures.semantic_response(connection)
    order = []

    def diagnose(request):
        order.append(request.question_kind)
        data = body(request)
        if request.question_kind == "J4":
            assert not connection.in_transaction and provider.calls == []
            with connect_database(path) as reader:
                claim = get_claim(reader, admitted.claim_id)
                assert claim["semantic_responses"] == 1
                assert claim["current_revision_id"] == admitted.after.anchor.revision_id
            source = request.provenance
            assert source.response_admission_event_id == admitted.operation_id
            assert source.question_event_id == question.record.issued_question.event_id
            assert source.question_text == question.record.issued_question.text
            assert (
                source.earlier_evidence_anchor == question.record.issued_question.anchor
            )
            assert request.evidence.employee_justification == "For daily running"
            data["answers"][request.question_name]["score"] = 2
        return ProviderResult(response_json=json.dumps(data))

    def critical(request):
        order.append(request.question_kind)
        return fixtures.label_response(request, "UNRELATED")

    provider.diagnostic_provider.respond = staticmethod(diagnose)
    provider.respond = staticmethod(critical)
    plan = fixtures.plan()
    result = fixtures.progress(connection, admitted, clock, plan=plan)
    assert order == ["J4", "J2", "J3"]
    assert result.reason == "J2_UNRELATED"
    j4, j3 = result.diagnostics
    assert j4.record.finding.value == Fraction(2)
    assert j3.record.request.provenance.j1_evaluation_id == (
        result.historical_j1.selected_evaluation_id
    )
    assert j3.record.request.provenance.j2_evaluation_id == plan.j2.evaluation_id
    assert get_claim(connection, admitted.claim_id)["semantic_responses"] == 1
    with write_transaction(connection):
        historical = read_diagnostic(connection, evaluation_id=j4.record.evaluation_id)
    assert historical.attribution == "HISTORICAL_STATE"
    assert historical.finding == j4.record.finding
    assert fixtures.progress(connection, admitted, clock, plan=plan).diagnostics == ()
    assert order == ["J4", "J2", "J3"]


@pytest.mark.parametrize("critical_failure", [False, True])
def test_j4_and_critical_failures_remain_independent(
    connection, provider, clock, critical_failure
):
    _, admitted = fixtures.semantic_response(connection, invoice_item_name="Gym shoes")
    provider.diagnostic_provider.respond = staticmethod(
        lambda request: ProviderResult(response_json=json.dumps(body(request)))
        if critical_failure
        else ProviderResult(failure_code="TIMEOUT")
    )

    def critical(request):
        assert [r.question_kind for r in provider.diagnostic_calls][0] == "J4"
        assert balance(connection) == 0
        return (
            ProviderResult(failure_code="TIMEOUT")
            if critical_failure
            else ProviderResult(response_json=response(request))
        )

    provider.respond = staticmethod(critical)
    result = fixtures.progress(connection, admitted, clock)
    assert result.diagnostics[0].record.completion == (
        "FINDING" if critical_failure else "FAILURE"
    )
    assert result.reason == (
        "TECHNICAL_FAILURE" if critical_failure else "FINAL_CHECKS_PASSED"
    )
    last = result.stages[-1].application.record
    assert last.after.counters == admitted.after.counters
    assert get_claim(connection, admitted.claim_id)["semantic_responses"] == 1
    assert balance(connection) == (0 if critical_failure else Decimal("1000"))
    assert [r.question_kind for r in provider.diagnostic_calls] == (
        ["J4"] if critical_failure else ["J4", "J3"]
    )


def test_carried_consumption_in_ordinary_correction_does_not_trigger_j4(
    connection, provider, clock
):
    _, accepted = fixtures.semantic_response(connection)
    with write_transaction(connection):
        context = read_active_revision_context(
            connection, claim_id=accepted.claim_id, context_event_id=accepted.event_id
        ).context
        corrected = attempt(
            connection,
            accepted.event_id,
            context,
            raw_input=payload(
                invoice_number=get_claim(connection, accepted.claim_id)[
                    "normalized_invoice_number"
                ],
                employee_justification="For daily running",
                requested_reimbursement="900",
            ),
            occurred_at=clock(),
        )
    assert corrected.outcome.value == "ADMITTED"
    result = fixtures.progress(connection, corrected, clock)
    assert result.reason == "FINAL_CHECKS_PASSED"
    assert [r.question_kind for r in provider.diagnostic_calls] == ["J3"]
    assert result.finalization.record.after.counters == accepted.after.counters


@pytest.mark.parametrize("failure", ["invalid", "allowance"])
def test_rejected_response_does_not_trigger_diagnostics(
    connection, provider, clock, failure
):
    source = j2.captured(connection)
    with write_transaction(connection):
        question = j2.apply(connection, source)
    if failure == "allowance":
        consume(connection)
    with write_transaction(connection):
        rejected = j2.respond(
            connection,
            question,
            **({"requested_reimbursement": "0"} if failure == "invalid" else {}),
        )
    assert rejected.outcome.value in ("INVALID", "POLICY_RESTRICTION")
    result = fixtures.progress(connection, rejected, clock)
    assert result.stages == result.diagnostics == ()
    assert provider.calls == provider.diagnostic_calls == []
    assert get_claim(connection, rejected.claim_id)["semantic_responses"] == 0


def test_canonical_final_return_does_not_trigger_j3(
    connection, provider, clock, monkeypatch
):
    finalize = app.finalize_claim

    def canonical(*args, **kwargs):
        finalize(*args, **kwargs)
        return finalize(*args, **(kwargs | {"operation_id": str(uuid4())}))

    monkeypatch.setattr(app, "finalize_claim", canonical)
    result = fixtures.submit(connection, clock)
    assert result.finalization.kind == "CANONICAL_RETURN"
    assert result.reason == "FINAL_CHECKS_PASSED"
    assert result.diagnostics == () and provider.diagnostic_calls == []


def test_unexpected_diagnostic_error_preserves_decision_without_replay_catchup(
    connection, provider, clock
):
    error = RuntimeError("diagnostic interrupted")

    def interrupted(request):
        assert get_claim(connection, request.anchor.claim_id)["status"] == "PROCESSABLE"
        raise error

    provider.diagnostic_provider.respond = staticmethod(interrupted)
    args = dict(admission_operation_id=str(uuid4()), plan=fixtures.plan())
    with pytest.raises(RuntimeError) as caught:
        fixtures.submit(connection, clock, **args)
    assert caught.value is error and not connection.in_transaction
    request = provider.diagnostic_calls[0]
    assert balance(connection) == Decimal("1000")
    with write_transaction(connection):
        assert read_diagnostic(
            connection, evaluation_id=request.evaluation_id
        ).completion == ("INCOMPLETE")
    replay = fixtures.submit(connection, clock, **args)
    assert replay.stop is app.ProgressStop.HISTORICAL_REPLAY
    assert replay.diagnostics == () and len(provider.diagnostic_calls) == 1
