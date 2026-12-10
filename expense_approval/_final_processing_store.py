"""Own the serialized final-processing boundary, including durable return."""

import sqlite3
from dataclasses import replace

from expense_approval import _final_processing_history as history
from expense_approval import final_processing as app
from expense_approval import j2_application as j2
from expense_approval._final_processing_authority import (
    _assess,
    _current_authority,
    _result_inventory,
    _source_inventory,
)
from expense_approval._j1_application_financial import (
    _observe_financial,
    _preflight_financial,
)
from expense_approval._revision_admission_store import _blocking_owner, _state
from expense_approval.allowance_policy import AllowanceOutcome
from expense_approval.claim_store import get_claim
from expense_approval.database import write_transaction
from expense_approval.initial_admission import _one
from expense_approval.revision_admission import COUNTER_NAMES


def _persist(connection, record):
    a, b = record.before, record.after
    if record.outcome in app.TERMINAL:
        count = connection.execute(
            "UPDATE claims SET status=?,reason_code=?,state_version=?,outstanding_question_event_id=NULL "
            "WHERE claim_id=? AND status IS ? AND reason_code IS ? "
            "AND current_evidence_version=? AND state_version=? AND outstanding_question_event_id IS ? "
            "AND EXISTS(SELECT 1 FROM claim_revisions r WHERE r.revision_id=? AND r.claim_id=claims.claim_id "
            "AND r.evidence_version=claims.current_evidence_version AND r.disposition='ACCEPTED') AND "
            + " AND ".join(f"{name}=?" for name in COUNTER_NAMES),
            (
                b.anchor.status,
                b.reason_code,
                b.anchor.state_version,
                a.anchor.claim_id,
                a.anchor.status,
                a.reason_code,
                a.anchor.evidence_version,
                a.anchor.state_version,
                a.question_event_id,
                a.anchor.revision_id,
                *(getattr(a.counters, name) for name in COUNTER_NAMES),
            ),
        ).rowcount
        if count != 1:
            raise app.MalformedFinalProcessingHistory(
                "Serialized terminal write lost its guard."
            )
    connection.execute(
        "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,revision_id,evidence_version,evaluation_id,from_status,to_status,details_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            record.command.operation_id,
            a.anchor.claim_id,
            record.command.occurred_at.isoformat(),
            history.EVENT,
            a.anchor.revision_id,
            a.anchor.evidence_version,
            history._outer_evaluation(record),
            a.anchor.status,
            b.anchor.status,
            app.encode_final_processing(record),
        ),
    )
    return app.FinalProcessingResult(
        record.command, app.FinalReturnKind.RECORDED, record
    )


def _run(connection, command):
    if _one(
        connection,
        "SELECT event_id FROM claim_events WHERE event_id=?",
        (command.operation_id,),
    ):
        record = history._read(connection, operation_id=command.operation_id)
        if record.command != command:
            raise app.FinalProcessingConflict(
                "Operation identifies another normalized command."
            )
        return app.FinalProcessingResult(
            command, app.FinalReturnKind.EXACT_REPLAY, record
        )
    claim = get_claim(connection, command.target.claim_id)
    if claim is None:
        if _one(
            connection,
            "SELECT claim_id FROM claims WHERE claim_id=?",
            (command.target.claim_id,),
        ):
            raise app.MalformedFinalProcessingHistory(
                "Claim lacks current accepted evidence."
            )
        raise LookupError("Claim does not exist.")
    history._revision(connection, command.target)
    handoff = history._requested_handoff(connection, command)
    before = _state(claim)
    evidence = history._evidence(connection, before.anchor)
    records, canonical, unsupported = history._inventory(
        connection, command.target.claim_id
    )
    for record in records:
        try:
            history._full(connection, record)
        except (
            j2.UnsupportedJ2ApplicationHistory,
            app.UnsupportedFinalProcessingHistory,
        ):
            unsupported = True
    if canonical is not None and not unsupported:
        if handoff is None:
            raise app.UnsupportedFinalProcessingHistory(
                "Canonical return requires supported caller handoff ownership."
            )
        if handoff.outcome is not j2.ApplicationOutcome.HANDOFF:
            raise ValueError("Requested operation is not an accepted handoff.")
        return app.FinalProcessingResult(
            command, app.FinalReturnKind.CANONICAL_RETURN, canonical
        )
    if before.anchor.status == "PROCESSABLE":
        if handoff is None:
            raise app.UnsupportedFinalProcessingHistory(
                "Existing return requires supported caller handoff ownership."
            )
        if handoff.outcome is not j2.ApplicationOutcome.HANDOFF:
            raise ValueError("Requested operation is not an accepted handoff.")
        observation = app.ExistingProcessableObservation(
            before,
            evidence,
            app.ProvenanceSupport.UNSUPPORTED
            if unsupported
            else app.ProvenanceSupport.UNPROVEN,
        )
        return app.FinalProcessingResult(
            command, app.FinalReturnKind.EXISTING_PROCESSABLE, existing=observation
        )
    if unsupported:
        raise app.UnsupportedFinalProcessingHistory(
            "Required final inventory cannot establish canonical uniqueness."
        )
    empty = j2.ContextObservation(j2.ObservationSupport.NOT_ASSESSED)
    values = dict(
        command=command,
        before=before,
        after=before,
        handoff=handoff,
        context_before=empty,
        context_after=empty,
        evidence=evidence,
    )

    def audit(outcome, reason, **observations):
        return _persist(
            connection,
            app.FinalProcessingRecord(
                outcome=outcome, reason=reason, **(values | observations)
            ),
        )

    if before.anchor != command.target:
        return audit(app.FinalOutcome.STALE, "CURRENT_ANCHOR_CHANGED")
    if before.anchor.status not in (None, "NEED_INFO", "HUMAN_REVIEW"):
        return audit(app.FinalOutcome.STALE, "STATE_NOT_ELIGIBLE")
    if handoff is None:
        return audit(app.FinalOutcome.BLOCKED, "HANDOFF_UNSUPPORTED")
    if handoff.outcome is not j2.ApplicationOutcome.HANDOFF:
        return audit(app.FinalOutcome.BLOCKED, "NOT_SUPPORTED_HANDOFF")
    if handoff.recorded_handoff_anchor != before.anchor:
        return audit(app.FinalOutcome.STALE, "HANDOFF_ANCHOR_MISMATCH")
    local, context, current_snapshot = _current_authority(connection, command, handoff)
    values.update(context_before=context, context_after=context)
    if local is not None:
        return audit(app.FinalOutcome.BLOCKED, local.blocker, authority=local)
    inventory = _source_inventory(connection, handoff)
    values["source_inventory"] = inventory
    if inventory.selection_support is app.SelectionSupport.UNSUPPORTED:
        return audit(app.FinalOutcome.BLOCKED, "CANDIDATE_ARBITRATION_UNSUPPORTED")
    if inventory.selected_evaluation_id != handoff.command.evaluation_id:
        return audit(app.FinalOutcome.SUPERSEDED, "SOURCE_J2_SELECTION_CHANGED")
    if handoff.before != handoff.after:
        result_inventory = _result_inventory(connection, handoff)
        values["result_inventory"] = result_inventory
        if result_inventory.presence is app.PopulationPresence.PRESENT:
            return audit(app.FinalOutcome.SUPERSEDED, "RESULT_ANCHOR_ATTEMPT_PRESENT")
        if result_inventory.presence is app.PopulationPresence.UNESTABLISHED:
            return audit(app.FinalOutcome.BLOCKED, "CANDIDATE_ARBITRATION_UNSUPPORTED")
    authority = _assess(connection, command, handoff, current_snapshot)
    values["authority"] = authority
    if authority.blocker is not None:
        return audit(app.FinalOutcome.BLOCKED, authority.blocker)
    current = current_snapshot.current
    owner = _blocking_owner(connection, current.identity, command.target.claim_id)
    values.update(
        duplicate_support=j2.ObservationSupport.SUPPORTED, blocking_claim_id=owner
    )
    if owner is not None:
        # Both coherent active projections cannot own the same key with the
        # recognized index. Do not disguise persisted ownership corruption as policy.
        raise app.MalformedFinalProcessingHistory(
            "Eligible claim has contradictory duplicate ownership."
        )
    observed = _observe_financial(
        connection, current, supported=_preflight_financial(connection, current)
    )
    financial = j2.FinancialObservation(
        j2.ObservationSupport(observed.support.value), observed.assessment
    )
    values["financial"] = financial
    if financial.support is j2.ObservationSupport.UNSUPPORTED:
        return audit(app.FinalOutcome.BLOCKED, "FINANCIAL_EVIDENCE_UNSUPPORTED")
    deficient = financial.assessment.outcome is AllowanceOutcome.EXCEEDS_ALLOWANCE
    outcome = (
        app.FinalOutcome.POLICY_RESTRICTION
        if deficient
        else app.FinalOutcome.PROCESSABLE
    )
    reason = "FINAL_ALLOWANCE_EXCEEDED" if deficient else "FINAL_CHECKS_PASSED"
    after = replace(
        before,
        anchor=replace(
            before.anchor,
            status=outcome.value,
            state_version=before.anchor.state_version + 1,
        ),
        reason_code=reason,
        question_event_id=None,
    )
    values.update(
        after=after,
        context_after=j2.ContextObservation(j2.ObservationSupport.ABSENT),
        retired_context_event_id=context.event_id,
        terminal_decision_event_id=command.operation_id,
    )
    return _persist(
        connection, app.FinalProcessingRecord(outcome=outcome, reason=reason, **values)
    )


def _finalize(connection, command):
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("Final processing requires a SQLite connection.")
    if connection.in_transaction:
        raise ValueError(
            "Final processing owns BEGIN IMMEDIATE; nesting is prohibited."
        )
    if (
        connection.autocommit != sqlite3.LEGACY_TRANSACTION_CONTROL
        or connection.isolation_level is not None
    ):
        raise ValueError("Use the explicit-transaction connection convention.")
    # No database authority is acquired before the serialized boundary.
    with write_transaction(connection):
        from expense_approval._j2_application_history import _require_snapshot

        _require_snapshot(connection)
        result = _run(connection, command)
    return result
