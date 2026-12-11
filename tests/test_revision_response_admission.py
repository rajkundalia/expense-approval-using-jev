"""Counted admission through real context validation; producers are fixtures only."""

import json
import sqlite3
from dataclasses import asdict, replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_revision_admission_execution import (
    LATER,
    assert_current_context,
    attempt,
    no_action_seed,
    receipt,
    snapshot,
)
from test_revision_context import (
    ACTIONS,
    NOW,
    insert_context_event,
    open_context,
    payload,
    seed,
)

import expense_approval._revision_admission_store as admission_store
from expense_approval.claim_store import get_claim, insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evaluation_store import complete_evaluation, create_evaluation
from expense_approval.revision_admission import (
    ACTION_COUNTER,
    COUNTER_LIMITS,
    COUNTER_NAMES,
    PENDING_EVALUATION_REASON,
    RevisionAction,
    RevisionCounters,
    RevisionOutcome,
    RevisionReason,
)
from expense_approval.revision_context import (
    SEMANTIC_QUESTION,
    ContextMode,
    RequestReason,
    read_active_revision_context,
)

REASONS = tuple(RequestReason)
COUNTED_ACTIONS = tuple(ACTION_COUNTER)


@pytest.fixture(autouse=True)
def trusted_legacy_origin_premise(monkeypatch):
    """Isolate M11 mechanics using pre-M16 future-producer fixtures.

    These SQL fixtures never established J2 application provenance. M16's
    production origin requirement is exercised without this premise in the
    test_j2_application modules, including legacy-origin rejection.
    """
    from expense_approval import _j2_application_origin

    monkeypatch.setattr(
        _j2_application_origin,
        "require_semantic_lineage",
        lambda connection, context: None,
    )


@pytest.fixture
def connection(tmp_path):
    path = tmp_path / "response-admission.sqlite3"
    initialize_database(path)
    with connect_database(path) as connected:
        yield connected


def seed_counts(connection, reason, counters):
    event, original = seed(
        connection,
        reason,
        mutate=lambda details: details["context_after"].update(
            counters=asdict(counters)
        ),
    )
    with write_transaction(connection):
        connection.execute(
            """UPDATE claims SET uncertain_item_corrections=?,
                reliable_item_corrections=?,category_corrections=?,semantic_responses=?
                WHERE claim_id=?""",
            (
                *(getattr(counters, name) for name in COUNTER_NAMES),
                original.state.anchor.claim_id,
            ),
        )
        actual = read_active_revision_context(
            connection, claim_id=original.state.anchor.claim_id, context_event_id=event
        )
        assert actual.reason_code is None
    return event, actual.context


def fixture_next_request(connection, previous_event, previous, reason):
    """Future-producer fixture after unchanged-value admission; never application issuance."""
    event, question = str(uuid4()), str(uuid4())
    anchor = replace(
        previous.state.anchor, state_version=previous.state.anchor.state_version + 1
    )
    opened = open_context(
        reason,
        claim=anchor.claim_id,
        revision=anchor.revision_id,
        event=event,
        question=question,
    )
    context = replace(
        opened,
        state=replace(opened.state, anchor=anchor, counters=previous.state.counters),
        obligation=replace(opened.obligation, origin_anchor=anchor),
        previous_context_event_id=previous_event,
    )
    if reason is RequestReason.SEMANTIC_CLARIFICATION:
        connection.execute(
            """INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,
                evidence_version,revision_id,details_json) VALUES (?,?,?,?,?,?,?)""",
            (
                question,
                anchor.claim_id,
                LATER.isoformat(),
                SEMANTIC_QUESTION,
                anchor.evidence_version,
                anchor.revision_id,
                json.dumps(
                    {
                        "format": "semantic-question",
                        "version": 1,
                        "question_revision": context.obligation.question_revision,
                        "text": context.obligation.question_text,
                        "category": "WELLNESS",
                        "evidence_anchor": asdict(anchor),
                    }
                ),
            ),
        )
    connection.execute(
        "UPDATE claims SET state_version=?,reason_code=?,outstanding_question_event_id=? WHERE claim_id=?",
        (
            anchor.state_version,
            context.state.reason_code,
            context.state.question_event_id,
            anchor.claim_id,
        ),
    )
    insert_context_event(
        connection, event, context, from_status=previous.state.anchor.status
    )
    assert (
        read_active_revision_context(
            connection, claim_id=anchor.claim_id, context_event_id=event
        ).context
        == context
    )
    return event, context


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("last_opportunity", [False, True])
def test_unchanged_responses_increment_only_designated_counter_atomically(
    connection, reason, last_opportunity
):
    action = ACTIONS[reason]
    counter = ACTION_COUNTER[action]
    maximum = COUNTER_LIMITS[COUNTER_NAMES.index(counter)]
    counts = replace(
        RevisionCounters(1, 1, 2, 2),
        **{counter: maximum - 1 if last_opportunity else 0},
    )
    event, context = seed_counts(connection, reason, counts)
    with write_transaction(connection):
        result = attempt(connection, event, context, action=action)
        assert result.outcome is RevisionOutcome.ADMITTED
        assert result.action is action
        assert result.after.counters == replace(
            counts, **{counter: getattr(counts, counter) + 1}
        )
        assert result.after.anchor.status == context.state.anchor.status
        assert result.after.reason_code == PENDING_EVALUATION_REASON
        assert result.after.question_event_id is None
        successor = assert_current_context(connection, result)
        assert successor.mode is ContextMode.AWAITING_EVALUATION
        assert successor.obligation is None
        assert successor.consumption.obligation == context.obligation
        assert successor.consumption.admission_event_id == result.event_id
        assert successor.consumption.counter_before == getattr(counts, counter)
        assert successor.consumption.counter_after == getattr(counts, counter) + 1
        record = receipt(connection, result)
        assert record["request"]["action"] == action.value
        assert (
            record["context_before"]["obligation"]["context_id"]
            == context.obligation.context_id
        )
        assert (
            record["context_after"]["consumption"]["admission_event_id"]
            == result.event_id
        )
        assert connection.execute(
            "SELECT action_kind,disposition FROM claim_revisions WHERE revision_id=?",
            (result.attempted_revision_id,),
        ).fetchone() == (action.value, "ACCEPTED")


@pytest.mark.parametrize("reason", REASONS)
def test_multifield_response_consumes_one_action_and_retains_original_provenance(
    connection, reason
):
    event, context = seed(connection, reason)
    with write_transaction(connection):
        original = connection.execute(
            "SELECT raw_evidence_json FROM claim_revisions WHERE revision_id=?",
            (context.state.anchor.revision_id,),
        ).fetchone()[0]
        result = attempt(
            connection,
            event,
            context,
            action=ACTIONS[reason],
            raw_input=payload(
                employee_id="other",
                invoice_number="replacement",
                invoice_item_name="Phone",
                reimbursement_category="SMARTPHONE",
                employee_justification="For my own use",
                invoice_item_amount="1500",
                requested_reimbursement="1100",
            ),
        )
        assert result.outcome is RevisionOutcome.ADMITTED
        after = assert_current_context(connection, result)
        assert after.state.counters == replace(
            context.state.counters, **{ACTION_COUNTER[ACTIONS[reason]]: 1}
        )
        assert after.consumption.obligation == context.obligation
        assert (
            dict(after.consumption.obligation.fields)["reimbursement_category"]
            == "WELLNESS"
        )
        assert (
            get_claim(connection, result.claim_id)["current_reimbursement_category"]
            == "SMARTPHONE"
        )
        assert (
            connection.execute(
                "SELECT raw_evidence_json FROM claim_revisions WHERE revision_id=?",
                (context.state.anchor.revision_id,),
            ).fetchone()[0]
            == original
        )
        if reason is RequestReason.SEMANTIC_CLARIFICATION:
            assert (
                after.consumption.obligation.question_event_id
                == context.state.question_event_id
            )
            assert (
                after.consumption.obligation.origin_anchor.revision_id
                == context.state.anchor.revision_id
            )
            assert (
                receipt(connection, result)["context_after"]["consumption"][
                    "obligation"
                ]["question_text"]
                == context.obligation.question_text
            )
            assert (
                connection.execute(
                    "SELECT count(*) FROM claim_events WHERE event_id=?",
                    (context.state.question_event_id,),
                ).fetchone()[0]
                == 1
            )


@pytest.mark.parametrize("reason", REASONS)
def test_exhaustion_is_event_only_without_evidence_counter_or_lifecycle_changes(
    connection, reason
):
    event, context = seed_counts(connection, reason, RevisionCounters(1, 1, 2, 2))
    with write_transaction(connection):
        before = dict(get_claim(connection, context.state.anchor.claim_id))
        revisions = connection.execute(
            "SELECT count(*) FROM claim_revisions"
        ).fetchone()[0]
        result = attempt(
            connection,
            event,
            context,
            action=ACTIONS[reason],
            raw_input=payload(
                invoice_date="2026-07-30",
                invoice_item_amount="40000",
                requested_reimbursement="35000",
            ),
        )
        assert result.outcome is RevisionOutcome.LIMIT_REACHED
        assert result.reason_code is RevisionReason.RESPONSE_OPPORTUNITY_EXHAUSTED
        assert result.attempted_revision_id is None
        assert result.after == result.before
        assert dict(get_claim(connection, result.claim_id)) == before
        assert (
            connection.execute("SELECT count(*) FROM claim_revisions").fetchone()[0]
            == revisions
        )
        assert receipt(connection, result)["context_after"] is None
        assert (
            read_active_revision_context(
                connection, claim_id=result.claim_id, context_event_id=event
            ).context
            == context
        )


@pytest.mark.parametrize(
    "reason", [RequestReason.J1_CATEGORY_MISMATCH, RequestReason.SEMANTIC_CLARIFICATION]
)
def test_two_opportunities_have_distinct_consumption_and_third_response_is_rejected(
    connection, reason
):
    event, context = seed(connection, reason)
    counter = ACTION_COUNTER[ACTIONS[reason]]
    with write_transaction(connection):
        first = attempt(connection, event, context, action=ACTIONS[reason])
        after_first = assert_current_context(connection, first)
        next_event, next_context = fixture_next_request(
            connection, first.event_id, after_first, reason
        )
        second = attempt(connection, next_event, next_context, action=ACTIONS[reason])
        after_second = assert_current_context(connection, second)
        assert getattr(after_second.state.counters, counter) == 2
        assert (
            after_second.consumption.obligation.context_id
            != after_first.consumption.obligation.context_id
        )
        final_event, final_context = fixture_next_request(
            connection, second.event_id, after_second, reason
        )
        third = attempt(connection, final_event, final_context, action=ACTIONS[reason])
        assert third.outcome is RevisionOutcome.LIMIT_REACHED
        assert third.after.anchor.status == "NEED_INFO"
        assert (
            receipt(connection, first)["context_after"]["consumption"][
                "admission_event_id"
            ]
            == first.event_id
        )


@pytest.mark.parametrize(
    "first_reason,next_reason",
    [
        (RequestReason.J1_INSUFFICIENT_INFORMATION, RequestReason.J1_MIXED_ITEMS),
        (RequestReason.J1_MIXED_ITEMS, RequestReason.J1_INSUFFICIENT_INFORMATION),
    ],
)
def test_reliable_item_counter_is_shared_across_label_changes(
    connection, first_reason, next_reason
):
    event, context = seed(connection, first_reason)
    with write_transaction(connection):
        first = attempt(
            connection, event, context, action=RevisionAction.RELIABLE_ITEM_RESPONSE
        )
        after = assert_current_context(connection, first)
        next_event, next_context = fixture_next_request(
            connection, first.event_id, after, next_reason
        )
        result = attempt(
            connection,
            next_event,
            next_context,
            action=RevisionAction.RELIABLE_ITEM_RESPONSE,
        )
        assert result.outcome is RevisionOutcome.LIMIT_REACHED
        assert result.after.counters.reliable_item_corrections == 1
        assert result.after == result.before


@pytest.mark.parametrize(
    "reason,wrong_action",
    [
        (reason, action)
        for reason in REASONS
        for action in COUNTED_ACTIONS
        if action is not ACTIONS[reason]
    ],
)
def test_wrong_action_is_rejected_without_counter_or_revision_changes(
    connection, reason, wrong_action
):
    event, context = seed(connection, reason)
    with write_transaction(connection):
        before = dict(get_claim(connection, context.state.anchor.claim_id))
        result = attempt(
            connection,
            event,
            context,
            action=wrong_action,
            raw_input=payload(invoice_date="2026-07-30"),
        )
        assert result.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
        assert result.reason_code is RevisionReason.ACTION_CONTEXT_MISMATCH
        assert result.attempted_revision_id is None
        assert dict(get_claim(connection, result.claim_id)) == before


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize(
    "bad_input", [{}, {"requested_reimbursement": "0"}, {"invoice_date": "2026-07-30"}]
)
def test_failed_validation_preserves_opportunity_and_valid_fresh_resubmission_counts_once(
    connection, reason, bad_input
):
    counter = ACTION_COUNTER[ACTIONS[reason]]
    maximum = COUNTER_LIMITS[COUNTER_NAMES.index(counter)]
    counts = replace(RevisionCounters(1, 1, 2, 2), **{counter: maximum - 1})
    event, context = seed_counts(connection, reason, counts)
    with write_transaction(connection):
        rejected = attempt(
            connection,
            event,
            context,
            action=ACTIONS[reason],
            raw_input={} if not bad_input else payload(**bad_input),
        )
        assert rejected.outcome is RevisionOutcome.INVALID
        assert rejected.after == rejected.before
        assert rejected.after.counters == context.state.counters
        assert (
            read_active_revision_context(
                connection, claim_id=rejected.claim_id, context_event_id=event
            ).context
            == context
        )
        accepted = attempt(connection, event, context, action=ACTIONS[reason])
        assert accepted.outcome is RevisionOutcome.ADMITTED
        assert accepted.operation_id != rejected.operation_id
        assert getattr(accepted.after.counters, counter) == maximum
        assert_current_context(connection, accepted)


@pytest.mark.parametrize("reason", REASONS)
def test_duplicate_conflict_preserves_active_response_and_precedes_allowance(
    connection, monkeypatch, reason
):
    event, context = seed(connection, reason)
    with write_transaction(connection):
        insert_initial_claim(
            connection, raw_input=payload(invoice_number="blocked"), submitted_at=NOW
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                admission_store,
                "assess_candidate_allowance",
                lambda *a, **k: pytest.fail("Duplicate must precede allowance"),
            )
            result = attempt(
                connection,
                event,
                context,
                action=ACTIONS[reason],
                raw_input=payload(invoice_number="blocked"),
            )
        assert result.outcome is RevisionOutcome.DUPLICATE_CONFLICT
        assert result.after == result.before
        assert result.action is ACTIONS[reason]
        assert (
            read_active_revision_context(
                connection, claim_id=result.claim_id, context_event_id=event
            ).context
            == context
        )
        accepted = attempt(connection, event, context, action=ACTIONS[reason])
        assert accepted.outcome is RevisionOutcome.ADMITTED
        assert_current_context(connection, accepted)


@pytest.mark.parametrize("reason", REASONS)
def test_allowance_failure_is_terminal_without_response_acceptance_or_identity_replacement(
    connection, reason
):
    counter = ACTION_COUNTER[ACTIONS[reason]]
    maximum = COUNTER_LIMITS[COUNTER_NAMES.index(counter)]
    counts = replace(RevisionCounters(1, 1, 2, 2), **{counter: maximum - 1})
    event, context = seed_counts(connection, reason, counts)
    with write_transaction(connection):
        previous = dict(get_claim(connection, context.state.anchor.claim_id))
        result = attempt(
            connection,
            event,
            context,
            action=ACTIONS[reason],
            raw_input=payload(
                employee_id="other",
                invoice_number="candidate",
                invoice_item_amount="40000",
                requested_reimbursement="35000",
            ),
        )
        assert result.outcome is RevisionOutcome.POLICY_RESTRICTION
        assert result.after.counters == result.before.counters
        terminal = assert_current_context(connection, result)
        assert terminal.mode is ContextMode.TERMINAL_RESTRICTION
        assert terminal.obligation is terminal.consumption is None
        assert terminal.state.question_event_id is None
        current = get_claim(connection, result.claim_id)
        for field in (
            "normalized_employee_id",
            "normalized_invoice_number",
            "current_revision_id",
            "current_evidence_version",
        ):
            assert current[field] == previous[field]
        record = receipt(connection, result)
        assert (
            record["context_before"]["obligation"]["context_id"]
            == context.obligation.context_id
        )
        assert (
            record["result"]["before"]["counters"]
            == record["result"]["after"]["counters"]
        )
        assert connection.execute(
            "SELECT disposition,evidence_version FROM claim_revisions WHERE revision_id=?",
            (result.attempted_revision_id,),
        ).fetchone() == ("ALLOWANCE_FAILURE", None)


@pytest.mark.parametrize("reason", REASONS)
def test_stale_guards_preserve_counted_action_and_skip_context_validation(
    connection, monkeypatch, reason
):
    event, context = seed(connection, reason)
    monkeypatch.setattr(
        admission_store,
        "read_active_revision_context",
        lambda *a, **k: pytest.fail("Stale must precede context lookup"),
    )
    with write_transaction(connection):
        result = attempt(
            connection,
            event,
            context,
            action=ACTIONS[reason],
            expected_state_version=3,
            raw_input={},
        )
        assert result.outcome is RevisionOutcome.STALE
        assert result.action is ACTIONS[reason]
        assert result.after == result.before


@pytest.mark.parametrize("reason", REASONS)
def test_subsequent_ordinary_corrections_carry_consumption_and_cannot_smuggle_a_response(
    connection, reason
):
    event, context = seed(connection, reason)
    with write_transaction(connection):
        counted = attempt(connection, event, context, action=ACTIONS[reason])
        consumed = assert_current_context(connection, counted)
        ordinary = attempt(
            connection,
            counted.event_id,
            consumed,
            raw_input=payload(requested_reimbursement="900"),
        )
        carried = assert_current_context(connection, ordinary)
        assert carried.consumption == consumed.consumption
        assert ordinary.after.counters == counted.after.counters
        protected = (
            "employee_justification"
            if reason is RequestReason.SEMANTIC_CLARIFICATION
            else "invoice_item_name"
        )
        rejected = attempt(
            connection,
            ordinary.event_id,
            carried,
            raw_input=payload(
                requested_reimbursement="900", **{protected: "Another response"}
            ),
        )
        assert rejected.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
        assert rejected.reason_code is RevisionReason.PROTECTED_FIELDS_CHANGED
        assert rejected.after == rejected.before
        repeated = attempt(
            connection, ordinary.event_id, carried, action=ACTIONS[reason]
        )
        assert repeated.reason_code is RevisionReason.ACTION_CONTEXT_MISMATCH
        assert repeated.after.counters == counted.after.counters


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("failure", ["receipt", "revision", "counter_update"])
def test_count_increment_evidence_consumption_and_receipt_roll_back_together(
    connection, reason, failure
):
    event, context = seed(connection, reason)
    counter = ACTION_COUNTER[ACTIONS[reason]]
    with write_transaction(connection):
        prior = insert_initial_claim(
            connection,
            raw_input=payload(invoice_number="prior-caller-work"),
            submitted_at=NOW,
        )
        if failure == "receipt":
            sql = "CREATE TEMP TRIGGER abort_response BEFORE INSERT ON claim_events WHEN NEW.event_kind='CLAIM_REVISION_ADMITTED' BEGIN SELECT RAISE(ABORT,'fixture failure'); END"
        elif failure == "revision":
            sql = "CREATE TEMP TRIGGER abort_response BEFORE INSERT ON claim_revisions BEGIN SELECT RAISE(ABORT,'fixture failure'); END"
        else:
            sql = f"CREATE TEMP TRIGGER abort_response AFTER UPDATE OF {counter} ON claims BEGIN SELECT RAISE(FAIL,'fixture failure'); END"
        connection.execute(sql)
        before = snapshot(connection)
        with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
            attempt(connection, event, context, action=ACTIONS[reason])
        assert snapshot(connection) == before
        assert get_claim(connection, prior) is not None
        assert connection.in_transaction


@pytest.mark.parametrize("reason", REASONS)
def test_existing_operation_ids_and_new_attempts_cannot_recount_accepted_response(
    connection, reason
):
    event, context = seed(connection, reason)
    operation = str(uuid4())
    with write_transaction(connection):
        accepted = attempt(
            connection, event, context, action=ACTIONS[reason], operation_id=operation
        )
        after = assert_current_context(connection, accepted)
        before = snapshot(connection)
        replay = attempt(
            connection,
            event,
            context,
            action=ACTIONS[reason],
            operation_id=operation,
        )
        assert replay == replace(accepted, replayed=True)
        assert snapshot(connection) == before
        fresh = attempt(connection, accepted.event_id, after, action=ACTIONS[reason])
        assert fresh.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
        assert fresh.after.counters == accepted.after.counters


def test_semantic_acceptance_survives_recorded_technical_failure_and_retry(connection):
    event, context = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
    with write_transaction(connection):
        result = attempt(
            connection, event, context, action=RevisionAction.SEMANTIC_RESPONSE
        )
        before = dict(get_claim(connection, result.claim_id))
        for index in range(2):
            evaluation_id = str(uuid4())
            start = LATER + timedelta(seconds=index)
            create_evaluation(
                connection,
                evaluation_id=evaluation_id,
                claim_id=result.claim_id,
                evidence_version=result.after.anchor.evidence_version,
                evaluation_run_id=str(uuid4()),
                question_kind="J2",
                question_revision="fixture-purpose-v1",
                model_version="fixture-model",
                expected_status=result.after.anchor.status,
                expected_state_version=result.after.anchor.state_version,
                started_at=start,
                input_snapshot_json='{"fixture":true}',
            )
            complete_evaluation(
                connection,
                claim_id=result.claim_id,
                evaluation_id=evaluation_id,
                completed_at=start,
                response_json=None,
                failure_code="TIMEOUT",
            )
        assert dict(get_claim(connection, result.claim_id)) == before
        assert result.after.counters.semantic_responses == 1
        assert_current_context(connection, result)


@pytest.mark.parametrize("action", COUNTED_ACTIONS)
def test_no_open_obligation_cannot_accept_a_counted_response(connection, action):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        result = attempt(connection, event, context, action=action)
        assert result.reason_code is RevisionReason.ACTION_CONTEXT_MISMATCH
        assert result.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
        assert result.attempted_revision_id is None
        assert result.after == result.before


@pytest.mark.parametrize(
    "reason,eligibility",
    [
        *[(reason, "exhausted") for reason in REASONS],
        *[(reason, "eligible") for reason in REASONS],
        (RequestReason.SEMANTIC_CLARIFICATION, "wrong_action"),
        (RequestReason.SEMANTIC_CLARIFICATION, "no_obligation"),
    ],
)
def test_counted_eligibility_precedes_structural_validation(
    connection, reason, eligibility
):
    action = ACTIONS[reason]
    if eligibility == "exhausted":
        event, context = seed_counts(connection, reason, RevisionCounters(1, 1, 2, 2))
        expected_outcome = RevisionOutcome.LIMIT_REACHED
        expected_reason = RevisionReason.RESPONSE_OPPORTUNITY_EXHAUSTED
    elif eligibility == "no_obligation":
        event, context = no_action_seed(connection)
        expected_outcome = RevisionOutcome.ACTION_NOT_ALLOWED
        expected_reason = RevisionReason.ACTION_CONTEXT_MISMATCH
    else:
        event, context = seed(connection, reason)
        if eligibility == "wrong_action":
            action = next(
                candidate for candidate in COUNTED_ACTIONS if candidate is not action
            )
            expected_outcome = RevisionOutcome.ACTION_NOT_ALLOWED
            expected_reason = RevisionReason.ACTION_CONTEXT_MISMATCH
        else:
            expected_outcome = RevisionOutcome.INVALID
            expected_reason = RevisionReason.INVALID_FIELDS
    with write_transaction(connection):
        before = dict(get_claim(connection, context.state.anchor.claim_id))
        revision_count = connection.execute(
            "SELECT count(*) FROM claim_revisions"
        ).fetchone()[0]
        event_count = connection.execute(
            "SELECT count(*) FROM claim_events"
        ).fetchone()[0]
        result = attempt(connection, event, context, action=action, raw_input={})
        assert result.outcome is expected_outcome
        assert result.reason_code is expected_reason
        assert result.after == result.before
        assert dict(get_claim(connection, result.claim_id)) == before
        invalid = eligibility == "eligible"
        assert (result.attempted_revision_id is not None) == invalid
        assert bool(result.validation_issues) == invalid
        assert connection.execute("SELECT count(*) FROM claim_revisions").fetchone()[
            0
        ] == revision_count + int(invalid)
        assert (
            connection.execute("SELECT count(*) FROM claim_events").fetchone()[0]
            == event_count + 1
        )
        record = receipt(connection, result)
        assert record["context_after"] is None
        assert record["result"]["before"] == record["result"]["after"]
        assert (
            read_active_revision_context(
                connection, claim_id=result.claim_id, context_event_id=event
            ).context
            == context
        )


@pytest.mark.parametrize("reason", REASONS)
def test_outer_rollback_removes_acceptance_and_same_operation_can_be_freshly_retried(
    connection, reason
):
    event, context = seed(connection, reason)
    operation = str(uuid4())
    before = snapshot(connection)
    with pytest.raises(RuntimeError, match="fixture rollback"):
        with write_transaction(connection):
            accepted = attempt(
                connection,
                event,
                context,
                action=ACTIONS[reason],
                operation_id=operation,
            )
            assert_current_context(connection, accepted)
            raise RuntimeError("fixture rollback")
    assert snapshot(connection) == before
    with write_transaction(connection):
        fresh = attempt(
            connection, event, context, action=ACTIONS[reason], operation_id=operation
        )
        assert fresh.outcome is RevisionOutcome.ADMITTED
        assert getattr(fresh.after.counters, ACTION_COUNTER[ACTIONS[reason]]) == 1
        assert_current_context(connection, fresh)
