"""Targeted S1-F1/F2 regressions; production issuers, deliberately damaged links."""

import json
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_j1_application import captured as captured_j1
from test_j2_application import apply, captured
from test_j2_application import connection as _connection_fixture
from test_revision_context import seed
from test_semantic_prerequisite_reader import snapshot

from expense_approval import _j2_application_origin as origin
from expense_approval import j2_application as app
from expense_approval.database import write_transaction
from expense_approval.revision_context import RequestReason, _event_context_flat
from expense_approval.semantic_execution import MalformedExecutionProvenance

connection = _connection_fixture


def _replace_obligation_identity(connection, record, obligation_id, *, damage=None):
    """Keep the peer's distinct context/question; alter only its claimed identity."""
    receipt = json.loads(app.encode_j2_application(record))
    fields = receipt["record"]["fields"]
    fields["context_after"]["fields"]["context"]["fields"]["obligation"]["fields"][
        "context_id"
    ] = obligation_id
    context = json.loads(
        connection.execute(
            "SELECT details_json FROM claim_events WHERE event_id=?",
            (record.issued_context_event_id,),
        ).fetchone()[0]
    )
    context["context_after"]["obligation"]["context_id"] = obligation_id
    if damage == "inner-owner":
        fields["command"]["fields"]["target"]["fields"]["claim_id"] = (
            "contradictory-third-owner"
        )
    with corruption(connection):
        connection.execute(
            "UPDATE claim_events SET details_json=? WHERE event_id=?",
            (json.dumps(receipt), record.command.operation_id),
        )
        connection.execute(
            "UPDATE claim_events SET details_json=? WHERE event_id=?",
            (json.dumps(context), record.issued_context_event_id),
        )
        if damage == "outer-source":
            connection.execute(
                "UPDATE claim_events SET evaluation_id=? WHERE event_id=?",
                (record.assessment.saved_j1_evaluation_id, record.command.operation_id),
            )


@pytest.mark.parametrize("damage", [None, "inner-owner", "outer-source"])
@pytest.mark.parametrize("unsupported", [False, True])
@pytest.mark.parametrize("peer_first", [False, True])
def test_duplicate_obligation_discovers_cross_owner_issuer(
    connection, damage, unsupported, peer_first
):
    own_source = captured(connection)
    peer_source = captured(connection)
    with write_transaction(connection):
        if peer_first:
            peer = apply(connection, peer_source).record
            own = apply(connection, own_source).record
        else:
            own = apply(connection, own_source).record
            peer = apply(connection, peer_source).record
        assert own.command.target.claim_id != peer.command.target.claim_id
        assert own.issued_context_event_id != peer.issued_context_event_id
        assert own.issued_question.event_id != peer.issued_question.event_id
        _replace_obligation_identity(
            connection, peer, own.issued_obligation.context_id, damage=damage
        )
        if unsupported:
            document = json.loads(app.encode_j2_application(own))
            document["record"]["fields"]["issued_question"]["fields"][
                "catalog_revision"
            ] = "future-catalog"
            with corruption(connection):
                connection.execute(
                    "UPDATE claim_events SET details_json=? WHERE event_id=?",
                    (json.dumps(document), own.command.operation_id),
                )
        before = snapshot(connection)
        with pytest.raises(app.MalformedJ2ApplicationHistory):
            app.read_j2_application(connection, operation_id=own.command.operation_id)
        assert snapshot(connection) == before


def test_obligation_alone_recognizes_required_origin_without_catalog_or_source_signal(
    connection,
):
    legacy_event, legacy = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
    source = captured(connection)
    with write_transaction(connection):
        peer = apply(connection, source).record
        _replace_obligation_identity(connection, peer, legacy.obligation.context_id)
        event, context = _event_context_flat(connection, legacy_event)
        assert event["evaluation_id"] is None
        assert context.obligation.question_revision != app.CATALOG_REVISION
        with pytest.raises(app.MalformedJ2ApplicationHistory):
            origin.verify_recognized_origin(connection, event, context)


@pytest.mark.parametrize("unsupported", [False, True])
def test_origin_inventory_discovers_obligation_collision_before_unsupported(
    connection, unsupported
):
    own_source = captured(connection)
    peer_source = captured(connection)
    with write_transaction(connection):
        own = apply(connection, own_source).record
        peer = apply(connection, peer_source).record
        _replace_obligation_identity(connection, peer, own.issued_obligation.context_id)
        if unsupported:
            with corruption(connection):
                connection.execute(
                    "UPDATE semantic_execution_captures SET capture_json=? WHERE evaluation_id=?",
                    ('{"format":"future","version":2}', own_source.evaluation_id),
                )
        with pytest.raises(app.MalformedJ2ApplicationHistory):
            origin._verify_origin(connection, own.issued_context_event_id)


@pytest.mark.parametrize("unsupported", [None, "admission", "capture", "selected-j1"])
def test_persisted_wrong_kind_is_integrity_failure_before_unsupported(
    connection, unsupported
):
    source = captured(connection)
    with write_transaction(connection):
        with corruption(connection):
            connection.execute(
                "UPDATE evaluations SET question_kind='J1' WHERE evaluation_id=?",
                (source.evaluation_id,),
            )
            if unsupported == "admission":
                connection.execute(
                    "UPDATE semantic_execution_admissions SET admission_json=? WHERE evaluation_id=?",
                    ('{"format":"future","version":2}', source.evaluation_id),
                )
            elif unsupported in ("capture", "selected-j1"):
                identifier = (
                    source.evaluation_id
                    if unsupported == "capture"
                    else source.selected_j1_evaluation_id
                )
                connection.execute(
                    "UPDATE semantic_execution_captures SET capture_json=? WHERE evaluation_id=?",
                    ('{"format":"future","version":2}', identifier),
                )
        before = snapshot(connection)
        with pytest.raises(
            (MalformedExecutionProvenance, app.MalformedJ2ApplicationHistory)
        ):
            apply(connection, source)
        assert snapshot(connection) == before


@pytest.mark.parametrize("unsupported", [False, True])
def test_genuine_j1_is_plain_invalid_command_without_writes(connection, unsupported):
    source = captured_j1(connection)
    with write_transaction(connection):
        if unsupported:
            with corruption(connection):
                connection.execute(
                    "UPDATE semantic_execution_admissions SET admission_json=? WHERE evaluation_id=?",
                    ('{"format":"future","version":2}', source.evaluation_id),
                )
        before = snapshot(connection)
        with pytest.raises(ValueError) as error:
            apply(connection, source, operation_id=str(uuid4()))
        assert type(error.value) is ValueError
        assert snapshot(connection) == before
