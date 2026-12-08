"""Unmocked mixed-family origin proofs and exception-safe dependency boundaries."""

from datetime import timedelta

import pytest
from test_j1_application_execution import apply as apply_j1
from test_j1_application_recovery import pending_application
from test_j2_application import apply, captured, respond
from test_j2_application import connection as _connection_fixture
from test_revision_context import NOW

from expense_approval import _j2_application_history as history
from expense_approval import j2_application as app
from expense_approval._application_origin import (
    _EXECUTIONS,
    _FRAMES,
    execution_frame,
    origin_frame,
)
from expense_approval.database import write_transaction
from expense_approval.revision_context import _event_context, _event_context_flat
from expense_approval.semantic_execution import (
    MalformedExecutionProvenance,
    read_execution_provenance,
)

connection = _connection_fixture


def test_mixed_j1_recovery_j2_question_and_admitted_response(connection):
    recovery = pending_application(connection, "recovery")
    with write_transaction(connection):
        apply_j1(connection, recovery, occurred_at=NOW + timedelta(seconds=40))
    source = captured(
        connection, claim_id=recovery.assessment.target_anchor.claim_id, seconds=50
    )
    with write_transaction(connection):
        question = apply(connection, source)
        accepted = respond(connection, question)
        assert accepted.after.counters.semantic_responses == 1
        assert (
            app.read_j2_application(
                connection, operation_id=question.record.command.operation_id
            )
            == question.record
        )
        assert (
            read_execution_provenance(
                connection, evaluation_id=source.evaluation_id
            ).admission
            == source
        )
    next_source = captured(
        connection,
        claim_id=source.assessment.target_anchor.claim_id,
        label="SUPPORTED",
        seconds=70,
    )
    with write_transaction(connection):
        handoff = apply(connection, next_source)
        assert handoff.record.outcome is app.ApplicationOutcome.HANDOFF
        assert (
            app.read_j2_application(
                connection, operation_id=handoff.record.command.operation_id
            )
            == handoff.record
        )
    assert not _FRAMES.get() and not _EXECUTIONS.get()


def test_subject_is_flat_but_self_and_forward_dependencies_fail(connection):
    source = captured(connection)
    with write_transaction(connection):
        question = apply(connection, source)
        event, context = _event_context_flat(
            connection, question.record.issued_context_event_id
        )
        accepted = respond(connection, question)
    later = captured(
        connection, claim_id=source.assessment.target_anchor.claim_id, seconds=40
    )
    with write_transaction(connection):
        with origin_frame(connection, event, context):
            assert _event_context_flat(connection, event["event_id"])[1] == context
            with pytest.raises(ValueError, match="reenters"):
                _event_context(connection, event["event_id"])
            with pytest.raises(
                MalformedExecutionProvenance, match="historical|history"
            ):
                read_execution_provenance(connection, evaluation_id=later.evaluation_id)
        assert (
            read_execution_provenance(
                connection, evaluation_id=later.evaluation_id
            ).admission
            == later
        )
        assert accepted.after.anchor.state_version > context.state.anchor.state_version
    assert not _FRAMES.get() and not _EXECUTIONS.get()


def test_nested_public_execution_reader_cannot_reset_cycle_set(connection):
    source = captured(connection)
    with write_transaction(connection):
        with execution_frame(connection, source.evaluation_id):
            with pytest.raises(MalformedExecutionProvenance, match="history"):
                read_execution_provenance(
                    connection, evaluation_id=source.evaluation_id
                )
        assert (
            read_execution_provenance(
                connection, evaluation_id=source.evaluation_id
            ).admission
            == source
        )
    assert not _FRAMES.get() and not _EXECUTIONS.get()


def test_origin_uses_core_and_source_not_full_application_reader(
    connection, monkeypatch
):
    source = captured(connection)
    with write_transaction(connection):
        question = apply(connection, source)
        from expense_approval._j2_application_origin import _verify_origin

        def forbidden(*args, **kwargs):
            raise AssertionError("Origin must not call full application history.")

        monkeypatch.setattr(history, "_read_application", forbidden)
        _verify_origin(connection, question.record.issued_context_event_id)
    assert not _FRAMES.get() and not _EXECUTIONS.get()
