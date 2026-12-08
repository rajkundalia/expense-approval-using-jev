"""Mandatory J2-origin recognition and bounded historical authority proofs."""

import sqlite3

from expense_approval._application_origin import origin_frame
from expense_approval._j2_clarification import CATALOG_REVISION
from expense_approval.initial_admission import _one
from expense_approval.revision_admission import RevisionAction
from expense_approval.revision_context import (
    CONTEXT_ESTABLISHED,
    ContextMode,
    RevisionContext,
    _event_context_flat,
)
from expense_approval.semantic_requests import UnsupportedClaimEvidence


def require_named_retry(connection, admission, context) -> bool:
    """Corroborate the exact admitted retry and affirmative technical predecessor.

    The caller obtains supported M14 provenance and proven context history first.
    These flat comparisons add no current selection or execution permission.
    """
    from expense_approval import j2_application as app

    before = context.context
    a = admission.assessment
    if before.state.reason_code != "TECHNICAL_FAILURE" or a.retry is None:
        return False
    event = _one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (context.event_id,)
    )
    stored = _one(
        connection,
        "SELECT * FROM semantic_execution_admissions WHERE evaluation_id=?",
        (admission.evaluation_id,),
    )
    if (
        before.mode is not ContextMode.NO_EMPLOYEE_ACTION
        or before.state.anchor.status != "HUMAN_REVIEW"
        or a.question_kind != "J2"
        or a.target_anchor != before.state.anchor
        or a.context is None
        or a.context.event_id != context.event_id
        or a.context.context != before
        or a.retry_evaluation_id != a.retry.evaluation_id
        or event is None
        or event["event_kind"] != CONTEXT_ESTABLISHED
        or event["claim_id"] != before.state.anchor.claim_id
        or event["evaluation_id"] != a.retry.evaluation_id
        or stored is None
        or stored["retry_evaluation_id"] != a.retry.evaluation_id
    ):
        raise app.MalformedJ2ApplicationHistory(
            "J2 recovery contradicts its exact admitted retry or predecessor."
        )
    return True


def _claimed_context(
    connection: sqlite3.Connection,
    event_id: str,
    claim_id: str,
    *,
    obligation_id: str | None = None,
) -> bool:
    from expense_approval import _j2_application_history as history

    for row in history._rows(
        connection,
        "SELECT * FROM claim_events WHERE event_kind=?",
        (history.APPLICATION_EVENT,),
    ):
        outer = row["claim_id"] == claim_id
        try:
            value = history._object(row["details_json"])
        except history.app.MalformedJ2ApplicationHistory:
            if outer:
                raise
            continue
        if (
            obligation_id is not None
            and history._issued_obligation_id(value) == obligation_id
        ):
            return True
        if (
            value.get("format") == "j2-application-receipt"
            and value.get("version") == 1
        ):
            node = value.get("record")
            fields = node.get("fields", {}) if type(node) is dict else {}
            if type(fields) is dict:
                if fields.get("issued_context_event_id") == event_id:
                    return True
                question = fields.get("issued_question")
                if (
                    type(question) is dict
                    and type(question.get("fields")) is dict
                    and question["fields"].get("event_id") == event_id
                ):
                    return True
    return False


def _verify_origin(connection: sqlite3.Connection, event_id: str) -> None:
    from expense_approval import _j2_application_history as history
    from expense_approval import j2_application as app

    event, context = _event_context_flat(connection, event_id)
    if event["event_kind"] != CONTEXT_ESTABLISHED:
        raise app.MalformedJ2ApplicationHistory(
            "J2 obligation origin is not an establishment."
        )
    with origin_frame(connection, event, context):
        inventory = history._discover_application_history(
            connection,
            claim_id=event["claim_id"],
            evaluation_id=event["evaluation_id"] or "unproven-origin",
            _defer_unsupported=True,
            _emitted_context_event_id=event_id,
            _origin=True,
            _obligation_id=context.obligation.context_id
            if context.obligation
            else None,
        )
        issuers = [
            record
            for record in inventory.records
            if record.issued_context_event_id == event_id
        ]
        if len(issuers) > 1:
            raise app.MalformedJ2ApplicationHistory("J2 context has duplicate issuers.")
        if not issuers:
            if inventory.canonical is not None:
                raise app.MalformedJ2ApplicationHistory(
                    "Accepted J2 source emitted another context."
                )
            raise UnsupportedClaimEvidence(
                "Required J2 application issuer is unproven."
            )
        record = issuers[0]
        if (
            record.outcome
            not in (app.ApplicationOutcome.APPLIED, app.ApplicationOutcome.HANDOFF)
            or record.context_after.context != context
            or record.command.evaluation_id != event["evaluation_id"]
            or record.after != context.state
            or record.before.anchor.state_version >= context.state.anchor.state_version
        ):
            raise app.MalformedJ2ApplicationHistory(
                "J2 issuer contradicts emitted context."
            )
        if context.mode is ContextMode.AWAITING_EVALUATION and (
            record.outcome is not app.ApplicationOutcome.HANDOFF
            or record.before == record.after
        ):
            raise app.MalformedJ2ApplicationHistory(
                "Awaiting J2 origin requires a state-only recovery handoff."
            )
        # Core has already checked flat after-artifacts. Only earlier authority is
        # followed here, under the frame shared with M14 and J1 origin proofs.
        unsupported = inventory.unsupported
        if record.context_before.context is not None:
            try:
                if (
                    history._context_history(connection, record.context_before.event_id)
                    != record.context_before.context
                ):
                    raise app.MalformedJ2ApplicationHistory(
                        "J2 predecessor context differs."
                    )
            except UnsupportedClaimEvidence:
                unsupported = True
        try:
            history._corroborate_source_history(connection, record)
        except app.UnsupportedJ2ApplicationHistory:
            unsupported = True
        if unsupported:
            raise UnsupportedClaimEvidence(
                "Required J2 application issuer is unsupported."
            )


def verify_recognized_origin(
    connection: sqlite3.Connection, event, context: RevisionContext
) -> bool:
    """Independent signals require proof, even when the issuer cannot decode."""
    source = (
        _one(
            connection,
            "SELECT question_kind FROM evaluations WHERE evaluation_id=?",
            (event["evaluation_id"],),
        )
        if event["evaluation_id"]
        else None
    )
    if event["evaluation_id"] is not None and source is None:
        raise ValueError("Context references a missing evaluation.")
    required = event["event_kind"] == CONTEXT_ESTABLISHED and (
        (source is not None and source[0] == "J2")
        or _claimed_context(connection, event["event_id"], event["claim_id"])
    )
    origins = {event["event_id"]} if required else set()
    obligations = (
        context.obligation,
        context.consumption.obligation if context.consumption else None,
    )
    for obligation in obligations:
        if (
            obligation is None
            or obligation.action is not RevisionAction.SEMANTIC_RESPONSE
        ):
            continue
        origin = _one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (obligation.origin_event_id,),
        )
        question = _one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (obligation.question_event_id,),
        )
        from expense_approval._j2_application_history import _object

        origin_source = (
            _one(
                connection,
                "SELECT question_kind FROM evaluations WHERE evaluation_id=?",
                (origin["evaluation_id"],),
            )
            if origin and origin["evaluation_id"]
            else None
        )
        question_source = (
            _one(
                connection,
                "SELECT question_kind FROM evaluations WHERE evaluation_id=?",
                (question["evaluation_id"],),
            )
            if question and question["evaluation_id"]
            else None
        )
        revision = (
            _object(question["details_json"]).get("question_revision")
            if question
            else None
        )
        if (
            obligation.question_revision == CATALOG_REVISION
            or revision == CATALOG_REVISION
            or (origin_source is not None and origin_source[0] == "J2")
            or (question_source is not None and question_source[0] == "J2")
            or _claimed_context(
                connection,
                obligation.origin_event_id,
                context.state.anchor.claim_id,
                obligation_id=obligation.context_id,
            )
            or _claimed_context(
                connection,
                obligation.question_event_id,
                context.state.anchor.claim_id,
                obligation_id=obligation.context_id,
            )
        ):
            origins.add(obligation.origin_event_id)
    for event_id in sorted(origins):
        _verify_origin(connection, event_id)
    return event["event_id"] in origins


def require_semantic_lineage(
    connection: sqlite3.Connection, context: RevisionContext | None
) -> None:
    """Fresh M16 authority never substitutes generic semantic lineage for proof."""
    if context is None:
        return
    obligations = (
        context.obligation,
        context.consumption.obligation if context.consumption else None,
    )
    for obligation in obligations:
        if (
            obligation is not None
            and obligation.action is RevisionAction.SEMANTIC_RESPONSE
        ):
            _verify_origin(connection, obligation.origin_event_id)
