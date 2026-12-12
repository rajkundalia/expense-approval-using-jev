"""HTTP commands through real admission, runtime and persistence; no live clients."""

import json
from dataclasses import asdict, replace
from datetime import timedelta
from itertools import count
from uuid import uuid4

import pytest
import test_employee_actions as employees
from fastapi.testclient import TestClient
from test_claim_orchestration import plan
from test_claim_orchestration_retry import failed_context
from test_diagnostic_responses import body as diagnostic_body
from test_revision_admission_execution import snapshot
from test_revision_context import NOW, payload
from test_semantic_prerequisite_retry import response

from expense_approval import (
    api,
    api_commands,
    claim_orchestration,
    diagnostic_runtime,
    semantic_runtime,
)
from expense_approval.claim_changes import cancel_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evidence import encode_raw_evidence
from expense_approval.semantic_execution import admit_semantic_execution
from expense_approval.semantic_provider import (
    ProviderConfigurationError,
    ProviderResult,
    require_provider_credentials,
)
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "commands.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as connection:
        yield connection


@pytest.fixture
def provider(monkeypatch, path):
    def forbidden(*args, **kwargs):
        raise AssertionError("Live SDK construction is forbidden.")

    monkeypatch.setattr("expense_approval.semantic_provider.TypeSafeClient", forbidden)

    class Critical:
        calls = []

        def __init__(self, settings):
            require_provider_credentials(settings)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def invoke(self, request):
            # A competing writer can acquire its lock during each remote call.
            with connect_database(path) as reader, write_transaction(reader):
                assert reader.execute("SELECT count(*) FROM claims").fetchone()[0]
            self.calls.append(request)
            return self.respond(request)

        @staticmethod
        def respond(request):
            return ProviderResult(response_json=response(request))

    class Diagnostic(Critical):
        calls = []

        @staticmethod
        def respond(request):
            return ProviderResult(response_json=json.dumps(diagnostic_body(request)))

    Critical.diagnostic = Diagnostic
    monkeypatch.setattr(semantic_runtime, "JevProvider", Critical)
    monkeypatch.setattr(diagnostic_runtime, "JevProvider", Diagnostic)
    return Critical


@pytest.fixture
def client(path, provider):
    seconds = count(200)
    app = api.create_app(
        database_path=path,
        environment={"OPENROUTER_API_KEY": "synthetic-api-key"},
        clock=lambda: NOW + timedelta(seconds=next(seconds)),
    )
    with TestClient(app) as client:
        yield client


def credentials(client, present):
    client.app.state.runtime = replace(
        client.app.state.runtime,
        settings=Settings(
            openrouter_api_key="synthetic-restored-key" if present else None
        ),
    )


def initial(**changes):
    return {
        "admission_operation_id": str(uuid4()),
        "plan": asdict(plan()),
        "raw_input": payload(),
        **changes,
    }


def current(client, claim_id):
    result = client.get(f"/api/claims/{claim_id}")
    assert result.status_code == 200, result.text
    return result.json()


def revision(view, **changes):
    return initial(
        **(
            {
                "target": view["anchor"],
                "action": "ORDINARY_CORRECTION",
                "context_event_id": view["context"]["event_id"],
                "raw_input": view["evidence"],
            }
            | changes
        )
    )


def seed(connection, client, scenario="semantic"):
    event, context = employees.issued(connection, scenario)
    claim_id = context.state.anchor.claim_id
    return claim_id, current(client, claim_id)


def test_creation_replay_keeps_location_and_receipt_separate_from_current(
    client, connection, provider
):
    command = initial()
    result = client.post("/api/claims", json=command)
    assert result.status_code == 201, result.text
    body = result.json()
    assert body["command_result"]["outcome"] == "ADMITTED"
    assert body["command_result"]["anchor"]["status"] is None
    assert body["current_claim"]["anchor"]["status"] == "PROCESSABLE"
    assert body["progression"]["recorded_outcome"]["outcome"] == "PROCESSABLE"
    assert len(provider.calls) == 2 and len(provider.diagnostic.calls) == 1
    before = snapshot(connection)
    credentials(client, False)
    replay = client.post("/api/claims", json=command)
    assert (
        replay.status_code == 201
        and replay.headers["location"] == result.headers["location"]
    )
    assert replay.json()["replayed"] and replay.json()["progression"] is None
    assert replay.json()["command_result"] == body["command_result"]
    assert snapshot(connection) == before and len(provider.calls) == 2
    conflict = client.post(
        "/api/claims",
        json={**command, "raw_input": payload(invoice_item_name="changed")},
    )
    assert conflict.status_code == 409
    duplicate = client.post("/api/claims", json=initial())
    assert (
        duplicate.status_code == 409
        and duplicate.json()["command_result"]["outcome"] == "DUPLICATE_CONFLICT"
    )


@pytest.mark.parametrize(
    "text,status",
    [
        ("{", 400),
        ('{"a":1,"a":2}', 400),
        ('{"raw_input":{"a":1,"a":2}}', 400),
        ('{"raw_input":{"a":NaN}}', 400),
        ('{"a":Infinity}', 400),
        ("[]", 422),
        ("{}", 422),
    ],
)
def test_json_boundary_does_not_admit(client, connection, provider, text, status):
    before = snapshot(connection)
    result = client.post(
        "/api/claims", content=text, headers={"content-type": "application/json"}
    )
    assert result.status_code == status
    assert snapshot(connection) == before and provider.calls == []


def test_metadata_validation_and_opaque_raw_evidence(client, connection):
    command = initial()
    for changes in (
        {"raw_input": None},
        {"plan": {**command["plan"], "final_operation_id": "bad"}},
        {"admission_operation_id": command["plan"]["j1"]["evaluation_id"]},
    ):
        result = client.post("/api/claims", json={**command, **changes})
        assert result.status_code == 422
    claim_id, view = seed(connection, client)
    raw = {
        **view["evidence"],
        "invoice_item_amount": None,
        "requested_reimbursement": 12.25,
        "unknown-private-field": [False, {"nested": None}],
    }
    raw.pop("invoice_line_number")
    command = revision(view, raw_input=raw)
    result = client.post(f"/api/claims/{claim_id}/revisions", json=command)
    assert result.status_code == 422, result.text
    body = result.json()
    assert body["command_result"]["outcome"] == "INVALID"
    assert body["current_claim"] == view and body["progression"] is None
    row = connection.execute(
        "SELECT raw_evidence_json FROM claim_revisions WHERE revision_id=?",
        (body["command_result"]["attempted_revision_id"],),
    ).fetchone()
    assert row[0] == encode_raw_evidence(raw)
    assert "unknown-private-field" not in result.text
    cancellation = {"operation_id": str(uuid4()), "target": view["anchor"]}
    assert (
        client.post(
            f"/api/claims/{claim_id}/cancellations", json=cancellation
        ).status_code
        == 200
    )
    credentials(client, False)
    replay = client.post(f"/api/claims/{claim_id}/revisions", json=command)
    assert replay.status_code == 422 and replay.json()["replayed"]
    assert replay.json()["command_result"] == body["command_result"]
    assert replay.json()["current_claim"]["anchor"]["status"] == "CANCELLED"


@pytest.mark.parametrize("key", [None, "   "])
def test_missing_key_initial_rolls_back_and_same_ids_work_after_restore(
    client, connection, provider, key
):
    client.app.state.runtime = replace(
        client.app.state.runtime, settings=Settings(openrouter_api_key=key)
    )
    before = snapshot(connection)
    command = initial()
    result = client.post("/api/claims", json=command)
    assert (
        result.status_code == 503
        and result.json()["error"]["code"] == "PROVIDER_CONFIGURATION_REQUIRED"
    )
    assert snapshot(connection) == before and provider.calls == []
    credentials(client, True)
    assert client.post("/api/claims", json=command).status_code == 201
    assert len(provider.calls) == 2


@pytest.mark.parametrize("action", ["ORDINARY_CORRECTION", "SEMANTIC_RESPONSE"])
def test_missing_key_revision_rolls_back_evidence_audit_and_count_then_resubmits(
    client, connection, provider, action
):
    claim_id, view = seed(
        connection,
        client,
        "technical" if action == "ORDINARY_CORRECTION" else "semantic",
    )
    command = revision(
        view,
        action=action,
        raw_input={**view["evidence"], "employee_justification": "For daily running"},
    )
    # Ordinary purpose-only correction preserves the open semantic obligation;
    # changing the item requires a fresh J1 prerequisite assessment.
    if action == "ORDINARY_CORRECTION":
        command["raw_input"]["invoice_item_name"] = "Gym shoes"
        command["raw_input"]["employee_justification"] = view["evidence"][
            "employee_justification"
        ]
    before = snapshot(connection)
    credentials(client, False)
    result = client.post(f"/api/claims/{claim_id}/revisions", json=command)
    assert result.status_code == 503, result.text
    assert result.json()["command_result"] is None
    assert result.json()["current_claim"] == view
    assert snapshot(connection) == before and provider.calls == []
    assert current(client, claim_id) == view
    credentials(client, True)
    result = client.post(f"/api/claims/{claim_id}/revisions", json=command)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["command_result"]["outcome"] == "ADMITTED"
    used = body["current_claim"]["counters"]["semantic_responses"]["used"]
    assert used == int(action == "SEMANTIC_RESPONSE")
    if action == "SEMANTIC_RESPONSE":
        assert provider.diagnostic.calls[0].question_kind == "J4"
    before = snapshot(connection)
    calls = (len(provider.calls), len(provider.diagnostic.calls))
    credentials(client, False)
    replay = client.post(f"/api/claims/{claim_id}/revisions", json=command)
    assert replay.status_code == 200 and replay.json()["replayed"]
    assert replay.json()["progression"] is None and snapshot(connection) == before
    assert (len(provider.calls), len(provider.diagnostic.calls)) == calls


def test_keyless_deterministic_outcomes_and_preserved_obligation(
    client, connection, provider
):
    credentials(client, False)
    invalid = client.post("/api/claims", json=initial(raw_input={}))
    assert invalid.status_code == 422
    restricted = initial(
        raw_input=payload(invoice_item_amount="40000", requested_reimbursement="31000")
    )
    first = client.post("/api/claims", json=restricted)
    assert (
        first.status_code == 201
        and first.json()["command_result"]["outcome"] == "POLICY_RESTRICTION"
    )
    assert client.post("/api/claims", json=restricted).json()["replayed"]
    claim_id, view = seed(connection, client)
    command = revision(
        view, raw_input={**view["evidence"], "requested_reimbursement": "900"}
    )
    result = client.post(f"/api/claims/{claim_id}/revisions", json=command)
    assert result.status_code == 200, result.text
    after = result.json()["current_claim"]
    assert after["context"]["obligation"] == view["context"]["obligation"]
    assert result.json()["progression"]["stop"] == "EMPLOYEE_ACTION"
    assert provider.calls == [] and provider.diagnostic.calls == []


def test_keyless_inability_resolution_cancellation_and_stale_replay(
    client, connection, provider
):
    claim_id, view = seed(connection, client, "mixed")
    credentials(client, False)
    command = {
        "operation_id": str(uuid4()),
        "target": view["anchor"],
        "context_event_id": view["context"]["event_id"],
        "kind": "INSEPARABLE_BUNDLE",
    }
    result = client.post(f"/api/claims/{claim_id}/component-inability", json=command)
    assert result.status_code == 200, result.text
    assert result.json()["command_result"]["outcome"] == "REFERRED"
    reported = result.json()["current_claim"]
    correction = revision(
        reported, resolves_inability_operation_id=command["operation_id"]
    )
    # Explicit resolution creates a new evaluation obligation, so credentials
    # are required even for unchanged values. Rollback preserves the report.
    resolved = client.post(f"/api/claims/{claim_id}/revisions", json=correction)
    assert resolved.status_code == 503
    assert current(client, claim_id) == reported
    credentials(client, True)
    resolved = client.post(f"/api/claims/{claim_id}/revisions", json=correction)
    assert resolved.status_code == 200, resolved.text
    view = resolved.json()["current_claim"]
    assert view["context"]["active_inability_operation_id"] is None
    credentials(client, False)
    stale = {"operation_id": str(uuid4()), "target": reported["anchor"]}
    rejected = client.post(f"/api/claims/{claim_id}/cancellations", json=stale)
    assert rejected.status_code == 409
    cancellation = {"operation_id": str(uuid4()), "target": view["anchor"]}
    cancelled = client.post(f"/api/claims/{claim_id}/cancellations", json=cancellation)
    assert cancelled.status_code == 200
    assert client.post(
        f"/api/claims/{claim_id}/cancellations", json=cancellation
    ).json()["replayed"]
    replay = client.post(f"/api/claims/{claim_id}/cancellations", json=stale)
    assert replay.status_code == 409 and replay.json()["replayed"]
    assert client.post(
        f"/api/claims/{claim_id}/component-inability", json=command
    ).json()["replayed"]
    wrong = {**cancellation, "cancellation_reason": "changed"}
    assert (
        client.post(f"/api/claims/{claim_id}/cancellations", json=wrong).status_code
        == 409
    )
    # The approved conservative preflight can require a key even when saved J1
    # resolution subsequently blocks dispatch.
    assert provider.calls == []


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_explicit_named_retry_and_keyless_historical_replay(
    client, connection, provider, kind
):
    failed, referral, admission = failed_context(connection, kind)
    claim_id = referral.record.after.anchor.claim_id
    view = current(client, claim_id)
    descriptor = view["technical_retry"]
    assert descriptor["failed_evaluation_id"] == failed.evaluation_id
    command = {
        "target": descriptor["target"],
        "admission_operation_id": admission,
        "plan": asdict(plan()),
        "retry": {"question_kind": kind, "failed_evaluation_id": failed.evaluation_id},
    }
    result = client.post(f"/api/claims/{claim_id}/technical-retries", json=command)
    assert result.status_code == 200, result.text
    assert result.json()["current_claim"]["anchor"]["status"] == "PROCESSABLE"
    assert result.json()["current_claim"]["counters"]["semantic_responses"]["used"] == 1
    assert len(provider.calls) == (2 if kind == "J1" else 1)
    before = snapshot(connection)
    credentials(client, False)
    replay = client.post(f"/api/claims/{claim_id}/technical-retries", json=command)
    assert replay.status_code == 200 and replay.json()["replayed"]
    assert replay.json()["progression"]["recorded_outcome"]["outcome"] == "PROCESSABLE"
    assert snapshot(connection) == before
    stale = {**command, "plan": asdict(plan())}
    assert (
        client.post(f"/api/claims/{claim_id}/technical-retries", json=stale).status_code
        == 409
    )


def test_diagnostic_only_configuration_preserves_exact_decision_and_consumption(
    client, connection, provider, monkeypatch
):
    def fail(settings):
        raise ProviderConfigurationError("private diagnostic detail")

    monkeypatch.setattr(diagnostic_runtime, "JevProvider", fail)
    command = initial()
    result = client.post("/api/claims", json=command)
    assert result.status_code == 201, result.text
    body = result.json()
    assert body["current_claim"]["anchor"]["status"] == "PROCESSABLE"
    assert (
        body["progression"]["recorded_outcome"]["operation_id"]
        == command["plan"]["final_operation_id"]
    )
    assert (
        body["progression"]["diagnostic_configuration_issue"]["code"]
        == "PROVIDER_CONFIGURATION_REQUIRED"
    )
    assert "private diagnostic detail" not in result.text
    assert (
        connection.execute(
            "SELECT count(*) FROM evaluations WHERE question_kind='J3'"
        ).fetchone()[0]
        == 0
    )
    allowance = client.get(
        "/api/allowances", params={"employee_id": "emp-1", "invoice_date": "2026-10-01"}
    ).json()
    assert allowance["items"][0]["consumed"] == "1000.00"
    assert client.post("/api/claims", json=command).json()["progression"] is None
    # An unrelated earlier decision cannot absorb a configuration exception.
    monkeypatch.setattr(semantic_runtime, "JevProvider", fail)
    result = client.post(
        "/api/claims", json=initial(raw_input=payload(invoice_number="other"))
    )
    assert result.status_code == 503, result.text
    assert result.json()["current_claim"]["anchor"]["status"] is None
    assert result.json()["progression"] is None


def test_missing_target_wrong_anchor_and_unexpected_errors_are_safe(
    client, connection, monkeypatch
):
    claim_id, view = seed(connection, client)
    command = {"operation_id": str(uuid4()), "target": view["anchor"]}
    missing = {**command, "target": {**view["anchor"], "claim_id": "absent"}}
    assert (
        client.post("/api/claims/absent/cancellations", json=missing).status_code == 404
    )
    wrong = {**command, "target": {**view["anchor"], "revision_id": "wrong"}}
    assert (
        client.post(f"/api/claims/{claim_id}/cancellations", json=wrong).status_code
        == 409
    )
    mismatch = {**command, "target": {**view["anchor"], "claim_id": "other"}}
    assert (
        client.post(f"/api/claims/{claim_id}/cancellations", json=mismatch).status_code
        == 422
    )

    def broken(*args, **kwargs):
        raise ValueError("secret programming failure")

    monkeypatch.setattr(api_commands, "admit_initial_claim", broken)
    client._transport.raise_server_exceptions = False
    result = client.post("/api/claims", json=initial())
    assert result.status_code == 500 and "secret" not in result.text


@pytest.mark.parametrize("mode", ["failure", "stale", "incomplete"])
def test_retry_replay_classifies_saved_outcome_and_never_resumes(
    client,
    connection,
    provider,
    mode,
):
    provider.respond = staticmethod(
        lambda request: ProviderResult(failure_code="TIMEOUT")
    )
    created = client.post("/api/claims", json=initial()).json()
    view = created["current_claim"]
    claim_id = view["anchor"]["claim_id"]
    descriptor = view["technical_retry"]
    command = {
        "admission_operation_id": descriptor["admission_operation_id"],
        "target": descriptor["target"],
        "plan": asdict(plan()),
        "retry": {
            "question_kind": "J1",
            "failed_evaluation_id": descriptor["failed_evaluation_id"],
        },
    }
    if mode == "stale":
        # The callback executes in the worker, so use a worker-owned connection.
        def worker_cancel(request):
            with connect_database(client.app.state.runtime.database_path) as worker:
                with write_transaction(worker):
                    cancel_claim(
                        worker,
                        claim_id=claim_id,
                        operation_id=str(uuid4()),
                        expected_status=view["anchor"]["status"],
                        expected_evidence_version=view["anchor"]["evidence_version"],
                        expected_state_version=view["anchor"]["state_version"],
                        occurred_at=NOW + timedelta(seconds=400),
                    )
            return ProviderResult(failure_code="TIMEOUT")

        provider.respond = staticmethod(worker_cancel)
    elif mode == "incomplete":
        with write_transaction(connection):
            admitted = admit_semantic_execution(
                connection,
                evaluation_id=command["plan"]["j1"]["evaluation_id"],
                evaluation_run_id=command["plan"]["evaluation_run_id"],
                target=api_commands.AnchorView(**command["target"]).to_domain(),
                question_kind="J1",
                settings=client.app.state.runtime.settings,
                admitted_at=NOW + timedelta(seconds=400),
                retry_evaluation_id=descriptor["failed_evaluation_id"],
            )
            assert admitted.admission is not None
    expected = 409 if mode == "stale" else 200
    result = client.post(f"/api/claims/{claim_id}/technical-retries", json=command)
    assert result.status_code == expected, result.text
    assert (
        result.json()["progression"]["stop"]
        == {
            "failure": "TECHNICAL_FAILURE",
            "stale": "STALE",
            "incomplete": "INCOMPLETE_ATTEMPT",
        }[mode]
    )
    calls = len(provider.calls)
    before = snapshot(connection)
    credentials(client, False)
    replay = client.post(f"/api/claims/{claim_id}/technical-retries", json=command)
    assert replay.status_code == expected and replay.json()["replayed"]
    assert snapshot(connection) == before and len(provider.calls) == calls


@pytest.mark.parametrize(
    "interruption", ["j1_handoff", "j2_incomplete", "j2_captured", "j2_handoff"]
)
def test_downstream_retry_interruptions_remain_incomplete_on_http_replay(
    client,
    connection,
    provider,
    monkeypatch,
    interruption,
):
    provider.respond = staticmethod(
        lambda request: ProviderResult(failure_code="TIMEOUT")
    )
    view = client.post("/api/claims", json=initial()).json()["current_claim"]
    descriptor = view["technical_retry"]
    claim_id = view["anchor"]["claim_id"]
    command = {
        "admission_operation_id": descriptor["admission_operation_id"],
        "target": descriptor["target"],
        "plan": asdict(plan()),
        "retry": {
            "question_kind": "J1",
            "failed_evaluation_id": descriptor["failed_evaluation_id"],
        },
    }
    provider.respond = staticmethod(
        lambda request: ProviderResult(response_json=response(request))
    )

    def interrupted(*args, **kwargs):
        raise RuntimeError("interrupted command")

    with monkeypatch.context() as patch:
        if interruption == "j1_handoff":
            execute = claim_orchestration.execute_semantic_attempt

            def before_j2(*args, **kwargs):
                if kwargs["question_kind"] == "J2":
                    interrupted()
                return execute(*args, **kwargs)

            patch.setattr(claim_orchestration, "execute_semantic_attempt", before_j2)
        elif interruption == "j2_incomplete":

            def provider_interruption(request):
                if request.question_kind == "J2":
                    interrupted()
                return ProviderResult(response_json=response(request))

            patch.setattr(provider, "respond", staticmethod(provider_interruption))
        elif interruption == "j2_captured":
            apply = claim_orchestration.j2.apply_j2_outcome

            def rollback_application(*args, **kwargs):
                apply(*args, **kwargs)
                interrupted()

            patch.setattr(
                claim_orchestration.j2, "apply_j2_outcome", rollback_application
            )
        else:
            patch.setattr(claim_orchestration, "finalize_claim", interrupted)
        client._transport.raise_server_exceptions = False
        result = client.post(f"/api/claims/{claim_id}/technical-retries", json=command)
        client._transport.raise_server_exceptions = True
        assert result.status_code == 500

    before = snapshot(connection)
    calls = len(provider.calls)
    credentials(client, False)
    result = client.post(f"/api/claims/{claim_id}/technical-retries", json=command)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["replayed"]
    progression = body["progression"]
    assert progression["stop"] == "INCOMPLETE_ATTEMPT"
    # A saved handoff is explicitly a stage result, never a completed decision.
    assert progression["recorded_outcome"]["outcome"] == "HANDOFF"
    stages = progression["stages"]
    assert stages[0]["application_outcome"] == "HANDOFF"
    if interruption == "j1_handoff":
        assert len(stages) == 1
    else:
        assert stages[1]["completion"] == (
            "INCOMPLETE" if interruption == "j2_incomplete" else "CAPTURED"
        )
        assert stages[1]["application_outcome"] == (
            "HANDOFF" if interruption == "j2_handoff" else None
        )
    assert snapshot(connection) == before and len(provider.calls) == calls
    assert provider.diagnostic.calls == []


@pytest.mark.parametrize("kind", ["revision", "cancellation", "inability"])
def test_absent_target_version_is_durably_stale_and_replays_after_version_exists(
    client,
    connection,
    provider,
    kind,
):
    claim_id, view = seed(connection, client)
    credentials(client, False)
    target = {
        **view["anchor"],
        "evidence_version": view["anchor"]["evidence_version"] + 1,
    }
    if kind == "revision":
        command = revision(view, target=target)
        endpoint = "revisions"
        operation_id = command["admission_operation_id"]
    else:
        command = {"operation_id": str(uuid4()), "target": target}
        endpoint = "cancellations" if kind == "cancellation" else "component-inability"
        operation_id = command["operation_id"]
        if kind == "inability":
            command.update(
                context_event_id=view["context"]["event_id"], kind="INSEPARABLE_BUNDLE"
            )
    url = f"/api/claims/{claim_id}/{endpoint}"
    result = client.post(url, json=command)
    assert result.status_code == 409, result.text
    body = result.json()
    assert body["command_result"]["outcome"] == "STALE"
    assert body["command_result"]["event_id"] == operation_id
    assert not body["replayed"] and body["current_claim"] == view
    assert (
        connection.execute(
            "SELECT count(*) FROM claim_events WHERE event_id=?", (operation_id,)
        ).fetchone()[0]
        == 1
    )
    if kind == "revision":
        attempted = body["command_result"]["attempted_revision_id"]
        assert connection.execute(
            "SELECT disposition, raw_evidence_json FROM claim_revisions WHERE revision_id=?",
            (attempted,),
        ).fetchone() == ("STALE", encode_raw_evidence(command["raw_input"]))
    # Make the formerly absent version real, with a different server revision ID.
    correction = revision(
        view, raw_input={**view["evidence"], "requested_reimbursement": "900"}
    )
    advanced = client.post(f"/api/claims/{claim_id}/revisions", json=correction)
    assert advanced.status_code == 200, advanced.text
    assert (
        advanced.json()["current_claim"]["anchor"]["evidence_version"]
        == target["evidence_version"]
    )
    before = snapshot(connection)
    replay = client.post(url, json=command)
    assert replay.status_code == 409, replay.text
    assert replay.json()["replayed"]
    assert replay.json()["command_result"] == body["command_result"]
    assert snapshot(connection) == before and provider.calls == []


@pytest.mark.parametrize("kind", ["revision", "cancellation", "inability"])
def test_contradictory_revision_identity_uses_the_operation_anchor_contract(
    client,
    connection,
    provider,
    kind,
):
    claim_id, view = seed(connection, client)
    credentials(client, False)
    target = {**view["anchor"], "revision_id": "contradictory-revision"}
    if kind == "revision":
        command = revision(view, target=target)
        endpoint = "revisions"
    else:
        command = {"operation_id": str(uuid4()), "target": target}
        endpoint = "cancellations" if kind == "cancellation" else "component-inability"
        if kind == "inability":
            command.update(
                context_event_id=view["context"]["event_id"], kind="INSEPARABLE_BUNDLE"
            )
    before = snapshot(connection)
    url = f"/api/claims/{claim_id}/{endpoint}"
    result = client.post(url, json=command)
    assert result.status_code == 409, result.text
    if kind == "inability":
        # This public operation persists the complete target. A different
        # revision ID is itself a durable STALE observation, not adapter metadata.
        assert result.json()["command_result"]["outcome"] == "STALE"
        assert result.json()["current_claim"] == view
        recorded = snapshot(connection)
        replay = client.post(url, json=command)
        assert replay.status_code == 409 and replay.json()["replayed"]
        assert snapshot(connection) == recorded
        changed = {**command, "target": view["anchor"]}
        conflict = client.post(url, json=changed)
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "COMMAND_IDENTITY_CONFLICT"
    else:
        # These operations accept status/version guards only. Their redundant
        # HTTP revision assertion must not silently authorize a mutation.
        assert result.json()["error"]["code"] == "COMMAND_IDENTITY_CONFLICT"
        assert snapshot(connection) == before
    assert provider.calls == []
