"""Revision/response admission persistence; no context issuer."""

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from expense_approval.allowance_policy import AllowanceOutcome
from expense_approval.candidate_allowance import assess_candidate_allowance
from expense_approval.claim_input import ClaimInput
from expense_approval.claim_store import get_claim
from expense_approval.evidence import encode_raw_evidence
from expense_approval.identity import normalize_identity_text
from expense_approval.initial_admission import ValidationIssue, _validation_issue
from expense_approval.revision_admission import (
    ACTION_COUNTER,
    COUNTER_NAMES,
    PENDING_EVALUATION_REASON,
    RevisionAction,
    RevisionAdmissionResult,
    RevisionCounters,
    RevisionOutcome,
    RevisionReason,
    RevisionState,
    _operation_id,
    _text,
)
from expense_approval.revision_context import (
    REVISION_ADMITTED,
    REVISION_RESTRICTED,
    Applicability,
    ContextMode,
    ResponseConsumption,
    RevisionContext,
    _assess_counted_action_eligibility,
    _revision_fields,
    assess_revision_action,
    read_active_revision_context,
)
from expense_approval.semantic_requests import EvidenceAnchor, UnsupportedClaimEvidence
from expense_approval.validation import validate_invoice_date

_REJECTED_EVENT = "CLAIM_REVISION_ADMISSION_REJECTED"
_ATTEMPT_EVENT = "CLAIM_REVISION_ATTEMPT_REJECTED"
_IDENTITY_ERROR = (
    "UNIQUE constraint failed: claims.normalized_employee_id, "
    "claims.normalized_merchant_name, claims.normalized_invoice_number, "
    "claims.invoice_line_number"
)
_IDENTITY_COLUMNS = (
    "normalized_employee_id",
    "normalized_merchant_name",
    "normalized_invoice_number",
    "invoice_line_number",
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _one(
    connection: sqlite3.Connection, statement: str, parameters: tuple[Any, ...]
) -> sqlite3.Row | None:
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        return cursor.execute(statement, parameters).fetchone()


def _state(claim: sqlite3.Row) -> RevisionState:
    return RevisionState(
        EvidenceAnchor(
            claim["claim_id"],
            claim["current_revision_id"],
            claim["current_evidence_version"],
            claim["status"],
            claim["state_version"],
        ),
        claim["reason_code"],
        RevisionCounters(*(claim[name] for name in COUNTER_NAMES)),
        claim["outstanding_question_event_id"],
    )


def _context_payload(context: RevisionContext | None) -> dict[str, Any] | None:
    """Serialize an admission successor or retained context, never issue one."""
    if context is None:
        return None

    def obligation_payload(obligation: Any) -> dict[str, Any] | None:
        if obligation is None:
            return None
        value = asdict(obligation)
        value["fields"] = dict(obligation.fields)
        return value

    state = context.state
    anchor = asdict(state.anchor)
    anchor.pop("claim_id")
    anchor["reason_code"] = state.reason_code
    consumption = None
    if context.consumption is not None:
        consumption = asdict(context.consumption)
        consumption["obligation"] = obligation_payload(context.consumption.obligation)
    return {
        "format": "revision-admission-context",
        "version": 1,
        "claim_id": state.anchor.claim_id,
        "anchor": anchor,
        "counters": asdict(state.counters),
        "mode": context.mode.value,
        "obligation": obligation_payload(context.obligation),
        "consumption": consumption,
        "question_event_id": state.question_event_id,
        "previous_context_event_id": context.previous_context_event_id,
        "last_semantic_decision_event_id": context.last_semantic_decision_event_id,
    }


def _result_payload(result: RevisionAdmissionResult) -> dict[str, Any]:
    value = asdict(result)
    if result.allowance is not None:
        assessment = result.allowance
        value["allowance"] = {
            "category": assessment.category.value,
            "period": asdict(assessment.period)
            if assessment.period is not None
            else None,
            "requested": str(assessment.requested),
            **{
                name: None
                if getattr(assessment, name) is None
                else str(getattr(assessment, name))
                for name in ("cap", "consumed", "remaining")
            },
            "outcome": assessment.outcome.value,
        }
    return value


@dataclass(frozen=True, slots=True)
class _PreparedRevision:
    candidate: ClaimInput
    identity: tuple[str, str, str, str]
    invoice_date: str
    category: str
    item_amount: str
    requested_amount: str


def _prepare(candidate: ClaimInput) -> _PreparedRevision:
    """Detach SQL projections from the stable, once-validated caller input."""
    return _PreparedRevision(
        candidate,
        (
            normalize_identity_text(candidate.employee_id),
            normalize_identity_text(candidate.merchant_name),
            normalize_identity_text(candidate.invoice_number),
            str(Decimal(candidate.invoice_line_number)),
        ),
        candidate.invoice_date.isoformat(),
        candidate.reimbursement_category.value,
        str(candidate.invoice_item_amount),
        str(candidate.requested_reimbursement),
    )


def _current_input(
    connection: sqlite3.Connection, claim: sqlite3.Row, state: RevisionState
) -> ClaimInput:
    # Identity and financial/date projections are accepted storage authority.
    # Read exact semantic text from immutable evidence; never reconstruct an
    # unsupported arbitrary object or substitute candidate text for old evidence.
    fields = _revision_fields(
        connection,
        state.anchor,
        frozenset(
            {"invoice_item_name", "reimbursement_category", "employee_justification"}
        ),
    )
    return ClaimInput.model_validate(
        {
            "employee_id": claim["normalized_employee_id"],
            "merchant_name": claim["normalized_merchant_name"],
            "invoice_number": claim["normalized_invoice_number"],
            "invoice_line_number": int(Decimal(claim["invoice_line_number"])),
            "invoice_date": claim["current_invoice_date"],
            "invoice_item_amount": claim["current_invoice_item_amount"],
            "requested_reimbursement": claim["current_requested_reimbursement"],
            **fields,
        }
    )


def _blocking_owner(
    connection: sqlite3.Connection, identity: tuple[str, str, str, str], claim_id: str
) -> str | None:
    row = _one(
        connection,
        """SELECT claim_id FROM claims
        WHERE normalized_employee_id=? AND normalized_merchant_name=?
          AND normalized_invoice_number=? AND invoice_line_number=? AND claim_id<>?
          AND (status IS NULL OR status IN ('NEED_INFO','HUMAN_REVIEW','PROCESSABLE'))""",
        (*identity, claim_id),
    )
    return None if row is None else row["claim_id"]


def _insert_revision(
    connection: sqlite3.Connection,
    *,
    result: RevisionAdmissionResult,
    raw: str,
    timestamp: str,
    details: dict[str, Any],
    prepared: _PreparedRevision | None,
) -> None:
    accepted = result.outcome is RevisionOutcome.ADMITTED
    disposition = (
        "ACCEPTED"
        if accepted
        else "ALLOWANCE_FAILURE"
        if result.outcome is RevisionOutcome.POLICY_RESTRICTION
        else result.outcome.value
    )
    connection.execute(
        """INSERT INTO claim_revisions (
        revision_id,claim_id,evidence_version,submitted_at,action_kind,disposition,
        raw_evidence_json,invoice_date,reimbursement_category,invoice_item_amount,
        requested_reimbursement,validation_details_json
    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            result.attempted_revision_id,
            result.claim_id,
            result.after.anchor.evidence_version if accepted else None,
            timestamp,
            result.action.value,
            disposition,
            raw,
            None if prepared is None else prepared.invoice_date,
            None if prepared is None else prepared.category,
            None if prepared is None else prepared.item_amount,
            None if prepared is None else prepared.requested_amount,
            _json(details),
        ),
    )


def _persist_operation(
    connection: sqlite3.Connection,
    *,
    result: RevisionAdmissionResult,
    request: dict[str, Any],
    timestamp: str,
    claim: sqlite3.Row,
    before_context: RevisionContext | None,
    after_context: RevisionContext | None,
    details: dict[str, Any],
    prepared: _PreparedRevision | None = None,
) -> None:
    if result.attempted_revision_id is not None:
        _insert_revision(
            connection,
            result=result,
            raw=request["raw_evidence_json"],
            timestamp=timestamp,
            details=details,
            prepared=prepared,
        )
    restricted = result.outcome is RevisionOutcome.POLICY_RESTRICTION
    admitted = result.outcome is RevisionOutcome.ADMITTED
    attempt_event_id = str(uuid4()) if restricted else None
    if restricted:
        # The failed candidate has no evidence version. A separate immutable
        # attempt link avoids binding that row to the retained accepted version
        # used by the terminal context-transition event.
        connection.execute(
            """INSERT INTO claim_events (
            event_id,claim_id,occurred_at,event_kind,revision_id,from_status,to_status,details_json
        ) VALUES (?,?,?,?,?,?,?,?)""",
            (
                attempt_event_id,
                result.claim_id,
                timestamp,
                _ATTEMPT_EVENT,
                result.attempted_revision_id,
                result.before.anchor.status,
                result.before.anchor.status,
                _json(
                    {
                        "operation_event_id": result.event_id,
                        "reason_code": result.reason_code.value,
                    }
                ),
            ),
        )
    payload = {
        "format": "revision-admission-receipt",
        "version": 1,
        "request": request,
        "result": _result_payload(result),
        "occurred_at": timestamp,
        "context_before": _context_payload(before_context),
        "context_after": _context_payload(after_context),
        "identity_before": {name: claim[name] for name in _IDENTITY_COLUMNS},
        "identity_after": dict(zip(_IDENTITY_COLUMNS, prepared.identity, strict=True))
        if admitted
        else {name: claim[name] for name in _IDENTITY_COLUMNS},
        "original_submission": {
            "submitted_at": claim["submitted_at"],
            "business_date": claim["original_submission_date"],
        },
        "attempt_event_id": attempt_event_id,
        "details": details,
    }
    connection.execute(
        """INSERT INTO claim_events (
        event_id,claim_id,occurred_at,event_kind,evidence_version,revision_id,
        from_status,to_status,details_json
    ) VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            result.event_id,
            result.claim_id,
            timestamp,
            REVISION_ADMITTED
            if admitted
            else REVISION_RESTRICTED
            if restricted
            else _REJECTED_EVENT,
            result.after.anchor.evidence_version if admitted or restricted else None,
            result.after.anchor.revision_id
            if admitted or restricted
            else result.attempted_revision_id,
            result.before.anchor.status,
            result.after.anchor.status,
            _json(payload),
        ),
    )


def _guarded_update(
    connection: sqlite3.Connection,
    *,
    before: RevisionState,
    after: RevisionState,
    identity: tuple[str, str, str, str] | None,
) -> None:
    assignments = "status=?,reason_code=?,state_version=?,current_evidence_version=?,outstanding_question_event_id=?"
    values: tuple[Any, ...] = (
        after.anchor.status,
        after.reason_code,
        after.anchor.state_version,
        after.anchor.evidence_version,
        after.question_event_id,
    )
    if identity is not None:
        assignments += ",normalized_employee_id=?,normalized_merchant_name=?,normalized_invoice_number=?,invoice_line_number=?"
        values += identity
    counter_guards = ""
    counter_values: tuple[int, ...] = ()
    for name in COUNTER_NAMES:
        previous_count = getattr(before.counters, name)
        accepted_count = getattr(after.counters, name)
        if accepted_count != previous_count:
            assignments += f",{name}=?"
            values += (accepted_count,)
            counter_guards += f" AND {name}=?"
            counter_values += (previous_count,)
    with closing(
        connection.execute(
            f"""UPDATE claims SET {assignments}
        WHERE claim_id=? AND status IS ? AND status IN ('NEED_INFO','HUMAN_REVIEW')
          AND current_evidence_version=? AND state_version=?{counter_guards}""",
            (
                *values,
                before.anchor.claim_id,
                before.anchor.status,
                before.anchor.evidence_version,
                before.anchor.state_version,
                *counter_values,
            ),
        )
    ) as cursor:
        if cursor.rowcount != 1:
            raise RuntimeError("Guarded revision admission did not update one claim.")


def _admit_fresh_revision(
    connection: sqlite3.Connection,
    *,
    operation_id: str,
    claim_id: str,
    action: RevisionAction,
    expected_status: str | None,
    expected_evidence_version: int,
    expected_state_version: int,
    context_event_id: str,
    raw_input: dict[str, object],
    occurred_at: datetime,
    resolves_inability_operation_id: str | None = None,
) -> RevisionAdmissionResult:
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("Admission requires a SQLite connection.")
    if connection.text_factory is not str or not connection.in_transaction:
        raise ValueError(
            "Admission requires standard text decoding and caller-owned write transaction."
        )
    _operation_id(operation_id)
    _text(claim_id)
    _text(context_event_id)
    if resolves_inability_operation_id is not None:
        _operation_id(resolves_inability_operation_id)
    if type(action) is not RevisionAction:
        raise TypeError("Admission requires a RevisionAction.")
    if expected_status is not None and (
        type(expected_status) is not str
        or expected_status
        not in (
            "NEED_INFO",
            "HUMAN_REVIEW",
            "POLICY_RESTRICTION",
            "CANCELLED",
            "PROCESSABLE",
        )
    ):
        raise ValueError("Invalid expected status.")
    for version in (expected_evidence_version, expected_state_version):
        if type(version) is not int or version <= 0:
            raise ValueError("Expected versions must be positive built-in integers.")
    if type(raw_input) is not dict:
        raise TypeError("Raw input must be a built-in dictionary.")
    if not isinstance(occurred_at, datetime) or occurred_at.utcoffset() is None:
        raise ValueError("Operation instant must be an aware datetime.")
    timestamp = occurred_at.astimezone(timezone.utc).isoformat(timespec="microseconds")
    raw = encode_raw_evidence(raw_input)
    request = {
        "claim_id": claim_id,
        "action": action.value,
        "expected_status": expected_status,
        "expected_evidence_version": expected_evidence_version,
        "expected_state_version": expected_state_version,
        "context_event_id": context_event_id,
        "raw_evidence_json": raw,
    }
    if resolves_inability_operation_id is not None:
        request["resolves_inability_operation_id"] = resolves_inability_operation_id
    event = _one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (operation_id,)
    )
    if event is not None:
        from expense_approval._revision_admission_replay import replay_revision

        return replay_revision(connection, event, request)
    claim = get_claim(connection, claim_id)
    if claim is None:
        raise LookupError("Claim does not exist.")
    before = _state(claim)
    expected = EvidenceAnchor(
        claim_id,
        before.anchor.revision_id,
        expected_evidence_version,
        expected_status,
        expected_state_version,
    )
    connection.execute("SAVEPOINT revision_admission_operation")
    try:
        result = _admit_captured(
            connection,
            operation_id=operation_id,
            action=action,
            request=request,
            raw_input=raw_input,
            timestamp=timestamp,
            claim=claim,
            before=before,
            expected=expected,
        )
        connection.execute("RELEASE SAVEPOINT revision_admission_operation")
        return result
    except BaseException:
        if connection.in_transaction:
            try:
                connection.execute("ROLLBACK TO SAVEPOINT revision_admission_operation")
                connection.execute("RELEASE SAVEPOINT revision_admission_operation")
            except sqlite3.Error:
                pass  # Preserve the originating operation/transaction failure.
        raise


def _admit_captured(
    connection: sqlite3.Connection,
    *,
    operation_id: str,
    action: RevisionAction,
    request: dict[str, Any],
    raw_input: dict[str, object],
    timestamp: str,
    claim: sqlite3.Row,
    before: RevisionState,
    expected: EvidenceAnchor,
) -> RevisionAdmissionResult:
    context: RevisionContext | None = None
    authoritative_id: str | None = None

    def reject(
        outcome: RevisionOutcome,
        reason: RevisionReason,
        *,
        issues: tuple[ValidationIssue, ...] = (),
        owner: str | None = None,
    ) -> RevisionAdmissionResult:
        attempted = (
            str(uuid4())
            if outcome
            in (
                RevisionOutcome.INVALID,
                RevisionOutcome.DUPLICATE_CONFLICT,
                RevisionOutcome.STALE,
            )
            else None
        )
        result = RevisionAdmissionResult(
            operation_id,
            action,
            outcome,
            reason,
            before,
            before,
            expected,
            attempted,
            authoritative_id,
            None,
            validation_issues=issues,
        )
        details = {
            "reason_code": reason.value,
            "validation_issues": [asdict(issue) for issue in issues],
            "blocking_claim_id": owner,
        }
        _persist_operation(
            connection,
            result=result,
            request=request,
            timestamp=timestamp,
            claim=claim,
            before_context=context,
            after_context=None,
            details=details,
        )
        return result

    if (
        before.anchor.status,
        before.anchor.evidence_version,
        before.anchor.state_version,
    ) != (expected.status, expected.evidence_version, expected.state_version):
        return reject(RevisionOutcome.STALE, RevisionReason.EXPECTED_STATE_MISMATCH)
    if before.anchor.status not in ("NEED_INFO", "HUMAN_REVIEW"):
        return reject(RevisionOutcome.NOT_EDITABLE, RevisionReason.STATE_NOT_EDITABLE)
    lookup = read_active_revision_context(
        connection,
        claim_id=before.anchor.claim_id,
        context_event_id=request["context_event_id"],
    )
    context, authoritative_id = lookup.context, lookup.event_id
    if lookup.reason_code is not None:
        return reject(RevisionOutcome.ACTION_NOT_ALLOWED, lookup.reason_code)
    from expense_approval._employee_action_store import (
        RESOLUTION,
        active_report,
        supersedes,
    )

    inability = active_report(connection, authoritative_id, context)
    resolution = request.get(RESOLUTION)
    if resolution is not None and (
        action is not RevisionAction.ORDINARY_CORRECTION
        or inability is None
        or inability.command.operation_id != resolution
    ):
        return reject(
            RevisionOutcome.ACTION_NOT_ALLOWED, RevisionReason.ACTION_CONTEXT_MISMATCH
        )
    if action is RevisionAction.SEMANTIC_RESPONSE:
        from expense_approval._j2_application_origin import require_semantic_lineage

        try:
            require_semantic_lineage(connection, context)
        except UnsupportedClaimEvidence:
            return reject(
                RevisionOutcome.ACTION_NOT_ALLOWED, RevisionReason.CONTEXT_UNVERIFIABLE
            )
    # Declared response matching and limits need no candidate values. Ordinary
    # field-based applicability still follows structural parsing below.
    if action is not RevisionAction.ORDINARY_CORRECTION:
        eligibility = _assess_counted_action_eligibility(context=context, action=action)
        if eligibility.applicability is Applicability.LIMIT_REACHED:
            return reject(RevisionOutcome.LIMIT_REACHED, eligibility.reason_code)
        if eligibility.applicability is not Applicability.APPLICABLE:
            return reject(RevisionOutcome.ACTION_NOT_ALLOWED, eligibility.reason_code)
    try:
        candidate = ClaimInput.model_validate(raw_input)
    except ValidationError as error:
        issues = tuple(
            _validation_issue(item)
            for item in error.errors(
                include_url=False, include_input=False, include_context=False
            )
        )
        return reject(
            RevisionOutcome.INVALID, RevisionReason.INVALID_FIELDS, issues=issues
        )
    try:
        current = _current_input(connection, claim, before)
    except UnsupportedClaimEvidence:
        return reject(
            RevisionOutcome.ACTION_NOT_ALLOWED, RevisionReason.CONTEXT_UNVERIFIABLE
        )
    applicability = assess_revision_action(
        context=context,
        action=action,
        current=current,
        candidate=candidate,
    )
    if applicability.applicability is Applicability.LIMIT_REACHED:
        return reject(RevisionOutcome.LIMIT_REACHED, applicability.reason_code)
    if applicability.applicability is not Applicability.APPLICABLE:
        return reject(RevisionOutcome.ACTION_NOT_ALLOWED, applicability.reason_code)
    # Structural parsing supplies the values used by applicability. Separate
    # invoice-date eligibility applies only to an admissible employee action.
    original_submission_date = date.fromisoformat(claim["original_submission_date"])
    try:
        validate_invoice_date(
            candidate.invoice_date,
            original_submission_date,
        )
    except ValueError as error:
        return reject(
            RevisionOutcome.INVALID,
            RevisionReason.INVALID_INVOICE_DATE,
            issues=(ValidationIssue(("invoice_date",), "invoice_window", str(error)),),
        )
    prepared = _prepare(candidate)
    owner = _blocking_owner(connection, prepared.identity, before.anchor.claim_id)
    if owner is not None:
        return reject(
            RevisionOutcome.DUPLICATE_CONFLICT,
            RevisionReason.IDENTITY_ALREADY_OWNED,
            owner=owner,
        )
    assessment = assess_candidate_allowance(connection, candidate=candidate)
    restricted = assessment.outcome is AllowanceOutcome.EXCEEDS_ALLOWANCE
    attempted_id = str(uuid4())
    counted = action is not RevisionAction.ORDINARY_CORRECTION
    carry_open = (
        not counted
        and context.mode is ContextMode.OPEN_EMPLOYEE_ACTION
        and not applicability.supersedes_question
    )
    carry_inability = (
        not restricted
        and inability is not None
        and not supersedes(
            connection,
            inability,
            {
                "invoice_item_name": candidate.invoice_item_name,
                "invoice_item_amount": candidate.invoice_item_amount,
            },
            resolution,
        )
    )
    counters = before.counters
    consumption = context.consumption
    if counted and not restricted:
        counter = ACTION_COUNTER[action]
        previous_count = getattr(before.counters, counter)
        counters = replace(before.counters, **{counter: previous_count + 1})
        consumption = ResponseConsumption(
            context.obligation, operation_id, previous_count, previous_count + 1
        )
    after = replace(
        before,
        anchor=replace(
            before.anchor,
            revision_id=before.anchor.revision_id if restricted else attempted_id,
            evidence_version=before.anchor.evidence_version + int(not restricted),
            state_version=before.anchor.state_version + 1,
            status="POLICY_RESTRICTION" if restricted else before.anchor.status,
        ),
        reason_code="REVISION_ALLOWANCE_EXCEEDED"
        if restricted
        else before.reason_code
        if carry_open or carry_inability
        else PENDING_EVALUATION_REASON,
        question_event_id=before.question_event_id
        if carry_open and not restricted
        else None,
        counters=counters,
    )
    successor = RevisionContext(
        after,
        ContextMode.TERMINAL_RESTRICTION
        if restricted
        else ContextMode.NO_EMPLOYEE_ACTION
        if carry_inability
        else ContextMode.OPEN_EMPLOYEE_ACTION
        if carry_open
        else ContextMode.AWAITING_EVALUATION,
        context.obligation if carry_open and not restricted else None,
        None if restricted else consumption,
        authoritative_id,
        context.last_semantic_decision_event_id,
    )
    result = RevisionAdmissionResult(
        operation_id,
        action,
        RevisionOutcome.POLICY_RESTRICTION if restricted else RevisionOutcome.ADMITTED,
        RevisionReason.REVISION_ALLOWANCE_EXCEEDED
        if restricted
        else RevisionReason.REVISION_ADMISSION_PASSED,
        before,
        after,
        expected,
        attempted_id,
        authoritative_id,
        operation_id,
        assessment,
    )
    connection.execute("SAVEPOINT revision_admission_mutation")
    # Only errors from the guarded identity UPDATE may be classified as a
    # duplicate. Candidate INSERT/audit failures always propagate. The enclosing
    # operation savepoint rolls back all ordinary failures and partial statements.
    try:
        _guarded_update(
            connection,
            before=before,
            after=after,
            identity=None if restricted else prepared.identity,
        )
    except sqlite3.IntegrityError as error:
        if (
            restricted
            or not connection.in_transaction
            or error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE
            or str(error) != _IDENTITY_ERROR
        ):
            raise
        connection.execute("ROLLBACK TO SAVEPOINT revision_admission_mutation")
        connection.execute("RELEASE SAVEPOINT revision_admission_mutation")
        owner = _blocking_owner(connection, prepared.identity, before.anchor.claim_id)
        if owner is None:
            raise
        return reject(
            RevisionOutcome.DUPLICATE_CONFLICT,
            RevisionReason.IDENTITY_ALREADY_OWNED,
            owner=owner,
        )
    _persist_operation(
        connection,
        result=result,
        request=request,
        timestamp=timestamp,
        claim=claim,
        before_context=context,
        after_context=successor,
        details={
            "reason_code": result.reason_code.value,
            "validation_issues": [],
            "blocking_claim_id": None,
        },
        prepared=prepared,
    )
    connection.execute("RELEASE SAVEPOINT revision_admission_mutation")
    return result
