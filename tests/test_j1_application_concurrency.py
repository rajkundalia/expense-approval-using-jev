"""Two-connection serialization of application, admission and claim changes."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from test_j1_application import captured
from test_j1_application_execution import apply
from test_j1_application_recovery import pending_application, revision_history
from test_revision_admission_execution import attempt
from test_revision_context import NOW, payload

from expense_approval import j1_application as app
from expense_approval.claim_changes import cancel_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_admission import RevisionOutcome
from expense_approval.revision_context import read_active_revision_context
from expense_approval.semantic_execution import (
    admit_semantic_execution,
    capture_semantic_completion,
)
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "application-races.sqlite3"
    initialize_database(database)
    return database


def waiting_writer(pool, path, operation):
    attempting = Event()

    def run():
        with connect_database(path) as c:
            attempting.set()
            with write_transaction(c):
                return operation(c)

    future = pool.submit(run)
    assert attempting.wait(5)
    assert not future.done()
    return future


@pytest.mark.parametrize("same_operation", [False, True])
@pytest.mark.parametrize("kind", ["failure", "recovery"])
def test_applications_serialize_to_duplicate_or_exact_replay(
    path, same_operation, kind
):
    with connect_database(path) as c:
        source = pending_application(c, kind)
    operation_id = str(uuid4())
    with ThreadPoolExecutor(max_workers=1) as pool, connect_database(path) as c:
        with write_transaction(c):
            first = apply(c, source, operation_id=operation_id)
            future = waiting_writer(
                pool,
                path,
                lambda other: apply(
                    other,
                    source,
                    operation_id=operation_id if same_operation else str(uuid4()),
                ),
            )
        second = future.result(timeout=20)
        if same_operation:
            assert second.replayed and second.record == first.record
        else:
            assert second.record.outcome is app.ApplicationOutcome.ALREADY_RECORDED
            assert (
                second.record.canonical_operation_id
                == first.record.command.operation_id
            )
        assert second.next_step_anchor is None
        with write_transaction(c):
            assert (
                app.read_j1_application(
                    c, operation_id=second.record.command.operation_id
                )
                == second.record
            )
            assert (
                c.execute(
                    "SELECT state_version FROM claims WHERE claim_id=?",
                    (source.assessment.target_anchor.claim_id,),
                ).fetchone()[0]
                == source.assessment.target_anchor.state_version + 1
            )


@pytest.mark.parametrize("kind", ["failure", "recovery"])
def test_competing_state_changing_attempts_only_one_consumes_anchor(path, kind):
    with connect_database(path) as c:
        older = pending_application(c, kind)
        selected = captured(
            c,
            existing_claim_id=older.assessment.target_anchor.claim_id,
            failure="PROVIDER_ERROR",
            admitted_at=NOW + timedelta(seconds=40),
            retry_evaluation_id=older.assessment.retry_evaluation_id,
        )
    with ThreadPoolExecutor(max_workers=1) as pool, connect_database(path) as c:
        with write_transaction(c):
            winner = apply(c, selected)
            future = waiting_writer(pool, path, lambda other: apply(other, older))
        loser = future.result(timeout=20)
        assert winner.record.outcome is app.ApplicationOutcome.APPLIED
        assert loser.record.outcome is app.ApplicationOutcome.STALE
        with write_transaction(c):
            assert (
                app.read_j1_application(
                    c, operation_id=winner.record.command.operation_id
                )
                == winner.record
            )
            assert (
                app.read_j1_application(
                    c, operation_id=loser.record.command.operation_id
                )
                == loser.record
            )


def test_new_pending_admission_committing_first_supersedes_application(path):
    with connect_database(path) as c:
        source = captured(c, failure="TIMEOUT")
    with ThreadPoolExecutor(max_workers=1) as pool, connect_database(path) as c:
        with write_transaction(c):
            pending = admit_semantic_execution(
                c,
                evaluation_id=str(uuid4()),
                evaluation_run_id="newer",
                target=source.assessment.target_anchor,
                question_kind="J1",
                settings=Settings(),
                admitted_at=NOW + timedelta(seconds=20),
            )
            future = waiting_writer(pool, path, lambda other: apply(other, source))
        superseded = future.result(timeout=20)
        assert superseded.record.outcome is app.ApplicationOutcome.SUPERSEDED
        assert (
            superseded.record.selection.selected_evaluation_id
            == pending.admission.evaluation_id
        )
        assert superseded.record.selection.candidates[0].completed_at is None
        with write_transaction(c):
            capture_semantic_completion(
                c,
                evaluation_id=pending.admission.evaluation_id,
                claim_id=source.assessment.target_anchor.claim_id,
                completed_at=NOW + timedelta(seconds=70),
                response_json=None,
                failure_code="TIMEOUT",
            )
            result = apply(
                c, pending.admission, occurred_at=NOW + timedelta(seconds=80)
            )
            assert result.record.outcome is app.ApplicationOutcome.APPLIED
            assert (
                app.read_j1_application(
                    c, operation_id=superseded.record.command.operation_id
                )
                == superseded.record
            )


def test_admission_after_unchanged_handoff_does_not_revoke_history(path):
    with connect_database(path) as c:
        source = captured(c)

    def admit_next(c):
        return admit_semantic_execution(
            c,
            evaluation_id=str(uuid4()),
            evaluation_run_id="after-handoff",
            target=source.assessment.target_anchor,
            question_kind="J1",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=70),
        )

    with ThreadPoolExecutor(max_workers=1) as pool, connect_database(path) as c:
        with write_transaction(c):
            handoff = apply(c, source)
            future = waiting_writer(pool, path, admit_next)
        newer = future.result(timeout=20)
        with write_transaction(c):
            capture_semantic_completion(
                c,
                evaluation_id=newer.admission.evaluation_id,
                claim_id=source.assessment.target_anchor.claim_id,
                completed_at=NOW + timedelta(seconds=71),
                response_json=None,
                failure_code="TIMEOUT",
            )
            assert (
                apply(
                    c, newer.admission, occurred_at=NOW + timedelta(seconds=80)
                ).record.outcome
                is app.ApplicationOutcome.APPLIED
            )
            assert (
                app.read_j1_application(
                    c, operation_id=handoff.record.command.operation_id
                )
                == handoff.record
            )
            replay = apply(c, source, operation_id=handoff.record.command.operation_id)
            assert replay.replayed and replay.next_step_anchor is None


@pytest.mark.parametrize("change", ["revision", "cancellation"])
@pytest.mark.parametrize("application_first", [False, True])
def test_intervening_changes_and_application_follow_serialized_guards(
    path, change, application_first
):
    with connect_database(path) as c:
        _, revision = revision_history(c)
        source = captured(
            c,
            existing_claim_id=revision.claim_id,
            failure="TIMEOUT",
            admitted_at=NOW + timedelta(seconds=30),
        )
        with write_transaction(c):
            context = read_active_revision_context(
                c, claim_id=revision.claim_id, context_event_id=revision.event_id
            ).context
        invoice = c.execute(
            "SELECT normalized_invoice_number FROM claims WHERE claim_id=?",
            (revision.claim_id,),
        ).fetchone()[0]

    def alter(c):
        target = source.assessment.target_anchor
        if change == "cancellation":
            return cancel_claim(
                c,
                claim_id=target.claim_id,
                operation_id=str(uuid4()),
                expected_status=target.status,
                expected_evidence_version=target.evidence_version,
                expected_state_version=target.state_version,
                occurred_at=NOW + timedelta(seconds=70 if application_first else 50),
            )
        return attempt(
            c,
            revision.event_id,
            context,
            raw_input=payload(invoice_number=invoice),
            occurred_at=NOW + timedelta(seconds=70 if application_first else 50),
        )

    with ThreadPoolExecutor(max_workers=1) as pool, connect_database(path) as c:
        with write_transaction(c):
            if application_first:
                application = apply(c, source)
                future = waiting_writer(pool, path, alter)
            else:
                changed = alter(c)
                future = waiting_writer(pool, path, lambda other: apply(other, source))
        second = future.result(timeout=20)
        if application_first:
            assert second.outcome == (
                "STALE" if change == "cancellation" else RevisionOutcome.STALE
            )
        else:
            assert changed.outcome == (
                "CANCELLED" if change == "cancellation" else RevisionOutcome.ADMITTED
            )
            application = second
            assert application.record.outcome is app.ApplicationOutcome.STALE
        with write_transaction(c):
            assert (
                app.read_j1_application(
                    c, operation_id=application.record.command.operation_id
                )
                == application.record
            )
