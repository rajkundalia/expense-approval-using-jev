"""Serialized application, complete rollback, currency and committed history."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from test_j1_application_concurrency import waiting_writer
from test_j2_application import apply, captured, respond
from test_j2_application import connection as _connection_fixture
from test_revision_context import NOW
from test_semantic_prerequisite_reader import anchor, snapshot

from expense_approval import _j2_application_store as store
from expense_approval import j2_application as app
from expense_approval.claim_changes import cancel_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.semantic_execution import (
    admit_semantic_execution,
    capture_semantic_completion,
)
from expense_approval.settings import Settings

connection = _connection_fixture


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "j2-races.sqlite3"
    initialize_database(path)
    return path


@pytest.mark.parametrize("same_operation", [False, True])
@pytest.mark.parametrize("label", ["SUPPORTED", "UNCLEAR"])
def test_same_evaluation_serializes_to_one_acceptance(path, same_operation, label):
    with connect_database(path) as connection:
        source = captured(connection, label=label)
    operation = str(uuid4())
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        connect_database(path) as connection,
    ):
        with write_transaction(connection):
            first = apply(connection, source, operation_id=operation)
            future = waiting_writer(
                pool,
                path,
                lambda other: apply(
                    other,
                    source,
                    operation_id=operation if same_operation else str(uuid4()),
                ),
            )
        second = future.result(timeout=30)
        assert second.next_step_anchor is None
        if same_operation:
            assert second.replayed and second.record == first.record
        else:
            assert second.record.outcome is app.ApplicationOutcome.ALREADY_RECORDED
        with write_transaction(connection):
            assert (
                app.read_j2_application(
                    connection, operation_id=first.record.command.operation_id
                )
                == first.record
            )


def test_later_pending_admission_after_handoff_does_not_grant_currency(path):
    with connect_database(path) as connection:
        source = captured(connection, label="SUPPORTED")
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        connect_database(path) as connection,
    ):
        with write_transaction(connection):
            handoff = apply(connection, source)
            future = waiting_writer(
                pool,
                path,
                lambda other: admit_semantic_execution(
                    other,
                    evaluation_id="pending-after-handoff",
                    evaluation_run_id="race",
                    target=source.assessment.target_anchor,
                    question_kind="J2",
                    settings=Settings(),
                    admitted_at=NOW + timedelta(seconds=30),
                ),
            )
        admitted = future.result(timeout=30)
        with write_transaction(connection):
            blocked = apply(
                connection, admitted.admission, occurred_at=NOW + timedelta(seconds=40)
            )
            assert blocked.record.reason == "SOURCE_PENDING"
            assert (
                blocked.record.assessment.financial.support
                is app.ObservationSupport.NOT_ASSESSED
            )
            assert (
                app.read_j2_application(
                    connection, operation_id=handoff.record.command.operation_id
                )
                == handoff.record
            )
            capture_semantic_completion(
                connection,
                evaluation_id=admitted.admission.evaluation_id,
                claim_id=source.assessment.target_anchor.claim_id,
                completed_at=NOW + timedelta(seconds=41),
                response_json=None,
                failure_code="TIMEOUT",
            )
            # Completion does not rewrite the earlier observed pending inventory.
            assert (
                app.read_j2_application(
                    connection, operation_id=blocked.record.command.operation_id
                )
                == blocked.record
            )


def test_competing_state_changing_candidates_only_selected_one_applies(path):
    with connect_database(path) as connection:
        older = captured(connection)
        newer = captured(
            connection,
            claim_id=older.assessment.target_anchor.claim_id,
            label="UNRELATED",
            seconds=30,
        )
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        connect_database(path) as connection,
    ):
        with write_transaction(connection):
            winner = apply(connection, newer)
            future = waiting_writer(
                pool,
                path,
                lambda other: apply(
                    other, older, occurred_at=NOW + timedelta(seconds=40)
                ),
            )
        loser = future.result(timeout=30)
        assert winner.record.reason == "J2_UNRELATED"
        assert loser.record.outcome is app.ApplicationOutcome.STALE
        assert loser.record.selection is loser.record.assessment is None


@pytest.mark.parametrize("stage", ["context", "receipt"])
def test_savepoint_rolls_back_question_context_and_claim_preserving_caller_work(
    connection, monkeypatch, stage
):
    source = captured(connection)
    event = store._event
    sentinel = RuntimeError("injected application failure")

    def fail(c, record, *, context=False):
        if context == (stage == "context"):
            raise sentinel
        return event(c, record, context=context)

    monkeypatch.setattr(store, "_event", fail)
    with write_transaction(connection):
        connection.execute("CREATE TEMP TABLE caller_work(value INTEGER)")
        connection.execute("INSERT INTO caller_work VALUES (1)")
        before = snapshot(connection)
        with pytest.raises(RuntimeError) as error:
            apply(connection, source)
        assert error.value is sentinel
        assert snapshot(connection) == before
        assert connection.execute("SELECT value FROM caller_work").fetchone()[0] == 1


def test_transaction_abort_keeps_original_exception(connection):
    source = captured(connection)
    before = snapshot(connection)
    connection.execute(
        "CREATE TEMP TRIGGER application_abort BEFORE UPDATE ON claims BEGIN SELECT RAISE(ROLLBACK,'j2-abort'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="j2-abort"):
        with write_transaction(connection):
            apply(connection, source)
    assert not connection.in_transaction and snapshot(connection) == before


def test_outer_commit_failure_invalidates_provisional_application(connection):
    source = captured(connection)
    before = snapshot(connection)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        with write_transaction(connection):
            provisional = apply(connection, source)
            connection.execute("PRAGMA defer_foreign_keys=ON")
            connection.execute(
                "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,details_json) VALUES(?,?,?,?,?)",
                (str(uuid4()), "missing", NOW.isoformat(), "TEST_COMMIT_FAILURE", "{}"),
            )
    assert snapshot(connection) == before
    with write_transaction(connection):
        retried = apply(
            connection, source, operation_id=provisional.record.command.operation_id
        )
        assert not retried.replayed


def test_committed_reopened_question_response_handoff_and_replay(path):
    with connect_database(path) as connection:
        source = captured(connection)
        with write_transaction(connection):
            question = apply(connection, source)
    with connect_database(path) as connection:
        with write_transaction(connection):
            assert (
                app.read_j2_application(
                    connection, operation_id=question.record.command.operation_id
                )
                == question.record
            )
            accepted = respond(
                connection, question, employee_justification="For daily running"
            )
            assert accepted.after.counters.semantic_responses == 1
        supported = captured(
            connection,
            claim_id=source.assessment.target_anchor.claim_id,
            label="SUPPORTED",
            seconds=40,
        )
        with write_transaction(connection):
            handoff = apply(connection, supported)
            assert handoff.record.before == handoff.record.after
            assert handoff.record.context_before.context.consumption is not None
    with connect_database(path) as connection:
        with write_transaction(connection):
            assert (
                app.read_j2_application(
                    connection, operation_id=handoff.record.command.operation_id
                )
                == handoff.record
            )
            replay = apply(
                connection, supported, operation_id=handoff.record.command.operation_id
            )
            assert replay.replayed and replay.next_step_anchor is None
            state = anchor(connection, source.assessment.target_anchor.claim_id)
            cancel_claim(
                connection,
                operation_id=str(uuid4()),
                claim_id=state.claim_id,
                expected_status=state.status,
                expected_evidence_version=state.evidence_version,
                expected_state_version=state.state_version,
                occurred_at=NOW + timedelta(seconds=60),
            )
            assert (
                app.read_j2_application(
                    connection, operation_id=handoff.record.command.operation_id
                )
                == handoff.record
            )
