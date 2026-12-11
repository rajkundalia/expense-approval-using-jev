"""Private renewed checks are observations, never integrated permission."""

from dataclasses import FrozenInstanceError, replace
from decimal import Decimal, localcontext
from uuid import uuid4

import pytest
from test_revision_admission_execution import attempt, no_action_seed
from test_revision_context import ACTIONS, NOW, payload, seed
from test_revision_response_admission import seed_counts
from test_semantic_prerequisite_reader import (
    admit,
    anchor,
    change_event,
    read,
    replace_raw,
    snapshot,
)

import expense_approval._semantic_prerequisite_eligibility as eligibility
from expense_approval.claim_store import insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evidence import encode_raw_evidence
from expense_approval.revision_admission import ACTION_COUNTER, RevisionCounters
from expense_approval.revision_context import ContextMode, RequestReason
from expense_approval.semantic_prerequisites import MalformedSemanticPrerequisiteHistory
from expense_approval.semantic_prerequisites import PrerequisiteReason as Reason
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "renewed.sqlite3"
    initialize_database(database)
    return database


@pytest.fixture
def connection(path):
    with connect_database(path) as connected:
        yield connected


def assess(connection, claim_id, **changes):
    return eligibility._assess_eligibility(
        connection,
        target=anchor(connection, claim_id),
        question_kind="J1",
        settings=Settings(),
        **changes,
    )


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_initial_checks_pass_privately_without_current_request_or_j1_integration(
    connection, kind
):
    result = admit(connection)
    with write_transaction(connection):
        facts = eligibility._assess_eligibility(
            connection,
            target=anchor(connection, result.claim_id),
            question_kind=kind,
            settings=Settings(),
        )
        assert facts.local_checks_passed and facts.reason is None
        assert facts.candidate.invoice_item_name == "Running shoes"
        assert facts.allowance.requested == Decimal("1000")
        assert not hasattr(facts, "request") and not hasattr(facts, "historical_j1")
        with pytest.raises(FrozenInstanceError):
            facts.reason = Reason.ALLOWANCE_EXCEEDED


@pytest.mark.parametrize("consumed,blocked", [("29000", False), ("29000.01", True)])
def test_changed_allowance_with_identical_claim_coordinates_is_reassessed(
    connection, consumed, blocked
):
    result = admit(connection)
    target = anchor(connection, result.claim_id)
    with write_transaction(connection):
        assert assess(connection, result.claim_id).local_checks_passed
        owner = insert_initial_claim(
            connection,
            raw_input=payload(
                invoice_number="other",
                invoice_item_amount="40000",
                requested_reimbursement=consumed,
            ),
            submitted_at=NOW,
        )
        connection.execute(
            "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
            (owner,),
        )
        before = snapshot(connection)
        with localcontext() as context:
            context.prec = 2
            facts = assess(connection, result.claim_id)
        assert anchor(connection, result.claim_id) == target
        assert facts.local_checks_passed is not blocked
        assert facts.reason is (Reason.ALLOWANCE_EXCEEDED if blocked else None)
        assert facts.allowance.consumed == Decimal(consumed)
        assert facts.allowance.remaining == (
            Decimal("999.99") if blocked else Decimal("1000")
        )
        assert snapshot(connection) == before


def test_identity_blocker_precedes_allowance_and_excludes_self(connection, monkeypatch):
    result = admit(connection)
    with write_transaction(connection):
        assert assess(connection, result.claim_id).local_checks_passed
        owner = insert_initial_claim(
            connection, raw_input=payload(invoice_number="other"), submitted_at=NOW
        )
        connection.execute("DROP INDEX claims_blocking_identity")
        connection.execute(
            "UPDATE claims SET normalized_invoice_number='invoice' WHERE claim_id=?",
            (owner,),
        )

        def should_not_run(*args, **kwargs):
            raise RuntimeError("allowance should not be reached")

        monkeypatch.setattr(eligibility, "assess_candidate_allowance", should_not_run)
        facts = assess(connection, result.claim_id)
        assert (
            facts.reason is Reason.IDENTITY_BLOCKED and facts.blocking_claim_id == owner
        )
        assert facts.allowance is None


@pytest.mark.parametrize("category", ["BUSINESS_HOTEL", "BUSINESS_TRANSPORT"])
def test_uncapped_current_policy_is_not_restricted_by_a_fixed_cap(connection, category):
    result = admit(
        connection,
        reimbursement_category=category,
        invoice_item_amount="1000000",
        requested_reimbursement="1000000",
    )
    with write_transaction(connection):
        facts = assess(connection, result.claim_id)
        assert facts.local_checks_passed and facts.allowance.cap is None


@pytest.mark.parametrize("invoice_date", ["2026-07-31", "2026-10-31"])
def test_invoice_window_uses_original_submission_date_not_execution_clock(
    connection, invoice_date
):
    result = admit(connection, invoice_date=invoice_date)
    with write_transaction(connection):
        assert (
            assess(connection, result.claim_id).candidate.invoice_date.isoformat()
            == invoice_date
        )


@pytest.mark.parametrize("invoice_date", ["2026-07-30", "2026-11-01"])
def test_accepted_date_ineligibility_is_integrity_failure_even_for_terminal_target(
    connection, invoice_date
):
    result = admit(connection)
    with write_transaction(connection):
        raw = encode_raw_evidence(payload(invoice_date=invoice_date))
        replace_raw(connection, result.revision_id, raw)
        connection.execute(
            "UPDATE claim_revisions SET invoice_date=? WHERE revision_id=?",
            (invoice_date, result.revision_id),
        )
        change_event(
            connection,
            result.event_id,
            lambda doc: doc["request"].update(raw_evidence_json=raw),
        )
        connection.execute(
            "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
            (result.claim_id,),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            assess(connection, result.claim_id)


# SQL-only semantic questions lack the required M16 issuer provenance.
# Valid semantic response admission/capture is covered through real J2 producers.
@pytest.mark.parametrize(
    "reason",
    [
        reason
        for reason in RequestReason
        if reason is not RequestReason.SEMANTIC_CLARIFICATION
    ],
)
def test_accepted_final_response_is_evaluated_without_recounting_or_limit_rejection(
    connection, reason
):
    maximum = (
        2
        if reason
        in (RequestReason.J1_CATEGORY_MISMATCH, RequestReason.SEMANTIC_CLARIFICATION)
        else 1
    )
    counter = ACTION_COUNTER[ACTIONS[reason]]
    counts = replace(RevisionCounters(0, 0, 0, 0), **{counter: maximum - 1})
    event, context = seed_counts(connection, reason, counts)
    with write_transaction(connection):
        result = attempt(connection, event, context, action=ACTIONS[reason])
        before = snapshot(connection)
        facts = assess(connection, result.claim_id)
        assert facts.local_checks_passed
        assert getattr(facts.snapshot.current.counters, counter) == maximum
        assert facts.snapshot.context.context.mode is ContextMode.AWAITING_EVALUATION
        assert snapshot(connection) == before


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_authoritative_open_action_blocks_requested_kind_before_unproven_admission(
    connection, kind
):
    _, context = seed(connection)
    with write_transaction(connection):
        facts = eligibility._assess_eligibility(
            connection,
            target=context.state.anchor,
            question_kind=kind,
            settings=Settings(),
        )
        assert facts.reason is Reason.EMPLOYEE_RESPONSE_REQUIRED
        assert facts.allowance is None


def test_no_employee_action_is_not_fresh_evaluation_readiness(connection):
    _, context = no_action_seed(connection)
    with write_transaction(connection):
        assert (
            assess(connection, context.state.anchor.claim_id).reason
            is Reason.NO_EVALUATION_OBLIGATION
        )


@pytest.mark.parametrize("status", ["CANCELLED", "PROCESSABLE", "POLICY_RESTRICTION"])
def test_terminal_state_is_conclusive_without_reaching_allowance(
    connection, status, monkeypatch
):
    result = admit(connection)
    with write_transaction(connection):
        connection.execute(
            "UPDATE claims SET status=?,state_version=2 WHERE claim_id=?",
            (status, result.claim_id),
        )
        monkeypatch.setattr(
            eligibility,
            "assess_candidate_allowance",
            lambda **kwargs: pytest.fail("must not read allowance"),
        )
        assert (
            assess(connection, result.claim_id).reason
            is Reason.CURRENT_STATE_INELIGIBLE
        )


def test_opaque_current_required_text_stays_unsupported(connection):
    class Item(str):
        pass

    result = admit(connection, invoice_item_name=Item("Running shoes"))
    with write_transaction(connection):
        facts = assess(connection, result.claim_id)
        assert facts.reason is Reason.CURRENT_EVIDENCE_UNSUPPORTED
        assert facts.candidate is None and facts.allowance is None


def test_missing_application_admission_precedes_identity_and_allowance(connection):
    with write_transaction(connection):
        claim = insert_initial_claim(connection, raw_input=payload(), submitted_at=NOW)
        assert assess(connection, claim).reason is Reason.ADMISSION_UNPROVEN


def test_reconstruction_renews_known_structural_money_and_date_checks_without_placeholder_text(
    connection,
):
    result = admit(connection)
    with write_transaction(connection):
        current = read(connection, result.claim_id).current
        for changed in (
            replace(current, invoice_item_amount=Decimal("1200.001")),
            replace(current, requested_reimbursement=Decimal("2000")),
            replace(current, justification=""),
            replace(
                current,
                item_name=None,
                invoice_date=current.invoice_date.replace(year=2025),
            ),
        ):
            with pytest.raises(MalformedSemanticPrerequisiteHistory):
                eligibility._reconstruct_candidate(changed)


def test_private_assessment_preserves_deferred_transaction_pending_work_and_connection_settings(
    connection,
):
    original = snapshot(connection)
    connection.execute("BEGIN")
    try:
        from expense_approval.initial_admission import admit_initial_claim

        result = admit_initial_claim(
            connection, operation_id=str(uuid4()), raw_input=payload(), submitted_at=NOW
        )
        pending = snapshot(connection)
        changes = connection.total_changes

        def factory(cursor, row):
            return list(row)

        connection.row_factory = factory
        statements = []
        connection.set_trace_callback(statements.append)
        assert assess(connection, result.claim_id).local_checks_passed
        connection.set_trace_callback(None)
        assert connection.row_factory is factory and connection.text_factory is str
        assert connection.in_transaction and connection.total_changes == changes
        assert snapshot(connection) == pending
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
    finally:
        connection.set_trace_callback(None)
        connection.execute("ROLLBACK")
    assert snapshot(connection) == original


def test_allowance_changes_are_visible_only_after_a_new_wal_snapshot(path, connection):
    result = admit(connection)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("BEGIN")
    try:
        assert assess(connection, result.claim_id).local_checks_passed
        with connect_database(path) as writer, write_transaction(writer):
            claim = insert_initial_claim(
                writer,
                raw_input=payload(
                    invoice_number="other",
                    invoice_item_amount="30000",
                    requested_reimbursement="30000",
                ),
                submitted_at=NOW,
            )
            writer.execute(
                "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
                (claim,),
            )
        assert assess(connection, result.claim_id).local_checks_passed
    finally:
        connection.execute("ROLLBACK")
    connection.execute("BEGIN")
    try:
        assert assess(connection, result.claim_id).reason is Reason.ALLOWANCE_EXCEEDED
    finally:
        connection.execute("ROLLBACK")


@pytest.mark.parametrize(
    "stage",
    [
        "_read_prerequisite_snapshot",
        "_reconstruct_candidate",
        "assess_candidate_allowance",
    ],
)
@pytest.mark.parametrize(
    "error_type", [OverflowError, RecursionError, MemoryError, RuntimeError]
)
def test_unexpected_errors_escape_unchanged_and_preserve_pending_work(
    connection, monkeypatch, stage, error_type
):
    result = admit(connection)
    failure = error_type("injected")

    def fail(*args, **kwargs):
        raise failure

    with write_transaction(connection):
        pending = snapshot(connection)
        monkeypatch.setattr(eligibility, stage, fail)
        with pytest.raises(error_type) as caught:
            assess(connection, result.claim_id)
        assert caught.value is failure
        assert connection.in_transaction and snapshot(connection) == pending
