"""Durable revision replay, immutable receipt integrity and real writer races."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from threading import Event
from uuid import uuid4

import pytest
from test_revision_admission_execution import (
    LATER,
    assert_current_context,
    attempt,
    consumed_claim,
    no_action_seed,
    receipt,
    snapshot,
)
from test_revision_context import ACTIONS, NOW, payload, seed
from test_revision_response_admission import seed_counts

import expense_approval._revision_admission_store as admission_store
from expense_approval.claim_changes import (
    MalformedOperationReceipt,
    OperationIdConflict,
    UnverifiableReplayConflict,
    cancel_claim,
    correct_claim,
)
from expense_approval.claim_store import insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_admission import (
    ACTION_COUNTER,
    RevisionAction,
    RevisionCounters,
    RevisionOutcome,
    RevisionReason,
)
from expense_approval.revision_context import RequestReason


@pytest.fixture(autouse=True)
def trusted_legacy_origin_premise(monkeypatch):
    """Keep legacy M11 receipt/replay fixtures independent of the M16 producer.

    Historical legacy receipts must remain readable. Unmocked production origin
    and fresh-admission rejection cases live in test_j2_application_authority.
    """
    from expense_approval import _j2_application_origin

    monkeypatch.setattr(
        _j2_application_origin,
        "require_semantic_lineage",
        lambda connection, context: None,
    )


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "replay.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(database):
    with connect_database(database) as connected:
        yield connected


def cancel(connection, state):
    return cancel_claim(
        connection,
        operation_id=str(uuid4()),
        claim_id=state.anchor.claim_id,
        expected_status=state.anchor.status,
        expected_evidence_version=state.anchor.evidence_version,
        expected_state_version=state.anchor.state_version,
        occurred_at=LATER,
    )


@pytest.mark.parametrize(
    "reason,outcome",
    [
        # Acceptance and each response limit carry action-specific counter/context facts.
        *[(reason, RevisionOutcome.ADMITTED) for reason in (None, *RequestReason)],
        *[(reason, RevisionOutcome.LIMIT_REACHED) for reason in RequestReason],
        # Other receipt outcomes use the same reader for ordinary and counted actions.
        *[
            (reason, outcome)
            for reason in (None, RequestReason.SEMANTIC_CLARIFICATION)
            for outcome in RevisionOutcome
            if outcome not in (RevisionOutcome.ADMITTED, RevisionOutcome.LIMIT_REACHED)
        ],
    ],
)
def test_every_outcome_and_action_replays_committed_history_without_writes(
    connection, reason, outcome, monkeypatch
):
    action = RevisionAction.ORDINARY_CORRECTION if reason is None else ACTIONS[reason]
    if outcome is RevisionOutcome.LIMIT_REACHED:
        counter = ACTION_COUNTER[action]
        counts = replace(
            RevisionCounters(0, 0, 0, 0),
            **{
                counter: 2
                if counter in ("category_corrections", "semantic_responses")
                else 1
            },
        )
        event, context = seed_counts(connection, reason, counts)
    else:
        event, context = (
            no_action_seed(connection) if reason is None else seed(connection, reason)
        )
    raw, overrides = payload(), {}
    if outcome is RevisionOutcome.INVALID:
        raw = {}
    elif outcome is RevisionOutcome.DUPLICATE_CONFLICT:
        with write_transaction(connection):
            insert_initial_claim(
                connection, raw_input=payload(invoice_number="other"), submitted_at=NOW
            )
        raw = payload(invoice_number="other")
    elif outcome is RevisionOutcome.STALE:
        overrides["expected_state_version"] = 99
    elif outcome is RevisionOutcome.NOT_EDITABLE:
        with write_transaction(connection):
            cancel(connection, context.state)
        overrides.update(
            expected_status="CANCELLED",
            expected_state_version=context.state.anchor.state_version + 1,
        )
    elif outcome is RevisionOutcome.ACTION_NOT_ALLOWED:
        event = "wrong-context-assertion"
    elif outcome is RevisionOutcome.POLICY_RESTRICTION:
        raw = payload(invoice_item_amount="40000", requested_reimbursement="35000")
    operation = str(uuid4())
    with write_transaction(connection):
        original = attempt(
            connection,
            event,
            context,
            operation_id=operation,
            action=action,
            raw_input=raw,
            **overrides,
        )
        assert original.outcome is outcome
    with write_transaction(connection):
        # Mutable allowance changes cannot alter the recorded financial snapshot.
        consumed_claim(connection, invoice_number="later-consumer")
    before = snapshot(connection)
    statements = []
    connection.set_trace_callback(statements.append)
    monkeypatch.setattr(
        admission_store,
        "get_claim",
        lambda *args: pytest.fail("Fresh claim lookup during replay"),
    )
    monkeypatch.setattr(
        admission_store,
        "assess_candidate_allowance",
        lambda *args, **kwargs: pytest.fail("Financial reassessment during replay"),
    )
    with write_transaction(connection):
        replay = attempt(
            connection,
            event,
            context,
            operation_id=operation,
            action=action,
            raw_input=raw,
            occurred_at=LATER + timedelta(days=900),
            **overrides,
        )
    connection.set_trace_callback(None)
    assert replay == replace(original, replayed=True)
    assert snapshot(connection) == before
    assert not any(
        " FROM claims" in sql
        or sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "SAVEPOINT"))
        for sql in statements
    )


@pytest.mark.parametrize(
    "reason,later",
    [
        *[(reason, "admission") for reason in (None, *RequestReason)],
        *[(None, later) for later in ("legacy", "cancellation", "restriction")],
        (RequestReason.SEMANTIC_CLARIFICATION, "restriction"),
        (RequestReason.J1_MIXED_ITEMS, "restriction"),
    ],
)
def test_historical_acceptance_survives_later_changes(connection, reason, later):
    event, context = (
        no_action_seed(connection) if reason is None else seed(connection, reason)
    )
    action = RevisionAction.ORDINARY_CORRECTION if reason is None else ACTIONS[reason]
    operation = str(uuid4())
    with write_transaction(connection):
        original = attempt(
            connection, event, context, operation_id=operation, action=action
        )
        successor = assert_current_context(connection, original)
    with write_transaction(connection):
        if later == "cancellation":
            cancel(connection, original.after)
        elif later == "legacy":
            correct_claim(
                connection,
                action_kind="ORDINARY_CORRECTION",
                operation_id=str(uuid4()),
                claim_id=original.claim_id,
                expected_status=original.after.anchor.status,
                expected_evidence_version=original.after.anchor.evidence_version,
                expected_state_version=original.after.anchor.state_version,
                raw_input=payload(invoice_number="legacy"),
                occurred_at=LATER,
            )
        else:
            changes = {"invoice_number": "later"}
            if later == "restriction":
                changes.update(
                    invoice_item_amount="40000", requested_reimbursement="35000"
                )
                # Mixed-item consumption protects item price; request alone can exceed cap.
                changes["invoice_item_amount"] = (
                    "1200" if reason is RequestReason.J1_MIXED_ITEMS else "40000"
                )
                if reason is RequestReason.J1_MIXED_ITEMS:
                    consumed_claim(
                        connection,
                        requested_reimbursement="29500",
                        invoice_item_amount="30000",
                        invoice_number="balance",
                    )
                    changes["requested_reimbursement"] = "1000"
            attempt(
                connection, original.event_id, successor, raw_input=payload(**changes)
            )
    before = snapshot(connection)
    with write_transaction(connection):
        assert attempt(
            connection, event, context, operation_id=operation, action=action
        ) == replace(original, replayed=True)
    assert snapshot(connection) == before


@pytest.mark.parametrize(
    "change",
    [
        "order",
        "presence",
        "decimal",
        "whitespace",
        "action",
        "claim",
        "status",
        "evidence",
        "state",
        "context",
    ],
)
def test_exact_request_equivalence_and_metadata_conflicts(connection, change):
    event, context = no_action_seed(connection)
    operation, raw = str(uuid4()), payload()
    with write_transaction(connection):
        attempt(connection, event, context, operation_id=operation, raw_input=raw)
    override = {}
    if change == "order":
        raw = dict(reversed(list(raw.items())))
    elif change == "presence":
        raw["invoice_line_number"] = 1
    elif change == "decimal":
        raw["requested_reimbursement"] = Decimal("1000")
    elif change == "whitespace":
        raw["employee_id"] += " "
    else:
        override = {
            "action": {"action": RevisionAction.SEMANTIC_RESPONSE},
            "claim": {"claim_id": "absent"},
            "status": {"expected_status": "HUMAN_REVIEW"},
            "evidence": {"expected_evidence_version": 9},
            "state": {"expected_state_version": 9},
            "context": {"context_event_id": "other"},
        }[change]
    before = snapshot(connection)
    with write_transaction(connection), pytest.raises(OperationIdConflict) as error:
        attempt(
            connection,
            event,
            context,
            operation_id=operation,
            raw_input=raw,
            **override,
        )
    assert type(error.value) is OperationIdConflict
    assert snapshot(connection) == before


@pytest.mark.parametrize("original_incomplete", [True, False])
@pytest.mark.parametrize("metadata_mismatch", [True, False])
def test_metadata_precedes_incomplete_capture(
    connection, original_incomplete, metadata_mismatch
):
    event, context = no_action_seed(connection)
    operation = str(uuid4())
    raw = payload(extra=object()) if original_incomplete else payload()
    with write_transaction(connection):
        attempt(connection, event, context, operation_id=operation, raw_input=raw)
    retry = raw if original_incomplete else payload(extra=object())
    with write_transaction(connection), pytest.raises(OperationIdConflict) as error:
        attempt(
            connection,
            event,
            context,
            operation_id=operation,
            raw_input=retry,
            **({"claim_id": "different"} if metadata_mismatch else {}),
        )
    assert type(error.value) is (
        OperationIdConflict if metadata_mismatch else UnverifiableReplayConflict
    )


def rewrite_receipt(connection, result, mutate):
    """Deliberate corruption fixture bypasses immutable-history protection."""
    record = receipt(connection, result)
    mutate(record)
    connection.execute("DROP TRIGGER events_no_update")
    connection.execute(
        "UPDATE claim_events SET details_json=? WHERE event_id=?",
        (json.dumps(record), result.event_id),
    )


@pytest.mark.parametrize(
    "corruption",
    [
        "version",
        "extra",
        "bool_version",
        "replayed",
        "counter",
        "reason",
        "identity",
        "submission",
        "timestamp",
        "capture",
        "before",
        "after",
        "allowance",
        "period",
        "attempt",
        "diagnostics",
        "action",
        "guards",
        "consumption",
    ],
)
def test_malformed_receipts_precede_request_conflicts(connection, corruption):
    event, context = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
    operation = str(uuid4())
    with write_transaction(connection):
        original = attempt(
            connection,
            event,
            context,
            operation_id=operation,
            action=RevisionAction.SEMANTIC_RESPONSE,
        )

        def mutate(record):
            if corruption == "version":
                record["version"] = 2
            elif corruption == "extra":
                record["unknown"] = None
            elif corruption == "bool_version":
                record["version"] = True
            elif corruption == "replayed":
                record["result"]["replayed"] = True
            elif corruption == "counter":
                record["result"]["after"]["counters"]["semantic_responses"] = True
            elif corruption == "reason":
                record["result"]["reason_code"] = "INVALID_FIELDS"
            elif corruption == "identity":
                record["identity_before"]["normalized_invoice_number"] = "fabricated"
            elif corruption == "submission":
                record["original_submission"]["business_date"] = "2020-01-01"
            elif corruption == "timestamp":
                record["occurred_at"] = NOW.isoformat()
            elif corruption == "capture":
                record["request"]["raw_evidence_json"] = (
                    '{"format":"raw-evidence","version":1,"value":{"type":"unknown"}}'
                )
            elif corruption == "before":
                record["result"]["before"]["anchor"]["revision_id"] = "missing"
            elif corruption == "after":
                record["context_after"]["previous_context_event_id"] = "missing"
            elif corruption == "allowance":
                record["result"]["allowance"]["consumed"] = "100"
            elif corruption == "period":
                record["result"]["allowance"]["period"]["year"] = 2025
            elif corruption == "attempt":
                record["attempt_event_id"] = operation
            elif corruption == "diagnostics":
                record["details"]["blocking_claim_id"] = original.claim_id
            elif corruption == "action":
                record["result"]["action"] = "CATEGORY_RESPONSE"
            elif corruption == "guards":
                record["request"]["expected_state_version"] = 99
            elif corruption == "consumption":
                record["context_after"]["consumption"]["admission_event_id"] = "missing"

        rewrite_receipt(connection, original, mutate)
    before = snapshot(connection)
    with write_transaction(connection), pytest.raises(MalformedOperationReceipt):
        attempt(
            connection,
            event,
            context,
            operation_id=operation,
            claim_id="different",
            raw_input=payload(extra=object()),
        )
    assert snapshot(connection) == before


@pytest.mark.parametrize(
    "target", ["revision", "event", "context", "question", "restriction_attempt"]
)
def test_contradictory_immutable_references_fail_closed(connection, target):
    event, context = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
    operation = str(uuid4())
    raw = (
        payload(invoice_item_amount="40000", requested_reimbursement="35000")
        if target == "restriction_attempt"
        else payload()
    )
    with write_transaction(connection):
        original = attempt(
            connection,
            event,
            context,
            operation_id=operation,
            action=RevisionAction.SEMANTIC_RESPONSE,
            raw_input=raw,
        )
        connection.execute("DROP TRIGGER events_no_update")
        if target == "revision":
            connection.execute("DROP TRIGGER revisions_no_update")
            connection.execute(
                "UPDATE claim_revisions SET requested_reimbursement='999' WHERE revision_id=?",
                (original.attempted_revision_id,),
            )
        elif target == "event":
            connection.execute(
                "UPDATE claim_events SET occurred_at=? WHERE event_id=?",
                (NOW.isoformat(), operation),
            )
        elif target == "context":
            connection.execute(
                "UPDATE claim_events SET details_json='{}' WHERE event_id=?", (event,)
            )
        elif target == "question":
            connection.execute(
                "UPDATE claim_events SET details_json='{}' WHERE event_id=?",
                (context.state.question_event_id,),
            )
        else:
            attempt_id = receipt(connection, original)["attempt_event_id"]
            connection.execute(
                "UPDATE claim_events SET details_json='{}' WHERE event_id=?",
                (attempt_id,),
            )
    with write_transaction(connection), pytest.raises(MalformedOperationReceipt):
        attempt(
            connection,
            event,
            context,
            operation_id=operation,
            action=RevisionAction.SEMANTIC_RESPONSE,
            raw_input=raw,
        )


def test_duplicate_json_and_unrelated_event_precedence(connection):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        with pytest.raises(OperationIdConflict) as error:
            attempt(
                connection,
                event,
                context,
                operation_id=event,
                raw_input=payload(extra=object()),
            )
        assert type(error.value) is OperationIdConflict
        original = attempt(connection, event, context)
        connection.execute("DROP TRIGGER events_no_update")
        text = connection.execute(
            "SELECT details_json FROM claim_events WHERE event_id=?",
            (original.event_id,),
        ).fetchone()[0]
        connection.execute(
            "UPDATE claim_events SET details_json=? WHERE event_id=?",
            ('{"version":1,' + text[1:], original.event_id),
        )
        with pytest.raises(MalformedOperationReceipt):
            attempt(connection, event, context, operation_id=original.operation_id)


@pytest.mark.parametrize(
    "pair",
    [
        "same_ordinary",
        "same_counted",
        "ordinary_ordinary",
        "counted_counted",
        "ordinary_counted",
        "counted_ordinary",
        "ordinary_cancel",
        "counted_cancel",
        "cancel_ordinary",
        "cancel_counted",
        "same_conflict",
    ],
)
def test_serialized_competing_writers_use_real_connections_and_commits(database, pair):
    with connect_database(database) as first:
        event, context = seed(first)
        with write_transaction(first):
            insert_initial_claim(
                first, raw_input=payload(invoice_number="unrelated"), submitted_at=NOW
            )
        operation = str(uuid4())
        left, right = (
            pair.split("_")
            if not pair.startswith("same_")
            else ("counted", "counted")
            if pair == "same_counted"
            else ("ordinary", "ordinary")
        )

        def execute(connection, kind, operation_id):
            if kind == "cancel":
                return cancel(connection, context.state)
            return attempt(
                connection,
                event,
                context,
                operation_id=operation_id,
                action=RevisionAction.UNCERTAIN_ITEM_RESPONSE
                if kind == "counted"
                else RevisionAction.ORDINARY_CORRECTION,
            )

        started = Event()

        def competing():
            with connect_database(database) as second:
                started.set()
                with write_transaction(second):
                    return execute(
                        second,
                        "counted" if pair == "same_conflict" else right,
                        operation if pair.startswith("same_") else str(uuid4()),
                    )

        with ThreadPoolExecutor(max_workers=1) as executor:
            with write_transaction(first):
                winner = execute(first, left, operation)
                future = executor.submit(competing)
                assert started.wait(2)
                with pytest.raises(TimeoutError):
                    future.result(timeout=0.05)
            if pair == "same_conflict":
                with pytest.raises(OperationIdConflict):
                    future.result(timeout=5)
            else:
                loser = future.result(timeout=5)
                if pair.startswith("same_"):
                    assert loser == replace(winner, replayed=True)
                else:
                    assert loser.outcome == "STALE"
        assert first.execute("PRAGMA foreign_key_check").fetchall() == []
        assert first.execute("SELECT count(*) FROM claims").fetchone()[0] == 2
        assert first.execute(
            "SELECT count(*) FROM claim_revisions WHERE action_kind<>'INITIAL' AND disposition='ACCEPTED'"
        ).fetchone()[0] == int(left != "cancel")


@pytest.mark.parametrize("failure", ["abort", "transaction", "commit", "outer"])
@pytest.mark.parametrize("counted", [False, True])
def test_atomic_failure_and_fresh_retry_across_transaction_boundaries(
    connection, failure, counted
):
    event, context = seed(connection)
    operation = str(uuid4())
    action = (
        RevisionAction.UNCERTAIN_ITEM_RESPONSE
        if counted
        else RevisionAction.ORDINARY_CORRECTION
    )
    before = snapshot(connection)
    if failure in ("abort", "transaction"):
        connection.execute(
            f"CREATE TEMP TRIGGER injected BEFORE INSERT ON claim_events WHEN NEW.event_kind='CLAIM_REVISION_ADMITTED' BEGIN SELECT RAISE({'ABORT' if failure == 'abort' else 'ROLLBACK'}, 'injected failure'); END"
        )
    with pytest.raises((sqlite3.IntegrityError, RuntimeError)):
        with write_transaction(connection):
            insert_initial_claim(
                connection,
                raw_input=payload(invoice_number="prior-work"),
                submitted_at=NOW,
            )
            attempt(connection, event, context, operation_id=operation, action=action)
            if failure == "commit":
                connection.execute(
                    "UPDATE claims SET outstanding_question_event_id='missing' WHERE claim_id=?",
                    (context.state.anchor.claim_id,),
                )
            elif failure == "outer":
                raise RuntimeError("outer rollback")
    assert not connection.in_transaction
    assert snapshot(connection) == before
    if failure in ("abort", "transaction"):
        connection.execute("DROP TRIGGER injected")
    with write_transaction(connection):
        fresh = attempt(
            connection, event, context, operation_id=operation, action=action
        )
        assert not fresh.replayed
    with write_transaction(connection):
        assert attempt(
            connection, event, context, operation_id=operation, action=action
        ) == replace(fresh, replayed=True)


@pytest.mark.parametrize(
    "case",
    [
        "date",
        "protected",
        "wrong_action",
        "unavailable",
        "unverifiable",
        "superseded",
        "carried",
        "uncapped",
    ],
)
def test_additional_receipt_relationships(connection, case):
    raw = payload()
    event, context = (
        no_action_seed(connection)
        if case == "uncapped"
        else seed(
            connection,
            RequestReason.SEMANTIC_CLARIFICATION
            if case == "superseded"
            else RequestReason.J1_UNRELIABLE,
        )
    )
    action = RevisionAction.ORDINARY_CORRECTION
    expected = RevisionOutcome.ADMITTED
    if case == "date":
        raw = payload(invoice_date="2020-01-01")
        expected = RevisionOutcome.INVALID
    elif case == "protected":
        raw = payload(invoice_item_name="Changed", invoice_date="2020-01-01")
        expected = RevisionOutcome.ACTION_NOT_ALLOWED
    elif case == "wrong_action":
        action = RevisionAction.CATEGORY_RESPONSE
        raw = {}
        expected = RevisionOutcome.ACTION_NOT_ALLOWED
    elif case in ("unavailable", "unverifiable"):
        if case == "unavailable":
            with write_transaction(connection):
                correction = correct_claim(
                    connection,
                    action_kind="ORDINARY_CORRECTION",
                    operation_id=str(uuid4()),
                    claim_id=context.state.anchor.claim_id,
                    expected_status=context.state.anchor.status,
                    expected_evidence_version=context.state.anchor.evidence_version,
                    expected_state_version=context.state.anchor.state_version,
                    raw_input=raw,
                    occurred_at=LATER,
                )
            context = replace(
                context,
                state=replace(
                    context.state,
                    anchor=replace(
                        context.state.anchor,
                        revision_id=correction.revision_id,
                        evidence_version=correction.evidence_version_after,
                        state_version=correction.state_version_after,
                    ),
                ),
            )
        else:
            # An accepted storage capture may contain opaque nonessential text.
            connection.execute("DROP TRIGGER revisions_no_update")
            from expense_approval.evidence import encode_raw_evidence

            connection.execute(
                "UPDATE claim_revisions SET raw_evidence_json=? WHERE revision_id=?",
                (
                    encode_raw_evidence(payload(employee_justification=object())),
                    context.state.anchor.revision_id,
                ),
            )
        expected = RevisionOutcome.ACTION_NOT_ALLOWED
    elif case == "superseded":
        raw = payload(invoice_item_name="Gym shoes")
    elif case == "uncapped":
        raw = payload(reimbursement_category="BUSINESS_HOTEL")
    with write_transaction(connection):
        original = attempt(connection, event, context, action=action, raw_input=raw)
        assert original.outcome is expected
        if case == "unverifiable":
            assert original.reason_code is RevisionReason.CONTEXT_UNVERIFIABLE
    before = snapshot(connection)
    with write_transaction(connection):
        assert attempt(
            connection,
            event,
            context,
            action=action,
            raw_input=raw,
            operation_id=original.operation_id,
        ) == replace(original, replayed=True)
    assert snapshot(connection) == before


@pytest.mark.parametrize("opaque", ["amount", "key"])
def test_accepted_incomplete_capture_is_unverifiable_after_receipt_validation(
    connection,
    opaque,
):
    class Amount(str):
        pass

    event, context = no_action_seed(connection)
    raw, operation = payload(requested_reimbursement=Amount("1000")), str(uuid4())
    if opaque == "key":
        raw = payload()
        raw[Amount("requested_reimbursement")] = raw.pop("requested_reimbursement")
    with write_transaction(connection):
        original = attempt(
            connection, event, context, raw_input=raw, operation_id=operation
        )
        assert original.outcome is RevisionOutcome.ADMITTED
    with write_transaction(connection), pytest.raises(UnverifiableReplayConflict):
        attempt(connection, event, context, raw_input=raw, operation_id=operation)


@pytest.mark.parametrize("counted", [False, True])
def test_waiting_same_operation_is_fresh_after_winning_writer_rolls_back(
    database, counted
):
    with connect_database(database) as first:
        event, context = seed(first)
        operation = str(uuid4())
        action = (
            RevisionAction.UNCERTAIN_ITEM_RESPONSE
            if counted
            else RevisionAction.ORDINARY_CORRECTION
        )
        started = Event()

        def competing():
            with connect_database(database) as second:
                started.set()
                with write_transaction(second):
                    return attempt(
                        second, event, context, operation_id=operation, action=action
                    )

        with ThreadPoolExecutor(max_workers=1) as executor:
            with pytest.raises(RuntimeError, match="rollback first"):
                with write_transaction(first):
                    provisional = attempt(
                        first, event, context, operation_id=operation, action=action
                    )
                    future = executor.submit(competing)
                    assert started.wait(2)
                    with pytest.raises(TimeoutError):
                        future.result(timeout=0.05)
                    raise RuntimeError("rollback first")
            committed = future.result(timeout=5)
        assert not committed.replayed
        assert committed.attempted_revision_id != provisional.attempted_revision_id
        assert committed.after.counters == provisional.after.counters
        with write_transaction(first):
            assert attempt(
                first, event, context, operation_id=operation, action=action
            ) == replace(committed, replayed=True)


@pytest.mark.parametrize("reason", ["CONTEXT_UNAVAILABLE", "CONTEXT_UNVERIFIABLE"])
def test_fabricated_context_availability_is_malformed(connection, reason):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        original = attempt(connection, "wrong-assertion", context)

        def mutate(record):
            record["result"]["reason_code"] = reason
            record["details"]["reason_code"] = reason
            if reason == "CONTEXT_UNAVAILABLE":
                record["context_before"] = None
                record["result"]["context_before_event_id"] = None
            else:
                record["request"]["context_event_id"] = event

        rewrite_receipt(connection, original, mutate)
    with write_transaction(connection), pytest.raises(MalformedOperationReceipt):
        attempt(connection, event, context, operation_id=original.operation_id)


def test_large_integer_capture_replays_without_string_conversion_limit(connection):
    event, context = no_action_seed(connection)
    raw = payload(invoice_line_number=10**4500)
    with write_transaction(connection):
        original = attempt(connection, event, context, raw_input=raw)
    with write_transaction(connection):
        assert attempt(
            connection,
            event,
            context,
            raw_input=raw,
            operation_id=original.operation_id,
        ) == replace(original, replayed=True)


@pytest.mark.parametrize(
    "field,value",
    [
        ("employee_id", "unrelated-employee"),
        ("merchant_name", "unrelated-merchant"),
        ("invoice_number", "unrelated-invoice"),
        ("invoice_line_number", 2),
    ],
)
def test_duplicate_receipt_rejects_consistently_substituted_unrelated_owner(
    connection, field, value
):
    event, context = no_action_seed(connection)
    raw = payload(invoice_number="blocked")
    with write_transaction(connection):
        insert_initial_claim(connection, raw_input=raw, submitted_at=NOW)
        unrelated = insert_initial_claim(
            connection, raw_input={**raw, field: value}, submitted_at=NOW
        )
        original = attempt(connection, event, context, raw_input=raw)
        assert original.outcome is RevisionOutcome.DUPLICATE_CONFLICT
        rewrite_receipt(
            connection,
            original,
            lambda record: record["details"].update(blocking_claim_id=unrelated),
        )
        # Corrupt both diagnostic copies consistently; equality alone must not
        # authenticate an unrelated owner.
        connection.execute("DROP TRIGGER revisions_no_update")
        details = receipt(connection, original)["details"]
        connection.execute(
            "UPDATE claim_revisions SET validation_details_json=? WHERE revision_id=?",
            (json.dumps(details), original.attempted_revision_id),
        )
    before = snapshot(connection)
    with write_transaction(connection), pytest.raises(MalformedOperationReceipt):
        attempt(
            connection,
            event,
            context,
            operation_id=original.operation_id,
            raw_input=raw,
        )
    assert snapshot(connection) == before


@pytest.mark.parametrize("later", ["identity", "cancel", "identity_then_cancel"])
def test_duplicate_replay_preserves_original_owner_history_after_changes(
    connection, later, monkeypatch
):
    event, context = no_action_seed(connection)
    owner_event, owner_context = seed(
        connection, raw_input=payload(invoice_number="blocked")
    )
    raw = payload(
        invoice_number=" BLOCKED ",
        employee_id=" EMP-1 ",
        merchant_name=" SHOP ",
        invoice_line_number=1,
    )
    with write_transaction(connection):
        original = attempt(connection, event, context, raw_input=raw)
        assert original.outcome is RevisionOutcome.DUPLICATE_CONFLICT
        assert (
            receipt(connection, original)["details"]["blocking_claim_id"]
            == owner_context.state.anchor.claim_id
        )
    with write_transaction(connection):
        owner_state = owner_context.state
        if later != "cancel":
            changed = attempt(
                connection,
                owner_event,
                owner_context,
                raw_input=payload(invoice_number="owner-moved"),
            )
            assert changed.outcome is RevisionOutcome.ADMITTED
            owner_state = changed.after
        if later != "identity":
            cancel(connection, owner_state)
        # Reacquiring the old identity must not replace the recorded owner.
        replacement = insert_initial_claim(
            connection, raw_input=payload(invoice_number="blocked"), submitted_at=NOW
        )
        assert replacement != owner_context.state.anchor.claim_id
    before = snapshot(connection)
    monkeypatch.setattr(
        admission_store,
        "get_claim",
        lambda *args: pytest.fail("Current claim lookup during replay"),
    )
    statements = []
    connection.set_trace_callback(statements.append)
    with write_transaction(connection):
        replay = attempt(
            connection,
            event,
            context,
            raw_input=raw,
            operation_id=original.operation_id,
        )
    connection.set_trace_callback(None)
    assert replay == replace(original, replayed=True)
    assert snapshot(connection) == before
    assert not any(" FROM claims" in statement for statement in statements)


@pytest.mark.parametrize("opaque", ["identity", "key", "format", "unrelated_field"])
def test_duplicate_owner_corroboration_does_not_require_unavailable_capture(
    connection, opaque
):
    from expense_approval.evidence import encode_raw_evidence

    class CapturedText(str):
        pass

    event, context = no_action_seed(connection)
    raw = payload(invoice_number="blocked")
    with write_transaction(connection):
        owner = insert_initial_claim(connection, raw_input=raw, submitted_at=NOW)
        original = attempt(connection, event, context, raw_input=raw)
        assert original.outcome is RevisionOutcome.DUPLICATE_CONFLICT
        historical = dict(raw)
        if opaque == "identity":
            historical["invoice_number"] = CapturedText("blocked")
        elif opaque == "key":
            historical[CapturedText("invoice_number")] = historical.pop(
                "invoice_number"
            )
        elif opaque == "unrelated_field":
            historical["employee_justification"] = CapturedText("For running")
        captured = encode_raw_evidence(historical)
        if opaque == "format":
            envelope = json.loads(captured)
            envelope["version"] = 99
            captured = json.dumps(envelope)
        # Model an immutable legacy capture unavailable to the version-1 reader.
        connection.execute("DROP TRIGGER revisions_no_update")
        connection.execute(
            "UPDATE claim_revisions SET raw_evidence_json=? WHERE claim_id=?",
            (captured, owner),
        )
    with write_transaction(connection):
        assert attempt(
            connection,
            event,
            context,
            raw_input=raw,
            operation_id=original.operation_id,
        ) == replace(original, replayed=True)
