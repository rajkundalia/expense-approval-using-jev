"""Version-1 revision receipts: immutable history only, never current authority."""

import re
import sqlite3
import struct
from contextlib import closing
from dataclasses import fields, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from expense_approval.allowance_policy import (
    AllowanceAssessment,
    AllowanceOutcome,
    AllowancePeriod,
    AllowancePeriodKind,
)
from expense_approval.claim_changes import (
    MalformedOperationReceipt,
    OperationIdConflict,
    UnverifiableReplayConflict,
)
from expense_approval.claim_input import ClaimInput, ReimbursementCategory
from expense_approval.identity import normalize_identity_text
from expense_approval.initial_admission import (
    ValidationIssue,
    _capture,
    _date_text,
    _integer,
    _members,
    _money_text,
    _one,
    _strict_json,
    _validation_issue,
)
from expense_approval.revision_admission import (
    COUNTER_NAMES,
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
    CONTEXT_ESTABLISHED,
    REVISION_ADMITTED,
    REVISION_RESTRICTED,
    Applicability,
    RevisionContext,
    _accepted_revision,
    _anchor,
    _assess_counted_action_eligibility,
    _context,
    _revision_fields,
    _verify_history,
    assess_revision_action,
)
from expense_approval.semantic_requests import UnsupportedClaimEvidence
from expense_approval.validation import parse_money, validate_invoice_date

_REJECTED = "CLAIM_REVISION_ADMISSION_REJECTED"
_IDENTITY = (
    "normalized_employee_id",
    "normalized_merchant_name",
    "normalized_invoice_number",
    "invoice_line_number",
)
_REQUEST = (
    "claim_id",
    "action",
    "expected_status",
    "expected_evidence_version",
    "expected_state_version",
    "context_event_id",
    "raw_evidence_json",
)
_STATUSES = (
    None,
    "NEED_INFO",
    "HUMAN_REVIEW",
    "POLICY_RESTRICTION",
    "CANCELLED",
    "PROCESSABLE",
)


def _stamp(value: Any) -> datetime:
    _text(value)
    instant = datetime.fromisoformat(value)
    if (
        instant.utcoffset() != timedelta(0)
        or instant.isoformat(timespec="microseconds") != value
    ):
        raise ValueError("Noncanonical UTC timestamp.")
    return instant


def _state(value: Any) -> RevisionState:
    _members(value, ("anchor", "reason_code", "counters", "question_event_id"))
    _members(value["counters"], COUNTER_NAMES)
    return RevisionState(
        _anchor(value["anchor"]),
        value["reason_code"],
        RevisionCounters(**value["counters"]),
        value["question_event_id"],
    )


def _assessment(value: Any) -> AllowanceAssessment | None:
    if value is None:
        return None
    _members(
        value,
        ("category", "period", "requested", "cap", "consumed", "remaining", "outcome"),
    )
    period = value["period"]
    if period is not None:
        _members(period, ("kind", "year", "month"))
        period = AllowancePeriod(
            AllowancePeriodKind(period["kind"]), period["year"], period["month"]
        )
    return AllowanceAssessment(
        ReimbursementCategory(value["category"]),
        period,
        _money_text(value["requested"]),
        *(
            _money_text(value[name]) if value[name] is not None else None
            for name in ("cap", "consumed", "remaining")
        ),
        AllowanceOutcome(value["outcome"]),
    )


def _result(value: Any) -> RevisionAdmissionResult:
    _members(value, (field.name for field in fields(RevisionAdmissionResult)))
    if value["replayed"] is not False or type(value["validation_issues"]) is not list:
        raise ValueError("Invalid stored replay flag or diagnostics.")
    issues = []
    for issue in value["validation_issues"]:
        _members(issue, ("location", "code", "message"))
        if type(issue["location"]) is not list:
            raise ValueError("Invalid diagnostic location.")
        issues.append(
            ValidationIssue(tuple(issue["location"]), issue["code"], issue["message"])
        )
    return RevisionAdmissionResult(
        **{
            **value,
            "action": RevisionAction(value["action"]),
            "outcome": RevisionOutcome(value["outcome"]),
            "reason_code": RevisionReason(value["reason_code"]),
            "before": _state(value["before"]),
            "after": _state(value["after"]),
            "expected_anchor": _anchor(value["expected_anchor"]),
            "allowance": _assessment(value["allowance"]),
            "validation_issues": tuple(issues),
        }
    )


def _scalar(node: dict[str, Any]) -> Any:
    """Read encoder scalars only; never recreate opaque Python objects."""
    tag = node["type"]
    if tag in ("str", "bool", "null"):
        return node["value"]
    if tag == "int":
        return int(Decimal(node["value"]))
    if tag == "date":
        return date.fromisoformat(node["value"])
    if tag == "decimal":
        return Decimal((node["sign"], tuple(node["digits"]), node["exponent"]))
    if tag == "float":
        value = node["value"]
        if value == "nan":
            return struct.unpack("!d", bytes.fromhex(node["bits"]))[0]
        return (
            float(value) if value in ("infinity", "-infinity") else float.fromhex(value)
        )
    raise ValueError("Not a supported claim scalar.")


def _captured_fields(raw: str) -> dict[str, Any]:
    _capture(raw)
    # Incomplete values and non-string keys are deliberately left unverifiable.
    return {
        name: node
        for name, node in _strict_json(raw)["value"]["entries"]
        if type(name) is str
    }


def _identity(value: Any) -> None:
    _members(value, _IDENTITY)
    for name in _IDENTITY:
        _text(value[name])
        if (
            name != "invoice_line_number"
            and normalize_identity_text(value[name]) != value[name]
        ):
            raise ValueError("Noncanonical identity snapshot.")
    line = Decimal(value["invoice_line_number"])
    if (
        re.fullmatch(r"[1-9][0-9]*", value["invoice_line_number"]) is None
        or not line.is_finite()
        or line <= 0
        or line != line.to_integral_value()
        or str(line) != value["invoice_line_number"]
    ):
        raise ValueError("Invalid line identity.")


def _known_duplicate_identity(raw: str) -> dict[str, str]:
    """Read supported identity facts only; opaque historical evidence stays unknown."""
    try:
        nodes = _captured_fields(raw)
        opaque_keys = any(
            type(name) is not str for name, _ in _strict_json(raw)["value"]["entries"]
        )
    except (
        KeyError,
        TypeError,
        ValueError,
        InvalidOperation,
        OverflowError,
        RecursionError,
    ):
        # Owner evidence is corroboration, not a prerequisite for replay. An
        # unavailable capture format cannot establish a contradictory identity.
        return {}
    known = {}
    for name in ("employee_id", "merchant_name", "invoice_number"):
        node = nodes.get(name)
        if node is not None and node["type"] == "str" and node["value"].strip():
            known[name] = normalize_identity_text(node["value"])
    line = nodes.get("invoice_line_number")
    if line is None and not opaque_keys:
        known["invoice_line_number"] = "1"
    elif line is not None and line["type"] == "int" and Decimal(line["value"]) > 0:
        known["invoice_line_number"] = line["value"]
    return known


def _corroborate_duplicate_owner(
    connection: sqlite3.Connection, owner: str, raw: str
) -> None:
    """Reject only owners contradicted by every accepted historical identity.

    A matching or indeterminate revision is sufficient. This does not reconstruct
    when an owner blocked the key, or require it to own that key today.
    """
    attempted = _known_duplicate_identity(raw)
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = None
        history = cursor.execute(
            "SELECT raw_evidence_json FROM claim_revisions WHERE claim_id=? AND disposition='ACCEPTED'",
            (owner,),
        ).fetchall()
    for (captured,) in history:
        known = _known_duplicate_identity(captured)
        if not any(
            name in known and known[name] != value for name, value in attempted.items()
        ):
            return
    if history:
        raise ValueError("Historical duplicate owner contradicts attempted identity.")


def _projections(revision: sqlite3.Row, identity: dict[str, str] | None) -> None:
    """Corroborate every available projection against immutable captured scalars."""
    _capture(revision["raw_evidence_json"], initial=True)
    nodes = _captured_fields(revision["raw_evidence_json"])
    opaque_keys = any(
        type(name) is not str
        for name, _ in _strict_json(revision["raw_evidence_json"])["value"]["entries"]
    )
    for name in (
        "invoice_date",
        "reimbursement_category",
        "invoice_item_amount",
        "requested_reimbursement",
    ):
        if name not in nodes:
            # The accepted-input shape check bounds how many missing names an
            # opaque key can explain. Never invent its original spelling.
            continue
        node = nodes[name]
        if node["type"] == "incomplete":
            continue
        value = _scalar(node)
        if name == "invoice_date":
            actual = ClaimInput.parse_invoice_date(value).isoformat()
        elif name == "reimbursement_category":
            actual = ReimbursementCategory(value).value
        else:
            actual = str(parse_money(value))
        if actual != revision[name]:
            raise ValueError("Candidate projection contradicts capture.")
    amount, requested = (
        _money_text(revision["invoice_item_amount"]),
        _money_text(revision["requested_reimbursement"]),
    )
    if not 0 < requested <= amount:
        raise ValueError("Invalid candidate amounts.")
    _date_text(revision["invoice_date"])
    ReimbursementCategory(revision["reimbursement_category"])
    if identity is not None:
        for source, target in zip(
            ("employee_id", "merchant_name", "invoice_number", "invoice_line_number"),
            _IDENTITY,
            strict=True,
        ):
            node = nodes.get(source)
            if node is None and opaque_keys:
                continue
            if node is not None and node["type"] == "incomplete":
                continue
            value = (
                1 if node is None and source == "invoice_line_number" else _scalar(node)
            )
            if source == "invoice_line_number" and (
                type(value) is not int or value <= 0
            ):
                raise ValueError("Accepted line number must be a positive integer.")
            actual = (
                str(Decimal(value))
                if source == "invoice_line_number"
                else normalize_identity_text(value)
            )
            if actual != identity[target]:
                raise ValueError("Identity contradicts captured evidence.")


def _direct_check(operation, *args, **kwargs):
    return operation(*args, **kwargs)


def _receipt_context_consistency(
    connection, event, receipt, result, verify_history, read_context, check
):
    request = receipt["request"]
    before, after = result.before, result.after
    admitted = result.outcome is RevisionOutcome.ADMITTED
    mutates = admitted or result.outcome is RevisionOutcome.POLICY_RESTRICTION
    context = None
    if receipt["context_before"] is not None:
        context = check(read_context, receipt["context_before"])
        if result.context_before_event_id is None or (
            context is not None and context.state != before
        ):
            raise ValueError("Before-context does not match immutable history.")
        verified = check(verify_history, connection, result.context_before_event_id)
        if verified is not None and context is not None and verified != context:
            raise ValueError("Before-context does not match immutable history.")
    elif result.context_before_event_id is not None:
        raise ValueError("Missing before-context snapshot.")
    if mutates:
        if (
            receipt["context_before"] is None
            or request["context_event_id"] != result.context_before_event_id
        ):
            raise ValueError("Invalid admission context transition.")
        resolution = request.get("resolves_inability_operation_id")
        if resolution is not None and context is not None:
            from expense_approval._employee_action_store import active_report

            inability = active_report(
                connection, result.context_before_event_id, context
            )
            if (
                result.action is not RevisionAction.ORDINARY_CORRECTION
                or inability is None
                or inability.command.operation_id != resolution
            ):
                raise ValueError(
                    "Resolution assertion does not identify the active report."
                )
        successor = check(read_context, receipt["context_after"])
        if successor is not None and (
            successor.state != after
            or successor.previous_context_event_id != result.context_before_event_id
        ):
            raise ValueError("Invalid admission context transition.")
        verified = check(verify_history, connection, event["event_id"])
        if verified is not None and successor is not None and verified != successor:
            raise ValueError("Invalid admission context transition.")
        if successor is not None:
            consumed = successor.consumption
            if (
                admitted
                and result.action is not RevisionAction.ORDINARY_CORRECTION
                and (
                    consumed is None
                    or consumed.admission_event_id != result.operation_id
                    or consumed.obligation.action is not result.action
                    or (
                        context is not None
                        and consumed.obligation != context.obligation
                    )
                )
            ):
                raise ValueError("Counted action/consumption mismatch.")
            if (
                admitted
                and result.action is RevisionAction.ORDINARY_CORRECTION
                and context is not None
                and consumed != context.consumption
            ):
                raise ValueError("Ordinary correction invented consumption.")
    elif receipt["context_after"] is not None:
        raise ValueError("Rejection has an after-context.")
    return context


def _historical_consistency(
    connection: sqlite3.Connection,
    event: sqlite3.Row,
    receipt: dict[str, Any],
    result: RevisionAdmissionResult,
    *,
    verify_history=None,
    check=None,
    read_context=None,
    check_capture=None,
    check_projections=None,
) -> None:
    if verify_history is None:
        verify_history = _verify_history
    if check is None:
        check = _direct_check
    if read_context is None:
        read_context = _context
    if check_capture is None:
        check_capture = _capture
    if check_projections is None:
        check_projections = _projections
    request = receipt["request"]
    before, after = result.before, result.after
    admitted = result.outcome is RevisionOutcome.ADMITTED
    restricted = result.outcome is RevisionOutcome.POLICY_RESTRICTION
    mutates = admitted or restricted
    if (
        event["event_id"] != result.operation_id
        or event["claim_id"] != result.claim_id
        or event["occurred_at"] != receipt["occurred_at"]
        or event["evaluation_id"] is not None
        or event["from_status"] != before.anchor.status
        or event["to_status"] != after.anchor.status
        or event["event_kind"]
        != (
            REVISION_ADMITTED
            if admitted
            else REVISION_RESTRICTED
            if restricted
            else _REJECTED
        )
        or event["revision_id"]
        != (after.anchor.revision_id if mutates else result.attempted_revision_id)
        or event["evidence_version"]
        != (after.anchor.evidence_version if mutates else None)
    ):
        raise ValueError("Operation event contradicts receipt.")
    if (
        request["claim_id"],
        request["action"],
        request["expected_status"],
        request["expected_evidence_version"],
        request["expected_state_version"],
    ) != (
        result.claim_id,
        result.action.value,
        result.expected_anchor.status,
        result.expected_anchor.evidence_version,
        result.expected_anchor.state_version,
    ) or result.expected_anchor.revision_id != before.anchor.revision_id:
        raise ValueError("Request/result guards disagree.")
    accepted = _accepted_revision(connection, before.anchor)
    check(check_projections, accepted, receipt["identity_before"])
    if not admitted and receipt["identity_after"] != receipt["identity_before"]:
        raise ValueError("Unaccepted candidate changed identity.")
    original = receipt["original_submission"]
    _members(original, ("submitted_at", "business_date"))
    stamp = _stamp(original["submitted_at"])
    business = _date_text(original["business_date"])
    if stamp.astimezone(ZoneInfo("Asia/Kolkata")).date() != business:
        raise ValueError("Original business date mismatch.")
    initial = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE claim_id=? AND evidence_version=1",
        (result.claim_id,),
    )
    stored = _one(
        connection,
        "SELECT * FROM claim_events WHERE claim_id=? AND event_kind='INITIAL_CLAIM_STORED'",
        (result.claim_id,),
    )
    if (
        initial is None
        or stored is None
        or initial["submitted_at"] != original["submitted_at"]
        or initial["action_kind"] != "INITIAL"
        or initial["disposition"] != "ACCEPTED"
        or stored["revision_id"] != initial["revision_id"]
        or stored["occurred_at"] != original["submitted_at"]
        or stored["evidence_version"] != 1
    ):
        raise ValueError("Missing original submission provenance.")
    context = check(
        _receipt_context_consistency,
        connection,
        event,
        receipt,
        result,
        verify_history,
        read_context,
        check,
    )
    details = receipt["details"]
    _members(details, ("reason_code", "validation_issues", "blocking_claim_id"))
    if (
        details["reason_code"] != result.reason_code.value
        or details["validation_issues"] != receipt["result"]["validation_issues"]
    ):
        raise ValueError("Diagnostic snapshots disagree.")
    owner = details["blocking_claim_id"]
    if result.outcome is RevisionOutcome.DUPLICATE_CONFLICT:
        _text(owner)
        if (
            owner == result.claim_id
            or _one(
                connection,
                "SELECT revision_id FROM claim_revisions WHERE claim_id=?",
                (owner,),
            )
            is None
        ):
            raise ValueError("Invalid historical duplicate owner.")
        _corroborate_duplicate_owner(connection, owner, request["raw_evidence_json"])
    elif owner is not None:
        raise ValueError("Unexpected duplicate owner.")
    if result.outcome is RevisionOutcome.INVALID:
        if result.reason_code is RevisionReason.INVALID_INVOICE_DATE:
            if result.validation_issues != (
                ValidationIssue(
                    ("invoice_date",),
                    "invoice_window",
                    result.validation_issues[0].message,
                ),
            ):
                raise ValueError("Invalid date diagnostic.")
        elif any(
            issue.code
            not in {
                "missing",
                "string_type",
                "string_unicode",
                "extra_forbidden",
                "invalid_key",
                "enum",
                "int_type",
                "greater_than",
                "value_error",
                "invalid_field",
            }
            for issue in result.validation_issues
        ):
            raise ValueError("Uncontrolled structural diagnostic.")
    if context is not None or not mutates:
        check(_rejection_context, connection, result, request, context)
        check(_context_availability, connection, result, context)
        check(
            _validate_candidate_diagnostics,
            connection,
            result,
            request,
            context,
            business,
        )
    revision = None
    if result.attempted_revision_id is not None:
        revision = _one(
            connection,
            "SELECT * FROM claim_revisions WHERE revision_id=?",
            (result.attempted_revision_id,),
        )
        if (
            revision is None
            or revision["claim_id"] != result.claim_id
            or revision["submitted_at"] != receipt["occurred_at"]
            or revision["action_kind"] != result.action.value
            or revision["raw_evidence_json"] != request["raw_evidence_json"]
            or revision["disposition"]
            != (
                "ACCEPTED"
                if admitted
                else "ALLOWANCE_FAILURE"
                if restricted
                else result.outcome.value
            )
            or revision["evidence_version"]
            != (after.anchor.evidence_version if admitted else None)
            or _strict_json(revision["validation_details_json"]) != details
        ):
            raise ValueError("Attempted revision contradicts receipt.")
        if mutates:
            check(
                check_projections,
                revision,
                receipt["identity_after"] if admitted else None,
            )
            validate_invoice_date(_date_text(revision["invoice_date"]), business)
            assessment = result.allowance
            if revision[
                "reimbursement_category"
            ] != assessment.category.value or revision[
                "requested_reimbursement"
            ] != str(assessment.requested):
                raise ValueError("Financial snapshot/candidate mismatch.")
            invoice, period = _date_text(revision["invoice_date"]), assessment.period
            if period is not None and (
                period.year != invoice.year
                or (
                    period.kind is AllowancePeriodKind.MONTHLY
                    and period.month != invoice.month
                )
            ):
                raise ValueError("Financial period/candidate mismatch.")
            if context is not None:
                check(
                    _accepted_applicability,
                    connection,
                    context,
                    result,
                    revision,
                    check_capture=check_capture,
                )
        elif any(
            revision[name] is not None
            for name in (
                "invoice_date",
                "reimbursement_category",
                "invoice_item_amount",
                "requested_reimbursement",
            )
        ):
            raise ValueError("Failed candidate has unexpected projections.")
    if restricted:
        attempt_id = receipt["attempt_event_id"]
        _text(attempt_id)
        attempt = _one(
            connection, "SELECT * FROM claim_events WHERE event_id=?", (attempt_id,)
        )
        if (
            attempt is None
            or attempt["event_kind"] != "CLAIM_REVISION_ATTEMPT_REJECTED"
            or attempt["claim_id"] != result.claim_id
            or attempt["revision_id"] != result.attempted_revision_id
            or attempt["evidence_version"] is not None
            or attempt["evaluation_id"] is not None
            or attempt["occurred_at"] != receipt["occurred_at"]
            or attempt["from_status"] != before.anchor.status
            or attempt["to_status"] != before.anchor.status
            or _strict_json(attempt["details_json"])
            != {
                "operation_event_id": result.operation_id,
                "reason_code": result.reason_code.value,
            }
        ):
            raise ValueError("Invalid restriction attempt linkage.")
    elif receipt["attempt_event_id"] is not None:
        raise ValueError("Unexpected restriction attempt event.")


def _accepted_applicability(
    connection: sqlite3.Connection,
    context: RevisionContext,
    result: RevisionAdmissionResult,
    revision: sqlite3.Row,
    *,
    check_capture=None,
) -> None:
    if check_capture is None:
        check_capture = _capture
    if result.action is not RevisionAction.ORDINARY_CORRECTION:
        if (
            _assess_counted_action_eligibility(
                context=context, action=result.action
            ).applicability
            is not Applicability.APPLICABLE
        ):
            raise ValueError("Mutation lacks an applicable opportunity.")
    # Fully captured inputs permit corroborating all field comparisons as well.
    old = _accepted_revision(connection, result.before.anchor)
    if check_capture(old["raw_evidence_json"]) or check_capture(
        revision["raw_evidence_json"]
    ):
        return
    current = ClaimInput.model_validate(
        {
            name: _scalar(node)
            for name, node in _captured_fields(old["raw_evidence_json"]).items()
        }
    )
    candidate = ClaimInput.model_validate(
        {
            name: _scalar(node)
            for name, node in _captured_fields(revision["raw_evidence_json"]).items()
        }
    )
    if (
        assess_revision_action(
            context=context, action=result.action, current=current, candidate=candidate
        ).applicability
        is not Applicability.APPLICABLE
    ):
        raise ValueError("Mutation contradicts recorded action applicability.")


def _rejection_context(
    connection: sqlite3.Connection,
    result: RevisionAdmissionResult,
    request: dict[str, Any],
    context: RevisionContext | None,
) -> None:
    reason = result.reason_code
    if result.outcome in (RevisionOutcome.STALE, RevisionOutcome.NOT_EDITABLE):
        if context is not None or result.context_before_event_id is not None:
            raise ValueError("Early guard rejection cannot claim context observation.")
        return
    if reason is RevisionReason.CONTEXT_UNAVAILABLE:
        if context is not None or result.context_before_event_id is not None:
            raise ValueError("Unavailable context has fabricated authority.")
    elif reason is RevisionReason.CONTEXT_UNVERIFIABLE:
        if (
            context is not None
            and result.context_before_event_id != request["context_event_id"]
        ):
            raise ValueError("Unverifiable evidence has a mismatched context.")
    elif reason is RevisionReason.CONTEXT_MISMATCH:
        if (
            result.context_before_event_id is None
            or result.context_before_event_id == request["context_event_id"]
        ):
            raise ValueError("Context assertion is not mismatched.")
        if context is None:
            raise ValueError("Mismatching assertion requires observed authority.")
    elif result.outcome not in (RevisionOutcome.STALE, RevisionOutcome.NOT_EDITABLE):
        if (
            context is None
            or result.context_before_event_id != request["context_event_id"]
        ):
            raise ValueError("Outcome requires matching historical context.")
        if reason in (
            RevisionReason.RESPONSE_OPPORTUNITY_EXHAUSTED,
            RevisionReason.ACTION_CONTEXT_MISMATCH,
        ):
            resolution = request.get("resolves_inability_operation_id")
            if (
                resolution is not None
                and reason is RevisionReason.ACTION_CONTEXT_MISMATCH
            ):
                from expense_approval._employee_action_store import active_report

                inability = active_report(
                    connection, result.context_before_event_id, context
                )
                if (
                    result.action is RevisionAction.ORDINARY_CORRECTION
                    and inability is not None
                    and inability.command.operation_id == resolution
                ):
                    raise ValueError("Applicable resolution recorded as inapplicable.")
                return
            assessed = _assess_counted_action_eligibility(
                context=context, action=result.action
            )
            if assessed.reason_code is not reason:
                raise ValueError("Rejection contradicts recorded opportunity.")
        elif (
            result.action is not RevisionAction.ORDINARY_CORRECTION
            and _assess_counted_action_eligibility(
                context=context, action=result.action
            ).applicability
            is not Applicability.APPLICABLE
        ):
            raise ValueError("Recorded outcome bypasses counted eligibility.")


def _context_availability(
    connection: sqlite3.Connection,
    result: RevisionAdmissionResult,
    context: RevisionContext | None,
) -> None:
    """Corroborate context absence/unsupported evidence at the recorded coordinate."""
    reason = result.reason_code
    if reason not in (
        RevisionReason.CONTEXT_UNAVAILABLE,
        RevisionReason.CONTEXT_UNVERIFIABLE,
    ):
        return
    if context is not None:
        try:
            _revision_fields(
                connection,
                result.before.anchor,
                frozenset(
                    {
                        "invoice_item_name",
                        "reimbursement_category",
                        "employee_justification",
                    }
                ),
            )
        except UnsupportedClaimEvidence:
            return
        raise ValueError("Supported historical fields recorded as unverifiable.")
    observed = _one(
        connection,
        """SELECT count(*) AS count, min(event_id) AS event_id
        FROM claim_events WHERE claim_id=? AND event_kind IN (?,?,?)
        AND json_extract(details_json,'$.context_after.anchor.state_version')=?""",
        (
            result.claim_id,
            CONTEXT_ESTABLISHED,
            REVISION_ADMITTED,
            REVISION_RESTRICTED,
            result.before.anchor.state_version,
        ),
    )
    if reason is RevisionReason.CONTEXT_UNAVAILABLE and observed["count"] == 0:
        return
    if reason is RevisionReason.CONTEXT_UNVERIFIABLE and observed["count"] == 1:
        try:
            _verify_history(connection, observed["event_id"])
        except UnsupportedClaimEvidence:
            return
    raise ValueError("Context availability contradicts immutable transitions.")


def _decode_node(node: dict[str, Any]) -> Any:
    """Decode only complete encoder grammar into built-in values."""
    if node["type"] == "list":
        return [_decode_node(item) for item in node["items"]]
    if node["type"] == "dict":
        return {key: _decode_node(item) for key, item in node["entries"]}
    return _scalar(node)


def _validate_candidate_diagnostics(
    connection: sqlite3.Connection,
    result: RevisionAdmissionResult,
    request: dict[str, Any],
    context: RevisionContext | None,
    business_date: date,
) -> None:
    """Check historical diagnostics/applicability without fresh eligibility reads."""
    if result.outcome is RevisionOutcome.INVALID:
        for issue in result.validation_issues:
            if issue.code == "invoice_window":
                continue
            canonical = _validation_issue({"type": issue.code, "loc": issue.location})
            if issue != canonical:
                raise ValueError("Noncanonical structural diagnostic.")
    if (
        result.outcome
        not in (RevisionOutcome.INVALID, RevisionOutcome.DUPLICATE_CONFLICT)
        and result.reason_code is not RevisionReason.PROTECTED_FIELDS_CHANGED
    ):
        return
    raw = request["raw_evidence_json"]
    if _capture(raw):
        return
    try:
        candidate = ClaimInput.model_validate(_decode_node(_strict_json(raw)["value"]))
    except ValidationError as error:
        issues = tuple(
            _validation_issue(item)
            for item in error.errors(
                include_url=False, include_input=False, include_context=False
            )
        )
        if (
            result.reason_code is not RevisionReason.INVALID_FIELDS
            or result.validation_issues != issues
        ):
            raise ValueError(
                "Structural diagnostics contradict captured input."
            ) from None
        return
    if result.reason_code is RevisionReason.INVALID_FIELDS:
        raise ValueError("Structurally valid input recorded as invalid fields.")
    old = _accepted_revision(connection, result.before.anchor)
    if not _capture(old["raw_evidence_json"]):
        current = ClaimInput.model_validate(
            _decode_node(_strict_json(old["raw_evidence_json"])["value"])
        )
        applicability = assess_revision_action(
            context=context, action=result.action, current=current, candidate=candidate
        )
        if result.reason_code is RevisionReason.PROTECTED_FIELDS_CHANGED:
            if applicability.reason_code is not result.reason_code:
                raise ValueError(
                    "Protected-field rejection contradicts immutable evidence."
                )
            return
        if applicability.applicability is not Applicability.APPLICABLE:
            raise ValueError("Candidate diagnostics bypass recorded applicability.")
    try:
        validate_invoice_date(candidate.invoice_date, business_date)
    except ValueError as error:
        expected = (ValidationIssue(("invoice_date",), "invoice_window", str(error)),)
        if (
            result.reason_code is not RevisionReason.INVALID_INVOICE_DATE
            or result.validation_issues != expected
        ):
            raise ValueError(
                "Date diagnostics contradict historical submission."
            ) from None
    else:
        if result.reason_code is RevisionReason.INVALID_INVOICE_DATE:
            raise ValueError("Eligible invoice recorded as invalid date.")


def _corroborate_revision_receipt(
    connection,
    event,
    *,
    verify_history=None,
    check=None,
    read_context=None,
    check_capture=None,
    check_projections=None,
):
    """Corroborate supported receipt facts; resource/internal failures escape."""
    if check is None:
        check = _direct_check
    if check_capture is None:
        check_capture = _capture
    receipt = _strict_json(event["details_json"])
    _members(
        receipt,
        (
            "format",
            "version",
            "request",
            "result",
            "occurred_at",
            "context_before",
            "context_after",
            "identity_before",
            "identity_after",
            "original_submission",
            "attempt_event_id",
            "details",
        ),
    )
    if receipt["format"] != "revision-admission-receipt":
        raise ValueError("Invalid revision receipt format.")
    _integer(receipt["version"], 1)
    original = receipt["request"]
    _members(
        original,
        (*_REQUEST, "resolves_inability_operation_id")
        if "resolves_inability_operation_id" in original
        else _REQUEST,
    )
    if "resolves_inability_operation_id" in original:
        _operation_id(original["resolves_inability_operation_id"])
    _text(original["claim_id"])
    _text(original["context_event_id"])
    RevisionAction(original["action"])
    if original["expected_status"] not in _STATUSES:
        raise ValueError("Invalid expected status.")
    for name in ("expected_evidence_version", "expected_state_version"):
        _integer(original[name])
        if original[name] <= 0:
            raise ValueError("Invalid expected version.")
    incomplete = check(check_capture, original["raw_evidence_json"])
    result = _result(receipt["result"])
    _stamp(receipt["occurred_at"])
    _identity(receipt["identity_before"])
    _identity(receipt["identity_after"])
    _historical_consistency(
        connection,
        event,
        receipt,
        result,
        verify_history=verify_history,
        check=check,
        read_context=read_context,
        check_capture=check_capture,
        check_projections=check_projections,
    )
    return receipt, result, incomplete


def replay_revision(
    connection: sqlite3.Connection, event: sqlite3.Row, request: dict[str, Any]
) -> RevisionAdmissionResult:
    """Resolve revision-specific precedence before any fresh-state reads."""
    if event["event_kind"] not in (REVISION_ADMITTED, REVISION_RESTRICTED, _REJECTED):
        raise OperationIdConflict("Operation ID identifies an unrelated event.")
    try:
        receipt, result, incomplete = _corroborate_revision_receipt(connection, event)
        original = receipt["request"]
    except (
        KeyError,
        TypeError,
        ValueError,
        InvalidOperation,
        OverflowError,
        RecursionError,
    ):
        raise MalformedOperationReceipt(
            "Stored revision-admission receipt is malformed or inconsistent."
        ) from None
    if any(
        original[name] != request[name]
        for name in _REQUEST
        if name != "raw_evidence_json"
    ) or original.get("resolves_inability_operation_id") != request.get(
        "resolves_inability_operation_id"
    ):
        raise OperationIdConflict("Operation ID identifies different request metadata.")
    if incomplete or _capture(request["raw_evidence_json"]):
        raise UnverifiableReplayConflict("Incomplete capture prevents proving replay.")
    if original["raw_evidence_json"] != request["raw_evidence_json"]:
        raise OperationIdConflict("Operation ID identifies different captured input.")
    return replace(result, replayed=True)
