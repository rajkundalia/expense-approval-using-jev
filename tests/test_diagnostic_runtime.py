"""Explicit diagnostic dispatch and history through real source producers."""

import json
from dataclasses import replace
from datetime import timedelta
from fractions import Fraction
from uuid import uuid4

import pytest
import test_j2_application as j2
from test_diagnostic_requests import question_and_response
from test_diagnostic_responses import body
from test_revision_admission_execution import attempt, snapshot
from test_revision_context import NOW, payload

from expense_approval import diagnostic_requests as requests
from expense_approval import diagnostic_runtime as runtime
from expense_approval.allowance_policy import AllowancePeriod, AllowancePeriodKind
from expense_approval.allowance_store import read_consumed_allowance
from expense_approval.claim_changes import cancel_claim
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.claim_store import get_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evaluation_store import EvaluationStateConflict
from expense_approval.final_processing import finalize_claim
from expense_approval.revision_context import read_active_revision_context
from expense_approval.semantic_provider import ProviderResult
from expense_approval.settings import Settings

SETTINGS = Settings(openrouter_api_key="synthetic-diagnostic-key")


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "diagnostics.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as connection:
        yield connection


@pytest.fixture
def provider(monkeypatch):
    class ControlledProvider:
        calls = []

        def __init__(self, settings):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def invoke(self, request):
            self.calls.append(request)
            return self.respond(request)

        @staticmethod
        def respond(request):
            data = body(request) | {"usage": {}, "id": "provider-id"}
            return ProviderResult(
                response_json="\n" + json.dumps(data, indent=2) + "\n"
            )

    monkeypatch.setattr(runtime, "JevProvider", ControlledProvider)
    return ControlledProvider


def material(connection, kind="J3"):
    if kind == "J4":
        _, admitted = question_and_response(connection)
        with write_transaction(connection):
            return requests.build_j4_request(
                connection, response_admission_event_id=admitted.operation_id
            )
    source = j2.captured(connection)
    with write_transaction(connection):
        applied = j2.apply(connection, source)
        return requests.build_j3_request(
            connection,
            outcome_kind="J2_APPLICATION",
            outcome_event_id=applied.record.command.operation_id,
        )


def run(connection, request, **changes):
    return runtime.execute_diagnostic_attempt(
        connection,
        **(
            dict(
                request=request,
                settings=SETTINGS,
                started_at=NOW + timedelta(seconds=90),
                clock=lambda: NOW + timedelta(seconds=100),
            )
            | changes
        ),
    )


def read(path, request):
    with connect_database(path) as reader, write_transaction(reader):
        return runtime.read_diagnostic(reader, evaluation_id=request.evaluation_id)


def cancel(connection, request):
    anchor = request.anchor
    return cancel_claim(
        connection,
        claim_id=anchor.claim_id,
        operation_id=str(uuid4()),
        expected_status=anchor.status,
        expected_evidence_version=anchor.evidence_version,
        expected_state_version=anchor.state_version,
        occurred_at=NOW + timedelta(seconds=95),
    )


@pytest.mark.parametrize("kind", ["J3", "J4"])
def test_committed_creation_exact_response_and_reopened_history(
    connection, path, provider, kind
):
    request = material(connection, kind)
    before = snapshot(connection)
    original_respond = provider.respond

    def respond(observed):
        assert not connection.in_transaction
        saved = read(path, request)  # Separate writer observes committed creation.
        assert saved.completion is runtime.DiagnosticCompletion.INCOMPLETE
        assert saved.display_status == "INCOMPLETE"
        assert saved.request.input_snapshot_json == request.input_snapshot_json
        return original_respond(observed)

    provider.respond = staticmethod(respond)
    result = run(connection, request)
    assert not result.replayed
    assert result.record == read(path, request)
    assert result.record.completion is runtime.DiagnosticCompletion.FINDING
    assert result.record.attribution is runtime.DiagnosticAttribution.CURRENT
    assert result.record.disposition == "DIAGNOSTIC"
    assert result.record.response_json == original_respond(request).response_json
    assert result.record.finding.request.provenance == request.provenance
    assert result.record.started_at == NOW + timedelta(seconds=90)
    assert result.record.completed_at == NOW + timedelta(seconds=100)
    assert snapshot(connection)[:3] == before[:3]
    changes = connection.total_changes
    replay = run(connection, request, started_at=NOW + timedelta(days=1))
    assert replay.replayed and replay.record == result.record
    assert connection.total_changes == changes
    assert len(provider.calls) == 1


def test_absence_and_read_only_contract(connection):
    with write_transaction(connection):
        before = snapshot(connection)
        assert runtime.read_diagnostic(connection, evaluation_id="absent") is None
        assert snapshot(connection) == before
    with pytest.raises(ValueError, match="snapshot"):
        runtime.read_diagnostic(connection, evaluation_id="absent")


@pytest.mark.parametrize("failure", ["TIMEOUT", "INVALID_SEMANTICS", "INVALID_JSON"])
def test_expected_failures_preserve_decision_and_are_durable(
    connection, path, provider, failure
):
    request = material(connection)
    before = snapshot(connection)
    if failure == "TIMEOUT":
        observed = ProviderResult(failure_code="TIMEOUT")
    elif failure == "INVALID_JSON":
        observed = ProviderResult(response_json="not json")
    else:
        data = body(request)
        data["answers"][request.question_name]["noul"] = 1.5
        observed = ProviderResult(response_json=json.dumps(data))
    provider.respond = staticmethod(lambda request: observed)
    result = run(connection, request).record
    assert result.completion is runtime.DiagnosticCompletion.FAILURE
    assert result.display_status == "UNAVAILABLE" and result.finding is None
    if failure == "INVALID_SEMANTICS":
        assert result.interpretation_failure.reason == "INVALID_NUMBER"
        assert result.response_json == observed.response_json
    else:
        assert result.failure_code == (
            "TIMEOUT" if failure == "TIMEOUT" else "INVALID_RESPONSE"
        )
    assert result == read(path, request)
    assert snapshot(connection)[:3] == before[:3]


@pytest.mark.parametrize("stage", ["invoke", "capture"])
def test_unexpected_failure_leaves_incomplete_attempt_and_never_redispatches(
    connection, path, provider, monkeypatch, stage
):
    request = material(connection)
    error = RuntimeError("unexpected internal failure")
    if stage == "invoke":

        def fail(request):
            raise error

        provider.respond = staticmethod(fail)
    else:
        complete = runtime.complete_evaluation

        def fail(*args, **kwargs):
            complete(*args, **kwargs)
            raise error

        monkeypatch.setattr(runtime, "complete_evaluation", fail)
    with pytest.raises(RuntimeError) as caught:
        run(connection, request)
    assert caught.value is error
    saved = read(path, request)
    assert saved.completion is runtime.DiagnosticCompletion.INCOMPLETE
    assert saved.display_status == "INCOMPLETE" and saved.failure_code is None
    with write_transaction(connection):
        cancel(connection, request)
    saved = read(path, request)
    assert saved.attribution is runtime.DiagnosticAttribution.HISTORICAL_STATE
    replay = run(connection, request)
    assert replay.replayed and replay.record == saved
    assert len(provider.calls) == 1


@pytest.mark.parametrize("change", ["state", "evidence"])
def test_changes_during_call_keep_valid_historical_finding_and_replay(
    connection, path, provider, change
):
    request = material(connection, "J4")
    respond = provider.respond
    changed = []

    def advance(observed):
        with connect_database(path) as writer, write_transaction(writer):
            if change == "state":
                cancel(writer, request)
            else:
                context = read_active_revision_context(
                    writer,
                    claim_id=request.anchor.claim_id,
                    context_event_id=request.subject_event_id,
                ).context
                invoice = get_claim(writer, request.anchor.claim_id)[
                    "normalized_invoice_number"
                ]
                accepted = attempt(
                    writer,
                    request.subject_event_id,
                    context,
                    raw_input=payload(
                        invoice_number=invoice, requested_reimbursement="900"
                    ),
                    occurred_at=NOW + timedelta(seconds=95),
                )
                assert accepted.outcome.value == "ADMITTED"
            changed.append(snapshot(writer)[:3])
        return respond(observed)

    provider.respond = staticmethod(advance)
    result = run(connection, request).record
    assert result.disposition == "STALE"
    assert result.completion is runtime.DiagnosticCompletion.FINDING
    assert result.finding.value == Fraction(17, 10)
    assert result.attribution is (
        runtime.DiagnosticAttribution.HISTORICAL_STATE
        if change == "state"
        else runtime.DiagnosticAttribution.HISTORICAL_EVIDENCE
    )
    assert snapshot(connection)[:3] == changed[0]
    assert result == read(path, request)
    assert run(connection, request).replayed
    assert len(provider.calls) == 1


def test_replay_after_advancement_and_source_definition_conflicts(
    connection, provider, monkeypatch
):
    request = material(connection)
    run(connection, request)
    with write_transaction(connection):
        cancel(connection, request)
    replay = run(connection, request)
    assert replay.record.disposition == "DIAGNOSTIC"
    assert replay.record.attribution is runtime.DiagnosticAttribution.HISTORICAL_STATE
    conflicting = replace(
        request,
        provenance=replace(request.provenance, j1_evaluation_id="another-source"),
    )
    with pytest.raises(runtime.DiagnosticConflict):
        run(connection, conflicting)
    monkeypatch.setattr(requests, "J3_REVISION", "unapproved-definition")
    changed = replace(request)
    with pytest.raises(runtime.UnsupportedDiagnosticHistory):
        run(connection, changed)
    assert len(provider.calls) == 1


def test_new_attempt_rejects_changed_anchor_and_supplied_unproven_material(
    connection, provider
):
    request = material(connection)
    conflicting = replace(
        request, evidence=replace(request.evidence, employee_justification="invented")
    )
    with pytest.raises(runtime.DiagnosticConflict):
        run(connection, conflicting)
    with write_transaction(connection):
        cancel(connection, request)
    with pytest.raises(EvaluationStateConflict):
        run(connection, request)
    with write_transaction(connection):
        assert (
            runtime.read_diagnostic(connection, evaluation_id=request.evaluation_id)
            is None
        )
    assert provider.calls == []


def test_caller_transaction_cannot_dispatch_provisional_subject(connection, provider):
    request = material(connection)
    with write_transaction(connection):
        with pytest.raises(ValueError, match="unnested"):
            run(connection, request)
    assert provider.calls == []


def test_final_diagnostic_preserves_existing_consumption(connection, provider):
    source = j2.captured(connection, label="SUPPORTED")
    with write_transaction(connection):
        handoff = j2.apply(connection, source)
    final = finalize_claim(
        connection,
        operation_id=str(uuid4()),
        handoff_operation_id=handoff.record.command.operation_id,
        target=handoff.next_step_anchor,
        settings=Settings(),
        occurred_at=NOW + timedelta(seconds=40),
    )
    with write_transaction(connection):
        request = requests.build_j3_request(
            connection,
            outcome_kind="FINAL_PROCESSING",
            outcome_event_id=final.record.command.operation_id,
        )
    employee = get_claim(connection, request.anchor.claim_id)["normalized_employee_id"]

    def consumed():
        return read_consumed_allowance(
            connection,
            employee_id=employee,
            category=ReimbursementCategory.WELLNESS,
            period=AllowancePeriod(AllowancePeriodKind.ANNUAL, NOW.year, None),
        )

    before = snapshot(connection)[:3]
    balance = consumed()
    assert balance > 0
    result = run(connection, request)
    assert result.record.completion is runtime.DiagnosticCompletion.FINDING
    assert snapshot(connection)[:3] == before
    assert consumed() == balance


@pytest.mark.parametrize("completed", [True, False])
def test_replay_and_conflict_precede_provider_construction(
    connection, path, provider, monkeypatch, completed
):
    request = material(connection)
    if not completed:

        def interrupted(request):
            raise RuntimeError("interrupted provider call")

        provider.respond = staticmethod(interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            run(connection, request)
    else:
        run(connection, request)
    saved = read(path, request)
    before = snapshot(connection)

    def unavailable(settings):
        raise AssertionError("Replay must not initialize a provider")

    monkeypatch.setattr(runtime, "JevProvider", unavailable)
    replay = run(connection, request, settings=Settings())
    assert replay.replayed and replay.record == saved
    assert replay.record.completion is (
        runtime.DiagnosticCompletion.FINDING
        if completed
        else runtime.DiagnosticCompletion.INCOMPLETE
    )
    conflicting = replace(
        request,
        provenance=replace(request.provenance, j1_evaluation_id="another-source"),
    )
    with pytest.raises(runtime.DiagnosticConflict):
        run(connection, conflicting, settings=Settings())
    assert snapshot(connection) == before
    assert len(provider.calls) == 1


@pytest.mark.parametrize("stage", ["construct", "enter"])
def test_fresh_provider_preparation_failure_creates_no_attempt(
    connection, path, monkeypatch, stage
):
    request = material(connection)
    before = snapshot(connection)

    class UnavailableProvider:
        def __init__(self, settings):
            if stage == "construct":
                raise ValueError("provider configuration unavailable")

        def __enter__(self):
            raise ValueError("provider configuration unavailable")

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(runtime, "JevProvider", UnavailableProvider)
    with pytest.raises(ValueError, match="configuration unavailable"):
        run(connection, request)
    assert read(path, request) is None
    assert snapshot(connection) == before
    assert not connection.in_transaction


def test_attempt_created_during_provider_preparation_is_replayed(
    connection, path, provider, monkeypatch
):
    request = material(connection)
    winner = []

    class RacingProvider(provider):
        def __enter__(self):
            assert not connection.in_transaction
            with connect_database(path) as other, monkeypatch.context() as patch:
                patch.setattr(runtime, "JevProvider", provider)
                winner.append(run(other, request))
            return self

        def invoke(self, request):
            raise AssertionError("The losing attempt must not dispatch")

    monkeypatch.setattr(runtime, "JevProvider", RacingProvider)
    result = run(connection, request)
    assert result.replayed and not winner[0].replayed
    assert result.record == winner[0].record
    assert len(provider.calls) == 1
