"""Committed recovery, serialized uniqueness and mixed historical boundaries."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_j1_application import captured as captured_j1
from test_j1_application_concurrency import waiting_writer
from test_j1_application_execution import apply as apply_j1
from test_j1_application_recovery import pending_application
from test_j2_application import apply, captured, respond
from test_j2_application import connection as _connection_fixture
from test_j2_application_recovery import pending_recovery
from test_revision_context import NOW
from test_semantic_prerequisite_reader import snapshot

from expense_approval import _j2_application_store as store
from expense_approval import j2_application as app
from expense_approval._application_origin import (
    _EXECUTIONS,
    _FRAMES,
    execution_frame,
    origin_frame,
)
from expense_approval._semantic_execution_provenance import (
    _Checks,
    _context_event,
    _historical_context,
    _saved_context,
)
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_context import _event_context, _event_context_flat
from expense_approval.semantic_execution import (
    ExecutionProvenanceStatus,
    MalformedExecutionProvenance,
    admit_semantic_execution,
    encode_execution_admission,
    read_execution_provenance,
)
from expense_approval.semantic_prerequisites import PrerequisiteContextReference
from expense_approval.settings import Settings

connection = _connection_fixture


@pytest.fixture
def path(tmp_path):
    result = tmp_path / "j2-recovery.sqlite3"
    initialize_database(result)
    return result


@pytest.mark.parametrize("same_operation", [False, True])
def test_recovery_serializes_and_reopens_with_no_fresh_replay_anchor(
    path, same_operation
):
    with connect_database(path) as c:
        _, _, retry, _ = pending_recovery(c)
    operation = str(uuid4())
    with ThreadPoolExecutor(max_workers=1) as pool, connect_database(path) as c:
        with write_transaction(c):
            first = apply(c, retry, operation_id=operation)
            future = waiting_writer(
                pool,
                path,
                lambda other: apply(
                    other,
                    retry,
                    operation_id=operation if same_operation else str(uuid4()),
                ),
            )
        second = future.result(timeout=30)
        assert second.next_step_anchor is None
        assert (
            second.replayed
            if same_operation
            else second.record.outcome is app.ApplicationOutcome.ALREADY_RECORDED
        )
    with connect_database(path) as c, write_transaction(c):
        assert app.read_j2_application(c, operation_id=operation) == first.record
        assert apply(c, retry, operation_id=operation).next_step_anchor is None
        admitted = admit_semantic_execution(
            c,
            evaluation_id=str(uuid4()),
            evaluation_run_id="fresh-after-recovery",
            target=first.record.after.anchor,
            question_kind="J2",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=70),
        )
        assert admitted.admission is not None
    with connect_database(path) as c, write_transaction(c):
        assert (
            read_execution_provenance(
                c, evaluation_id=admitted.admission.evaluation_id
            ).status
            is ExecutionProvenanceStatus.ADMITTED_ONLY
        )
        # The recovery issuer is historical proof; a newer pending candidate
        # still blocks a new application despite matching handoff coordinates.
        blocked = apply(c, admitted.admission, occurred_at=NOW + timedelta(seconds=80))
        assert blocked.record.reason == "SOURCE_PENDING"
        assert app.read_j2_application(c, operation_id=operation) == first.record


@pytest.mark.parametrize("stage", ["context", "receipt", "outer", "abort", "commit"])
def test_recovery_rollback_is_atomic_and_results_remain_provisional(
    connection, monkeypatch, stage
):
    c = connection
    _, _, retry, _ = pending_recovery(c)
    before = snapshot(c)
    sentinel = RuntimeError("injected recovery failure")
    if stage in ("context", "receipt"):
        original = store._event

        def fail(c, record, *, context=False):
            original(c, record, context=context)
            if context == (stage == "context"):
                raise sentinel

        monkeypatch.setattr(store, "_event", fail)
        with write_transaction(c):
            c.execute("CREATE TEMP TABLE caller_work(value INTEGER)")
            c.execute("INSERT INTO caller_work VALUES(1)")
            with pytest.raises(RuntimeError) as caught:
                apply(c, retry)
            assert caught.value is sentinel
            assert snapshot(c) == before
            assert c.execute("SELECT value FROM caller_work").fetchone()[0] == 1
    else:
        if stage == "abort":
            c.execute(
                "CREATE TEMP TRIGGER recovery_abort BEFORE UPDATE ON claims BEGIN SELECT RAISE(ROLLBACK,'recovery-abort'); END"
            )
        with pytest.raises(
            RuntimeError if stage == "outer" else sqlite3.IntegrityError
        ):
            with write_transaction(c):
                apply(c, retry)
                if stage == "outer":
                    raise sentinel
                if stage == "commit":
                    c.execute("PRAGMA defer_foreign_keys=ON")
                    c.execute(
                        "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,details_json) VALUES(?,?,?,?,?)",
                        (str(uuid4()), "missing", NOW.isoformat(), "TEST", "{}"),
                    )
        assert not c.in_transaction
        assert snapshot(c) == before


@pytest.mark.parametrize(
    "reader",
    ["context", "m14_context", "m14_saved", "m14_history", "origin", "execution"],
)
def test_recovery_subject_is_flat_and_all_nested_dependencies_obey_bound(
    connection, reader
):
    c = connection
    _, _, retry, _ = pending_recovery(c)
    with write_transaction(c):
        result = apply(c, retry)
        event, context = _event_context_flat(c, result.record.issued_context_event_id)
        reference = PrerequisiteContextReference(event["event_id"], context)
        from expense_approval._j2_application_origin import _verify_origin

        callbacks = {
            "context": lambda: _event_context(c, event["event_id"]),
            "m14_context": lambda: _context_event(c, event["event_id"], _Checks()),
            "m14_saved": lambda: _saved_context(c, reference, _Checks()),
            "m14_history": lambda: _historical_context(c, event["event_id"], _Checks()),
            "origin": lambda: _verify_origin(c, event["event_id"]),
            "execution": lambda: read_execution_provenance(
                c, evaluation_id=retry.evaluation_id
            ),
        }
        if reader == "execution":
            with execution_frame(c, retry.evaluation_id):
                with pytest.raises(MalformedExecutionProvenance):
                    callbacks[reader]()
        else:
            with origin_frame(c, event, context):
                assert _event_context_flat(c, event["event_id"])[1] == context
                with pytest.raises(ValueError):
                    callbacks[reader]()
        _verify_origin(c, event["event_id"])
    assert not _FRAMES.get() and not _EXECUTIONS.get()


def test_forward_examined_context_cannot_hide_in_saved_execution(connection):
    c = connection
    _, _, retry, _ = pending_recovery(c)
    with write_transaction(c):
        result = apply(c, retry)
        record = result.record
        # The extra examined ID is not the saved selected context. It must
        # still obey the active proof ceiling at a nested public reader entry.
        modified = replace(
            retry,
            assessment=replace(
                retry.assessment,
                examined_context_event_ids=(
                    *retry.assessment.examined_context_event_ids,
                    record.issued_context_event_id,
                ),
            ),
        )
        with corruption(c):
            c.execute(
                "UPDATE semantic_execution_admissions SET admission_json=? WHERE evaluation_id=?",
                (encode_execution_admission(modified), retry.evaluation_id),
            )
        with pytest.raises(MalformedExecutionProvenance):
            event, context = _event_context_flat(c, record.issued_context_event_id)
            with origin_frame(c, event, context):
                read_execution_provenance(c, evaluation_id=retry.evaluation_id)
    assert not _FRAMES.get() and not _EXECUTIONS.get()


def test_duplicate_accepted_recovery_issuer_is_malformed(connection):
    c = connection
    _, _, retry, _ = pending_recovery(c)
    with write_transaction(c):
        record = apply(c, retry).record
        duplicate = replace(
            record, command=replace(record.command, operation_id=str(uuid4()))
        )
        store._event(c, duplicate)
        with pytest.raises(app.MalformedJ2ApplicationHistory):
            app.read_j2_application(c, operation_id=record.command.operation_id)


def test_mixed_j1_j2_j1_recovery_ancestry_keeps_shared_boundary(connection):
    c = connection
    j1 = pending_application(c, "recovery")
    with write_transaction(c):
        first = apply_j1(c, j1, occurred_at=NOW + timedelta(seconds=40))
    claim_id = j1.assessment.target_anchor.claim_id
    failed_j2 = captured(c, claim_id=claim_id, failure="TIMEOUT", seconds=50)
    with write_transaction(c):
        apply(c, failed_j2)
    retry_j2 = captured(
        c,
        claim_id=claim_id,
        retry=failed_j2.evaluation_id,
        label="SUPPORTED",
        seconds=70,
    )
    with write_transaction(c):
        middle = apply(c, retry_j2)
    failed_j1 = captured_j1(
        c,
        existing_claim_id=claim_id,
        failure="TIMEOUT",
        admitted_at=NOW + timedelta(seconds=90),
    )
    with write_transaction(c):
        apply_j1(c, failed_j1, occurred_at=NOW + timedelta(seconds=95))
    retry_j1 = captured_j1(
        c,
        existing_claim_id=claim_id,
        retry_evaluation_id=failed_j1.evaluation_id,
        admitted_at=NOW + timedelta(seconds=110),
    )
    with write_transaction(c):
        last = apply_j1(c, retry_j1, occurred_at=NOW + timedelta(seconds=115))
        assert (
            last.record.after.anchor.state_version
            > middle.record.after.anchor.state_version
            > first.record.after.anchor.state_version
        )
        assert (
            read_execution_provenance(c, evaluation_id=retry_j1.evaluation_id).admission
            == retry_j1
        )
        assert (
            app.read_j2_application(c, operation_id=middle.record.command.operation_id)
            == middle.record
        )
    assert not _FRAMES.get() and not _EXECUTIONS.get()


def test_first_response_recovery_issues_new_question_and_accepts_only_once(connection):
    c = connection
    _, _, retry, questions = pending_recovery(c, label="UNCLEAR", responses=1)
    with write_transaction(c):
        question = apply(c, retry)
        assert (
            question.record.issued_question.event_id
            != questions[0].record.issued_question.event_id
        )
        assert (
            question.record.context_after.context.obligation.context_id
            != questions[0].record.context_after.context.obligation.context_id
        )
        invalid = respond(c, question, requested_reimbursement="999999")
        assert invalid.after.counters.semantic_responses == 1
        accepted = respond(c, question)
        assert accepted.after.counters.semantic_responses == 2
        assert accepted.after.question_event_id is None
        assert (
            app.read_j2_application(
                c, operation_id=question.record.command.operation_id
            )
            == question.record
        )


def test_recovery_constructor_rejects_invented_effects(connection):
    c = connection
    _, _, retry, _ = pending_recovery(c)
    with write_transaction(c):
        record = apply(c, retry).record
        for change in (
            {"after": replace(record.after, reason_code="TECHNICAL_FAILURE")},
            {
                "after": replace(
                    record.after,
                    anchor=replace(record.after.anchor, status="NEED_INFO"),
                )
            },
            {"context_after": record.context_before},
            {"recorded_handoff_anchor": record.before.anchor},
        ):
            with pytest.raises(ValueError):
                replace(record, **change)
