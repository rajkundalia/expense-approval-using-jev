"""HTTP reads use real local producers and never prepare a provider."""

import sqlite3
from dataclasses import asdict
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from threading import get_ident
from uuid import uuid4

import pytest
import test_employee_actions as employee_fixtures
import test_final_processing as final_fixtures
import test_j1_application as j1
import test_j2_application as j2
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_claim_orchestration import plan, semantic_response
from test_claim_orchestration_retry import failed_context
from test_revision_context import NOW
from test_semantic_prerequisite_reader import admit

from expense_approval import api, api_reads
from expense_approval.api_models import AnchorView, ExecutionPlanView, decimal_text
from expense_approval.claim_changes import cancel_claim
from expense_approval.claim_store import list_employee_claims
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_context import (
    read_active_revision_context,
    read_current_revision_context,
)


@pytest.fixture(autouse=True)
def no_provider(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Startup and HTTP reads must not construct providers.")

    monkeypatch.setattr("expense_approval.semantic_provider.TypeSafeClient", forbidden)
    monkeypatch.setattr("expense_approval.semantic_runtime.JevProvider", forbidden)
    monkeypatch.setattr("expense_approval.diagnostic_runtime.JevProvider", forbidden)


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "api.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as connection:
        yield connection


@pytest.fixture
def client(path):
    with TestClient(
        api.create_app(database_path=path, environment={}),
    ) as client:
        yield client


def actions(body):
    return {action["action"]: action for action in body["actions"]}


def test_factory_has_no_database_side_effect_and_startup_needs_no_key(tmp_path):
    path = tmp_path / "new.sqlite3"
    app = api.create_app(database_path=path, environment={})
    assert not path.exists()
    with TestClient(app) as client:
        assert path.exists()
        assert app.state.runtime.settings.openrouter_api_key is None
        assert (
            client.get("/api/claims", params={"employee_id": "emp-1"}).json()["items"]
            == []
        )
        assert set(app.openapi()["paths"]) == {
            "/api/claims",
            "/api/claims/{claim_id}",
            "/api/allowances",
            "/api/claims/{claim_id}/revisions",
            "/api/claims/{claim_id}/component-inability",
            "/api/claims/{claim_id}/cancellations",
            "/api/claims/{claim_id}/technical-retries",
            "/api/claims/{claim_id}/history",
            "/api/claims/{claim_id}/decision-details",
        }
    with connect_database(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2


def test_explicit_dotenv_environment_precedence_and_no_implicit_search(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    file_database = tmp_path / "file.sqlite3"
    env_file.write_text(
        f"OPENROUTER_API_KEY=synthetic-file-key\nJEV_MIN_CONFIDENCE=0.8\n"
        f"JEV_MIN_PROBABILITY_MARGIN=0.4\nJEV_DATABASE_PATH={file_database.as_posix()}\n",
        encoding="utf-8",
    )
    with TestClient(api.create_app(environment={})) as client:
        assert client.app.state.runtime.settings.openrouter_api_key is None
        assert not file_database.exists()
    process_database = tmp_path / "process.sqlite3"
    app = api.create_app(
        environment={
            "JEV_ENV_FILE": str(env_file),
            "OPENROUTER_API_KEY": "synthetic-process-key",
            "JEV_MIN_CONFIDENCE": "0.75",
            "JEV_DATABASE_PATH": str(process_database),
        }
    )
    with TestClient(app) as client:
        runtime = app.state.runtime
        assert runtime.database_path == process_database
        assert (
            runtime.settings.openrouter_api_key.get_secret_value()
            == "synthetic-process-key"
        )
        assert runtime.settings.jev_min_confidence == 0.75
        assert runtime.settings.jev_min_probability_margin == 0.4
        assert (
            "synthetic-"
            not in client.get("/api/claims", params={"employee_id": "emp-1"}).text
        )
        assert not file_database.exists()


def test_bad_configuration_is_safe_and_does_not_create_database(tmp_path):
    path = tmp_path / "not-created.sqlite3"
    secret = "synthetic-secret-in-invalid-setting"
    app = api.create_app(database_path=path, environment={"JEV_MIN_CONFIDENCE": secret})
    with pytest.raises(api.ApiStartupError) as caught, TestClient(app):
        pass
    assert secret not in str(caught.value)
    assert not path.exists()


def test_startup_rejects_v1_without_automatic_migration(tmp_path):
    path = tmp_path / "v1.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(
            Path("expense_approval/schema_v1.sql").read_text(encoding="utf-8")
        )
        connection.execute("PRAGMA user_version=1")
        before = list(connection.iterdump())
    with (
        pytest.raises(api.ApiStartupError),
        TestClient(api.create_app(database_path=path, environment={})),
    ):
        pass
    with sqlite3.connect(path) as connection:
        assert list(connection.iterdump()) == before


def test_employee_listing_is_normalized_paginated_and_includes_terminal_claims(
    connection, client
):
    initial = admit(connection, invoice_number="first", employee_id=" EMP-1 ")
    question, accepted = semantic_response(connection)
    # Cancel the accepted editable response through the real public operation.
    with write_transaction(connection):
        cancel_claim(
            connection,
            claim_id=accepted.claim_id,
            operation_id=str(uuid4()),
            expected_status=accepted.after.anchor.status,
            expected_evidence_version=accepted.after.anchor.evidence_version,
            expected_state_version=accepted.after.anchor.state_version,
            occurred_at=NOW,
        )
    outsider = admit(connection, invoice_number="other", employee_id="emp-2")
    seen = []
    offset = 0
    while True:
        response = client.get(
            "/api/claims",
            params={"employee_id": " eMp-1 ", "limit": 1, "offset": offset},
        )
        assert response.status_code == 200
        body = response.json()
        seen.extend(body["items"])
        if body["next_offset"] is None:
            break
        offset = body["next_offset"]
    assert {item["anchor"]["claim_id"] for item in seen} == {
        initial.claim_id,
        accepted.claim_id,
    }
    assert outsider.claim_id not in str(seen)
    assert {item["anchor"]["status"] for item in seen} == {None, "CANCELLED"}
    assert (
        client.get("/api/claims", params={"employee_id": "nobody"}).json()["items"]
        == []
    )
    with write_transaction(connection):
        expected = sorted(
            seen, key=lambda item: (item["submitted_at"], item["anchor"]["claim_id"])
        )
        assert seen == expected
        page = list_employee_claims(connection, employee_id="EMP-1", limit=1)
        assert page.next_offset == 1


def test_current_question_and_counted_action_are_server_projected(connection, client):
    source = j2.captured(connection)
    with write_transaction(connection):
        question = j2.apply(connection, source).record
    body = client.get(f"/api/claims/{source.assessment.target_anchor.claim_id}").json()
    assert body["anchor"] == asdict(question.after.anchor)
    assert body["evidence"]["invoice_item_name"] == "Running shoes"
    assert body["evidence"]["invoice_item_amount"] == "1200.00"
    assert body["requested_reimbursement"] == "1000.00"
    assert body["context"]["event_id"] == question.issued_context_event_id
    obligation = body["context"]["obligation"]
    assert obligation["question_event_id"] == question.issued_question.event_id
    assert obligation["question_text"] == question.issued_question.text
    assert body["context"]["last_semantic_decision_attribution"] == "CURRENT"
    available = actions(body)
    assert available["SEMANTIC_RESPONSE"]["available"]
    assert available["ORDINARY_CORRECTION"]["requires_candidate_validation"]
    assert not available["CATEGORY_RESPONSE"]["available"]
    assert not available["TECHNICAL_RETRY"]["available"]
    assert body["counters"]["semantic_responses"] == {"used": 0, "limit": 2}
    assert body["technical_retry"] is None


def test_carried_semantic_reference_is_historical_and_response_cannot_be_recounted(
    connection, client
):
    question, accepted = semantic_response(connection)
    body = client.get(f"/api/claims/{accepted.claim_id}").json()
    assert body["context"]["event_id"] == accepted.event_id
    assert body["context"]["obligation"] is None
    assert (
        body["context"]["last_semantic_decision_event_id"]
        == question.record.issued_context_event_id
    )
    assert (
        body["context"]["last_semantic_decision_attribution"] == "HISTORICAL_EVIDENCE"
    )
    assert body["counters"]["semantic_responses"]["used"] == 1
    assert not actions(body)["SEMANTIC_RESPONSE"]["available"]
    assert actions(body)["ORDINARY_CORRECTION"]["available"]


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_named_retry_uses_authoritative_failure_and_source_admission(
    connection, client, kind
):
    failed, referral, admission_id = failed_context(connection, kind)
    body = client.get(f"/api/claims/{referral.record.after.anchor.claim_id}").json()
    retry = body["technical_retry"]
    assert retry["failed_evaluation_id"] == failed.evaluation_id
    assert retry["admission_operation_id"] == admission_id
    assert retry["target"] == asdict(referral.record.after.anchor)
    assert retry["question_kind"] == kind
    assert retry["applicability"] == "ELIGIBLE"
    assert retry["failure_reason"] == "TIMEOUT"
    assert retry["min_confidence"] == "0.7"
    assert retry["min_probability_margin"] == "0.3"
    assert actions(body)["TECHNICAL_RETRY"]["available"]
    assert (
        body["benefits_team_guidance"] == "Please get in touch with the Benefits Team."
    )


def test_inability_reference_survives_preserving_correction_without_enabling_retry(
    connection, client
):
    event, context = employee_fixtures.issued(connection)
    before = client.get(f"/api/claims/{context.state.anchor.claim_id}").json()
    assert actions(before)["RELIABLE_ITEM_RESPONSE"]["available"]
    assert not actions(before)["SEMANTIC_RESPONSE"]["available"]
    with write_transaction(connection):
        report = employee_fixtures.report(connection, event, context).record
        corrected, current = employee_fixtures.revise(
            connection,
            report.issued_context_event_id,
            report.context_after,
            fields={"invoice_item_amount": "1100"},
            occurred_at=NOW,
        )
    body = client.get(f"/api/claims/{corrected.claim_id}").json()
    assert (
        body["context"]["active_inability_operation_id"] == report.command.operation_id
    )
    assert body["context"]["event_id"] == corrected.event_id
    assert (
        body["benefits_team_guidance"] == "Please get in touch with the Benefits Team."
    )
    assert actions(body)["ORDINARY_CORRECTION"]["available"]
    assert actions(body)["CANCELLATION"]["available"]
    assert not actions(body)["TECHNICAL_RETRY"]["available"]


def test_processable_is_locked_and_allowance_is_exact_and_invoice_period_bound(
    connection, client
):
    final = final_fixtures.finalize(
        connection, final_fixtures.handoff(connection)
    ).record
    claim = client.get(f"/api/claims/{final.after.anchor.claim_id}").json()
    assert claim["anchor"]["status"] == "PROCESSABLE"
    assert "not made a payment" in claim["message"]
    assert not any(action["available"] for action in claim["actions"])
    response = client.get(
        "/api/allowances",
        params={"employee_id": " EMP-1 ", "invoice_date": "2026-10-01"},
    )
    assert response.status_code == 200
    body = response.json()
    by_category = {item["category"]: item for item in body["items"]}
    assert by_category["WELLNESS"] == {
        "category": "WELLNESS",
        "period_kind": "ANNUAL",
        "year": 2026,
        "month": None,
        "cap": "30000.00",
        "consumed": "1000.00",
        "remaining": "29000.00",
    }
    assert by_category["BROADBAND"]["month"] == 10
    assert by_category["BUSINESS_HOTEL"] == {
        "category": "BUSINESS_HOTEL",
        "period_kind": None,
        "year": None,
        "month": None,
        "cap": None,
        "consumed": None,
        "remaining": None,
    }
    next_year = client.get(
        "/api/allowances", params={"employee_id": "emp-1", "invoice_date": "2027-01-01"}
    ).json()
    assert next_year["items"][0]["consumed"] == "0.00"
    other = client.get(
        "/api/allowances", params={"employee_id": "emp-2", "invoice_date": "2026-10-01"}
    ).json()
    assert other["items"][0]["consumed"] == "0.00"
    assert body["currency"] == "INR" and body["reservation"] is False


def test_monthly_consumption_does_not_leak_into_another_invoice_month(
    connection, client
):
    initial = admit(
        connection, reimbursement_category="BROADBAND", invoice_item_name="Home fiber"
    )
    j1.captured(connection, existing_claim_id=initial.claim_id, label="BROADBAND")
    source = j2.captured(connection, claim_id=initial.claim_id, label="SUPPORTED")
    with write_transaction(connection):
        handoff = j2.apply(connection, source).record
    final_fixtures.finalize(connection, handoff)
    october = client.get(
        "/api/allowances",
        params={
            "employee_id": "emp-1",
            "invoice_date": "2026-10-31",
        },
    ).json()
    november = client.get(
        "/api/allowances",
        params={
            "employee_id": "emp-1",
            "invoice_date": "2026-11-01",
        },
    ).json()
    assert october["items"][2]["consumed"] == "1000.00"
    assert october["items"][2]["remaining"] == "2000.00"
    assert november["items"][2]["consumed"] == "0.00"


def test_current_context_discovery_preserves_assertion_contract(connection):
    source = j2.captured(connection)
    with write_transaction(connection):
        result = j2.apply(connection, source).record
    with write_transaction(connection):
        discovered = read_current_revision_context(
            connection, claim_id=result.after.anchor.claim_id
        )
        assert discovered.context == result.context_after.context
        assert discovered.event_id == result.issued_context_event_id
        mismatch = read_active_revision_context(
            connection,
            claim_id=result.after.anchor.claim_id,
            context_event_id=str(uuid4()),
        )
        assert mismatch.context == discovered.context
        assert mismatch.reason_code.value == "CONTEXT_MISMATCH"
    with pytest.raises(ValueError, match="snapshot"):
        read_current_revision_context(connection, claim_id=result.after.anchor.claim_id)


def test_worker_owns_connection_and_get_uses_one_snapshot(
    path, connection, client, monkeypatch
):
    connection.execute("PRAGMA journal_mode=WAL")
    source = j2.captured(connection)
    with write_transaction(connection):
        question = j2.apply(connection, source).record
    original = api_reads.read_current_revision_context
    observed = []

    def discover(reader, **kwargs):
        assert reader.in_transaction
        if not observed:
            target = question.after.anchor
            with connect_database(path) as other, write_transaction(other):
                cancel_claim(
                    other,
                    claim_id=target.claim_id,
                    operation_id=str(uuid4()),
                    expected_status=target.status,
                    expected_evidence_version=target.evidence_version,
                    expected_state_version=target.state_version,
                    occurred_at=NOW,
                )
        observed.append((get_ident(), reader.total_changes))
        return original(reader, **kwargs)

    monkeypatch.setattr(api_reads, "read_current_revision_context", discover)
    body = client.get(f"/api/claims/{question.after.anchor.claim_id}").json()
    assert body["anchor"]["status"] == "NEED_INFO"
    assert body["context"]["event_id"] == question.issued_context_event_id
    assert all(thread != get_ident() and changes == 0 for thread, changes in observed)
    newer = client.get(f"/api/claims/{question.after.anchor.claim_id}").json()
    assert newer["anchor"]["status"] == "CANCELLED"
    assert not any(action["available"] for action in newer["actions"])


def test_safe_errors_do_not_echo_inputs_or_internal_exceptions(
    path, connection, client, monkeypatch
):
    secret = "synthetic-do-not-echo"
    response = client.get(
        "/api/allowances", params={"employee_id": "emp-1", "invoice_date": secret}
    )
    assert response.status_code == 422 and secret not in response.text
    assert (
        client.get(
            "/api/allowances",
            params={
                "employee_id": "emp-1",
                "invoice_date": "1793404800",
            },
        ).status_code
        == 422
    )
    assert client.get("/api/claims/missing").status_code == 404
    assert client.get("/api/claims", params={"employee_id": " "}).status_code == 422
    assert (
        client.get(
            "/api/claims", params={"employee_id": "emp-1", "limit": 101}
        ).status_code
        == 422
    )
    accepted = admit(connection)

    def fail(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(api_reads, "current_claim", fail)
    with TestClient(
        api.create_app(database_path=path, environment={}),
        raise_server_exceptions=False,
    ) as handled:
        response = handled.get(f"/api/claims/{accepted.claim_id}")
    assert response.status_code == 500 and secret not in response.text
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"


def test_shared_identifier_and_exact_numeric_contracts():
    domain = plan()
    assert ExecutionPlanView.model_validate(asdict(domain)).to_domain() == domain
    wrong = asdict(domain)
    wrong["j2"]["application_operation_id"] = wrong["j1"]["application_operation_id"]
    with pytest.raises(ValidationError):
        ExecutionPlanView.model_validate(wrong)
    with pytest.raises(ValidationError):
        AnchorView(
            claim_id="claim",
            revision_id="revision",
            status=None,
            evidence_version=True,
            state_version=1,
        )
    with localcontext() as context:
        context.prec = 2
        assert decimal_text(Decimal("123456789.01")) == "123456789.01"
        assert decimal_text(Fraction(73, 100)) == "0.73"
