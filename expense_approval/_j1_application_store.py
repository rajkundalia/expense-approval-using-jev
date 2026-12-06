"""Serialized semantic J1 application; caller owns BEGIN IMMEDIATE and commit."""

import json
from dataclasses import replace
from uuid import uuid4

from expense_approval import _j1_application_history as history
from expense_approval import j1_application as app
from expense_approval._j1_application_assessment import _assess
from expense_approval._revision_admission_store import _context_payload, _state
from expense_approval.claim_store import get_claim
from expense_approval.decision_policy import PolicyAction, PolicyReason
from expense_approval.initial_admission import _one
from expense_approval.revision_admission import COUNTER_NAMES, PENDING_EVALUATION_REASON
from expense_approval.revision_context import (
    _REQUEST_ACTIONS,
    CONTEXT_ESTABLISHED,
    ContextMode,
    ResponseObligation,
    RevisionContext,
    _fields,
)
from expense_approval.semantic_execution import read_execution_provenance


def _event(connection, record, *, context=False):
    command = record.command
    connection.execute(
        "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,"
        "evidence_version,revision_id,evaluation_id,from_status,to_status,details_json) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            record.issued_context_event_id if context else command.operation_id,
            command.target.claim_id,
            command.occurred_at.isoformat(),
            CONTEXT_ESTABLISHED if context else history.APPLICATION_EVENT,
            command.target.evidence_version,
            command.target.revision_id,
            command.evaluation_id,
            record.before.anchor.status,
            record.after.anchor.status,
            json.dumps(
                {"context_after": _context_payload(record.context_after.context)}
            )
            if context
            else app.encode_j1_application(record),
        ),
    )


def _persist(connection, record):
    connection.execute("SAVEPOINT j1_application")
    try:
        if record.before != record.after:
            a, b = record.before, record.after
            # Preserve all evidence, identity and submission projections. Guard
            # the complete mutable authority observed by the application.
            count = connection.execute(
                "UPDATE claims SET status=?,reason_code=?,state_version=?,"
                "outstanding_question_event_id=NULL WHERE claim_id=? AND status IS ? "
                "AND reason_code IS ? AND EXISTS (SELECT 1 FROM claim_revisions r "
                "WHERE r.revision_id=? AND r.claim_id=claims.claim_id "
                "AND r.evidence_version=claims.current_evidence_version AND r.disposition='ACCEPTED') "
                "AND current_evidence_version=? "
                "AND state_version=? AND outstanding_question_event_id IS ? AND "
                + " AND ".join(f"{name}=?" for name in COUNTER_NAMES),
                (
                    b.anchor.status,
                    b.reason_code,
                    b.anchor.state_version,
                    a.anchor.claim_id,
                    a.anchor.status,
                    a.reason_code,
                    a.anchor.revision_id,
                    a.anchor.evidence_version,
                    a.anchor.state_version,
                    a.question_event_id,
                    *(getattr(a.counters, name) for name in COUNTER_NAMES),
                ),
            ).rowcount
            if count != 1:
                raise RuntimeError(
                    "Serialized J1 application lost its current-state guard."
                )
        if record.issued_context_event_id is not None:
            _event(connection, record, context=True)
        _event(connection, record)
        connection.execute("RELEASE SAVEPOINT j1_application")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK TO SAVEPOINT j1_application")
            connection.execute("RELEASE SAVEPOINT j1_application")
        raise
    return app.J1ApplicationResult(record, False, record.recorded_handoff_anchor)


def _effects(
    command,
    before,
    observation,
    selection,
    assessment,
    recommendation,
    current,
    failure,
):
    reason = recommendation.reason if recommendation is not None else None
    prior = (
        observation.context.last_semantic_decision_event_id
        if observation.context
        else None
    )
    values = dict(
        command=command,
        outcome=app.ApplicationOutcome.APPLIED,
        reason="TECHNICAL_FAILURE" if failure is not None else reason.value,
        before=before,
        after=before,
        context_before=observation,
        context_after=observation,
        selection=selection,
        assessment=assessment,
        recommendation=recommendation,
        failure=failure,
        prior_semantic_decision_event_id=prior,
    )
    if (
        recommendation is not None
        and recommendation.action is PolicyAction.CONTINUE_TO_J2
    ):
        after = before
        if (
            observation.context is not None
            and observation.context.mode is ContextMode.NO_EMPLOYEE_ACTION
        ):
            identifier = str(uuid4())
            after = replace(
                before,
                anchor=replace(
                    before.anchor,
                    status="HUMAN_REVIEW",
                    state_version=before.anchor.state_version + 1,
                ),
                reason_code=PENDING_EVALUATION_REASON,
                question_event_id=None,
            )
            context = RevisionContext(
                after,
                ContextMode.AWAITING_EVALUATION,
                None,
                None,
                observation.event_id,
                identifier,
            )
            values.update(
                after=after,
                issued_context_event_id=identifier,
                context_after=app.ContextObservation(
                    app.ObservationSupport.SUPPORTED, identifier, context
                ),
            )
        values.update(
            outcome=app.ApplicationOutcome.HANDOFF,
            recorded_handoff_anchor=after.anchor,
        )
    else:
        terminal = reason is PolicyReason.J1_OTHER
        correction = reason in app._CORRECTIONS
        after = replace(
            before,
            anchor=replace(
                before.anchor,
                status="POLICY_RESTRICTION"
                if terminal
                else "NEED_INFO"
                if correction
                else "HUMAN_REVIEW",
                state_version=before.anchor.state_version + 1,
            ),
            reason_code=values["reason"],
            question_event_id=None,
        )
        values["after"] = after
        if terminal:
            values.update(
                context_after=app.ContextObservation(app.ObservationSupport.ABSENT),
                retired_context_event_id=observation.event_id,
                terminal_decision_event_id=command.operation_id,
            )
        else:
            identifier = str(uuid4())
            obligation = None
            if correction:
                request_reason = app._CORRECTIONS[reason]
                fields = dict(
                    invoice_item_name=current.item_name,
                    reimbursement_category=current.selected_category.value,
                    invoice_item_amount=str(current.invoice_item_amount),
                )
                obligation = ResponseObligation(
                    str(uuid4()),
                    _REQUEST_ACTIONS[request_reason],
                    request_reason,
                    identifier,
                    after.anchor,
                    tuple(
                        (name, fields[name])
                        for name in sorted(_fields(request_reason, binding=True))
                    ),
                    None,
                    None,
                    None,
                )
            context = RevisionContext(
                after,
                ContextMode.OPEN_EMPLOYEE_ACTION
                if correction
                else ContextMode.NO_EMPLOYEE_ACTION,
                obligation,
                None,
                observation.event_id,
                prior if failure is not None else identifier,
            )
            values.update(
                issued_context_event_id=identifier,
                context_after=app.ContextObservation(
                    app.ObservationSupport.SUPPORTED,
                    identifier,
                    context,
                ),
            )
    return app.J1ApplicationRecord(**values)


def _apply(connection, command):
    history._require_snapshot(connection)
    if _one(
        connection,
        "SELECT event_id FROM claim_events WHERE event_id=?",
        (command.operation_id,),
    ):
        return history._replay_application(connection, command)
    claim = get_claim(connection, command.target.claim_id)
    source = _one(
        connection,
        "SELECT * FROM evaluations WHERE evaluation_id=?",
        (command.evaluation_id,),
    )
    if (
        claim is None
        and _one(
            connection,
            "SELECT claim_id FROM claims WHERE claim_id=?",
            (command.target.claim_id,),
        )
        is not None
    ):
        raise app.MalformedJ1ApplicationHistory(
            "Current claim has no accepted evidence."
        )
    if claim is None or source is None:
        raise LookupError("Application claim or evaluation does not exist.")
    if source["question_kind"] != "J1":
        raise ValueError("Application requires a J1 evaluation.")
    candidate = history._candidate(connection, source)
    if candidate.target != command.target:
        raise ValueError("Application source assertion differs from evaluation.")
    if command.occurred_at < candidate.started_at:
        raise ValueError("Application precedes source start/admission.")
    before = _state(claim)
    if (
        before.anchor.evidence_version < command.target.evidence_version
        or before.anchor.state_version < command.target.state_version
    ):
        raise app.MalformedJ1ApplicationHistory("Current coordinates precede source.")
    execution = read_execution_provenance(
        connection, evaluation_id=command.evaluation_id
    )
    inventory = history._discover_application_history(
        connection,
        claim_id=command.target.claim_id,
        evaluation_id=command.evaluation_id,
        _defer_unsupported=True,
    )
    unsupported = inventory.unsupported
    for record in inventory.records:
        try:
            history._corroborate_supported_history(connection, record)
        except app.UnsupportedJ1ApplicationHistory:
            unsupported = True
    unexamined = app.ContextObservation(app.ObservationSupport.NOT_ASSESSED)

    def audit(outcome, reason, **extra):
        if unsupported:
            raise app.UnsupportedJ1ApplicationHistory(
                "Required application inventory is unsupported."
            )
        return _persist(
            connection,
            app.J1ApplicationRecord(
                command,
                outcome,
                reason,
                before,
                before,
                unexamined,
                unexamined,
                **extra,
            ),
        )

    if inventory.canonical is not None:
        if command.occurred_at < inventory.canonical.command.occurred_at:
            raise ValueError(
                "Duplicate application precedes its canonical application."
            )
        return audit(
            app.ApplicationOutcome.ALREADY_RECORDED,
            "EVALUATION_ALREADY_HANDLED",
            canonical_operation_id=inventory.canonical.command.operation_id,
        )
    if before.anchor != command.target:
        return audit(app.ApplicationOutcome.STALE, "CURRENT_ANCHOR_CHANGED")
    selection = history._discover_candidates(connection, target=command.target)
    if selection.selected_evaluation_id != command.evaluation_id:
        return audit(
            app.ApplicationOutcome.SUPERSEDED,
            "ANOTHER_CANDIDATE_SELECTED",
            selection=selection,
        )
    assessment, observation, recommendation, current, failure = _assess(
        connection, command, execution
    )
    if unsupported:
        raise app.UnsupportedJ1ApplicationHistory(
            "Required application inventory is unsupported."
        )
    if assessment.outcome is app.AssessmentOutcome.BLOCKED:
        return _persist(
            connection,
            app.J1ApplicationRecord(
                command,
                app.ApplicationOutcome.BLOCKED,
                assessment.blocker.value,
                before,
                before,
                observation,
                observation,
                selection,
                assessment,
            ),
        )
    return _persist(
        connection,
        _effects(
            command,
            before,
            observation,
            selection,
            assessment,
            recommendation,
            current,
            failure,
        ),
    )
