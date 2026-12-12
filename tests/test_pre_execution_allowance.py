"""C1 service wiring: authority, terminal retirement, replay and atomicity."""

import sqlite3
from datetime import timedelta
from uuid import uuid4

import pytest
from test_j1_application import captured
from test_j1_application_execution import apply, consume
from test_j1_application_recovery import production_recovery
from test_revision_context import NOW
from test_semantic_prerequisite_reader import admit, anchor

from expense_approval import pre_execution_allowance as app
from expense_approval.claim_store import get_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_context import read_active_revision_context
from expense_approval.semantic_prerequisites import assess_semantic_prerequisites
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "pre-execution.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as connection:
        yield connection


def command(target, **changes):
    return (
        dict(
            operation_id=str(uuid4()),
            target=target,
            question_kind="J1",
            settings=Settings(),
            occurred_at=NOW + timedelta(seconds=100),
        )
        | changes
    )


def saved_evidence(c, claim_id):
    claim = dict(get_claim(c, claim_id))
    return {
        key: value
        for key, value in claim.items()
        if key
        not in (
            "status",
            "reason_code",
            "state_version",
            "outstanding_question_event_id",
        )
    }


@pytest.mark.parametrize("source", ["initial", "awaiting", "named_retry"])
def test_restriction_preserves_evidence_and_counts_and_retires_context(
    path, connection, source
):
    c = connection
    retry = None
    context_id = None
    kind = "J1"
    if source == "initial":
        claim_id = admit(c).claim_id
    elif source == "awaiting":
        _, _, _, recovery, _ = production_recovery(c, revised=True)
        claim_id = recovery.record.after.anchor.claim_id
        context_id = recovery.record.issued_context_event_id
        kind = "J2"
    else:
        failed = captured(c, failure="TIMEOUT")
        with write_transaction(c):
            referral = apply(c, failed)
        claim_id = failed.assessment.target_anchor.claim_id
        context_id = referral.record.issued_context_event_id
        retry = failed.evaluation_id
    target = anchor(c, claim_id)
    before = saved_evidence(c, claim_id)
    consume(c)
    args = command(target, question_kind=kind, retry_evaluation_id=retry)
    result = app.restrict_pre_execution_allowance(c, **args)
    assert result.record.outcome is app.RestrictionOutcome.RESTRICTED
    assert result.record.after.anchor.state_version == target.state_version + 1
    assert result.record.retired_context_event_id == context_id
    assert saved_evidence(c, claim_id) == before
    assert not c.in_transaction
    with connect_database(path) as reader, write_transaction(reader):
        assert (
            app.read_pre_execution_restriction(
                reader, operation_id=args["operation_id"]
            )
            == result.record
        )
        current = anchor(reader, claim_id)
        assert current.status == "POLICY_RESTRICTION"
        assessed = assess_semantic_prerequisites(
            reader, target=current, question_kind="J1", settings=Settings()
        )
        assert assessed.reason_code.value == "CURRENT_STATE_INELIGIBLE"
        if context_id:
            assert (
                read_active_revision_context(
                    reader, claim_id=claim_id, context_event_id=context_id
                ).context
                is None
            )
    replay = app.restrict_pre_execution_allowance(c, **args)
    assert replay.replayed and replay.record == result.record
    with pytest.raises(app.PreExecutionRestrictionConflict):
        app.restrict_pre_execution_allowance(
            c, **(args | {"occurred_at": NOW + timedelta(seconds=101)})
        )


def test_open_employee_action_and_unnamed_technical_referral_do_not_restrict(
    connection,
):
    c = connection
    sources = []
    for changes in ({"label": "MIXED_ITEMS"}, {"failure": "TIMEOUT"}):
        source = captured(c, **changes)
        with write_transaction(c):
            apply(c, source)
        sources.append(source)
    consume(c)
    for source, reason in zip(
        sources, ("EMPLOYEE_RESPONSE_REQUIRED", "NO_EVALUATION_OBLIGATION"), strict=True
    ):
        target = anchor(c, source.assessment.target_anchor.claim_id)
        before = dict(get_claim(c, target.claim_id))
        result = app.restrict_pre_execution_allowance(c, **command(target))
        assert result.record.outcome is app.RestrictionOutcome.BLOCKED
        assert result.record.reason == reason
        assert dict(get_claim(c, target.claim_id)) == before


def test_not_required_replay_is_history_not_new_financial_authority(connection):
    c = connection
    target = anchor(c, admit(c).claim_id)
    args = command(target)
    result = app.restrict_pre_execution_allowance(c, **args)
    assert result.record.outcome is app.RestrictionOutcome.NOT_REQUIRED
    consume(c)
    replay = app.restrict_pre_execution_allowance(c, **args)
    assert replay.replayed and replay.record == result.record
    assert anchor(c, target.claim_id) == target
    fresh = app.restrict_pre_execution_allowance(
        c, **(args | {"operation_id": str(uuid4())})
    )
    assert fresh.record.outcome is app.RestrictionOutcome.RESTRICTED


def test_changed_anchor_is_audited_without_overwriting_current_state(connection):
    c = connection
    source = captured(c, label="MIXED_ITEMS")
    with write_transaction(c):
        apply(c, source)
    target = source.assessment.target_anchor
    before = dict(get_claim(c, target.claim_id))
    consume(c)
    args = command(target)
    result = app.restrict_pre_execution_allowance(c, **args)
    assert result.record.outcome is app.RestrictionOutcome.STALE
    assert dict(get_claim(c, target.claim_id)) == before
    with write_transaction(c):
        assert (
            app.read_pre_execution_restriction(c, operation_id=args["operation_id"])
            == result.record
        )


def test_owned_transaction_rejects_caller_work_and_rolls_back_receipt_failure(
    connection,
):
    c = connection
    target = anchor(c, admit(c).claim_id)
    consume(c)
    args = command(target)
    with write_transaction(c):
        c.execute("SAVEPOINT caller_work")
        c.execute("CREATE TEMP TABLE caller_value(value)")
        c.execute("INSERT INTO caller_value VALUES(7)")
        with pytest.raises(ValueError, match="nesting"):
            app.restrict_pre_execution_allowance(c, **args)
        assert (
            c.in_transaction
            and c.execute("SELECT value FROM caller_value").fetchone()[0] == 7
        )
        c.execute("RELEASE SAVEPOINT caller_work")
    c.execute(
        "CREATE TEMP TRIGGER fail_c1 BEFORE INSERT ON claim_events WHEN NEW.event_kind='PRE_EXECUTION_ALLOWANCE_RECORDED' BEGIN SELECT RAISE(ABORT,'receipt failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="receipt failure"):
        app.restrict_pre_execution_allowance(c, **args)
    assert not c.in_transaction
    assert anchor(c, target.claim_id) == target
    assert not c.execute(
        "SELECT 1 FROM claim_events WHERE event_id=?", (args["operation_id"],)
    ).fetchone()
    c.execute("DROP TRIGGER fail_c1")
    assert (
        app.restrict_pre_execution_allowance(c, **args).record.outcome
        is app.RestrictionOutcome.RESTRICTED
    )
