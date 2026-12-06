"""Shared historical recovery origin proof, without emitted-context recursion."""

from contextvars import ContextVar

from expense_approval import _j1_application_history as history
from expense_approval import j1_application as app
from expense_approval.decision_policy import DecisionContext, PolicyAction, recommend_j1
from expense_approval.initial_admission import _one
from expense_approval.revision_context import ContextMode
from expense_approval.semantic_execution import (
    ExecutionProvenanceStatus,
    UnsupportedExecutionProvenance,
    decode_execution_admission,
    read_execution_provenance,
)
from expense_approval.semantic_requests import UnsupportedClaimEvidence
from expense_approval.semantic_responses import (
    InterpretedChoice,
    ResponseInterpretationError,
)

_BOUNDS = ContextVar("j1_recovery_origin_bounds", default=())


def _fail(message):
    raise app.MalformedJ1ApplicationHistory(message)


def _verify_recovery_origin(connection, event, context):
    """Validate core inventory then source history strictly before this state.

    No full application-history reader, current selection or financial reads.
    Nested source context proofs must strictly decrease the state bound.
    """
    bound = context.state.anchor
    stack = _BOUNDS.get()
    if any(
        key == (id(connection), bound.claim_id) and bound.state_version >= version
        for key, version in stack
    ):
        _fail("Recovery dependency is cyclic, same-state or forward.")
    token = _BOUNDS.set(
        (*stack, ((id(connection), bound.claim_id), bound.state_version))
    )
    try:
        _prove(connection, event, context)
    finally:
        _BOUNDS.reset(token)


def _prove(connection, event, context):
    identifier = event["evaluation_id"]
    inventory = history._discover_application_history(
        connection,
        claim_id=context.state.anchor.claim_id,
        evaluation_id=identifier or "unproven-recovery",
        _defer_unsupported=True,
        _emitted_context_event_id=event["event_id"],
    )
    issuers = [
        r for r in inventory.records if r.issued_context_event_id == event["event_id"]
    ]
    if len(issuers) > 1:
        _fail("Recovery has multiple application issuers.")
    if not issuers:
        # A recognized accepted source with a different emitted context is a
        # contradiction, whereas absence/opaque required origin proves nothing.
        if inventory.canonical is not None:
            _fail("Recovery source receipt identifies a different emitted context.")
        raise UnsupportedClaimEvidence("Recovery application origin is unproven.")
    record = issuers[0]
    before = record.context_before.context
    if (
        record.outcome is not app.ApplicationOutcome.HANDOFF
        or record.before == record.after
        or record.context_after.context != context
        or record.after != context.state
        or record.command.evaluation_id != identifier
        or before is None
        or before.mode is not ContextMode.NO_EMPLOYEE_ACTION
        or before.state.reason_code != "TECHNICAL_FAILURE"
        or record.before != before.state
        or context.previous_context_event_id != record.context_before.event_id
    ):
        _fail("Recovery receipt contradicts its emitted context or predecessor.")
    bound = context.state.anchor
    stored = _one(
        connection,
        "SELECT * FROM semantic_execution_admissions WHERE evaluation_id=?",
        (identifier,),
    )
    if stored is None:
        _fail("Recovery source has no required admission.")
    predecessor = _one(
        connection,
        "SELECT * FROM claim_events WHERE event_id=?",
        (record.context_before.event_id,),
    )
    if (
        predecessor is None
        or stored["retry_evaluation_id"] is None
        or predecessor["evaluation_id"] != stored["retry_evaluation_id"]
    ):
        _fail("Recovery is missing its exact named failure linkage.")
    unsupported = inventory.unsupported
    try:
        admission = decode_execution_admission(stored["admission_json"])
    except UnsupportedExecutionProvenance:
        admission = None
        unsupported = True
    if stored["expected_state_version"] >= bound.state_version:
        _fail("Recovery source is not strictly before emitted state.")
    if admission is not None:
        a = admission.assessment
        if (
            a.target_anchor != record.before.anchor
            or a.context is None
            or a.context.event_id != record.context_before.event_id
            or a.context.context != before
            or a.retry is None
            or a.retry_evaluation_id != a.retry.evaluation_id
            or a.question_kind != "J1"
            or record.assessment.evidence_admission_event_id != a.admission.event_id
        ):
            _fail("Recovery has no exact named-J1-retry source.")
        # Check explicit dependencies before the source reader can follow them.
        for dependency in a.examined_context_event_ids:
            raw = _one(
                connection, "SELECT * FROM claim_events WHERE event_id=?", (dependency,)
            )
            if raw is None or raw["claim_id"] != bound.claim_id:
                _fail("Recovery source has missing or wrong-owner context.")
            envelope = history._object(raw["details_json"]).get("context_after")
            if (
                type(envelope) is dict
                and envelope.get("format") == "revision-admission-context"
                and envelope.get("version") == 1
            ):
                anchor = envelope.get("anchor")
                if (
                    type(anchor) is dict
                    and type(anchor.get("state_version")) is int
                    and anchor["state_version"] >= bound.state_version
                ):
                    _fail("Recovery source context is same-state or forward.")
    execution = read_execution_provenance(connection, evaluation_id=identifier)
    if execution.status is ExecutionProvenanceStatus.UNSUPPORTED:
        unsupported = True
    elif execution.status is not ExecutionProvenanceStatus.CAPTURED:
        _fail("Recovery has no successful guarded capture.")
    else:
        a, capture = execution.admission.assessment, execution.capture
        if (
            capture.failure_code is not None
            or capture.disposition is not None
            or capture.completed_at > record.command.occurred_at
            or (a.min_confidence, a.min_probability_margin)
            != (record.command.min_confidence, record.command.min_probability_margin)
        ):
            _fail("Recovery capture or thresholds contradict semantic success.")
        try:
            result = InterpretedChoice(
                request=a.request,
                response_json=capture.response_json,
                min_confidence=a.min_confidence,
                min_probability_margin=a.min_probability_margin,
            )
        except ResponseInterpretationError:
            _fail("Recovery capture is a technical failure.")
        counts = record.before.counters
        recommendation = recommend_j1(
            result=result,
            context=DecisionContext(
                record.before.anchor,
                counts.uncertain_item_corrections,
                counts.reliable_item_corrections,
                counts.category_corrections,
                counts.semantic_responses,
            ),
        )
        if (
            recommendation.action is not PolicyAction.CONTINUE_TO_J2
            or recommendation != record.recommendation
        ):
            _fail("Recovery is not a reliable matching J1 handoff.")
    if unsupported:
        raise UnsupportedClaimEvidence("Required recovery origin is unsupported.")
