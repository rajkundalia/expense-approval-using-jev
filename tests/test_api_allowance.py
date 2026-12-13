"""Recorded financial explanations through real producers; no live providers."""

from dataclasses import asdict, replace
from decimal import Decimal

import pytest
import test_api_commands as commands
import test_j1_application as j1
import test_j2_application as j2
from fastapi.testclient import TestClient
from test_claim_orchestration_retry import failed_context
from test_j1_application_execution import apply as apply_j1
from test_j1_application_execution import consume
from test_revision_context import NOW, payload
from test_semantic_prerequisite_reader import change_event, snapshot
from test_semantic_prerequisite_retry import response

from expense_approval import api_allowance, api_commands, api_history, claim_store
from expense_approval.api_history_models import OperationHistoryView
from expense_approval.api_models import AnchorView
from expense_approval.claim_changes import MalformedOperationReceipt
from expense_approval.claim_store import list_claim_events
from expense_approval.database import connect_database, write_transaction
from expense_approval.initial_admission import _read_initial_receipt
from expense_approval.semantic_provider import ProviderResult

path = commands.path
connection = commands.connection
provider = commands.provider
client = commands.client


def surfaces(client, claim_id, message):
    current = commands.current(client, claim_id)
    assert current["message"] == message
    for endpoint in ("history", "decision-details"):
        result = client.get(f"/api/claims/{claim_id}/{endpoint}")
        assert result.status_code == 200, result.text
        body = result.json()
        operations = [op for op in body["operations"] if op["message"] == message]
        assert len(operations) == 1
        if endpoint == "decision-details":
            assert body["message"] == message
            assert body["current_decision"]["message"] == message
            assert body["current_state_producer"]["message"] == message
    return current


def initial_restriction(client):
    command = commands.initial(
        raw_input=payload(
            invoice_item_amount="35000.010", requested_reimbursement="35000.010"
        )
    )
    result = client.post("/api/claims", json=command)
    assert result.status_code == 201, result.text
    body = result.json()
    message = body["command_result"]["allowance_restriction_message"]
    assert "INR 35000.010" in message and "INR 30000" in message
    assert "WELLNESS (ANNUAL 2026)" in message
    return command, body, message


def test_initial_saved_amounts_survive_consumption_and_exact_replay(
    client, connection, monkeypatch
):
    command, body, message = initial_restriction(client)
    claim_id = body["current_claim"]["anchor"]["claim_id"]
    surfaces(client, claim_id, message)
    consume(connection)

    def forbidden_balance(*args, **kwargs):
        raise AssertionError(
            "Saved restriction presentation must not read a fresh balance."
        )

    monkeypatch.setattr(
        "expense_approval.api_reads.read_consumed_allowance", forbidden_balance
    )
    monkeypatch.setattr(
        "expense_approval.candidate_allowance.read_consumed_allowance",
        forbidden_balance,
    )
    before = snapshot(connection)
    replay = client.post("/api/claims", json=command).json()
    assert replay["replayed"] and replay["progression"] is None
    assert replay["command_result"] == body["command_result"]
    surfaces(client, claim_id, message)
    assert snapshot(connection) == before


@pytest.mark.parametrize(
    "scenario", ["ordinary", "uncertain", "mixed", "category", "semantic"]
)
def test_revision_attempted_scope_and_all_actions_preserve_accepted_evidence(
    client, connection, scenario
):
    if scenario in ("ordinary", "semantic"):
        claim_id, view = commands.seed(connection, client)
    else:
        source = j1.captured(
            connection,
            label={
                "ordinary": "MIXED_ITEMS",
                "uncertain": "WELLNESS",
                "mixed": "MIXED_ITEMS",
                "category": "SMARTPHONE",
            }[scenario],
            reliable=scenario != "uncertain",
        )
        with write_transaction(connection):
            applied = apply_j1(connection, source).record
        claim_id = applied.after.anchor.claim_id
        view = commands.current(client, claim_id)
    action = {
        "ordinary": "ORDINARY_CORRECTION",
        "uncertain": "UNCERTAIN_ITEM_RESPONSE",
        "mixed": "RELIABLE_ITEM_RESPONSE",
        "category": "CATEGORY_RESPONSE",
        "semantic": "SEMANTIC_RESPONSE",
    }[scenario]
    command = commands.revision(
        view,
        action=action,
        raw_input={
            **view["evidence"],
            "requested_reimbursement": "3500.01",
            "invoice_item_amount": "4000.00",
            "reimbursement_category": "BROADBAND",
            "invoice_date": "2026-09-01",
        },
    )
    result = client.post(f"/api/claims/{claim_id}/revisions", json=command)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["command_result"]["outcome"] == "POLICY_RESTRICTION"
    message = body["command_result"]["allowance_restriction_message"]
    assert (
        "attempted revision" in message and "accepted evidence is preserved" in message
    )
    assert "INR 3500.01" in message and "INR 3000" in message
    assert "BROADBAND (MONTHLY 2026-09)" in message
    current = surfaces(client, claim_id, message)
    assert (
        current["evidence"] == view["evidence"]
        and current["counters"] == view["counters"]
    )
    replay = client.post(f"/api/claims/{claim_id}/revisions", json=command).json()
    assert replay["replayed"] and replay["progression"] is None
    assert replay["command_result"] == body["command_result"]


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_preexecution_named_retry_projection_and_replay(client, connection, kind):
    failed, referral, admission_id = failed_context(connection, kind)
    target = referral.record.after.anchor
    consume(connection)
    command = dict(
        admission_operation_id=admission_id,
        target=asdict(target),
        retry=dict(question_kind=kind, failed_evaluation_id=failed.evaluation_id),
        plan=asdict(commands.plan()),
    )
    result = client.post(
        f"/api/claims/{target.claim_id}/technical-retries", json=command
    )
    assert result.status_code == 200, result.text
    body = result.json()
    recorded = body["progression"]["recorded_outcome"]
    assert recorded["reason_code"] == "PRE_EXECUTION_ALLOWANCE_EXCEEDED"
    message = recorded["allowance_restriction_message"]
    assert "INR 1000" in message and "INR 0.00" in message
    surfaces(client, target.claim_id, message)
    replay = client.post(
        f"/api/claims/{target.claim_id}/technical-retries", json=command
    ).json()
    assert replay["replayed"]
    assert replay["progression"]["recorded_outcome"] == recorded


def test_final_recheck_and_admission_only_replay(client, path, provider):
    def respond(request):
        if request.question_kind == "J2":
            with connect_database(path) as c:
                consume(c)
        return ProviderResult(response_json=response(request))

    provider.respond = staticmethod(respond)
    command = commands.initial()
    result = client.post("/api/claims", json=command)
    assert result.status_code == 201, result.text
    body = result.json()
    assert body["command_result"]["outcome"] == "ADMITTED"
    assert body["command_result"]["allowance_restriction_message"] is None
    recorded = body["progression"]["recorded_outcome"]
    assert recorded["reason_code"] == "FINAL_ALLOWANCE_EXCEEDED"
    message = recorded["allowance_restriction_message"]
    claim_id = body["current_claim"]["anchor"]["claim_id"]
    surfaces(client, claim_id, message)
    replay = client.post("/api/claims", json=command).json()
    assert replay["replayed"] and replay["progression"] is None
    assert replay["command_result"] == body["command_result"]
    assert replay["current_claim"]["message"] == message


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_semantic_restrictions_never_gain_financial_messages(client, connection, kind):
    if kind == "J1":
        source = j1.captured(connection, label="OTHER")
        with write_transaction(connection):
            record = apply_j1(connection, source).record
    else:
        source = j2.captured(connection, label="UNRELATED")
        with write_transaction(connection):
            record = j2.apply(connection, source).record
    assert api_allowance.restriction_message(record) is None
    assert api_commands._record_view(record).allowance_restriction_message is None
    current = commands.current(client, record.after.anchor.claim_id)
    assert "allowance" not in current["message"]


def test_invalid_duplicate_stale_and_processable_have_no_financial_explanation(
    client, connection
):
    invalid = client.post("/api/claims", json=commands.initial(raw_input={})).json()
    assert invalid["command_result"]["allowance_restriction_message"] is None
    command = commands.initial()
    successful = client.post("/api/claims", json=command).json()
    assert (
        successful["progression"]["recorded_outcome"]["allowance_restriction_message"]
        is None
    )
    duplicate = client.post("/api/claims", json=commands.initial()).json()
    assert duplicate["command_result"]["outcome"] == "DUPLICATE_CONFLICT"
    assert duplicate["command_result"]["allowance_restriction_message"] is None
    claim_id, view = commands.seed(connection, client)
    stale = commands.revision(view)
    stale["target"]["state_version"] += 1
    body = client.post(f"/api/claims/{claim_id}/revisions", json=stale).json()
    assert body["command_result"]["outcome"] == "STALE"
    assert body["command_result"]["allowance_restriction_message"] is None


@pytest.mark.parametrize("damage", ["missing", "amount", "period"])
def test_malformed_saved_assessment_preserves_safe_http_error(
    client, connection, damage
):
    _, body, _ = initial_restriction(client)
    identifier = body["command_result"]["event_id"]

    def mutate(node):
        assessment = node["result"]["allowance"]
        if damage == "missing":
            node["result"]["allowance"] = None
        elif damage == "amount":
            assessment["requested"] = "1"
        else:
            assessment["period"]["year"] = 2025

    with write_transaction(connection):
        change_event(connection, identifier, mutate)
    claim_id = body["current_claim"]["anchor"]["claim_id"]
    with pytest.raises(MalformedOperationReceipt):
        with write_transaction(connection):
            api_history.history(connection, claim_id=claim_id)
    # Reuse the outer client's running lifespan. Restarting it would correctly
    # reject the corruption fixture's deliberately dropped immutable trigger.
    safe = TestClient(client.app, raise_server_exceptions=False)
    try:
        for suffix in ("", "/history", "/decision-details"):
            response = safe.get(f"/api/claims/{claim_id}{suffix}")
            assert response.status_code == 500
            assert response.json() == {
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "The request could not be completed.",
                }
            }
    finally:
        safe.close()


def test_unsupported_and_missing_current_source_expose_no_amounts(client, connection):
    _, body, _ = initial_restriction(client)
    claim_id = body["current_claim"]["anchor"]["claim_id"]
    identifier = body["command_result"]["event_id"]
    with write_transaction(connection):
        change_event(connection, identifier, lambda node: node.update(version=2))
    current = commands.current(client, claim_id)
    assert current["message"] == api_allowance.UNAVAILABLE
    for endpoint in ("history", "decision-details"):
        result = client.get(f"/api/claims/{claim_id}/{endpoint}")
        assert result.status_code == 200, result.text
        assert api_allowance.UNAVAILABLE in result.text
        assert "35000.010, exceeding" not in result.text


def test_formatter_preserves_negative_remaining_and_rejects_contradictions(
    client, connection
):
    _, body, _ = initial_restriction(client)
    with write_transaction(connection):
        event = next(
            event
            for event in list_claim_events(
                connection, body["current_claim"]["anchor"]["claim_id"]
            )
            if event["event_id"] == body["command_result"]["event_id"]
        )
        record, _, _ = _read_initial_receipt(connection, event)
    assessment = replace(
        record.allowance, consumed=Decimal("30000.01"), remaining=Decimal("-0.01")
    )
    changed = replace(record, allowance=assessment)
    assert "INR -0.01" in api_allowance.restriction_message(changed)
    with pytest.raises(ValueError):
        api_allowance.restriction_message(
            replace(record, allowance=replace(record.allowance, remaining=Decimal("1")))
        )


def test_exact_anchor_selection_detects_duplicate_producers_and_reason_conflict():
    target = AnchorView(
        claim_id="claim",
        revision_id="revision",
        evidence_version=1,
        status="POLICY_RESTRICTION",
        state_version=2,
    )
    source = OperationHistoryView(
        operation_id="first",
        kind="INITIAL_CLAIM_RESTRICTED",
        occurred_at=NOW,
        support="SUPPORTED",
        after=target,
        produces_state=True,
        is_decision=True,
        reason_code="INITIAL_ALLOWANCE_EXCEEDED",
        message="saved",
    )
    unsupported = OperationHistoryView(
        operation_id="unknown", kind="unknown", occurred_at=NOW, support="UNSUPPORTED"
    )
    assert (
        api_allowance.select_current_producer([unsupported, source], target) == source
    )
    assert (
        api_allowance.select_current_producer(
            [source], target.model_copy(update={"state_version": 3})
        )
        is None
    )
    with pytest.raises(ValueError, match="Multiple"):
        api_allowance.select_current_producer(
            [unsupported, source, source.model_copy(update={"operation_id": "second"})],
            target,
        )
    with pytest.raises(ValueError, match="contradicts"):
        api_allowance.producer_message(source, "REVISION_ALLOWANCE_EXCEEDED")
    assert (
        api_allowance.producer_message(None, "FINAL_ALLOWANCE_EXCEEDED")
        == api_allowance.UNAVAILABLE
    )


@pytest.mark.parametrize("later", ["malformed", "duplicate"])
def test_unsupported_operation_cannot_hide_later_current_source_contradictions(
    client, connection, monkeypatch, later
):
    _, body, _ = initial_restriction(client)
    target = AnchorView(**body["current_claim"]["anchor"])
    with write_transaction(connection):
        operations = api_history.history(
            connection, claim_id=target.claim_id
        ).operations
    source = api_allowance.select_current_producer(operations, target)
    calls = []

    def operation(c, event, current, revisions):
        calls.append(event["event_id"])
        if len(calls) == 1:
            return source.model_copy(update={"support": "UNSUPPORTED"}), None
        if later == "malformed":
            raise ValueError("Independently malformed source")
        return source, None

    # The initial claim has a storage event plus its real restriction receipt.
    # Add no history: substitute read projections only to exercise scan ordering.
    monkeypatch.setattr(api_history, "_operation", operation)
    if later == "malformed":
        with pytest.raises(ValueError, match="Independently"):
            with write_transaction(connection):
                api_allowance.current_message(
                    connection, target, "INITIAL_ALLOWANCE_EXCEEDED"
                )
    else:
        events = list_claim_events(connection, target.claim_id)
        monkeypatch.setattr(
            claim_store, "list_claim_events", lambda c, claim_id: [*events, events[-1]]
        )
        with pytest.raises(ValueError, match="Multiple"):
            with write_transaction(connection):
                api_allowance.current_message(
                    connection, target, "INITIAL_ALLOWANCE_EXCEEDED"
                )
    assert len(calls) >= 2
