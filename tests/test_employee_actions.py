"""Explicit inability and its existing revision-admission integration."""

import sqlite3
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
import test_j1_application as j1_fixtures
import test_j2_application as j2_fixtures
from test_j1_application_execution import apply as apply_j1
from test_revision_admission_execution import attempt, snapshot
from test_revision_context import NOW, payload
from test_semantic_prerequisite_reader import admit

from expense_approval import employee_actions as app
from expense_approval.claim_changes import OperationIdConflict, cancel_claim
from expense_approval.claim_store import get_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_admission import RevisionAction, RevisionOutcome
from expense_approval.revision_context import ContextMode, read_active_revision_context
from expense_approval.semantic_prerequisites import assess_semantic_prerequisites
from expense_approval.settings import Settings

K = app.ComponentInabilityKind
Outcome = app.ComponentInabilityOutcome


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "employee.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as c:
        yield c


def issued(c, scenario="mixed"):
    if scenario == "mixed":
        source = j1_fixtures.captured(c, label="MIXED_ITEMS")
        with write_transaction(c):
            result = apply_j1(c, source)
    else:
        source = j2_fixtures.captured(
            c, **({"failure": "TIMEOUT"} if scenario == "technical" else {})
        )
        with write_transaction(c):
            result = j2_fixtures.apply(c, source)
            if scenario == "awaiting":
                accepted = j2_fixtures.respond(c, result)
                return accepted.event_id, context_for(
                    c, accepted.event_id, accepted.claim_id
                )
    r = result.record
    return r.issued_context_event_id, r.context_after.context


def context_for(c, event, claim_id):
    lookup = read_active_revision_context(c, claim_id=claim_id, context_event_id=event)
    assert lookup.reason_code is None
    return lookup.context


def report(c, event, context, kind=K.INSEPARABLE_BUNDLE, **changes):
    args = dict(
        operation_id=str(uuid4()),
        target=context.state.anchor,
        context_event_id=event,
        kind=kind,
        occurred_at=NOW + timedelta(seconds=100),
    )
    args.update(changes)
    return app.report_component_inability(c, **args)


def raw_for(c, context, **changes):
    invoice = get_claim(c, context.state.anchor.claim_id)["normalized_invoice_number"]
    return payload(invoice_number=invoice, **changes)


def revise(c, event, context, fields=None, **changes):
    result = attempt(
        c, event, context, raw_input=raw_for(c, context, **(fields or {})), **changes
    )
    if result.outcome is RevisionOutcome.ADMITTED:
        successor = context_for(c, result.event_id, result.claim_id)
        return result, successor
    return result, context


def test_durable_referral_preserves_claim_and_historical_replay(path, connection):
    c = connection
    event, context = issued(c)
    previous = dict(get_claim(c, context.state.anchor.claim_id))
    before = snapshot(c)
    with write_transaction(c):
        result = report(c, event, context)
        r = result.record
        assert (
            context_for(c, r.issued_context_event_id, previous["claim_id"])
            == r.context_after
        )
    current = dict(get_claim(c, previous["claim_id"]))
    assert current == {
        **previous,
        "status": "HUMAN_REVIEW",
        "reason_code": app.REASON,
        "state_version": previous["state_version"] + 1,
        "outstanding_question_event_id": None,
    }
    after = snapshot(c)
    assert after[1] == before[1] and after[3] == before[3]
    with write_transaction(c):
        cancel_claim(
            c,
            claim_id=previous["claim_id"],
            operation_id=str(uuid4()),
            expected_status="HUMAN_REVIEW",
            expected_evidence_version=r.after.anchor.evidence_version,
            expected_state_version=r.after.anchor.state_version,
            occurred_at=NOW + timedelta(seconds=101),
        )
    with connect_database(path) as reopened, write_transaction(reopened):
        saved = app.read_component_inability(
            reopened, operation_id=r.command.operation_id
        )
        assert saved == r
        before_replay = snapshot(reopened)
        replay = report(
            reopened,
            event,
            context,
            operation_id=r.command.operation_id,
            occurred_at=NOW + timedelta(days=1),
        )
        assert replay.replayed and replay.record == r
        assert snapshot(reopened) == before_replay
        with pytest.raises(app.ComponentInabilityConflict):
            report(
                reopened,
                event,
                context,
                K.COMPONENT_UNIDENTIFIABLE,
                operation_id=r.command.operation_id,
            )


@pytest.mark.parametrize("scenario", ["semantic", "awaiting", "technical"])
def test_unrelated_obligation_awaiting_and_existing_referral_are_applicable(
    connection, scenario
):
    c = connection
    event, context = issued(c, scenario)
    with write_transaction(c):
        r = report(c, event, context).record
        assert r.outcome is Outcome.REFERRED
        assert r.before.counters == r.after.counters
        assert r.context_after.obligation is r.context_after.consumption is None
        assert (
            context_for(c, r.issued_context_event_id, r.after.anchor.claim_id)
            == r.context_after
        )
        assessment = assess_semantic_prerequisites(
            c, target=r.after.anchor, question_kind="J1", settings=Settings()
        )
        assert assessment.reason_code.value == "NO_EVALUATION_OBLIGATION"


def test_stale_noneditable_and_context_rejection_are_audit_only(connection):
    c = connection
    initial = admit(c)
    from expense_approval.semantic_requests import EvidenceAnchor

    target = EvidenceAnchor(initial.claim_id, initial.revision_id, 1, None, 1)
    with write_transaction(c):
        result = app.report_component_inability(
            c,
            operation_id=str(uuid4()),
            target=target,
            context_event_id=str(uuid4()),
            kind=K.COMPONENT_UNIDENTIFIABLE,
            occurred_at=NOW,
        )
        assert result.record.outcome is Outcome.NOT_EDITABLE
    event, context = issued(c)
    with write_transaction(c):
        wrong = report(c, str(uuid4()), context)
        assert wrong.record.outcome is Outcome.ACTION_NOT_ALLOWED
        r = report(c, event, context).record
        stale = report(c, event, context)
        assert stale.record.outcome is Outcome.STALE and stale.record.before == r.after
        cancel_claim(
            c,
            claim_id=r.after.anchor.claim_id,
            operation_id=str(uuid4()),
            expected_status="HUMAN_REVIEW",
            expected_evidence_version=r.after.anchor.evidence_version,
            expected_state_version=r.after.anchor.state_version,
            occurred_at=NOW + timedelta(seconds=101),
        )
        target = replace(
            r.after.anchor,
            status="CANCELLED",
            state_version=r.after.anchor.state_version + 1,
        )
        rejected = report(c, r.issued_context_event_id, r.context_after, target=target)
        assert rejected.record.outcome is Outcome.NOT_EDITABLE
        assert (
            app.read_component_inability(
                c, operation_id=wrong.record.command.operation_id
            )
            == wrong.record
        )


def test_receipt_failure_rolls_back_claim_context_and_preserves_outer_work(connection):
    c = connection
    event, context = issued(c)
    with write_transaction(c):
        c.execute("CREATE TEMP TABLE prior_work(value)")
        c.execute("INSERT INTO prior_work VALUES(1)")
        before = snapshot(c)
        c.execute(
            "CREATE TEMP TRIGGER fail_inability BEFORE INSERT ON claim_events "
            "WHEN NEW.event_kind='CLAIM_EMPLOYEE_INABILITY_RECORDED' "
            "BEGIN SELECT RAISE(FAIL,'receipt failed'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="receipt failed"):
            report(c, event, context)
        assert snapshot(c) == before
        assert c.execute("SELECT value FROM prior_work").fetchone()[0] == 1
        c.execute("DROP TRIGGER fail_inability")
        assert report(c, event, context).record.outcome is Outcome.REFERRED


@pytest.mark.parametrize(
    "kind,insufficient,sufficient",
    [
        (
            K.COMPONENT_UNIDENTIFIABLE,
            {"invoice_item_amount": "1100"},
            {"invoice_item_name": "Single cellular line"},
        ),
        (
            K.COMPONENT_AMOUNT_UNIDENTIFIABLE,
            {"invoice_item_name": "Single cellular line"},
            {"invoice_item_amount": "1100"},
        ),
        (
            K.INSEPARABLE_BUNDLE,
            {"invoice_item_name": "Single cellular line"},
            {"invoice_item_amount": "1100"},
        ),
    ],
)
def test_kind_specific_supersession_uses_original_evidence_across_revisions(
    connection, kind, insufficient, sufficient
):
    c = connection
    event, context = issued(c)
    with write_transaction(c):
        r = report(c, event, context, kind).record
        first, carried = revise(
            c, r.issued_context_event_id, r.context_after, insufficient
        )
        assert carried.mode is ContextMode.NO_EMPLOYEE_ACTION
        unrelated, carried2 = revise(
            c,
            first.event_id,
            carried,
            insufficient | {"requested_reimbursement": "900"},
        )
        assert carried2.state.reason_code == app.REASON
        assert carried2.state.counters == r.before.counters
        replay = attempt(
            c,
            r.issued_context_event_id,
            r.context_after,
            operation_id=first.operation_id,
            raw_input=raw_for(c, context, **insufficient),
        )
        assert replay.replayed
        final, ready = revise(
            c, unrelated.event_id, carried2, insufficient | sufficient
        )
        assert ready.mode is ContextMode.AWAITING_EVALUATION
        assert ready.state.counters == r.before.counters
        assessment = assess_semantic_prerequisites(
            c, target=final.after.anchor, question_kind="J1", settings=Settings()
        )
        assert assessment.outcome.value == "ELIGIBLE"


def test_bundle_restoration_failed_correction_and_already_referred_keep_original_report(
    connection,
):
    c = connection
    event, context = issued(c)
    with write_transaction(c):
        r = report(c, event, context).record
        first, carried = revise(
            c,
            r.issued_context_event_id,
            r.context_after,
            {"invoice_item_name": "Cellular line"},
        )
        duplicate = report(
            c, first.event_id, carried, K.COMPONENT_AMOUNT_UNIDENTIFIABLE
        ).record
        assert (
            duplicate.outcome is Outcome.ALREADY_REFERRED
            and duplicate.before == duplicate.after
        )
        bad, _ = revise(
            c,
            first.event_id,
            carried,
            {"invoice_item_name": "Cellular line", "invoice_item_amount": "10"},
        )
        assert bad.outcome is RevisionOutcome.INVALID
        restored, still_referred = revise(
            c, first.event_id, carried, {"invoice_item_amount": "1100"}
        )
        assert still_referred.mode is ContextMode.NO_EMPLOYEE_ACTION
        final, ready = revise(
            c,
            restored.event_id,
            still_referred,
            {"invoice_item_name": "Cellular line", "invoice_item_amount": "1100"},
        )
        assert ready.mode is ContextMode.AWAITING_EVALUATION
        assert final.after.counters == r.before.counters


def test_explicit_resolution_unchanged_values_is_durable_identity_and_historical_replay(
    path, connection
):
    c = connection
    event, context = issued(c, "awaiting")
    with write_transaction(c):
        r = report(c, event, context).record
        values = raw_for(c, context)
        bad, _ = revise(
            c,
            r.issued_context_event_id,
            r.context_after,
            {"requested_reimbursement": "999999"},
            resolves_inability_operation_id=r.command.operation_id,
        )
        assert bad.outcome is RevisionOutcome.INVALID
        accepted, ready = revise(
            c,
            r.issued_context_event_id,
            r.context_after,
            resolves_inability_operation_id=r.command.operation_id,
        )
        assert ready.mode is ContextMode.AWAITING_EVALUATION
        assert ready.state.counters == r.before.counters
        assert ready.state.counters.semantic_responses == 1
    with connect_database(path) as reopened, write_transaction(reopened):
        args = dict(
            operation_id=accepted.operation_id,
            raw_input=values,
            resolves_inability_operation_id=r.command.operation_id,
        )
        replay = attempt(reopened, r.issued_context_event_id, r.context_after, **args)
        assert replay.replayed and replay.after == accepted.after
        with pytest.raises(OperationIdConflict):
            attempt(
                reopened,
                r.issued_context_event_id,
                r.context_after,
                operation_id=accepted.operation_id,
                raw_input=values,
            )
        with pytest.raises(OperationIdConflict):
            attempt(
                reopened,
                r.issued_context_event_id,
                r.context_after,
                **(args | {"resolves_inability_operation_id": str(uuid4())}),
            )


def test_resolution_requires_exact_active_report_and_ordinary_action(connection):
    c = connection
    event, context = issued(c)
    with write_transaction(c):
        before, _ = revise(
            c, event, context, resolves_inability_operation_id=str(uuid4())
        )
        assert before.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
        r = report(c, event, context).record
        for options in (
            {"resolves_inability_operation_id": str(uuid4())},
            {
                "resolves_inability_operation_id": r.command.operation_id,
                "action": RevisionAction.RELIABLE_ITEM_RESPONSE,
            },
        ):
            rejected, _ = revise(
                c, r.issued_context_event_id, r.context_after, **options
            )
            assert rejected.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
            replay = attempt(
                c,
                r.issued_context_event_id,
                r.context_after,
                operation_id=rejected.operation_id,
                raw_input=raw_for(c, context),
                **options,
            )
            assert replay.replayed
        accepted, ready = revise(
            c,
            r.issued_context_event_id,
            r.context_after,
            resolves_inability_operation_id=r.command.operation_id,
        )
        second = report(c, accepted.event_id, ready, K.COMPONENT_UNIDENTIFIABLE).record
        wrong, _ = revise(
            c,
            second.issued_context_event_id,
            second.context_after,
            resolves_inability_operation_id=r.command.operation_id,
        )
        assert wrong.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
        good, ready2 = revise(
            c,
            second.issued_context_event_id,
            second.context_after,
            resolves_inability_operation_id=second.command.operation_id,
        )
        assert ready2.mode is ContextMode.AWAITING_EVALUATION
        assert good.after.counters == r.before.counters


def test_no_implicit_report_and_outer_rollback_or_missing_transaction(connection):
    c = connection
    event, context = issued(c)
    assert get_claim(c, context.state.anchor.claim_id)["reason_code"] != app.REASON
    with pytest.raises(ValueError, match="caller-owned"):
        report(c, event, context)
    before = snapshot(c)
    with pytest.raises(RuntimeError, match="outer rollback"):
        with write_transaction(c):
            report(c, event, context)
            raise RuntimeError("outer rollback")
    assert snapshot(c) == before


def test_resolution_still_obeys_terminal_allowance_failure(connection):
    c = connection
    event, context = issued(c, "awaiting")
    with write_transaction(c):
        r = report(c, event, context).record
        values = raw_for(
            c, context, invoice_item_amount="50000", requested_reimbursement="40000"
        )
        restricted = attempt(
            c,
            r.issued_context_event_id,
            r.context_after,
            raw_input=values,
            resolves_inability_operation_id=r.command.operation_id,
        )
        assert restricted.outcome is RevisionOutcome.POLICY_RESTRICTION
        assert restricted.after.anchor.revision_id == r.after.anchor.revision_id
        assert (
            restricted.after.anchor.evidence_version == r.after.anchor.evidence_version
        )
        assert restricted.after.counters == r.after.counters
        replay = attempt(
            c,
            r.issued_context_event_id,
            r.context_after,
            operation_id=restricted.operation_id,
            raw_input=values,
            resolves_inability_operation_id=r.command.operation_id,
        )
        assert replay.replayed and replay.after == restricted.after


def test_amount_formatting_only_preserves_referral_in_admission_and_history(
    path, connection
):
    c = connection
    event, context = issued(c)
    with write_transaction(c):
        r = report(c, event, context, K.COMPONENT_AMOUNT_UNIDENTIFIABLE).record
        accepted, carried = revise(
            c,
            r.issued_context_event_id,
            r.context_after,
            {"invoice_item_amount": "1200.00"},
        )
        assert accepted.outcome is RevisionOutcome.ADMITTED
        assert carried.mode is ContextMode.NO_EMPLOYEE_ACTION
        assert carried.state.reason_code == app.REASON
        assert carried.state.counters == r.after.counters
        assert (
            get_claim(c, accepted.claim_id)["current_invoice_item_amount"] == "1200.00"
        )
    with connect_database(path) as reopened, write_transaction(reopened):
        historical = context_for(reopened, accepted.event_id, accepted.claim_id)
        assert historical == carried
        assessment = assess_semantic_prerequisites(
            reopened,
            target=accepted.after.anchor,
            question_kind="J1",
            settings=Settings(),
        )
        assert assessment.reason_code.value == "NO_EVALUATION_OBLIGATION"
        replay = attempt(
            reopened,
            r.issued_context_event_id,
            r.context_after,
            operation_id=accepted.operation_id,
            raw_input=raw_for(reopened, context, invoice_item_amount="1200.00"),
        )
        assert replay.replayed and replay.after == accepted.after


@pytest.mark.parametrize(
    "reason",
    [
        "TECHNICAL_FAILURE",
        "J1_UNCERTAIN_LIMIT_REACHED",
        "J1_RELIABLE_ITEM_LIMIT_REACHED",
        "J1_CATEGORY_LIMIT_REACHED",
        "J2_INCONSISTENT",
        "J2_SEMANTIC_LIMIT_REACHED",
        "EMPLOYEE_COMPONENT_INABILITY",
    ],
)
def test_guidance_covers_approved_referral_reasons(reason):
    assert app.benefits_team_guidance(status="HUMAN_REVIEW", reason_code=reason) == (
        "Please get in touch with the Benefits Team."
    )


@pytest.mark.parametrize(
    "status,reason",
    [
        ("NEED_INFO", app.REASON),
        ("CANCELLED", app.REASON),
        (None, None),
        ("HUMAN_REVIEW", "NO_EVALUATION_OBLIGATION"),
        ("HUMAN_REVIEW", None),
    ],
)
def test_guidance_requires_referral_status_and_recognized_reason(status, reason):
    assert app.benefits_team_guidance(status=status, reason_code=reason) is None


@pytest.mark.parametrize("technical", [True, False])
def test_produced_technical_and_semantic_referrals_have_guidance(connection, technical):
    c = connection
    source = j2_fixtures.captured(
        c, **({"failure": "TIMEOUT"} if technical else {"label": "INCONSISTENT"})
    )
    with write_transaction(c):
        result = j2_fixtures.apply(c, source)
        historical = result.record.after
        current = get_claim(c, historical.anchor.claim_id)
        assert historical.reason_code == (
            "TECHNICAL_FAILURE" if technical else "J2_INCONSISTENT"
        )
        assert (
            app.benefits_team_guidance(
                status=historical.anchor.status, reason_code=historical.reason_code
            )
            == app.benefits_team_guidance(
                status=current["status"], reason_code=current["reason_code"]
            )
            == "Please get in touch with the Benefits Team."
        )
