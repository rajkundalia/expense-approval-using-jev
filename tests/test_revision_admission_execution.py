"""Fresh ordinary admission integration; test producers remain fixture-only."""

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from test_revision_context import (
    NOW,
    fixture_admission,
    insert_context_event,
    payload,
    seed,
)

import expense_approval._revision_admission_store as admission_store
from expense_approval.claim_changes import OperationIdConflict, correct_claim
from expense_approval.claim_store import get_claim, insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_admission import (
    COUNTER_NAMES,
    PENDING_EVALUATION_REASON,
    RevisionAction,
    RevisionCounters,
    RevisionOutcome,
    RevisionReason,
    admit_claim_revision,
)
from expense_approval.revision_context import (
    ContextMode,
    MalformedAdmissionContext,
    RequestReason,
    parse_revision_context,
    read_active_revision_context,
)

LATER = datetime(2027, 3, 1, 12, tzinfo=timezone.utc)


@pytest.fixture
def connection(tmp_path):
    path = tmp_path / "ordinary-admission.sqlite3"
    initialize_database(path)
    with connect_database(path) as connected:
        yield connected


def no_action_seed(connection):
    def ordinary_context(details):
        context = details["context_after"]
        context["mode"] = "NO_EMPLOYEE_ACTION"
        context["obligation"] = None
        context["anchor"]["reason_code"] = "CORRECTION_AVAILABLE"

    event, original = seed(connection, mutate=ordinary_context)
    with write_transaction(connection):
        connection.execute(
            "UPDATE claims SET reason_code='CORRECTION_AVAILABLE' WHERE claim_id=?",
            (original.state.anchor.claim_id,),
        )
    return event, replace(
        original,
        mode=ContextMode.NO_EMPLOYEE_ACTION,
        obligation=None,
        state=replace(original.state, reason_code="CORRECTION_AVAILABLE"),
    )


def attempt(connection, event, context, **overrides):
    values = {
        "operation_id": str(uuid4()),
        "claim_id": context.state.anchor.claim_id,
        "action": RevisionAction.ORDINARY_CORRECTION,
        "expected_status": context.state.anchor.status,
        "expected_evidence_version": context.state.anchor.evidence_version,
        "expected_state_version": context.state.anchor.state_version,
        "context_event_id": event,
        "raw_input": payload(),
        "occurred_at": LATER,
    }
    values.update(overrides)
    return admit_claim_revision(connection, **values)


def snapshot(connection):
    return tuple(
        tuple(connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall())
        for table in ("claims", "claim_revisions", "claim_events", "evaluations")
    )


def receipt(connection, result):
    row = connection.execute(
        "SELECT details_json FROM claim_events WHERE event_id=?", (result.event_id,)
    ).fetchone()
    return json.loads(row[0])


def assert_current_context(connection, result):
    looked_up = read_active_revision_context(
        connection, claim_id=result.claim_id, context_event_id=result.event_id
    )
    assert looked_up.reason_code is None
    assert looked_up.context.state == result.after
    assert (
        parse_revision_context(json.dumps(receipt(connection, result)["context_after"]))
        == looked_up.context
    )
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    return looked_up.context


@pytest.mark.parametrize("reason", list(RequestReason))
def test_unrelated_ordinary_admission_carries_open_request_through_real_reader(
    connection, reason
):
    event, context = seed(connection, reason)
    with write_transaction(connection):
        previous = dict(get_claim(connection, context.state.anchor.claim_id))
        result = attempt(
            connection,
            event,
            context,
            raw_input=payload(invoice_number="revised", requested_reimbursement="900"),
        )
        assert result.outcome is RevisionOutcome.ADMITTED
        current = assert_current_context(connection, result)
        assert current.mode is ContextMode.OPEN_EMPLOYEE_ACTION
        assert current.obligation == context.obligation
        assert current.state.reason_code == context.state.reason_code
        assert current.state.question_event_id == context.state.question_event_id
        assert current.state.counters == context.state.counters
        row = get_claim(connection, result.claim_id)
        assert row["normalized_invoice_number"] == "revised"
        assert row["submitted_at"] == previous["submitted_at"]
        assert row["original_submission_date"] == previous["original_submission_date"]
        assert result.after.anchor.evidence_version == 2
        assert result.after.anchor.state_version == 3
        assert connection.execute("SELECT count(*) FROM evaluations").fetchone()[0] == 0


def test_no_action_and_repeated_ordinary_revisions_await_without_consumption(
    connection,
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        first = attempt(
            connection, event, context, raw_input=payload(invoice_item_name="Gym shoes")
        )
        first_context = assert_current_context(connection, first)
        assert first_context.state.reason_code == PENDING_EVALUATION_REASON
        assert first_context.consumption is None
        second = attempt(
            connection,
            first.event_id,
            first_context,
            raw_input=payload(employee_justification="For daily workouts"),
        )
        assert assert_current_context(connection, second).consumption is None
        assert second.after.counters == context.state.counters


def test_purpose_question_supersession_preserves_question_and_prior_decision_history(
    connection,
):
    event, context = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
    with write_transaction(connection):
        question = tuple(
            connection.execute(
                "SELECT * FROM claim_events WHERE event_id=?",
                (context.state.question_event_id,),
            ).fetchone()
        )
        result = attempt(
            connection, event, context, raw_input=payload(invoice_item_name="Gym shoes")
        )
        after = assert_current_context(connection, result)
        assert after.mode is ContextMode.AWAITING_EVALUATION
        assert after.consumption is None
        assert after.state.question_event_id is None
        assert after.last_semantic_decision_event_id == event
        assert (
            tuple(
                connection.execute(
                    "SELECT * FROM claim_events WHERE event_id=?",
                    (context.state.question_event_id,),
                ).fetchone()
            )
            == question
        )
        stored = receipt(connection, result)
        assert (
            stored["context_before"]["question_event_id"]
            == context.state.question_event_id
        )
        assert stored["request"]["context_event_id"] == event


@pytest.mark.parametrize(
    "reason,changes",
    [
        (RequestReason.J1_UNRELIABLE, {"invoice_item_name": "Gym shoes"}),
        (RequestReason.J1_CATEGORY_MISMATCH, {"reimbursement_category": "SMARTPHONE"}),
        (RequestReason.J1_MIXED_ITEMS, {"invoice_item_amount": "1500"}),
        (
            RequestReason.SEMANTIC_CLARIFICATION,
            {"employee_justification": "A response"},
        ),
        (
            RequestReason.SEMANTIC_CLARIFICATION,
            {"invoice_item_name": "Gym shoes", "employee_justification": "A response"},
        ),
    ],
)
def test_active_context_bypass_is_an_event_only_rejection(connection, reason, changes):
    event, context = seed(connection, reason)
    with write_transaction(connection):
        before = dict(get_claim(connection, context.state.anchor.claim_id))
        result = attempt(connection, event, context, raw_input=payload(**changes))
        assert result.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
        assert result.reason_code is RevisionReason.PROTECTED_FIELDS_CHANGED
        assert result.attempted_revision_id is None
        assert dict(get_claim(connection, result.claim_id)) == before
        assert receipt(connection, result)["context_after"] is None
        assert (
            read_active_revision_context(
                connection, claim_id=result.claim_id, context_event_id=event
            ).context
            == context
        )


@pytest.mark.parametrize("invoice_date", ["2026-07-30", "2026-11-01"])
@pytest.mark.parametrize(
    "reason,changes",
    [
        (RequestReason.J1_UNRELIABLE, {"invoice_item_name": "Gym shoes"}),
        (RequestReason.J1_INSUFFICIENT_INFORMATION, {"invoice_item_name": "Gym shoes"}),
        (RequestReason.J1_MIXED_ITEMS, {"invoice_item_amount": "1500"}),
        (RequestReason.J1_CATEGORY_MISMATCH, {"reimbursement_category": "SMARTPHONE"}),
        (
            RequestReason.SEMANTIC_CLARIFICATION,
            {"employee_justification": "A response"},
        ),
    ],
)
def test_applicability_precedes_invoice_date_eligibility(
    connection, reason, changes, invoice_date
):
    event, context = seed(connection, reason)
    with write_transaction(connection):
        before = dict(get_claim(connection, context.state.anchor.claim_id))
        revision_count = connection.execute(
            "SELECT count(*) FROM claim_revisions"
        ).fetchone()[0]
        result = attempt(
            connection,
            event,
            context,
            raw_input=payload(invoice_date=invoice_date, **changes),
        )
        assert result.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
        assert result.reason_code is RevisionReason.PROTECTED_FIELDS_CHANGED
        assert result.attempted_revision_id is None
        assert result.validation_issues == ()
        assert (
            connection.execute("SELECT count(*) FROM claim_revisions").fetchone()[0]
            == revision_count
        )
        assert dict(get_claim(connection, result.claim_id)) == before
        recorded = receipt(connection, result)
        assert recorded["context_after"] is None
        assert recorded["result"]["before"] == recorded["result"]["after"]


def test_structural_validation_still_precedes_protected_field_comparison(connection):
    event, context = seed(connection)
    with write_transaction(connection):
        result = attempt(
            connection,
            event,
            context,
            raw_input=payload(invoice_item_name="", invoice_date="2026-07-30"),
        )
        assert result.outcome is RevisionOutcome.INVALID
        assert result.reason_code is RevisionReason.INVALID_FIELDS
        assert result.attempted_revision_id is not None
        assert result.after == result.before


@pytest.mark.parametrize("reason", list(RequestReason))
def test_ordinary_admission_preserves_prior_consumption(connection, reason):
    event, context = seed(connection, reason)
    accepted_id = str(uuid4())
    consumed = fixture_admission(connection, accepted_id, context, consume=True)
    with write_transaction(connection):
        result = attempt(
            connection,
            accepted_id,
            consumed,
            raw_input=payload(requested_reimbursement="900"),
        )
        assert result.outcome is RevisionOutcome.ADMITTED
        after = assert_current_context(connection, result)
        assert after.consumption == consumed.consumption
        assert after.state.counters == consumed.state.counters


@pytest.mark.parametrize(
    "changes",
    [
        {"requested_reimbursement": "0"},
        {"requested_reimbursement": "1200.01"},
        {"invoice_item_amount": "1.001"},
        {"employee_id": ""},
        {"unrecognized-sensitive-name": "sensitive value"},
    ],
)
def test_invalid_candidates_preserve_claim_and_audit_sanitized_issues(
    connection, changes
):
    event, context = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
    with write_transaction(connection):
        before = dict(get_claim(connection, context.state.anchor.claim_id))
        result = attempt(connection, event, context, raw_input=payload(**changes))
        assert result.outcome is RevisionOutcome.INVALID
        assert dict(get_claim(connection, result.claim_id)) == before
        assert result.validation_issues
        assert "sensitive" not in str(result.validation_issues)
        row = connection.execute(
            "SELECT disposition,evidence_version FROM claim_revisions WHERE revision_id=?",
            (result.attempted_revision_id,),
        ).fetchone()
        assert tuple(row) == ("INVALID", None)
        assert (
            receipt(connection, result)["result"]["before"]
            == receipt(connection, result)["result"]["after"]
        )
        assert_current = read_active_revision_context(
            connection, claim_id=result.claim_id, context_event_id=event
        )
        assert assert_current.context == context


@pytest.mark.parametrize(
    "invoice_date,expected",
    [
        ("2026-07-31", RevisionOutcome.ADMITTED),
        ("2026-07-30", RevisionOutcome.INVALID),
        ("2026-10-31", RevisionOutcome.ADMITTED),
        ("2026-11-01", RevisionOutcome.INVALID),
    ],
)
def test_dates_use_original_submission_window_not_correction_date(
    connection, invoice_date, expected
):
    event, context = seed(connection)
    with write_transaction(connection):
        result = attempt(
            connection, event, context, raw_input=payload(invoice_date=invoice_date)
        )
        assert result.outcome is expected
        if expected is RevisionOutcome.INVALID:
            assert result.reason_code is RevisionReason.INVALID_INVOICE_DATE
            assert result.after == result.before
            assert result.attempted_revision_id is not None
            assert connection.execute(
                "SELECT disposition,evidence_version FROM claim_revisions WHERE revision_id=?",
                (result.attempted_revision_id,),
            ).fetchone() == ("INVALID", None)
            assert receipt(connection, result)["context_after"] is None
        else:
            assert_current_context(connection, result)


@pytest.mark.parametrize(
    "guard,value",
    [
        ("expected_status", "HUMAN_REVIEW"),
        ("expected_evidence_version", 2),
        ("expected_state_version", 3),
    ],
)
def test_stale_precedes_validation_and_context_inspection(
    connection, monkeypatch, guard, value
):
    event, context = seed(connection)

    def forbidden(*args, **kwargs):
        raise AssertionError("Stale admission must not inspect context or candidate")

    monkeypatch.setattr(admission_store, "read_active_revision_context", forbidden)
    with write_transaction(connection):
        before = dict(get_claim(connection, context.state.anchor.claim_id))
        result = attempt(connection, event, context, raw_input={}, **{guard: value})
        assert result.outcome is RevisionOutcome.STALE
        assert result.attempted_revision_id is not None
        assert dict(get_claim(connection, result.claim_id)) == before
        assert (
            connection.execute(
                "SELECT evidence_version FROM claim_events WHERE event_id=?",
                (result.event_id,),
            ).fetchone()[0]
            is None
        )


@pytest.mark.parametrize(
    "status", [None, "CANCELLED", "POLICY_RESTRICTION", "PROCESSABLE"]
)
def test_matching_noneditable_status_is_event_only(connection, status):
    event, context = seed(connection)
    with write_transaction(connection):
        # NULL's schema invariant requires the original initial state version.
        version = 1 if status is None else 2
        connection.execute(
            "UPDATE claims SET status=?,reason_code=NULL,state_version=? WHERE claim_id=?",
            (status, version, context.state.anchor.claim_id),
        )
        result = attempt(
            connection,
            event,
            context,
            expected_status=status,
            expected_state_version=version,
            raw_input={},
        )
        assert result.outcome is RevisionOutcome.NOT_EDITABLE
        assert result.attempted_revision_id is None
        assert result.after == result.before


@pytest.mark.parametrize(
    "blocker_status", [None, "NEED_INFO", "HUMAN_REVIEW", "PROCESSABLE"]
)
def test_duplicate_precedes_allowance_and_preserves_old_identity(
    connection, monkeypatch, blocker_status
):
    event, context = seed(connection)
    with write_transaction(connection):
        blocker = insert_initial_claim(
            connection, raw_input=payload(invoice_number="blocked"), submitted_at=NOW
        )
        if blocker_status is not None:
            connection.execute(
                "UPDATE claims SET status=? WHERE claim_id=?", (blocker_status, blocker)
            )
        monkeypatch.setattr(
            admission_store,
            "assess_candidate_allowance",
            lambda *a, **k: pytest.fail("Duplicate must precede allowance"),
        )
        before = dict(get_claim(connection, context.state.anchor.claim_id))
        result = attempt(
            connection,
            event,
            context,
            raw_input=payload(
                invoice_number=" BLOCKED ", requested_reimbursement="1100"
            ),
        )
        assert result.outcome is RevisionOutcome.DUPLICATE_CONFLICT
        assert dict(get_claim(connection, result.claim_id)) == before
        assert receipt(connection, result)["details"]["blocking_claim_id"] == blocker
        assert connection.execute(
            "SELECT disposition,evidence_version FROM claim_revisions WHERE revision_id=?",
            (result.attempted_revision_id,),
        ).fetchone() == ("DUPLICATE_CONFLICT", None)


def consumed_claim(connection, **changes):
    claim_id = insert_initial_claim(
        connection, raw_input=payload(**changes), submitted_at=NOW
    )
    connection.execute(
        "UPDATE claims SET status='PROCESSABLE' WHERE claim_id=?", (claim_id,)
    )
    return claim_id


def test_allowance_restriction_keeps_last_valid_evidence_and_identity(connection):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        before = dict(get_claim(connection, context.state.anchor.claim_id))
        result = attempt(
            connection,
            event,
            context,
            raw_input=payload(
                employee_id="different",
                invoice_number="new-identity",
                invoice_item_amount="40000",
                requested_reimbursement="35000",
            ),
        )
        assert result.outcome is RevisionOutcome.POLICY_RESTRICTION
        assert result.allowance.requested == Decimal("35000")
        current = dict(get_claim(connection, result.claim_id))
        for key in (
            "current_revision_id",
            "current_evidence_version",
            "normalized_employee_id",
            "normalized_merchant_name",
            "normalized_invoice_number",
            "invoice_line_number",
        ):
            assert current[key] == before[key]
        assert current["status"] == "POLICY_RESTRICTION"
        assert current["state_version"] == before["state_version"] + 1
        terminal = assert_current_context(connection, result)
        assert terminal.mode is ContextMode.TERMINAL_RESTRICTION
        assert terminal.obligation is terminal.consumption is None
        stored = receipt(connection, result)
        failed = connection.execute(
            "SELECT disposition,evidence_version,requested_reimbursement FROM claim_revisions WHERE revision_id=?",
            (result.attempted_revision_id,),
        ).fetchone()
        assert failed == ("ALLOWANCE_FAILURE", None, "35000")
        attempted_event = connection.execute(
            "SELECT revision_id,evidence_version FROM claim_events WHERE event_id=?",
            (stored["attempt_event_id"],),
        ).fetchone()
        assert attempted_event == (result.attempted_revision_id, None)
        assert stored["identity_before"] == stored["identity_after"]
        # The retained old key is released by terminal status; the candidate key
        # was never acquired. Both can now be submitted as distinct new claims.
        insert_initial_claim(connection, raw_input=payload(), submitted_at=NOW)
        insert_initial_claim(
            connection,
            raw_input=payload(employee_id="different", invoice_number="new-identity"),
            submitted_at=NOW,
        )


@pytest.mark.parametrize(
    "candidate,consumer,restricted",
    [
        (
            {},
            {
                "invoice_number": "used",
                "invoice_item_amount": "30000",
                "requested_reimbursement": "30000",
            },
            True,
        ),
        (
            {"employee_id": "other"},
            {
                "invoice_number": "used",
                "invoice_item_amount": "30000",
                "requested_reimbursement": "30000",
            },
            False,
        ),
        (
            {"reimbursement_category": "SMARTPHONE"},
            {
                "invoice_number": "used",
                "invoice_item_amount": "30000",
                "requested_reimbursement": "30000",
            },
            False,
        ),
        (
            {"reimbursement_category": "BROADBAND"},
            {
                "invoice_number": "used",
                "reimbursement_category": "BROADBAND",
                "requested_reimbursement": "3000",
                "invoice_item_amount": "3000",
            },
            True,
        ),
        (
            {"reimbursement_category": "BROADBAND", "invoice_date": "2026-09-01"},
            {
                "invoice_number": "used",
                "reimbursement_category": "BROADBAND",
                "requested_reimbursement": "3000",
                "invoice_item_amount": "3000",
            },
            False,
        ),
        (
            {"reimbursement_category": "BUSINESS_HOTEL"},
            {
                "invoice_number": "used",
                "invoice_item_amount": "30000",
                "requested_reimbursement": "30000",
            },
            False,
        ),
    ],
)
def test_allowance_uses_candidate_employee_category_and_invoice_period(
    connection, candidate, consumer, restricted
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        consumed_claim(connection, **consumer)
        result = attempt(connection, event, context, raw_input=payload(**candidate))
        assert result.outcome is (
            RevisionOutcome.POLICY_RESTRICTION
            if restricted
            else RevisionOutcome.ADMITTED
        )
        assert_current_context(connection, result)


@pytest.mark.parametrize(
    "first_outcome", ["admitted", "invalid", "event_only", "restricted"]
)
def test_existing_operation_ids_fail_without_writes_and_do_not_execute_replay(
    connection, first_outcome
):
    event, context = no_action_seed(connection)
    raw = payload()
    if first_outcome == "invalid":
        raw = {}
    elif first_outcome == "event_only":
        event = "mismatching-assertion"
    elif first_outcome == "restricted":
        raw = payload(invoice_item_amount="40000", requested_reimbursement="35000")
    operation = str(uuid4())
    with write_transaction(connection):
        attempt(connection, event, context, operation_id=operation, raw_input=raw)
        before = snapshot(connection)
        with pytest.raises(OperationIdConflict):
            attempt(connection, event, context, operation_id=operation, raw_input=raw)
        assert snapshot(connection) == before


@pytest.mark.parametrize(
    "failure",
    [
        "accepted_event",
        "restriction_event",
        "revision_insert",
        "suppressed_update",
        "after_update",
    ],
)
def test_operation_failures_roll_back_all_candidate_work_but_preserve_prior_caller_work(
    connection, failure
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        prior = insert_initial_claim(
            connection,
            raw_input=payload(invoice_number="earlier-caller-work"),
            submitted_at=NOW,
        )
        if failure == "revision_insert":
            trigger = "CREATE TEMP TRIGGER fail_revision BEFORE INSERT ON claim_revisions BEGIN SELECT RAISE(ABORT,'fixture revision failure'); END"
        elif failure in ("accepted_event", "restriction_event"):
            kind = (
                "CLAIM_REVISION_ADMITTED"
                if failure == "accepted_event"
                else "CLAIM_REVISION_RESTRICTED"
            )
            trigger = f"CREATE TEMP TRIGGER fail_event BEFORE INSERT ON claim_events WHEN NEW.event_kind='{kind}' BEGIN SELECT RAISE(ABORT,'fixture event failure'); END"
        else:
            action = (
                "SELECT RAISE(IGNORE);"
                if failure == "suppressed_update"
                else "SELECT RAISE(FAIL,'fixture after update failure');"
            )
            timing = "BEFORE" if failure == "suppressed_update" else "AFTER"
            trigger = f"CREATE TEMP TRIGGER fail_update {timing} UPDATE ON claims BEGIN {action} END"
        connection.execute(trigger)
        before = snapshot(connection)
        raw = (
            payload(
                invoice_number="candidate",
                invoice_item_amount="40000",
                requested_reimbursement="35000",
            )
            if failure == "restriction_event"
            else payload(invoice_number="candidate")
        )
        with pytest.raises((sqlite3.IntegrityError, RuntimeError)):
            attempt(connection, event, context, raw_input=raw)
        assert snapshot(connection) == before
        assert get_claim(connection, prior) is not None
        assert connection.in_transaction


def test_outer_rollback_removes_admission_receipt_and_allows_fresh_operation(
    connection,
):
    event, context = seed(connection)
    operation = str(uuid4())
    original = snapshot(connection)
    with pytest.raises(RuntimeError):
        with write_transaction(connection):
            attempt(connection, event, context, operation_id=operation)
            raise RuntimeError("outer fixture rollback")
    assert snapshot(connection) == original
    with write_transaction(connection):
        result = attempt(connection, event, context, operation_id=operation)
        assert result.outcome is RevisionOutcome.ADMITTED


def test_storage_level_correction_detaches_context_and_cannot_be_admitted_implicitly(
    connection,
):
    event, context = seed(connection)
    with write_transaction(connection):
        changed = correct_claim(
            connection,
            claim_id=context.state.anchor.claim_id,
            operation_id=str(uuid4()),
            action_kind="ORDINARY_CORRECTION",
            expected_status="NEED_INFO",
            expected_evidence_version=1,
            expected_state_version=2,
            raw_input=payload(),
            occurred_at=NOW,
        )
        result = attempt(
            connection,
            event,
            context,
            expected_evidence_version=changed.evidence_version_after,
            expected_state_version=changed.state_version_after,
        )
        assert result.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
        assert result.reason_code is RevisionReason.CONTEXT_UNAVAILABLE


def test_malformed_context_propagates_without_creating_an_operation(connection):
    event, context = seed(
        connection, mutate=lambda details: details["context_after"].update(version=2)
    )
    with write_transaction(connection):
        before = snapshot(connection)
        with pytest.raises(MalformedAdmissionContext):
            attempt(connection, event, context)
        assert snapshot(connection) == before


@pytest.mark.parametrize(
    "overrides",
    [
        {"action": RevisionAction.SEMANTIC_RESPONSE},
        {"action": "ORDINARY_CORRECTION"},
        {"operation_id": "invalid"},
        {"expected_evidence_version": True},
        {"expected_state_version": 0},
        {"raw_input": []},
        {"occurred_at": datetime(2026, 1, 1)},
        {"context_event_id": ""},
    ],
)
def test_invalid_internal_arguments_write_nothing(connection, overrides):
    event, context = seed(connection)
    with write_transaction(connection):
        before = snapshot(connection)
        with pytest.raises((TypeError, ValueError)):
            attempt(connection, event, context, **overrides)
        assert snapshot(connection) == before


def test_all_counters_preserved_at_nonzero_bounds(connection):
    counts = RevisionCounters(1, 1, 2, 2)
    event, context = seed(
        connection,
        mutate=lambda details: details["context_after"].update(
            counters={name: getattr(counts, name) for name in COUNTER_NAMES}
        ),
    )
    with write_transaction(connection):
        connection.execute(
            "UPDATE claims SET uncertain_item_corrections=1,reliable_item_corrections=1,category_corrections=2,semantic_responses=2 WHERE claim_id=?",
            (context.state.anchor.claim_id,),
        )
        result = attempt(
            connection, event, context, raw_input=payload(requested_reimbursement="900")
        )
        assert result.before.counters == result.after.counters == counts
        assert_current_context(connection, result)


def test_context_assertion_mismatch_is_audited_without_mutation(connection):
    event, context = seed(connection)
    with write_transaction(connection):
        before = dict(get_claim(connection, context.state.anchor.claim_id))
        result = attempt(connection, "older-or-foreign-context", context)
        assert result.reason_code is RevisionReason.CONTEXT_MISMATCH
        assert result.context_before_event_id == event
        assert receipt(connection, result)["context_before"] is not None
        assert dict(get_claim(connection, result.claim_id)) == before


def test_unrelated_global_event_id_cannot_be_reused(connection):
    event, context = seed(connection)
    with write_transaction(connection):
        before = snapshot(connection)
        with pytest.raises(OperationIdConflict):
            attempt(connection, event, context, operation_id=event)
        assert snapshot(connection) == before


def test_committed_admission_and_receipt_remain_readable_in_later_transaction(
    connection,
):
    event, context = seed(connection)
    with write_transaction(connection):
        result = attempt(connection, event, context)
    with write_transaction(connection):
        assert_current_context(connection, result)
        stored = receipt(connection, result)
        assert stored["format"] == "revision-admission-receipt"
        assert stored["version"] == 1
        assert stored["result"]["operation_id"] == result.operation_id
        assert stored["occurred_at"] == LATER.isoformat(timespec="microseconds")
        assert "occurred_at" not in stored["request"]
        assert stored["context_after"]["previous_context_event_id"] == event


def test_input_is_captured_and_candidate_validated_once(connection, monkeypatch):
    event, context = seed(connection)
    raw = payload(requested_reimbursement="900")
    captures = []
    validations = []
    capture = admission_store.encode_raw_evidence
    validate = admission_store.ClaimInput.model_validate

    def recording_capture(value):
        captures.append(value is raw)
        return capture(value)

    def recording_validate(value, **options):
        validations.append(value is raw)
        return validate(value, **options)

    monkeypatch.setattr(admission_store, "encode_raw_evidence", recording_capture)
    monkeypatch.setattr(
        admission_store.ClaimInput, "model_validate", recording_validate
    )
    with write_transaction(connection):
        result = attempt(connection, event, context, raw_input=raw)
        assert result.outcome is RevisionOutcome.ADMITTED
    assert captures == [True]
    assert validations.count(True) == 1


def test_nonstandard_row_factory_and_caller_savepoint_are_preserved(connection):
    event, context = seed(connection)
    with write_transaction(connection):
        connection.execute("SAVEPOINT caller_checkpoint")

        def row_factory(cursor, row):
            return dict(zip((part[0] for part in cursor.description), row, strict=True))

        connection.row_factory = row_factory
        result = attempt(connection, event, context)
        assert result.outcome is RevisionOutcome.ADMITTED
        assert connection.row_factory is row_factory
        assert connection.in_transaction
        connection.execute("ROLLBACK TO SAVEPOINT caller_checkpoint")
        connection.execute("RELEASE SAVEPOINT caller_checkpoint")
        assert get_claim(connection, result.claim_id)["state_version"] == 2


def test_admission_requires_transaction_and_standard_text_decoding(connection):
    event, context = seed(connection)
    with pytest.raises(ValueError):
        attempt(connection, event, context)
    with write_transaction(connection):
        connection.text_factory = bytes
        with pytest.raises(ValueError):
            attempt(connection, event, context)
        connection.text_factory = str
        assert (
            get_claim(connection, context.state.anchor.claim_id)["state_version"] == 2
        )


def test_unrelated_identity_update_integrity_error_is_not_a_duplicate(connection):
    event, context = seed(connection)
    with write_transaction(connection):
        connection.execute(
            "CREATE TEMP TRIGGER unrelated_failure BEFORE UPDATE ON claims BEGIN SELECT RAISE(ABORT,'unrelated constraint'); END"
        )
        before = snapshot(connection)
        with pytest.raises(sqlite3.IntegrityError, match="unrelated constraint"):
            attempt(connection, event, context)
        assert snapshot(connection) == before


def test_transaction_wide_abort_preserves_original_error_and_allows_fresh_retry(
    connection,
):
    event, context = seed(connection)
    operation = str(uuid4())
    with pytest.raises(sqlite3.IntegrityError, match="fixture transaction abort"):
        with write_transaction(connection):
            connection.execute(
                "CREATE TEMP TRIGGER abort_admission BEFORE UPDATE ON claims BEGIN SELECT RAISE(ROLLBACK,'fixture transaction abort'); END"
            )
            attempt(connection, event, context, operation_id=operation)
    assert not connection.in_transaction
    with write_transaction(connection):
        # The temporary trigger was created inside the aborted transaction too.
        result = attempt(connection, event, context, operation_id=operation)
        assert result.outcome is RevisionOutcome.ADMITTED


def test_human_review_corrections_remain_human_review_pending_evaluation(connection):
    event, context = no_action_seed(connection)
    human_event = str(uuid4())
    human = replace(
        context,
        state=replace(
            context.state,
            anchor=replace(
                context.state.anchor, status="HUMAN_REVIEW", state_version=3
            ),
        ),
        previous_context_event_id=event,
    )
    with write_transaction(connection):
        connection.execute(
            "UPDATE claims SET status='HUMAN_REVIEW',state_version=3 WHERE claim_id=?",
            (human.state.anchor.claim_id,),
        )
        insert_context_event(connection, human_event, human, from_status="NEED_INFO")
        result = attempt(
            connection,
            human_event,
            human,
            raw_input=payload(employee_justification="Revised purpose"),
        )
        assert result.outcome is RevisionOutcome.ADMITTED
        assert result.after.anchor.status == "HUMAN_REVIEW"
        assert result.after.reason_code == PENDING_EVALUATION_REASON
        assert_current_context(connection, result)
