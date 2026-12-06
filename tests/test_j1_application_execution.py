"""Slice 2 production semantic application and bounded recovery-origin guard."""

import json
import sqlite3
from dataclasses import replace
from datetime import timedelta, timezone
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_j1_application import captured
from test_revision_admission_execution import attempt
from test_revision_context import NOW, payload
from test_semantic_prerequisite_reader import admit, snapshot

from expense_approval import _j1_application_financial as financial
from expense_approval import _j1_application_store as store
from expense_approval import j1_application as app
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_admission import RevisionOutcome
from expense_approval.revision_context import (
    ContextMode,
    MalformedAdmissionContext,
    read_active_revision_context,
)
from expense_approval.semantic_execution import (
    ExecutionAdmissionOutcome,
    MalformedExecutionProvenance,
    admit_semantic_execution,
    read_execution_provenance,
)
from expense_approval.semantic_prerequisites import (
    MalformedSemanticPrerequisiteHistory,
    PrerequisiteOutcome,
    assess_semantic_prerequisites,
)
from expense_approval.settings import Settings


@pytest.fixture
def connection(tmp_path):
    path = tmp_path / "application-execution.sqlite3"
    initialize_database(path)
    with connect_database(path) as c:
        yield c


def apply(c, source, **changes):
    args = dict(
        operation_id=str(uuid4()),
        evaluation_id=source.evaluation_id,
        target=source.assessment.target_anchor,
        settings=Settings(),
        occurred_at=NOW + timedelta(seconds=60),
    )
    args.update(changes)
    return app.apply_j1_outcome(c, **args)


def respond(c, result, **changes):
    record = result.record
    context = record.context_after.context
    # Preserve authoritative identity rather than the fixture's default invoice.
    invoice = c.execute(
        "SELECT normalized_invoice_number FROM claims WHERE claim_id=?",
        (record.command.target.claim_id,),
    ).fetchone()[0]
    return attempt(
        c,
        record.issued_context_event_id,
        context,
        action=context.obligation.action,
        raw_input=payload(invoice_number=invoice, **changes),
        occurred_at=record.command.occurred_at + timedelta(seconds=1),
    )


def consume(c):
    other = admit(
        c,
        invoice_number=str(uuid4()),
        invoice_item_amount="30000",
        requested_reimbursement="30000",
    )
    with write_transaction(c):
        c.execute(
            "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
            (other.claim_id,),
        )
    return other


LABELS = (
    "WELLNESS",
    "SMARTPHONE",
    "BROADBAND",
    "MOBILE_BILL",
    "BUSINESS_HOTEL",
    "BUSINESS_TRANSPORT",
    "OTHER",
    "INSUFFICIENT_INFORMATION",
    "MIXED_ITEMS",
)


@pytest.mark.parametrize("label", LABELS)
@pytest.mark.parametrize("reliable", [False, True])
@pytest.mark.parametrize("deficit", [False, True])
def test_complete_semantic_matrix(connection, label, reliable, deficit):
    c = connection
    source = captured(c, label=label, reliable=reliable)
    if deficit:
        consume(c)
    with write_transaction(c):
        result = apply(c, source)
        record = result.record
        assert record.before.counters == record.after.counters
        assert (
            record.before.anchor.evidence_version
            == record.after.anchor.evidence_version
            == 1
        )
        assert record.assessment.financial.assessment.outcome.value == (
            "EXCEEDS_ALLOWANCE" if deficit else "WITHIN_ALLOWANCE"
        )
        expected = (
            "J1_UNRELIABLE"
            if not reliable
            else "J1_MATCHING_COVERED_CATEGORY"
            if label == "WELLNESS"
            else "J1_OTHER"
            if label == "OTHER"
            else "J1_INSUFFICIENT_INFORMATION"
            if label == "INSUFFICIENT_INFORMATION"
            else "J1_MIXED_ITEMS"
            if label == "MIXED_ITEMS"
            else "J1_CATEGORY_MISMATCH"
        )
        assert record.reason == expected
        if expected == "J1_MATCHING_COVERED_CATEGORY":
            assert record.outcome is app.ApplicationOutcome.HANDOFF
            assert record.before == record.after
            assert result.next_step_anchor == record.after.anchor
        elif expected == "J1_OTHER":
            assert record.after.anchor.status == "POLICY_RESTRICTION"
            assert record.context_after.support is app.ObservationSupport.ABSENT
            assert record.terminal_decision_event_id == record.command.operation_id
        else:
            active = read_active_revision_context(
                c,
                claim_id=record.command.target.claim_id,
                context_event_id=record.issued_context_event_id,
            )
            assert active.context == record.context_after.context
            assert active.context.mode is ContextMode.OPEN_EMPLOYEE_ACTION
            assert active.context.state.question_event_id is None
        assert (
            app.read_j1_application(c, operation_id=record.command.operation_id)
            == record
        )
        replay = apply(c, source, operation_id=record.command.operation_id)
        assert (
            replay.replayed
            and replay.next_step_anchor is None
            and replay.record == record
        )


@pytest.mark.parametrize(
    "first,second,reason",
    [
        ("unreliable", "unreliable", "J1_UNCERTAIN_LIMIT_REACHED"),
        ("INSUFFICIENT_INFORMATION", "MIXED_ITEMS", "J1_RELIABLE_ITEM_LIMIT_REACHED"),
        ("MIXED_ITEMS", "INSUFFICIENT_INFORMATION", "J1_RELIABLE_ITEM_LIMIT_REACHED"),
        ("SMARTPHONE", "BROADBAND", "J1_CATEGORY_MISMATCH"),
    ],
)
@pytest.mark.parametrize("deficit", [False, True])
def test_real_response_acceptance_and_authoritative_limits(
    connection, first, second, reason, deficit
):
    c = connection
    source = captured(
        c,
        label="OTHER" if first == "unreliable" else first,
        reliable=first != "unreliable",
    )
    with write_transaction(c):
        issued = apply(c, source)
        bad = respond(c, issued, requested_reimbursement="999999")
        assert bad.outcome is RevisionOutcome.INVALID
        accepted = respond(c, issued)
        assert accepted.outcome is RevisionOutcome.ADMITTED
        assert (
            sum(
                getattr(accepted.after.counters, n)
                for n in (
                    "uncertain_item_corrections",
                    "reliable_item_corrections",
                    "category_corrections",
                    "semantic_responses",
                )
            )
            == 1
        )
        fresh = assess_semantic_prerequisites(
            c, target=accepted.after.anchor, question_kind="J1", settings=Settings()
        )
        assert fresh.outcome is PrerequisiteOutcome.ELIGIBLE
    next_source = captured(
        c,
        existing_claim_id=source.assessment.target_anchor.claim_id,
        label="OTHER" if second == "unreliable" else second,
        reliable=second != "unreliable",
        admitted_at=NOW + timedelta(seconds=70),
    )
    if deficit:
        consume(c)
    with write_transaction(c):
        result = apply(c, next_source, occurred_at=NOW + timedelta(seconds=80))
        assert result.record.reason == reason
        assert (
            result.record.before.counters
            == accepted.after.counters
            == result.record.after.counters
        )
        if "LIMIT" in reason:
            assert result.record.after.anchor.status == "HUMAN_REVIEW"
            assert (
                result.record.context_after.context.mode
                is ContextMode.NO_EMPLOYEE_ACTION
            )
            assert result.record.issued_obligation is None
        assert (
            app.read_j1_application(c, operation_id=result.record.command.operation_id)
            == result.record
        )


def test_two_category_responses_then_referral(connection):
    c = connection
    source = captured(c, label="SMARTPHONE")
    for index in range(2):
        with write_transaction(c):
            issued = apply(
                c, source, occurred_at=NOW + timedelta(seconds=60 + index * 30)
            )
            accepted = respond(c, issued)
            assert accepted.outcome is RevisionOutcome.ADMITTED
            assert accepted.after.counters.category_corrections == index + 1
        source = captured(
            c,
            existing_claim_id=accepted.claim_id,
            label="SMARTPHONE",
            admitted_at=NOW + timedelta(seconds=70 + index * 30),
        )
    with write_transaction(c):
        result = apply(c, source, occurred_at=NOW + timedelta(seconds=120))
        assert result.record.reason == "J1_CATEGORY_LIMIT_REACHED"
        assert result.record.after.counters.category_corrections == 2


@pytest.mark.parametrize("label", ["WELLNESS", "OTHER"])
def test_handoff_and_terminal_retirement_after_accepted_response(connection, label):
    c = connection
    first = captured(c, label="MIXED_ITEMS")
    with write_transaction(c):
        issued = apply(c, first)
        accepted = respond(c, issued)
    source = captured(
        c,
        existing_claim_id=accepted.claim_id,
        label=label,
        admitted_at=NOW + timedelta(seconds=70),
    )
    with write_transaction(c):
        result = apply(c, source, occurred_at=NOW + timedelta(seconds=80))
        record = result.record
        if label == "WELLNESS":
            assert record.before == record.after
            assert record.context_after.context.consumption is not None
            j2 = assess_semantic_prerequisites(
                c, target=record.after.anchor, question_kind="J2", settings=Settings()
            )
            assert j2.outcome is PrerequisiteOutcome.ELIGIBLE
        else:
            assert record.retired_context_event_id == accepted.event_id
            assert record.context_before.context.consumption is not None
            assert (
                read_active_revision_context(
                    c, claim_id=accepted.claim_id, context_event_id=accepted.event_id
                ).context
                is None
            )
            assert (
                assess_semantic_prerequisites(
                    c,
                    target=record.after.anchor,
                    question_kind="J1",
                    settings=Settings(),
                ).outcome
                is not PrerequisiteOutcome.ELIGIBLE
            )
        assert (
            read_execution_provenance(c, evaluation_id=source.evaluation_id).capture
            is not None
        )
        assert (
            app.read_j1_application(c, operation_id=record.command.operation_id)
            == record
        )


def test_threshold_supersession_duplicate_and_replay(connection):
    c = connection
    older = captured(c)
    source = captured(
        c,
        existing_claim_id=older.assessment.target_anchor.claim_id,
        admitted_at=NOW + timedelta(seconds=20),
    )
    with write_transaction(c):
        assert apply(c, older).record.outcome is app.ApplicationOutcome.SUPERSEDED
        changed = apply(c, source, settings=Settings(jev_min_confidence=0.8))
        assert changed.record.reason == "THRESHOLDS_CHANGED"
        result = apply(c, source)
        duplicate = apply(c, source)
        assert duplicate.record.outcome is app.ApplicationOutcome.ALREADY_RECORDED
        assert (
            duplicate.record.canonical_operation_id
            == result.record.command.operation_id
        )
        assert duplicate.next_step_anchor is None
        replay = apply(
            c,
            source,
            operation_id=result.record.command.operation_id,
            occurred_at=result.record.command.occurred_at.astimezone(
                timezone(timedelta(hours=5, minutes=30))
            ),
        )
        assert replay.replayed and replay.next_step_anchor is None
        with pytest.raises(app.J1ApplicationConflict):
            apply(
                c,
                source,
                operation_id=result.record.command.operation_id,
                settings=Settings(jev_min_confidence=0.8),
            )


def test_stale_skips_current_finances_and_replays_after_change(connection, monkeypatch):
    c = connection
    old = captured(c, label="OTHER")
    newer = captured(
        c,
        existing_claim_id=old.assessment.target_anchor.claim_id,
        admitted_at=NOW + timedelta(seconds=20),
        label="MIXED_ITEMS",
    )
    with write_transaction(c):
        result = apply(c, newer)

        def forbidden(*args, **kwargs):
            raise AssertionError("stale must not assess current finances")

        monkeypatch.setattr(
            "expense_approval._j1_application_assessment._preflight_financial",
            forbidden,
        )
        stale = apply(c, old)
        assert stale.record.outcome is app.ApplicationOutcome.STALE
        assert stale.record.assessment is None and stale.record.selection is None
        assert apply(c, newer, operation_id=result.record.command.operation_id).replayed


@pytest.mark.parametrize("failure,body", [("TIMEOUT", None), (None, "{}")])
def test_technical_paths_issue_review_without_changing_evidence(
    connection, failure, body
):
    c = connection
    source = captured(c, failure=failure, body=body)
    with write_transaction(c):
        before = snapshot(c)
        result = apply(c, source)
        assert result.record.reason == "TECHNICAL_FAILURE"
        assert result.record.outcome is app.ApplicationOutcome.APPLIED
        assert result.record.after.anchor.status == "HUMAN_REVIEW"
        assert result.record.before.counters == result.record.after.counters
        assert (
            result.record.before.anchor.evidence_version
            == result.record.after.anchor.evidence_version
        )
        after = snapshot(c)
        assert before[1] == after[1]
        assert before[3] == after[3]


@pytest.mark.parametrize("stage", ["context", "receipt", "guard"])
def test_atomic_rollback_preserves_caller_work(connection, monkeypatch, stage):
    c = connection
    source = captured(c, label="MIXED_ITEMS")
    original = store._event
    with write_transaction(c):
        c.execute("CREATE TEMP TABLE caller_work(value TEXT)")
        c.execute("INSERT INTO caller_work VALUES('preserved')")
        before = snapshot(c)
        if stage == "guard":
            c.execute(
                "CREATE TEMP TRIGGER skip_application BEFORE UPDATE ON claims BEGIN SELECT RAISE(IGNORE); END"
            )
        else:

            def fail(connection, record, *, context=False):
                if context == (stage == "context"):
                    raise RuntimeError("injected write failure")
                return original(connection, record, context=context)

            monkeypatch.setattr(store, "_event", fail)
        with pytest.raises((RuntimeError, sqlite3.IntegrityError)):
            apply(c, source)
        assert snapshot(c) == before
        assert c.execute("SELECT value FROM caller_work").fetchone()[0] == "preserved"


def test_transaction_abort_preserves_original_exception(connection):
    c = connection
    source = captured(c, label="OTHER")
    before = snapshot(c)
    c.execute(
        "CREATE TEMP TRIGGER abort_application BEFORE UPDATE ON claims BEGIN SELECT RAISE(ROLLBACK,'abort'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="abort"):
        with write_transaction(c):
            apply(c, source)
    assert not c.in_transaction
    assert snapshot(c) == before


def test_outer_rollback_invalidates_provisional_effects(connection):
    c = connection
    source = captured(c, label="MIXED_ITEMS")
    before = snapshot(c)
    with pytest.raises(RuntimeError, match="outer"):
        with write_transaction(c):
            result = apply(c, source)
            assert result.record.outcome is app.ApplicationOutcome.APPLIED
            raise RuntimeError("outer")
    assert snapshot(c) == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("invoice_date", "2026-9-01"),
        ("requested_reimbursement", "bad"),
        ("invoice_item_amount", "1"),
    ],
)
def test_financial_corruption_precedes_opaque_source(connection, field, value):
    c = connection
    source = captured(c)
    other = consume(c)
    with write_transaction(c):
        with corruption(c):
            c.execute(
                f"UPDATE claim_revisions SET {field}=? WHERE revision_id=?",
                (value, other.revision_id),
            )
            c.execute(
                "UPDATE semantic_execution_admissions SET admission_json=? WHERE evaluation_id=?",
                (json.dumps({"format": "future", "version": 2}), source.evaluation_id),
            )
        with pytest.raises(app.MalformedJ1ApplicationHistory):
            apply(c, source)


def test_financial_opaque_raw_suffices_and_dependency_failure_propagates(
    connection, monkeypatch
):
    c = connection
    source = captured(c)
    other = consume(c)
    with write_transaction(c):
        with corruption(c):
            c.execute(
                "UPDATE claim_revisions SET raw_evidence_json='{}' WHERE revision_id=?",
                (other.revision_id,),
            )
        assert (
            apply(c, source).record.assessment.financial.assessment.outcome.value
            == "EXCEEDS_ALLOWANCE"
        )
        c.execute(
            "UPDATE claims SET status='POLICY_RESTRICTION',state_version=3 WHERE claim_id=?",
            (other.claim_id,),
        )
    another = captured(
        c,
        existing_claim_id=source.assessment.target_anchor.claim_id,
        admitted_at=NOW + timedelta(seconds=70),
    )
    error = ValueError("unexpected consumption failure")

    def broken(**kwargs):
        raise error

    monkeypatch.setattr(
        financial, "read_consumed_allowance", lambda *args, **kwargs: broken(**kwargs)
    )
    with write_transaction(c), pytest.raises(ValueError) as caught:
        apply(c, another, occurred_at=NOW + timedelta(seconds=80))
    assert caught.value is error


def recovery_fixture(c, *, label="WELLNESS", reliable=True, recover=True):
    """Produce supported technical referral and optional recovery through public APIs."""
    failed = captured(c, failure="TIMEOUT")
    with write_transaction(c):
        apply(c, failed, occurred_at=NOW + timedelta(seconds=20))
    retry = captured(
        c,
        existing_claim_id=failed.assessment.target_anchor.claim_id,
        retry_evaluation_id=failed.evaluation_id,
        admitted_at=NOW + timedelta(seconds=25),
        label=label,
        reliable=reliable,
    )
    if not recover:
        return failed, retry, None
    with write_transaction(c):
        recovery = apply(c, retry, occurred_at=NOW + timedelta(seconds=30)).record
    return failed, retry, recovery


@pytest.mark.parametrize(
    "damage",
    [
        None,
        "missing",
        "unsupported",
        "snapshot",
        "duplicate",
        "dangling",
        "wrong-owner",
    ],
)
def test_shared_recovery_origin_guard(connection, damage):
    c = connection
    _, retry, recovery = recovery_fixture(c)
    unrelated = captured(c) if damage == "wrong-owner" else None
    with write_transaction(c):
        if damage:
            with corruption(c):
                if damage == "missing":
                    c.execute(
                        "DELETE FROM claim_events WHERE event_id=?",
                        (recovery.command.operation_id,),
                    )
                elif damage == "unsupported":
                    c.execute(
                        "UPDATE claim_events SET details_json=? WHERE event_id=?",
                        (
                            json.dumps({"format": "future", "version": 2}),
                            recovery.command.operation_id,
                        ),
                    )
                elif damage == "snapshot":
                    changed = replace(
                        recovery,
                        command=replace(
                            recovery.command, occurred_at=NOW + timedelta(seconds=31)
                        ),
                    )
                    c.execute(
                        "UPDATE claim_events SET details_json=? WHERE event_id=?",
                        (
                            app.encode_j1_application(changed),
                            recovery.command.operation_id,
                        ),
                    )
                elif damage == "duplicate":
                    duplicate = replace(
                        recovery,
                        command=replace(recovery.command, operation_id=str(uuid4())),
                    )
                    store._event(c, duplicate)
                elif damage == "dangling":
                    c.execute(
                        "DELETE FROM semantic_execution_captures WHERE evaluation_id=?",
                        (retry.evaluation_id,),
                    )
                    c.execute(
                        "DELETE FROM semantic_execution_admissions WHERE evaluation_id=?",
                        (retry.evaluation_id,),
                    )
                else:
                    c.execute("PRAGMA defer_foreign_keys=ON")
                    c.execute(
                        "UPDATE claim_events SET evaluation_id=? WHERE event_id=?",
                        (unrelated.evaluation_id, recovery.command.operation_id),
                    )
        if damage in ("snapshot", "duplicate", "dangling", "wrong-owner"):
            with pytest.raises(
                (
                    MalformedAdmissionContext,
                    app.MalformedJ1ApplicationHistory,
                    MalformedExecutionProvenance,
                )
            ):
                read_active_revision_context(
                    c,
                    claim_id=recovery.command.target.claim_id,
                    context_event_id=recovery.issued_context_event_id,
                )
            with pytest.raises(
                (MalformedSemanticPrerequisiteHistory, MalformedExecutionProvenance)
            ):
                assess_semantic_prerequisites(
                    c,
                    target=recovery.after.anchor,
                    question_kind="J2",
                    settings=Settings(),
                )
            with pytest.raises(
                (MalformedSemanticPrerequisiteHistory, MalformedExecutionProvenance)
            ):
                admit_semantic_execution(
                    c,
                    evaluation_id=str(uuid4()),
                    evaluation_run_id="invalid-origin-j2",
                    target=recovery.after.anchor,
                    question_kind="J2",
                    settings=Settings(),
                    admitted_at=NOW + timedelta(seconds=40),
                )
            if damage == "wrong-owner":
                with corruption(c):
                    c.execute(
                        "UPDATE claim_events SET evaluation_id=? WHERE event_id=?",
                        (retry.evaluation_id, recovery.command.operation_id),
                    )
        else:
            active = read_active_revision_context(
                c,
                claim_id=recovery.command.target.claim_id,
                context_event_id=recovery.issued_context_event_id,
            )
            prerequisites = assess_semantic_prerequisites(
                c, target=recovery.after.anchor, question_kind="J2", settings=Settings()
            )
            if damage:
                assert active.context is None
                assert prerequisites.outcome is not PrerequisiteOutcome.ELIGIBLE
                assert prerequisites.context is None
                denied = admit_semantic_execution(
                    c,
                    evaluation_id=str(uuid4()),
                    evaluation_run_id="unproven-origin-j2",
                    target=recovery.after.anchor,
                    question_kind="J2",
                    settings=Settings(),
                    admitted_at=NOW + timedelta(seconds=40),
                )
                assert denied.outcome is ExecutionAdmissionOutcome.BLOCKED
                assert denied.assessment.context is None
            else:
                assert active.context == recovery.context_after.context
                assert prerequisites.outcome is PrerequisiteOutcome.ELIGIBLE
                admission = admit_semantic_execution(
                    c,
                    evaluation_id=str(uuid4()),
                    evaluation_run_id="j2",
                    target=recovery.after.anchor,
                    question_kind="J2",
                    settings=Settings(),
                    admitted_at=NOW + timedelta(seconds=40),
                )
                assert admission.outcome is ExecutionAdmissionOutcome.ADMITTED
                assert (
                    read_execution_provenance(
                        c, evaluation_id=admission.admission.evaluation_id
                    ).admission
                    is not None
                )


@pytest.mark.parametrize("contradiction", [False, True])
def test_unsupported_financial_projections_and_independent_precedence(
    connection, contradiction
):
    c = connection
    source = captured(c)
    other = consume(c)
    with write_transaction(c):
        c.execute("PRAGMA ignore_check_constraints=ON")
        with corruption(c):
            c.execute(
                "UPDATE claim_revisions SET requested_reimbursement=NULL WHERE revision_id=?",
                (other.revision_id,),
            )
            if contradiction:
                c.execute(
                    "UPDATE claim_revisions SET invoice_item_amount='bad' WHERE revision_id=?",
                    (other.revision_id,),
                )
        c.execute("PRAGMA ignore_check_constraints=OFF")
        if contradiction:
            with pytest.raises(app.MalformedJ1ApplicationHistory):
                apply(c, source)
        else:
            record = apply(c, source).record
            assert record.reason == "FINANCIAL_EVIDENCE_UNSUPPORTED"
            assert (
                record.assessment.financial.support
                is app.ObservationSupport.UNSUPPORTED
            )
            assert record.assessment.financial.assessment is None
            assert record.before == record.after


def test_uncapped_application_never_reads_consumption(connection, monkeypatch):
    c = connection
    initial = admit(
        c, invoice_number=str(uuid4()), reimbursement_category="BUSINESS_HOTEL"
    )
    source = captured(c, existing_claim_id=initial.claim_id, label="BUSINESS_HOTEL")

    def forbidden(*args, **kwargs):
        raise AssertionError("uncapped must not read consumption")

    monkeypatch.setattr(financial, "read_consumed_allowance", forbidden)
    with write_transaction(c):
        record = apply(c, source).record
        assert record.outcome is app.ApplicationOutcome.HANDOFF
        assert record.assessment.financial.assessment.outcome.value == "UNCAPPED"


def test_deficit_handoff_is_not_j2_admission_authority(connection):
    c = connection
    source = captured(c)
    consume(c)
    with write_transaction(c):
        result = apply(c, source)
        assert result.next_step_anchor is not None
        assessment = assess_semantic_prerequisites(
            c, target=result.next_step_anchor, question_kind="J2", settings=Settings()
        )
        assert assessment.reason_code.value == "ALLOWANCE_EXCEEDED"


def test_forged_current_counter_is_not_policy_authority(connection):
    c = connection
    source = captured(c, reliable=False)
    with write_transaction(c):
        c.execute(
            "UPDATE claims SET status='NEED_INFO',reason_code='FIELD_CORRECTION',uncertain_item_corrections=1 WHERE claim_id=?",
            (source.assessment.target_anchor.claim_id,),
        )
        # Same source anchor status has changed, hence stale rather than a
        # fabricated exhausted-counter referral. Reasserting it also cannot
        # manufacture a supported execution admission.
        record = apply(c, source).record
        assert record.outcome is app.ApplicationOutcome.STALE
        assert record.recommendation is None


def test_pending_attempt_blocks_older_success_and_replay_stays_historical(connection):
    c = connection
    source = captured(c)
    with write_transaction(c):
        pending = admit_semantic_execution(
            c,
            evaluation_id=str(uuid4()),
            evaluation_run_id="pending",
            target=source.assessment.target_anchor,
            question_kind="J1",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=20),
        )
        assert apply(c, source).record.outcome is app.ApplicationOutcome.SUPERSEDED
        blocked = apply(c, pending.admission)
        assert blocked.record.reason == "SOURCE_PENDING"
        assert (
            blocked.record.assessment.financial.support
            is app.ObservationSupport.NOT_ASSESSED
        )
        assert apply(
            c, pending.admission, operation_id=blocked.record.command.operation_id
        ).replayed


@pytest.mark.parametrize("forward", [False, True])
def test_recovery_source_cannot_depend_on_its_emitted_or_forward_state(
    connection, forward
):
    from expense_approval.semantic_execution import (
        decode_execution_admission,
        encode_execution_admission,
    )

    c = connection
    _, retry, recovery = recovery_fixture(c)
    with write_transaction(c):
        dependency = recovery.issued_context_event_id
        if forward:
            from test_revision_context import insert_context_event

            from expense_approval.revision_context import RevisionContext

            dependency = str(uuid4())
            state = replace(
                recovery.after,
                anchor=replace(recovery.after.anchor, state_version=4),
                reason_code="TECHNICAL_FAILURE",
            )
            context = RevisionContext(
                state,
                ContextMode.NO_EMPLOYEE_ACTION,
                None,
                None,
                recovery.issued_context_event_id,
                recovery.issued_context_event_id,
            )
            insert_context_event(c, dependency, context, from_status="HUMAN_REVIEW")
        raw = c.execute(
            "SELECT admission_json FROM semantic_execution_admissions WHERE evaluation_id=?",
            (retry.evaluation_id,),
        ).fetchone()[0]
        admission = decode_execution_admission(raw)
        altered = replace(
            admission,
            assessment=replace(
                admission.assessment,
                examined_context_event_ids=tuple(
                    sorted(
                        (
                            *admission.assessment.examined_context_event_ids,
                            dependency,
                        )
                    )
                ),
            ),
        )
        with corruption(c):
            c.execute(
                "UPDATE semantic_execution_admissions SET admission_json=? WHERE evaluation_id=?",
                (encode_execution_admission(altered), retry.evaluation_id),
            )
        with pytest.raises(MalformedAdmissionContext):
            read_active_revision_context(
                c,
                claim_id=recovery.command.target.claim_id,
                context_event_id=recovery.issued_context_event_id,
            )


def test_two_historical_recoveries_decrease_and_do_not_reassess_current_finances(
    connection, monkeypatch
):
    c = connection
    _, _, first = recovery_fixture(c)
    failed = captured(
        c,
        existing_claim_id=first.command.target.claim_id,
        failure="TIMEOUT",
        admitted_at=NOW + timedelta(seconds=40),
    )
    with write_transaction(c):
        apply(c, failed, occurred_at=NOW + timedelta(seconds=50))
    retry = captured(
        c,
        existing_claim_id=first.command.target.claim_id,
        retry_evaluation_id=failed.evaluation_id,
        admitted_at=NOW + timedelta(seconds=55),
    )
    with write_transaction(c):
        recovery = apply(c, retry, occurred_at=NOW + timedelta(seconds=60)).record

        def forbidden(*args, **kwargs):
            raise AssertionError("historical origin must not read current finances")

        monkeypatch.setattr(financial, "read_consumed_allowance", forbidden)
        active = read_active_revision_context(
            c,
            claim_id=first.command.target.claim_id,
            context_event_id=recovery.issued_context_event_id,
        )
        assert active.context == recovery.context_after.context
        assert (
            app.read_j1_application(c, operation_id=first.command.operation_id) == first
        )


@pytest.mark.parametrize(
    "label,reliable,expected",
    [
        ("WELLNESS", True, "J1_MATCHING_COVERED_CATEGORY"),
        ("OTHER", True, "J1_OTHER"),
        ("OTHER", False, "J1_UNRELIABLE"),
        ("MIXED_ITEMS", True, "J1_MIXED_ITEMS"),
    ],
)
def test_named_retry_semantics_and_matching_recovery(
    connection, label, reliable, expected
):
    c = connection
    _, retry, _ = recovery_fixture(c, label=label, reliable=reliable, recover=False)
    with write_transaction(c):
        record = apply(c, retry).record
        assert record.reason == expected
        if expected == "J1_MATCHING_COVERED_CATEGORY":
            assert record.outcome is app.ApplicationOutcome.HANDOFF
            assert (
                record.after.anchor.state_version
                == record.before.anchor.state_version + 1
            )
        else:
            assert record.outcome is app.ApplicationOutcome.APPLIED
        assert (
            app.read_j1_application(c, operation_id=record.command.operation_id)
            == record
        )


def test_counter_corruption_at_unchanged_awaiting_anchor_is_integrity_failure(
    connection,
):
    c = connection
    first = captured(c, label="MIXED_ITEMS")
    with write_transaction(c):
        accepted = respond(c, apply(c, first))
    source = captured(
        c, existing_claim_id=accepted.claim_id, admitted_at=NOW + timedelta(seconds=70)
    )
    with write_transaction(c):
        c.execute(
            "UPDATE claims SET category_corrections=1 WHERE claim_id=?",
            (accepted.claim_id,),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            apply(c, source, occurred_at=NOW + timedelta(seconds=80))


def test_wrong_owner_recovery_receipt_precedes_opaque_sibling(connection):
    c = connection
    failed, _, recovery = recovery_fixture(c)
    unrelated = captured(c)
    with write_transaction(c):
        duplicate = apply(c, failed).record
        c.execute("PRAGMA defer_foreign_keys=ON")
        with corruption(c):
            c.execute(
                "UPDATE claim_events SET details_json=? WHERE event_id=?",
                (
                    json.dumps({"format": "future", "version": 2}),
                    duplicate.command.operation_id,
                ),
            )
            c.execute(
                "UPDATE claim_events SET evaluation_id=? WHERE event_id=?",
                (unrelated.evaluation_id, recovery.command.operation_id),
            )
        with pytest.raises(MalformedAdmissionContext):
            read_active_revision_context(
                c,
                claim_id=recovery.command.target.claim_id,
                context_event_id=recovery.issued_context_event_id,
            )
        with corruption(c):
            c.execute(
                "UPDATE claim_events SET evaluation_id=? WHERE event_id=?",
                (recovery.command.evaluation_id, recovery.command.operation_id),
            )


def test_terminal_receipt_rejects_context_at_retired_after_state(connection):
    from test_revision_context import document

    c = connection
    source = captured(c, label="OTHER")
    with write_transaction(c):
        record = apply(c, source).record
        ghost = replace(
            record.after,
            anchor=replace(record.after.anchor, status="HUMAN_REVIEW"),
            reason_code="J1_RELIABLE_ITEM_LIMIT_REACHED",
        )
        context = store.RevisionContext(
            ghost, ContextMode.NO_EMPLOYEE_ACTION, None, None, None, None
        )
        c.execute(
            "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,evidence_version,revision_id,evaluation_id,from_status,to_status,details_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                str(uuid4()),
                ghost.anchor.claim_id,
                record.command.occurred_at.isoformat(),
                "CLAIM_ADMISSION_CONTEXT_ESTABLISHED",
                ghost.anchor.evidence_version,
                ghost.anchor.revision_id,
                source.evaluation_id,
                None,
                "HUMAN_REVIEW",
                json.dumps({"context_after": document(context)}),
            ),
        )
        with pytest.raises(
            app.MalformedJ1ApplicationHistory, match="Terminal retirement"
        ):
            app.read_j1_application(c, operation_id=record.command.operation_id)


def test_origin_discovers_wrong_owner_by_emitted_context_header(connection):
    c = connection
    _, _, recovery = recovery_fixture(c)
    other = captured(c)
    with write_transaction(c):
        body = json.loads(app.encode_j1_application(recovery))
        new_id = str(uuid4())
        fields = body["record"]["fields"]["command"]["fields"]
        fields["operation_id"] = new_id
        fields["evaluation_id"] = other.evaluation_id
        fields["target"]["fields"]["claim_id"] = other.assessment.target_anchor.claim_id
        fields["target"]["fields"]["revision_id"] = (
            other.assessment.target_anchor.revision_id
        )
        c.execute(
            "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,evidence_version,revision_id,evaluation_id,from_status,to_status,details_json) "
            "SELECT ?,?,occurred_at,event_kind,?,?,?,from_status,to_status,? FROM claim_events WHERE event_id=?",
            (
                new_id,
                other.assessment.target_anchor.claim_id,
                1,
                other.assessment.target_anchor.revision_id,
                other.evaluation_id,
                json.dumps(body),
                recovery.command.operation_id,
            ),
        )
        with pytest.raises(MalformedAdmissionContext):
            read_active_revision_context(
                c,
                claim_id=recovery.command.target.claim_id,
                context_event_id=recovery.issued_context_event_id,
            )


@pytest.mark.parametrize("error_type", [TypeError, ValueError, KeyError])
def test_financial_projection_dependency_failures_escape_unchanged(
    connection, monkeypatch, error_type
):
    c = connection
    source = captured(c)
    consume(c)
    error = error_type("unexpected shared projection validator failure")

    def broken(value):
        raise error

    monkeypatch.setattr(financial, "_money_text", broken)
    with write_transaction(c), pytest.raises(error_type) as caught:
        apply(c, source)
    assert caught.value is error


def test_committed_reopened_replay_after_response_is_historical(
    connection, monkeypatch
):
    c = connection
    source = captured(c, label="MIXED_ITEMS")
    with write_transaction(c):
        original = apply(c, source)
        accepted = respond(c, original)
        assert accepted.outcome is RevisionOutcome.ADMITTED
    path = c.execute("PRAGMA database_list").fetchone()[2]

    def forbidden(*args, **kwargs):
        raise AssertionError("historical replay must not assess current finance")

    monkeypatch.setattr(
        "expense_approval._j1_application_assessment._preflight_financial", forbidden
    )
    with connect_database(path) as reopened, write_transaction(reopened):
        assert (
            app.read_j1_application(
                reopened, operation_id=original.record.command.operation_id
            )
            == original.record
        )
        replay = apply(
            reopened,
            source,
            operation_id=original.record.command.operation_id,
            settings=Settings(openrouter_api_key="different"),
        )
        assert (
            replay.record == original.record
            and replay.replayed
            and replay.next_step_anchor is None
        )


def test_unknown_category_outside_required_financial_period_is_not_required(connection):
    c = connection
    source = captured(c)
    other = consume(c)
    with write_transaction(c):
        c.execute("PRAGMA ignore_check_constraints=ON")
        with corruption(c):
            c.execute(
                "UPDATE claim_revisions SET reimbursement_category=NULL,invoice_date='2025-10-01' WHERE revision_id=?",
                (other.revision_id,),
            )
        c.execute("PRAGMA ignore_check_constraints=OFF")
        record = apply(c, source).record
        assert record.outcome is app.ApplicationOutcome.HANDOFF
        assert (
            record.assessment.financial.assessment.outcome.value == "WITHIN_ALLOWANCE"
        )


def test_duplicate_before_canonical_is_invalid_command_without_writes(connection):
    c = connection
    source = captured(c)
    with write_transaction(c):
        canonical = apply(c, source).record
        c.execute("CREATE TEMP TABLE caller_work(value TEXT)")
        c.execute("INSERT INTO caller_work VALUES('preserved')")
        before = snapshot(c)
        # Source completion is at +11s; only canonical chronology is invalid.
        with pytest.raises(ValueError, match="precedes its canonical") as caught:
            apply(c, source, occurred_at=NOW + timedelta(seconds=20))
        assert type(caught.value) is ValueError
        assert snapshot(c) == before
        assert c.execute("SELECT value FROM caller_work").fetchone()[0] == "preserved"
        assert (
            app.read_j1_application(c, operation_id=canonical.command.operation_id)
            == canonical
        )


@pytest.mark.parametrize("offset", [0, 1])
def test_valid_duplicate_chronology_is_durable_and_replayable(connection, offset):
    c = connection
    source = captured(c)
    with write_transaction(c):
        canonical = apply(c, source).record
        instant = canonical.command.occurred_at + timedelta(seconds=offset)
        duplicate = apply(c, source, occurred_at=instant)
        assert duplicate.record.outcome is app.ApplicationOutcome.ALREADY_RECORDED
        assert duplicate.record.canonical_operation_id == canonical.command.operation_id
        assert duplicate.next_step_anchor is None
    path = c.execute("PRAGMA database_list").fetchone()[2]
    with connect_database(path) as reopened, write_transaction(reopened):
        assert (
            app.read_j1_application(
                reopened, operation_id=duplicate.record.command.operation_id
            )
            == duplicate.record
        )
        replay = apply(
            reopened,
            source,
            operation_id=duplicate.record.command.operation_id,
            occurred_at=instant,
        )
        assert replay.record == duplicate.record and replay.replayed
        assert replay.next_step_anchor is None


def test_duplicate_chronology_cannot_hide_known_inventory_corruption(connection):
    c = connection
    source = captured(c)
    with write_transaction(c):
        canonical = apply(c, source).record
        store._event(
            c,
            replace(
                canonical, command=replace(canonical.command, operation_id=str(uuid4()))
            ),
        )
        before = snapshot(c)
        with pytest.raises(
            app.MalformedJ1ApplicationHistory, match="duplicate accepted"
        ):
            apply(c, source, occurred_at=NOW + timedelta(seconds=20))
        assert snapshot(c) == before


def test_genuine_supported_j2_is_invalid_application_command_without_writes(connection):
    from test_semantic_prerequisite_retry import response

    from expense_approval.semantic_execution import capture_semantic_completion

    c = connection
    source = captured(c)
    with write_transaction(c):
        j2 = admit_semantic_execution(
            c,
            evaluation_id=str(uuid4()),
            evaluation_run_id="j2-kind-check",
            target=source.assessment.target_anchor,
            question_kind="J2",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=20),
        )
        assert j2.outcome is ExecutionAdmissionOutcome.ADMITTED
        capture_semantic_completion(
            c,
            evaluation_id=j2.admission.evaluation_id,
            claim_id=source.assessment.target_anchor.claim_id,
            completed_at=NOW + timedelta(seconds=21),
            response_json=response(j2.assessment.request),
            failure_code=None,
        )
        assert (
            read_execution_provenance(
                c, evaluation_id=j2.admission.evaluation_id
            ).status.value
            == "CAPTURED"
        )
        before = snapshot(c)
        with pytest.raises(ValueError, match="requires a J1") as caught:
            apply(c, j2.admission)
        assert type(caught.value) is ValueError
        assert snapshot(c) == before
        # The same genuine J2 is still excluded correctly from J1 arbitration.
        assert apply(c, source).record.outcome is app.ApplicationOutcome.HANDOFF


@pytest.mark.parametrize(
    "present,missing",
    [
        ("requested_reimbursement", "invoice_item_amount"),
        ("invoice_item_amount", "requested_reimbursement"),
    ],
)
@pytest.mark.parametrize("value", ["0", "-1", "-0", "0.001", "NaN"])
def test_invalid_monetary_projection_precedes_missing_peer(
    connection, present, missing, value
):
    c = connection
    source = captured(c)
    other = consume(c)
    with write_transaction(c):
        c.execute("PRAGMA ignore_check_constraints=ON")
        with corruption(c):
            c.execute(
                f"UPDATE claim_revisions SET {present}=?,{missing}=NULL WHERE revision_id=?",
                (value, other.revision_id),
            )
        c.execute("PRAGMA ignore_check_constraints=OFF")
        before = snapshot(c)
        with pytest.raises(ValueError) as caught:
            apply(c, source)
        assert not isinstance(caught.value, app.UnsupportedJ1ApplicationHistory)
        assert snapshot(c) == before


@pytest.mark.parametrize(
    "present,missing",
    [
        ("requested_reimbursement", "invoice_item_amount"),
        ("invoice_item_amount", "requested_reimbursement"),
    ],
)
def test_positive_monetary_projection_with_missing_peer_remains_unsupported(
    connection, present, missing
):
    c = connection
    source = captured(c)
    other = consume(c)
    with write_transaction(c):
        c.execute("PRAGMA ignore_check_constraints=ON")
        with corruption(c):
            c.execute(
                f"UPDATE claim_revisions SET {present}='1',{missing}=NULL WHERE revision_id=?",
                (other.revision_id,),
            )
        c.execute("PRAGMA ignore_check_constraints=OFF")
        record = apply(c, source).record
        assert record.reason == "FINANCIAL_EVIDENCE_UNSUPPORTED"
        assert record.assessment.financial.assessment is None


def test_missing_current_accepted_revision_is_integrity_failure(connection):
    c = connection
    source = captured(c)
    with write_transaction(c):
        c.execute("PRAGMA ignore_check_constraints=ON")
        c.execute(
            "UPDATE claims SET current_evidence_version=2 WHERE claim_id=?",
            (source.assessment.target_anchor.claim_id,),
        )
        c.execute("PRAGMA ignore_check_constraints=OFF")
        with pytest.raises(
            app.MalformedJ1ApplicationHistory, match="no accepted evidence"
        ):
            apply(c, source)
        c.execute(
            "UPDATE claims SET current_evidence_version=1 WHERE claim_id=?",
            (source.assessment.target_anchor.claim_id,),
        )
