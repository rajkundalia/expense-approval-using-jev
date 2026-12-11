"""Explicit outcome application consumes captures made through the real SDK."""

import json
from datetime import timedelta
from uuid import uuid4

import httpx2
import test_semantic_provider as provider_fixtures
import test_semantic_responses as response_fixtures
import test_semantic_runtime as runtime_fixtures
from test_revision_context import NOW

from expense_approval import j1_application, j2_application
from expense_approval.database import connect_database, write_transaction
from expense_approval.semantic_requests import build_semantic_request
from expense_approval.semantic_runtime import execute_semantic_attempt

database = runtime_fixtures.database
transport_client = provider_fixtures.transport_client


def test_sdk_runtime_captures_feed_explicit_j1_and_j2_application(
    database, transport_client
):
    path, connection, command = database
    claim_id = command["target"].claim_id
    current_request = build_semantic_request(
        connection, claim_id=claim_id, question_kind="J1"
    )

    def respond(wire):
        assert json.loads(wire.content) == current_request.to_request_dict()
        body = response_fixtures.response_body(current_request)
        return httpx2.Response(200, json=body | {"usage": {}})

    calls = transport_client(respond)
    first = execute_semantic_attempt(
        connection, **command, clock=lambda: NOW + timedelta(seconds=11)
    )
    with write_transaction(connection):
        j1 = j1_application.apply_j1_outcome(
            connection,
            operation_id=str(uuid4()),
            evaluation_id=first.capture.evaluation_id,
            target=first.admission_result.assessment.target_anchor,
            settings=command["settings"],
            occurred_at=NOW + timedelta(seconds=12),
        )
    assert j1.record.outcome is j1_application.ApplicationOutcome.HANDOFF

    # The caller explicitly chooses J2 using the handoff, not runtime progression.
    current_request = build_semantic_request(
        connection, claim_id=claim_id, question_kind="J2"
    )
    second = execute_semantic_attempt(
        connection,
        **(
            command
            | dict(
                evaluation_id="j2",
                question_kind="J2",
                target=j1.next_step_anchor,
                admitted_at=NOW + timedelta(seconds=20),
            )
        ),
        clock=lambda: NOW + timedelta(seconds=21),
    )
    assert (
        second.admission_result.admission.selected_j1_evaluation_id
        == first.capture.evaluation_id
    )
    with write_transaction(connection):
        j2 = j2_application.apply_j2_outcome(
            connection,
            operation_id=str(uuid4()),
            evaluation_id=second.capture.evaluation_id,
            target=second.admission_result.assessment.target_anchor,
            settings=command["settings"],
            occurred_at=NOW + timedelta(seconds=22),
        )
    assert j2.record.outcome is j2_application.ApplicationOutcome.HANDOFF
    assert j2.record.reason == "J2_SUPPORTED"
    assert len(calls) == 2

    # Receipts remain readable after both runtime and application commits.
    with connect_database(path) as reader, write_transaction(reader):
        assert (
            j1_application.read_j1_application(
                reader, operation_id=j1.record.command.operation_id
            )
            == j1.record
        )
        assert (
            j2_application.read_j2_application(
                reader, operation_id=j2.record.command.operation_id
            )
            == j2.record
        )
