"""Private Slice-2 checks; passing these checks is not a public assessment.

Current request return and J2 historical prerequisite integration are deferred.
No provider work, attempt coordination or lifecycle/financial writes occur.
"""

import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from pydantic import ValidationError

from expense_approval._historical_j1_reader import _json_object
from expense_approval._revision_admission_store import _blocking_owner
from expense_approval._semantic_prerequisite_reader import (
    _CurrentPrerequisiteEvidence,
    _PrerequisiteSnapshot,
    _read_prerequisite_snapshot,
    _supported_context,
)
from expense_approval._semantic_prerequisite_retry import (
    _read_retry_witness,
    _RetryMetadata,
    _RetryWitness,
)
from expense_approval.allowance_policy import AllowanceAssessment, AllowanceOutcome
from expense_approval.candidate_allowance import assess_candidate_allowance
from expense_approval.claim_input import ClaimInput
from expense_approval.initial_admission import _one
from expense_approval.revision_context import CONTEXT_ESTABLISHED, ContextMode
from expense_approval.semantic_prerequisites import (
    MalformedSemanticPrerequisiteHistory,
    PrerequisiteMode,
    PrerequisiteReason,
    PrerequisiteRetryReference,
)
from expense_approval.semantic_requests import (
    EvidenceAnchor,
    UnsupportedClaimEvidence,
    _validate_identifier,
    _validate_question_kind,
)
from expense_approval.semantic_responses import _settings_threshold
from expense_approval.settings import Settings
from expense_approval.validation import parse_money, validate_invoice_date


@dataclass(frozen=True, slots=True, repr=False)
class _EligibilityFacts:
    snapshot: _PrerequisiteSnapshot
    question_kind: str
    mode: PrerequisiteMode
    min_confidence: Fraction
    min_probability_margin: Fraction
    reason: PrerequisiteReason | None
    candidate: ClaimInput | None
    retry: PrerequisiteRetryReference | None
    allowance: AllowanceAssessment | None = None
    blocking_claim_id: str | None = None
    examined_retry_evaluation_id: str | None = None
    examined_retry_metadata: _RetryMetadata | None = None

    @property
    def local_checks_passed(self) -> bool:
        """J2 prerequisite and integrated public assessment are still outstanding."""
        return self.reason is None


def _reconstruct_candidate(current: _CurrentPrerequisiteEvidence) -> ClaimInput | None:
    try:
        employee, merchant, invoice, line = current.identity
        # Validate all available fields even if required semantic text is opaque.
        for text in (
            employee,
            merchant,
            invoice,
            current.item_name,
            current.justification,
        ):
            if text is not None:
                ClaimInput.require_nonblank_text(text)
        amount, requested = (
            parse_money(current.invoice_item_amount),
            parse_money(current.requested_reimbursement),
        )
        if requested > amount:
            raise ValueError("Requested amount exceeds accepted item amount.")
        validate_invoice_date(current.invoice_date, current.original_submission_date)
        if not current.supported:
            return None
        return ClaimInput.model_validate(
            dict(
                employee_id=employee,
                merchant_name=merchant,
                invoice_number=invoice,
                invoice_line_number=int(Decimal(line)),
                invoice_date=current.invoice_date,
                reimbursement_category=current.selected_category,
                invoice_item_name=current.item_name,
                employee_justification=current.justification,
                invoice_item_amount=amount,
                requested_reimbursement=requested,
            )
        )
    except (TypeError, ValueError, ValidationError):
        raise MalformedSemanticPrerequisiteHistory(
            "Accepted current evidence contradicts structural/date eligibility."
        ) from None


def _retry_link(connection, snapshot, witness: _RetryWitness | None, settings):
    if witness is None:
        return None
    target = snapshot.current.anchor
    failure_link_proven = False
    # Opaque context does not erase independently available event associations.
    ids = (
        (snapshot.context.event_id,)
        if snapshot.context is not None
        else snapshot.examined_context_event_ids
    )
    for identifier in ids:
        candidate = _one(
            connection, "SELECT * FROM claim_events WHERE event_id=?", (identifier,)
        )
        if candidate["event_kind"] != CONTEXT_ESTABLISHED:
            continue
        if snapshot.context is None and not (
            candidate["to_status"] == target.status
            and (
                candidate["revision_id"] == target.revision_id
                or candidate["evidence_version"] == target.evidence_version
            )
        ):
            continue
        event = candidate
        try:
            context = _supported_context(
                _json_object(event["details_json"])["context_after"]
            )
        except UnsupportedClaimEvidence:
            context = None
        except (KeyError, TypeError, ValueError):
            raise MalformedSemanticPrerequisiteHistory(
                "Malformed required retry transition context."
            ) from None
        linked_id = event["evaluation_id"]
        if linked_id is None:
            continue
        linked = _one(
            connection, "SELECT * FROM evaluations WHERE evaluation_id=?", (linked_id,)
        )
        if linked is None or linked["claim_id"] != target.claim_id:
            raise MalformedSemanticPrerequisiteHistory(
                "Authoritative evaluation linkage is missing or contradictory."
            )
        # A failure assertion belongs to this transition, never to all events
        # sharing the current claim's evidence/status. Opaque context proves no
        # such assertion, but independent association checks still apply.
        failure_asserted = (
            context is not None and context.state.reason_code == "TECHNICAL_FAILURE"
        )
        if context is not None and not failure_asserted:
            continue
        after = context.state.anchor if context is not None else target
        admitted = (
            snapshot.admission.original_after_anchor
            if snapshot.admission is not None
            else None
        )
        if (
            linked["evidence_version"] != target.evidence_version
            or event["revision_id"] != target.revision_id
            or event["evidence_version"] != target.evidence_version
            or (
                context is not None
                and linked["expected_state_version"] == after.state_version - 1
                and linked["expected_status"] != event["from_status"]
            )
            or (
                admitted is not None
                and linked["expected_state_version"] == admitted.state_version
                and linked["expected_status"] != admitted.status
            )
            or linked["expected_state_version"] >= after.state_version
            or linked["question_kind"] not in ("J1", "J2")
        ):
            raise MalformedSemanticPrerequisiteHistory(
                "Authoritative evaluation linkage is missing or contradictory."
            )
        associated = _read_retry_witness(
            connection,
            current=snapshot.current,
            question_kind=linked["question_kind"],
            evaluation_id=linked_id,
            settings=settings,
        )
        if associated.reason in (
            PrerequisiteReason.RETRY_TARGET_MISMATCH,
            PrerequisiteReason.RETRY_STALE,
            PrerequisiteReason.RETRY_ROLE_INELIGIBLE,
        ) or (
            associated.reason is PrerequisiteReason.RETRY_NOT_TECHNICAL_FAILURE
            and (failure_asserted or associated.metadata.completed_at is None)
        ):
            raise MalformedSemanticPrerequisiteHistory(
                "Authoritative failure linkage contradicts its evaluation."
            )
        if (
            snapshot.context is not None
            and event["event_id"] == snapshot.context.event_id
            and failure_asserted
            and associated.reason is None
            and linked_id == witness.evaluation_id
        ):
            failure_link_proven = True
    metadata = witness.metadata
    if metadata is None:
        return None
    needs_link = (
        metadata.source_anchor != target
        or snapshot.context is not None
        and snapshot.context.context.mode is ContextMode.NO_EMPLOYEE_ACTION
    )
    if needs_link and not failure_link_proven:
        return PrerequisiteReason.RETRY_CONTEXT_UNPROVEN
    return None


def _assess_eligibility(
    connection: sqlite3.Connection,
    *,
    target: EvidenceAnchor,
    question_kind: str,
    settings: Settings,
    retry_evaluation_id: str | None = None,
) -> _EligibilityFacts:
    """Corroborate preflight integrity, then apply approved local prerequisites.

    The caller owns the consistent transaction, settings and pending writes.
    No current request, historical J1 result or durable permission is returned.
    """
    _validate_question_kind(question_kind)
    if type(settings) is not Settings:
        raise TypeError("Settings must be a Settings instance.")
    thresholds = (
        _settings_threshold(settings.jev_min_confidence, "jev_min_confidence"),
        _settings_threshold(
            settings.jev_min_probability_margin, "jev_min_probability_margin"
        ),
    )
    if retry_evaluation_id is not None:
        _validate_identifier(retry_evaluation_id)
    snapshot = _read_prerequisite_snapshot(connection, target=target)
    candidate = _reconstruct_candidate(snapshot.current)
    witness = (
        _read_retry_witness(
            connection,
            current=snapshot.current,
            question_kind=question_kind,
            evaluation_id=retry_evaluation_id,
            settings=settings,
        )
        if retry_evaluation_id is not None
        else None
    )
    link_reason = _retry_link(connection, snapshot, witness, settings)
    mode = (
        PrerequisiteMode.TECHNICAL_RETRY
        if witness is not None
        else PrerequisiteMode.FRESH
    )

    def facts(reason, *, allowance=None, owner=None):
        return _EligibilityFacts(
            snapshot,
            question_kind,
            mode,
            *thresholds,
            reason,
            candidate,
            witness.reference if witness else None,
            allowance,
            owner,
            witness.evaluation_id if witness else None,
            witness.metadata if witness else None,
        )

    if target.status not in (None, "NEED_INFO", "HUMAN_REVIEW"):
        return facts(PrerequisiteReason.CURRENT_STATE_INELIGIBLE)
    if snapshot.context is not None:
        context_mode = snapshot.context.context.mode
        if context_mode is ContextMode.OPEN_EMPLOYEE_ACTION:
            return facts(PrerequisiteReason.EMPLOYEE_RESPONSE_REQUIRED)
        if context_mode is ContextMode.TERMINAL_RESTRICTION:
            return facts(PrerequisiteReason.CURRENT_STATE_INELIGIBLE)
        if context_mode is ContextMode.NO_EMPLOYEE_ACTION and witness is None:
            return facts(PrerequisiteReason.NO_EVALUATION_OBLIGATION)
    # Conclusive named-witness blockers precede unsupported prerequisites.
    if (
        witness is not None
        and witness.reason is not None
        and witness.reason is not PrerequisiteReason.RETRY_SNAPSHOT_UNSUPPORTED
    ):
        return facts(witness.reason)
    for reason in (
        snapshot.admission_reason,
        snapshot.evidence_reason,
        snapshot.context_reason,
        witness.reason if witness else None,
        link_reason,
    ):
        if reason is not None:
            return facts(reason)
    # A state-only change without a corroborated current context cannot be
    # authorized merely by unchanged evidence or historical admission.
    if (
        witness is not None
        and witness.reference.source_anchor != target
        and snapshot.context is None
    ):
        return facts(PrerequisiteReason.RETRY_CONTEXT_UNPROVEN)
    if snapshot.context is not None:
        from expense_approval._j2_application_origin import require_semantic_lineage
        from expense_approval.semantic_requests import UnsupportedClaimEvidence

        try:
            require_semantic_lineage(connection, snapshot.context.context)
        except UnsupportedClaimEvidence:
            return facts(PrerequisiteReason.CONTEXT_UNPROVEN)
    owner = _blocking_owner(connection, snapshot.current.identity, target.claim_id)
    if owner is not None:
        return facts(PrerequisiteReason.IDENTITY_BLOCKED, owner=owner)
    allowance = assess_candidate_allowance(connection, candidate=candidate)
    if allowance.outcome is AllowanceOutcome.EXCEEDS_ALLOWANCE:
        return facts(PrerequisiteReason.ALLOWANCE_EXCEEDED, allowance=allowance)
    return facts(None, allowance=allowance)
