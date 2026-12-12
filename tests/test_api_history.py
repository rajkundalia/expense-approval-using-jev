"""Historical HTTP projections over real producers; GETs forbid all providers."""

import json
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import timedelta
from threading import get_ident
from uuid import uuid4

import pytest
import test_api_commands as commands
import test_diagnostic_runtime as diagnostics
from test_claim_orchestration import label_response, plan
from test_claim_orchestration_retry import failed_context
from test_diagnostic_requests import question_and_response
from test_revision_context import NOW
from test_semantic_prerequisite_reader import admit, anchor

from expense_approval import api, api_history, diagnostic_runtime, semantic_runtime
from expense_approval.claim_changes import cancel_claim
from expense_approval.database import connect_database, write_transaction
from expense_approval.diagnostic_requests import J4_DISCLAIMER
from expense_approval.evaluation_store import complete_evaluation, create_evaluation
from expense_approval.j1_application import apply_j1_outcome
from expense_approval.revision_admission import RevisionAction, admit_claim_revision
from expense_approval.semantic_execution import admit_semantic_execution
from expense_approval.semantic_provider import ProviderResult
from expense_approval.settings import Settings

path = commands.path
connection = commands.connection
provider = commands.provider
client = commands.client


def snapshot(connection):
    return tuple(
        tuple(connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall())
        for table in (
            "claims",
            "claim_revisions",
            "claim_events",
            "evaluations",
            "semantic_execution_admissions",
            "semantic_execution_captures",
        )
    )


@pytest.fixture
def readonly(monkeypatch):
    def activate():
        def forbidden(*args, **kwargs):
            raise AssertionError("History GETs must never construct a provider.")

        monkeypatch.setattr(semantic_runtime, "JevProvider", forbidden)
        monkeypatch.setattr(diagnostic_runtime, "JevProvider", forbidden)
        monkeypatch.setattr(
            "expense_approval.semantic_provider.TypeSafeClient", forbidden
        )
        original = api.connect_database
        observed = []

        @contextmanager
        def read_connection(database_path):
            with original(database_path) as reader:
                reader.execute("PRAGMA query_only=ON")
                yield reader
                observed.append(
                    (get_ident(), reader.total_changes, reader.in_transaction)
                )

        monkeypatch.setattr(api, "connect_database", read_connection)
        return observed

    return activate


def get(client, claim_id, endpoint="decision-details"):
    response = client.get(f"/api/claims/{claim_id}/{endpoint}")
    assert response.status_code == 200, response.text
    return response.json()


def test_revision_history_final_authority_saved_j1_reuse_and_thresholds(
    client,
    connection,
    provider,
    readonly,
):
    claim_id, view = commands.seed(connection, client)
    rejected = commands.revision(
        view, raw_input={**view["evidence"], "invoice_item_amount": None}
    )
    invalid = client.post(f"/api/claims/{claim_id}/revisions", json=rejected)
    assert invalid.status_code == 422
    accepted = commands.revision(
        view,
        action="SEMANTIC_RESPONSE",
        raw_input={**view["evidence"], "employee_justification": "For daily running"},
    )
    result = client.post(f"/api/claims/{claim_id}/revisions", json=accepted)
    assert result.status_code == 200, result.text
    assert result.json()["current_claim"]["anchor"]["status"] == "PROCESSABLE"
    # Deliberately change current thresholds: historical reliability must remain
    # the recorded observation, including the selected historical J1 interval.
    client.app.state.runtime = replace(
        client.app.state.runtime,
        settings=Settings(jev_min_confidence=0.99, jev_min_probability_margin=0.99),
    )
    before = snapshot(connection)
    observed = readonly()
    history = get(client, claim_id, "history")
    details = get(client, claim_id)
    assert snapshot(connection) == before
    assert all(
        thread != get_ident() and changes == 0 and not transaction
        for thread, changes, transaction in observed
    )
    assert {revision["disposition"] for revision in history["revisions"]} == {
        "ACCEPTED",
        "INVALID",
    }
    failed = next(
        revision
        for revision in history["revisions"]
        if revision["disposition"] == "INVALID"
    )
    assert (
        failed["operation_id"] == rejected["admission_operation_id"]
        and failed["validation_issues"]
    )
    assert failed["capture_support"] == "SUPPORTED"
    assert ["invoice_item_amount", {"type": "null", "value": None}] in failed[
        "capture"
    ]["value"]["entries"]
    assert details["current_state_event_id"] == accepted["plan"]["final_operation_id"]
    final = details["current_decision"]
    assert (
        final["outcome"] == "PROCESSABLE"
        and final["after"] == details["current_anchor"]
    )
    assert final["j2_evaluation_id"] == accepted["plan"]["j2"]["evaluation_id"]
    j2 = next(
        e
        for e in details["evaluations"]
        if e["evaluation_id"] == final["j2_evaluation_id"]
    )
    assert j2["selected_j1_evaluation_id"] == final["selected_j1_evaluation_id"]
    assert (
        j2["j1_reuse"]["reuse_eligible"]
        and len(j2["j1_reuse"]["evidence_interval"]) == 2
    )
    assert j2["choice"]["min_confidence"] == "0.7" and j2["choice"]["reliable"]
    assert j2["choice"]["confidence"] == "0.7" and j2["choice"]["probabilities"]
    assert (
        j2["application_completion"] == "RECORDED"
        and j2["finalization_completion"] == "RECORDED"
    )
    diagnostic = details["diagnostics"]
    j4 = next(d for d in diagnostic if d["question_kind"] == "J4")
    assert j4["score"] == "1.7" and j4["confidence"] == "0.8"
    assert j4["probabilities"] == {"0": "0.1", "1": "0.1", "2": "0.8"}
    assert j4["disclaimer"] == J4_DISCLAIMER and j4["attribution"] == "HISTORICAL_STATE"
    assert j4["provenance"]["earlier_evidence_anchor"]["evidence_version"] == 1
    assert j4["provenance"]["accepted_anchor"]["evidence_version"] == 2
    j3 = next(
        d
        for d in diagnostic
        if d["question_kind"] == "J3" and d["completion"] == "FINDING"
    )
    assert (
        j3["probability"] == "0.73"
        and j3["confidence"] is None
        and j3["attribution"] == "CURRENT"
    )
    assert any(d["completion"] == "ABSENT" for d in diagnostic)


def test_current_state_producer_does_not_reattribute_carried_semantic_decision(
    client,
    connection,
    provider,
    readonly,
):
    provider.respond = staticmethod(
        lambda request: label_response(request, "UNCLEAR")
        if request.question_kind == "J2"
        else ProviderResult(response_json=commands.response(request))
    )
    created = client.post("/api/claims", json=commands.initial()).json()
    view = created["current_claim"]
    claim_id = view["anchor"]["claim_id"]
    correction = commands.revision(
        view, raw_input={**view["evidence"], "requested_reimbursement": "900"}
    )
    corrected = client.post(f"/api/claims/{claim_id}/revisions", json=correction)
    assert corrected.status_code == 200
    readonly()
    details = get(client, claim_id)
    assert details["current_state_event_id"] == correction["admission_operation_id"]
    assert details["current_decision"] is None
    semantic = details["retained_semantic_reference"]
    assert (
        semantic["operation_id"]
        == created["progression"]["recorded_outcome"]["operation_id"]
    )
    assert semantic["attribution"] == "HISTORICAL_EVIDENCE"
    assert (
        semantic["after"]["evidence_version"] == 1
        and details["current_anchor"]["evidence_version"] == 2
    )
    j3 = next(d for d in details["diagnostics"] if d["question_kind"] == "J3")
    assert j3["completion"] == "FINDING" and j3["attribution"] == "HISTORICAL_EVIDENCE"
    assert j3["stored_disposition"] == "DIAGNOSTIC"


def test_favorable_score_does_not_change_unfavorable_decision(
    client, connection, provider, readonly
):
    claim_id, view = commands.seed(connection, client)
    provider.respond = staticmethod(
        lambda request: label_response(request, "UNRELATED")
        if request.question_kind == "J2"
        else ProviderResult(response_json=commands.response(request))
    )
    command = commands.revision(
        view,
        action="SEMANTIC_RESPONSE",
        raw_input={**view["evidence"], "employee_justification": "For movies"},
    )
    result = client.post(f"/api/claims/{claim_id}/revisions", json=command)
    assert result.status_code == 200
    readonly()
    details = get(client, claim_id)
    assert details["current_decision"]["reason_code"] == "J2_UNRELATED"
    assert details["current_anchor"]["status"] == "POLICY_RESTRICTION"
    assert (
        next(d for d in details["diagnostics"] if d["question_kind"] == "J4")["score"]
        == "1.7"
    )


@pytest.mark.parametrize(
    "state", ["admitted", "captured", "handoff", "legacy_completed"]
)
def test_execution_capture_application_and_finalization_presence(
    client, connection, provider, readonly, state
):
    admission = admit(connection)
    target = anchor(connection, admission.claim_id)
    evaluation_id, operation_id = str(uuid4()), str(uuid4())
    kwargs = dict(
        evaluation_id=evaluation_id,
        evaluation_run_id=str(uuid4()),
        target=target,
        question_kind="J1",
        settings=client.app.state.runtime.settings,
        admitted_at=NOW + timedelta(seconds=20),
    )
    if state == "admitted":
        with write_transaction(connection):
            admit_semantic_execution(connection, **kwargs)
    elif state == "legacy_completed":
        with write_transaction(connection):
            create_evaluation(
                connection,
                evaluation_id=evaluation_id,
                evaluation_run_id=str(uuid4()),
                claim_id=target.claim_id,
                evidence_version=target.evidence_version,
                question_kind="J1",
                question_revision="legacy",
                model_version="legacy",
                expected_status=target.status,
                expected_state_version=target.state_version,
                started_at=NOW,
                input_snapshot_json="{}",
            )
            complete_evaluation(
                connection,
                evaluation_id=evaluation_id,
                claim_id=target.claim_id,
                completed_at=NOW + timedelta(seconds=10),
                response_json="{}",
                failure_code=None,
            )
    else:
        semantic_runtime.execute_semantic_attempt(
            connection, **kwargs, clock=lambda: NOW + timedelta(seconds=30)
        )
        if state == "handoff":
            with write_transaction(connection):
                apply_j1_outcome(
                    connection,
                    operation_id=operation_id,
                    evaluation_id=evaluation_id,
                    target=target,
                    settings=client.app.state.runtime.settings,
                    occurred_at=NOW + timedelta(seconds=40),
                )
    readonly()
    details = get(client, target.claim_id)
    evaluation = next(
        e for e in details["evaluations"] if e["evaluation_id"] == evaluation_id
    )
    assert details["current_decision"] is None
    if state == "legacy_completed":
        assert (
            evaluation["support"] == "UNSUPPORTED"
            and evaluation["completion"] == "COMPLETED_UNATTESTED"
        )
        assert evaluation["choice"] is None and evaluation["input_anchor"] is None
    else:
        assert evaluation["support"] == "SUPPORTED"
        assert evaluation["completion"] == (
            "INCOMPLETE" if state == "admitted" else "CAPTURED"
        )
        assert evaluation["application_completion"] == (
            "RECORDED" if state == "handoff" else "ABSENT"
        )
    assert evaluation["finalization_completion"] == "NOT_APPLICABLE"


@pytest.mark.parametrize(
    "state",
    [
        "absent",
        "incomplete",
        "provider_failure",
        "interpretation_failure",
        "unsupported",
    ],
)
def test_diagnostic_absence_incomplete_failure_and_unsupported(
    client, connection, provider, readonly, state
):
    request = diagnostics.material(connection)
    if state == "unsupported":
        with write_transaction(connection):
            create_evaluation(
                connection,
                evaluation_id=request.evaluation_id,
                evaluation_run_id=request.evaluation_run_id,
                claim_id=request.anchor.claim_id,
                evidence_version=request.anchor.evidence_version,
                question_kind="J3",
                question_revision="legacy",
                model_version=request.model_version,
                expected_status=request.anchor.status,
                expected_state_version=request.anchor.state_version,
                started_at=NOW + timedelta(seconds=90),
                input_snapshot_json="{}",
            )
    elif state != "absent":
        if state == "incomplete":

            def interrupted(request):
                raise RuntimeError("private-provider-detail")

            provider.diagnostic.respond = staticmethod(interrupted)
        elif state == "provider_failure":
            provider.diagnostic.respond = staticmethod(
                lambda request: ProviderResult(failure_code="TIMEOUT")
            )
        else:
            provider.diagnostic.respond = staticmethod(
                lambda request: ProviderResult(
                    response_json='{"private-provider-detail":true}'
                )
            )
        if state == "incomplete":
            with pytest.raises(RuntimeError):
                diagnostics.run(connection, request)
        else:
            diagnostics.run(connection, request)
    before = snapshot(connection)
    readonly()
    details = get(client, request.anchor.claim_id)
    projected = next(
        d
        for d in details["diagnostics"]
        if d["evaluation_id"] == request.evaluation_id
        or d["subject_event_id"] == request.subject_event_id
    )
    assert (
        projected["completion"]
        == {
            "absent": "ABSENT",
            "incomplete": "INCOMPLETE",
            "provider_failure": "FAILURE",
            "interpretation_failure": "FAILURE",
            "unsupported": "UNSUPPORTED",
        }[state]
    )
    assert projected["probability"] is None and projected["confidence"] is None
    assert projected["display_status"] == (
        "UNAVAILABLE" if "failure" in state else projected["completion"]
    )
    if state == "absent":
        assert projected["evaluation_id"] is None and projected["started_at"] is None
    if state == "unsupported":
        assert projected["support"] == "UNSUPPORTED" and projected["provenance"] is None
    assert "private-provider-detail" not in json.dumps(details)
    assert snapshot(connection) == before


def test_named_technical_recovery_provenance(client, connection, provider, readonly):
    failed, referral, admission_id = failed_context(connection, "J1")
    command = {
        "target": asdict(referral.record.after.anchor),
        "admission_operation_id": admission_id,
        "plan": asdict(plan()),
        "retry": {"question_kind": "J1", "failed_evaluation_id": failed.evaluation_id},
    }
    claim_id = command["target"]["claim_id"]
    result = client.post(f"/api/claims/{claim_id}/technical-retries", json=command)
    assert result.status_code == 200
    readonly()
    details = get(client, claim_id)
    recovered = next(
        e
        for e in details["evaluations"]
        if e["evaluation_id"] == command["plan"]["j1"]["evaluation_id"]
    )
    assert recovered["retry_evaluation_id"] == failed.evaluation_id
    assert recovered["retry_witness"]["failure_reason"] == "TIMEOUT"
    assert (
        details["current_decision"]["selected_j1_evaluation_id"]
        == recovered["evaluation_id"]
    )


def test_safe_missing_and_unexpected_history_errors(
    client, connection, monkeypatch, readonly
):
    admission = admit(connection)
    readonly()
    for endpoint in ("history", "decision-details"):
        assert client.get(f"/api/claims/missing/{endpoint}").status_code == 404

    def broken(*args, **kwargs):
        raise ValueError("private-internal-detail")

    monkeypatch.setattr(api_history, "list_claim_events", broken)
    client._transport.raise_server_exceptions = False
    for endpoint in ("history", "decision-details"):
        response = client.get(f"/api/claims/{admission.claim_id}/{endpoint}")
        assert (
            response.status_code == 500
            and "private-internal-detail" not in response.text
        )


def test_completed_j3_retains_finding_after_state_only_cancellation(
    client,
    connection,
    provider,
    readonly,
):
    request = diagnostics.material(connection)
    diagnostics.run(connection, request)
    command = {"operation_id": str(uuid4()), "target": asdict(request.anchor)}
    result = client.post(
        f"/api/claims/{request.anchor.claim_id}/cancellations", json=command
    )
    assert result.status_code == 200
    readonly()
    details = get(client, request.anchor.claim_id)
    j3 = next(
        d for d in details["diagnostics"] if d["evaluation_id"] == request.evaluation_id
    )
    assert j3["completion"] == "FINDING" and j3["probability"] == "0.73"
    assert (
        j3["attribution"] == "HISTORICAL_STATE"
        and j3["stored_disposition"] == "DIAGNOSTIC"
    )
    assert details["current_state_event_id"] == command["operation_id"]
    assert details["current_decision"]["outcome"] == "CANCELLED"


@pytest.mark.parametrize("advance", [False, True])
def test_j4_current_and_historical_evidence_are_distinct(
    client,
    connection,
    provider,
    readonly,
    advance,
):
    request = diagnostics.material(connection, "J4")
    diagnostics.run(connection, request)
    claim_id = request.anchor.claim_id
    if advance:
        view = commands.current(client, claim_id)
        command = commands.revision(
            view, raw_input={**view["evidence"], "requested_reimbursement": "900"}
        )
        result = client.post(f"/api/claims/{claim_id}/revisions", json=command)
        assert result.status_code == 200, result.text
    readonly()
    details = get(client, claim_id)
    j4 = next(
        d for d in details["diagnostics"] if d["evaluation_id"] == request.evaluation_id
    )
    assert j4["attribution"] == ("HISTORICAL_EVIDENCE" if advance else "CURRENT")
    assert j4["score"] == "1.7" and j4["disclaimer"] == J4_DISCLAIMER
    assert j4["provenance"]["question_text"] == request.provenance.question_text


def test_history_uses_one_snapshot_during_concurrent_cancellation(
    client,
    connection,
    path,
    monkeypatch,
    readonly,
):
    connection.execute("PRAGMA journal_mode=WAL")
    claim_id, view = commands.seed(connection, client)
    cancellation_id = str(uuid4())
    original = api_history.list_claim_evaluations
    fired = []

    def concurrent(reader, identifier):
        assert reader.in_transaction
        if not fired:
            with connect_database(path) as other, write_transaction(other):
                cancel_claim(
                    other,
                    claim_id=claim_id,
                    operation_id=cancellation_id,
                    expected_status=view["anchor"]["status"],
                    expected_evidence_version=view["anchor"]["evidence_version"],
                    expected_state_version=view["anchor"]["state_version"],
                    occurred_at=NOW + timedelta(seconds=500),
                )
            fired.append(True)
        return original(reader, identifier)

    monkeypatch.setattr(api_history, "list_claim_evaluations", concurrent)
    readonly()
    old = get(client, claim_id, "history")
    assert old["current_anchor"] == view["anchor"]
    assert not any(event["event_id"] == cancellation_id for event in old["events"])
    newer = get(client, claim_id, "history")
    assert newer["current_anchor"]["status"] == "CANCELLED"
    assert any(event["event_id"] == cancellation_id for event in newer["events"])


def test_failed_historical_capture_preserves_incomplete_key_descriptor(
    client,
    connection,
    readonly,
):
    claim_id, view = commands.seed(connection, client)
    with write_transaction(connection):
        rejected = admit_claim_revision(
            connection,
            claim_id=claim_id,
            operation_id=str(uuid4()),
            action=RevisionAction.ORDINARY_CORRECTION,
            expected_status=view["anchor"]["status"],
            expected_evidence_version=view["anchor"]["evidence_version"],
            expected_state_version=view["anchor"]["state_version"],
            context_event_id=view["context"]["event_id"],
            raw_input={**view["evidence"], 7: "non-string field name"},
            occurred_at=NOW + timedelta(seconds=100),
        )
    assert rejected.outcome.value == "INVALID"
    readonly()
    history = get(client, claim_id, "history")
    revision = next(
        r
        for r in history["revisions"]
        if r["revision_id"] == rejected.attempted_revision_id
    )
    assert (
        revision["capture_support"] == "PARTIAL"
        and revision["disposition"] == "INVALID"
    )
    assert revision["capture"]["value"]["entries"][-1][0]["reason"] == "non_string_key"


def test_partial_accepted_evidence_does_not_attest_missing_diagnostic(
    client,
    connection,
    readonly,
):
    class CapturedText(str):
        pass

    _, accepted = question_and_response(
        connection, employee_justification=CapturedText("For daily running")
    )
    readonly()
    history = get(client, accepted.claim_id, "history")
    capture = next(
        r
        for r in history["revisions"]
        if r["revision_id"] == accepted.after.anchor.revision_id
    )
    assert capture["capture_support"] == "PARTIAL"
    j4 = next(d for d in history["diagnostics"] if d["question_kind"] == "J4")
    assert j4["completion"] == "UNSUPPORTED" and j4["support"] == "UNSUPPORTED"
    assert j4["provenance"] is None and j4["score"] is None and j4["anchor"] is None
