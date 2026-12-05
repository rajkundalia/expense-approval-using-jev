"""Deterministic initial admission and durable replay; no execution authority."""

import json
import math
import re
import sqlite3
import struct
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from uuid import UUID

from pydantic import ValidationError

from expense_approval.allowance_policy import (
    AllowanceAssessment,
    AllowanceOutcome,
    AllowancePeriod,
    AllowancePeriodKind,
)
from expense_approval.candidate_allowance import assess_candidate_allowance
from expense_approval.claim_changes import (
    MalformedOperationReceipt,
    OperationIdConflict,
    UnverifiableReplayConflict,
)
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.claim_store import (
    _InitialClaimInsertError,
    _insert_prepared_initial_claim,
    _prepare_initial_claim,
)
from expense_approval.clock import business_date
from expense_approval.evidence import encode_raw_evidence
from expense_approval.validation import validate_invoice_date

_COUNTERS = (
    "uncertain_item_corrections",
    "reliable_item_corrections",
    "category_corrections",
    "semantic_responses",
)
_IDENTITY_ERROR = (
    "UNIQUE constraint failed: claims.normalized_employee_id, "
    "claims.normalized_merchant_name, claims.normalized_invoice_number, "
    "claims.invoice_line_number"
)


class AdmissionOutcome(StrEnum):
    INVALID = "INVALID"
    DUPLICATE_CONFLICT = "DUPLICATE_CONFLICT"
    POLICY_RESTRICTION = "POLICY_RESTRICTION"
    ADMITTED = "ADMITTED"


class AdmissionReason(StrEnum):
    INVALID_FIELDS = "INVALID_FIELDS"
    INVALID_INVOICE_DATE = "INVALID_INVOICE_DATE"
    IDENTITY_ALREADY_OWNED = "IDENTITY_ALREADY_OWNED"
    INITIAL_ALLOWANCE_EXCEEDED = "INITIAL_ALLOWANCE_EXCEEDED"
    INITIAL_ADMISSION_PASSED = "INITIAL_ADMISSION_PASSED"


def _uuid(value: str) -> None:
    if type(value) is not str:
        raise TypeError("Identifier must be a string.")
    try:
        parsed = UUID(value)
    except ValueError:
        raise ValueError("Identifier must be a canonical UUID4.") from None
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("Identifier must be a canonical UUID4.")


def _paise(value: Decimal) -> int:
    """Validate exact snapshot money without rounded Decimal arithmetic."""
    if type(value) is not Decimal:
        raise TypeError("Assessment money must be Decimal.")
    if not value.is_finite():
        raise ValueError("Assessment money must be finite.")
    numerator, denominator = value.as_integer_ratio()
    paise, remainder = divmod(numerator * 100, denominator)
    if remainder:
        raise ValueError("Assessment money must be representable in paise.")
    return paise


def _validate_allowance_value(value: AllowanceAssessment) -> None:
    """Value invariants only; no historical reads or allowance reassessment."""
    if type(value) is not AllowanceAssessment:
        raise TypeError("Persisted result requires an AllowanceAssessment.")
    if (
        type(value.category) is not ReimbursementCategory
        or type(value.outcome) is not AllowanceOutcome
    ):
        raise TypeError("Assessment category and outcome must use their enums.")
    requested = _paise(value.requested)
    if requested <= 0:
        raise ValueError("Assessment request must be positive.")
    if value.category in (
        ReimbursementCategory.BUSINESS_HOTEL,
        ReimbursementCategory.BUSINESS_TRANSPORT,
    ):
        if (
            any(
                part is not None
                for part in (value.period, value.cap, value.consumed, value.remaining)
            )
            or value.outcome is not AllowanceOutcome.UNCAPPED
        ):
            raise ValueError("Invalid uncapped assessment.")
        return
    if type(value.period) is not AllowancePeriod:
        raise TypeError("Capped assessment requires an AllowancePeriod.")
    period = value.period
    annual = value.category in (
        ReimbursementCategory.WELLNESS,
        ReimbursementCategory.SMARTPHONE,
    )
    if type(period.kind) is not AllowancePeriodKind or type(period.year) is not int:
        raise TypeError("Invalid allowance period types.")
    if not 1 <= period.year <= 9999 or period.kind is not (
        AllowancePeriodKind.ANNUAL if annual else AllowancePeriodKind.MONTHLY
    ):
        raise ValueError("Invalid allowance period.")
    if (annual and period.month is not None) or (
        not annual and (type(period.month) is not int or not 1 <= period.month <= 12)
    ):
        raise ValueError("Invalid allowance month.")
    cap, consumed, remaining = (
        _paise(part) for part in (value.cap, value.consumed, value.remaining)
    )
    # Version-1 receipt policy identities are fixed, not read from future settings.
    caps = {
        ReimbursementCategory.WELLNESS: 3000000,
        ReimbursementCategory.SMARTPHONE: 10000000,
        ReimbursementCategory.BROADBAND: 300000,
        ReimbursementCategory.MOBILE_BILL: 75000,
    }
    if cap != caps[value.category]:
        raise ValueError("Assessment cap does not match version-1 policy.")
    if cap <= 0 or consumed < 0 or remaining != cap - consumed:
        raise ValueError("Inconsistent assessment money.")
    if value.outcome is not (
        AllowanceOutcome.WITHIN_ALLOWANCE
        if requested <= remaining
        else AllowanceOutcome.EXCEEDS_ALLOWANCE
    ):
        raise ValueError("Inconsistent assessment outcome.")


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    location: tuple[str | int, ...]
    code: str
    message: str

    def __post_init__(self) -> None:
        if type(self.location) is not tuple or any(
            type(part) not in (str, int) for part in self.location
        ):
            raise TypeError("Issue location must be an immutable field path.")
        for value in (self.code, self.message):
            if type(value) is not str:
                raise TypeError("Issue code and message must be strings.")
            if not value.strip():
                raise ValueError("Issue code and message must be nonblank.")


def _validation_issue(error: dict[str, object]) -> ValidationIssue:
    """Project Pydantic diagnostics onto fixed fields, codes and messages only.

    Excluding input/context does not sanitize unknown field names in locations
    or employee-controlled exception text rendered into Pydantic messages.
    """
    fields = {
        "employee_id",
        "merchant_name",
        "invoice_number",
        "invoice_date",
        "invoice_item_name",
        "invoice_item_amount",
        "reimbursement_category",
        "requested_reimbursement",
        "employee_justification",
        "invoice_line_number",
    }
    messages = {
        "missing": "This field is required.",
        "string_type": "Enter text for this field.",
        "string_unicode": "Enter valid Unicode text.",
        "extra_forbidden": "Unexpected fields are not allowed.",
        "invalid_key": "Field names must be strings.",
        "enum": "Select a supported reimbursement category.",
        "int_type": "Invoice line number must be an integer.",
        "greater_than": "Invoice line number must be greater than zero.",
        "value_error": "Claim fields or requested amount are invalid.",
    }
    code = error["type"] if error["type"] in messages else "invalid_field"
    location = error["loc"]
    safe_location = ()
    if code not in ("extra_forbidden", "invalid_key") and (
        type(location) is tuple
        and len(location) == 1
        and type(location[0]) is str
        and location[0] in fields
    ):
        safe_location = location
    message = messages.get(code, "Enter valid claim fields.")
    if code == "value_error" and type(location) is tuple and not location:
        message = "Requested reimbursement must not exceed the item amount."
    elif code == "value_error" and safe_location:
        field = safe_location[0]
        if field in ("invoice_item_amount", "requested_reimbursement"):
            message = "Enter a positive INR amount representable in whole paise."
        elif field == "invoice_date":
            message = "Enter an invoice date as a date or valid YYYY-MM-DD text."
        else:
            message = "Enter a valid nonblank value for this field."
    return ValidationIssue(safe_location, code, message)


@dataclass(frozen=True, slots=True)
class InitialAdmissionResult:
    """Historical operation result, provisional until caller commit."""

    operation_id: str
    outcome: AdmissionOutcome
    reason_code: AdmissionReason
    claim_id: str | None = None
    revision_id: str | None = None
    event_id: str | None = None
    initial_storage_event_id: str | None = None
    submitted_at: datetime | None = None
    original_submission_date: date | None = None
    status_after: str | None = None
    claim_reason_code: str | None = None
    evidence_version_after: int | None = None
    state_version_after: int | None = None
    counters: tuple[int, int, int, int] | None = None
    outstanding_question_event_id: None = None
    allowance: AllowanceAssessment | None = None
    validation_issues: tuple[ValidationIssue, ...] = ()
    replayed: bool = False

    def __post_init__(self) -> None:
        _uuid(self.operation_id)
        if type(self.outcome) is not AdmissionOutcome:
            raise TypeError("Outcome must be an AdmissionOutcome.")
        if type(self.reason_code) is not AdmissionReason:
            raise TypeError("Reason must be an AdmissionReason.")
        reasons = {
            AdmissionOutcome.INVALID: (
                AdmissionReason.INVALID_FIELDS,
                AdmissionReason.INVALID_INVOICE_DATE,
            ),
            AdmissionOutcome.DUPLICATE_CONFLICT: (
                AdmissionReason.IDENTITY_ALREADY_OWNED,
            ),
            AdmissionOutcome.POLICY_RESTRICTION: (
                AdmissionReason.INITIAL_ALLOWANCE_EXCEEDED,
            ),
            AdmissionOutcome.ADMITTED: (AdmissionReason.INITIAL_ADMISSION_PASSED,),
        }
        if self.reason_code not in reasons[self.outcome]:
            raise ValueError("Outcome and reason do not match.")
        if type(self.replayed) is not bool or type(self.validation_issues) is not tuple:
            raise TypeError("Replay flag and issues have invalid types.")
        if any(type(issue) is not ValidationIssue for issue in self.validation_issues):
            raise TypeError("Issues must contain ValidationIssue values.")
        if self.outstanding_question_event_id is not None:
            raise ValueError("Initial admission has no outstanding question.")
        if self.outcome in (
            AdmissionOutcome.INVALID,
            AdmissionOutcome.DUPLICATE_CONFLICT,
        ):
            if (
                any(
                    value is not None
                    for value in (
                        self.claim_id,
                        self.revision_id,
                        self.event_id,
                        self.initial_storage_event_id,
                        self.submitted_at,
                        self.original_submission_date,
                        self.status_after,
                        self.claim_reason_code,
                        self.evidence_version_after,
                        self.state_version_after,
                        self.counters,
                        self.allowance,
                    )
                )
                or self.replayed
            ):
                raise ValueError(
                    "Unrecorded rejection cannot contain persisted context."
                )
            if bool(self.validation_issues) != (
                self.outcome is AdmissionOutcome.INVALID
            ):
                raise ValueError("Only invalid inputs have validation issues.")
            return
        for value in (
            self.claim_id,
            self.revision_id,
            self.event_id,
            self.initial_storage_event_id,
        ):
            _uuid(value)
        if (
            self.event_id != self.operation_id
            or self.initial_storage_event_id == self.event_id
        ):
            raise ValueError("Invalid admission event identity.")
        if (
            type(self.submitted_at) is not datetime
            or self.submitted_at.tzinfo is not timezone.utc
        ):
            raise TypeError("Recorded submission instant must be a UTC datetime.")
        if type(self.original_submission_date) is not date:
            raise TypeError("Recorded business date must be a date.")
        if business_date(lambda: self.submitted_at) != self.original_submission_date:
            raise ValueError("Submission instant and business date disagree.")
        restricted = self.outcome is AdmissionOutcome.POLICY_RESTRICTION
        if self.status_after != (
            "POLICY_RESTRICTION" if restricted else None
        ) or self.claim_reason_code != (
            "INITIAL_ALLOWANCE_EXCEEDED" if restricted else None
        ):
            raise ValueError("Invalid recorded status or claim reason.")
        if (
            type(self.evidence_version_after) is not int
            or type(self.state_version_after) is not int
        ):
            raise TypeError("Recorded versions must be integers.")
        if self.evidence_version_after != 1 or self.state_version_after != (
            2 if restricted else 1
        ):
            raise ValueError("Invalid initial versions.")
        if (
            type(self.counters) is not tuple
            or len(self.counters) != 4
            or any(type(value) is not int or value != 0 for value in self.counters)
        ):
            raise ValueError("Initial counters must be four integer zeros.")
        _validate_allowance_value(self.allowance)
        expected = (
            (AllowanceOutcome.EXCEEDS_ALLOWANCE,)
            if restricted
            else (AllowanceOutcome.WITHIN_ALLOWANCE, AllowanceOutcome.UNCAPPED)
        )
        if (
            type(self.allowance.outcome) is not AllowanceOutcome
            or self.allowance.outcome not in expected
        ):
            raise ValueError("Allowance outcome does not match admission.")
        if self.validation_issues:
            raise ValueError("Persisted outcomes cannot contain validation issues.")


def _receipt_json(result: InitialAdmissionResult, raw_evidence_json: str) -> str:
    """Produce version 1 only from a fresh, persisted-outcome value."""
    if result.allowance is None or result.replayed:
        raise ValueError("Receipt requires a fresh persisted outcome.")
    assessment = result.allowance
    period = assessment.period
    allowance = {
        "category": assessment.category.value,
        "period": None
        if period is None
        else {"kind": period.kind.value, "year": period.year, "month": period.month},
        "requested": str(assessment.requested),
        "cap": None if assessment.cap is None else str(assessment.cap),
        "consumed": None if assessment.consumed is None else str(assessment.consumed),
        "remaining": None
        if assessment.remaining is None
        else str(assessment.remaining),
        "outcome": assessment.outcome.value,
    }
    payload = {
        "operation_id": result.operation_id,
        "outcome": result.outcome.value,
        "reason_code": result.reason_code.value,
        "claim_id": result.claim_id,
        "revision_id": result.revision_id,
        "event_id": result.event_id,
        "initial_storage_event_id": result.initial_storage_event_id,
        "submitted_at": result.submitted_at.isoformat(timespec="microseconds"),
        "original_submission_date": result.original_submission_date.isoformat(),
        "status_after": result.status_after,
        "claim_reason_code": result.claim_reason_code,
        "evidence_version_after": result.evidence_version_after,
        "state_version_after": result.state_version_after,
        "counters": dict(zip(_COUNTERS, result.counters, strict=True)),
        "outstanding_question_event_id": None,
        "allowance": allowance,
        "validation_issues": [],
        "replayed": False,
    }
    return json.dumps(
        {
            "format": "initial-admission-receipt",
            "version": 1,
            "request": {
                "action_kind": "INITIAL_ADMISSION",
                "raw_evidence_json": raw_evidence_json,
            },
            "result": payload,
        },
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    )


def _validate_admission_arguments(connection, operation_id, raw_input, submitted_at):
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("Connection must be a sqlite3.Connection.")
    if connection.text_factory is not str:
        raise ValueError("Standard text decoding is required.")
    if not connection.in_transaction:
        raise ValueError("Admission requires an active caller-owned write transaction.")
    _uuid(operation_id)
    if type(raw_input) is not dict:
        raise TypeError("Raw input must be a built-in dictionary.")
    if not isinstance(submitted_at, datetime):
        raise TypeError("Submission instant must be a datetime.")
    if submitted_at.utcoffset() is None:
        raise ValueError("Submission instant must be timezone-aware.")


def _admit_fresh_initial_claim(
    connection: sqlite3.Connection,
    *,
    operation_id: str,
    raw_input: dict[str, object],
    submitted_at: datetime,
    raw_evidence_json: str | None = None,
) -> InitialAdmissionResult:
    """Private fresh-operation core, never replay resolution or execution authority.

    Use connect_database() inside caller-owned write_transaction() (BEGIN
    IMMEDIATE). The operation ID must be unused, including in caller-visible
    writes. Any existing event raises OperationIdConflict without reading its
    receipt. Optional capture is trusted private material from this same stable
    input; do not mutate input through preparation. Returns remain provisional.
    """
    _validate_admission_arguments(connection, operation_id, raw_input, submitted_at)
    if raw_evidence_json is None:
        raw_evidence_json = encode_raw_evidence(raw_input)
    elif type(raw_evidence_json) is not str:
        raise TypeError("Already-produced capture must be a string.")
    return _admit_fresh_captured(
        connection, operation_id, raw_input, submitted_at, raw_evidence_json
    )


def _admit_fresh_captured(
    connection, operation_id, raw_input, submitted_at, raw_evidence_json
):
    """Internal continuation after argument checks and one stable capture."""
    if (
        connection.execute(
            "SELECT 1 FROM claim_events WHERE event_id=?", (operation_id,)
        ).fetchone()
        is not None
    ):
        raise OperationIdConflict("Fresh admission requires an unused operation ID.")
    try:
        prepared = _prepare_initial_claim(
            raw_input=raw_input,
            submitted_at=submitted_at,
            raw_evidence_json=raw_evidence_json,
        )
    except ValidationError as error:
        issues = tuple(
            _validation_issue(item)
            for item in error.errors(
                include_url=False, include_input=False, include_context=False
            )
        )
        return InitialAdmissionResult(
            operation_id,
            AdmissionOutcome.INVALID,
            AdmissionReason.INVALID_FIELDS,
            validation_issues=issues,
        )
    except ValueError as error:
        # Preparation also performs projections/UUID generation. Translate only
        # the established invoice-window validator's own controlled rejections.
        origin = error.__traceback__
        while origin.tb_next is not None:
            origin = origin.tb_next
        if (
            type(error) is not ValueError
            or origin.tb_frame.f_code is not validate_invoice_date.__code__
            or not (
                str(error)
                == "Invoice date must not be after the original submission date."
                or str(error).startswith(
                    "Invoice date is too old; it must be on or after "
                )
            )
        ):
            raise
        return InitialAdmissionResult(
            operation_id,
            AdmissionOutcome.INVALID,
            AdmissionReason.INVALID_INVOICE_DATE,
            validation_issues=(
                ValidationIssue(("invoice_date",), "invoice_window", str(error)),
            ),
        )
    parameters = prepared.parameters
    connection.execute("SAVEPOINT fresh_initial_admission")
    try:
        try:
            _insert_prepared_initial_claim(connection, prepared)
        except _InitialClaimInsertError as failure:
            error = failure.original
            if (
                not connection.in_transaction
                or failure.stage != "CLAIM"
                or error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE
                or str(error) != _IDENTITY_ERROR
            ):
                raise error from None
            owner = connection.execute(
                """SELECT 1 FROM claims WHERE normalized_employee_id=?
                   AND normalized_merchant_name=? AND normalized_invoice_number=?
                   AND invoice_line_number=? AND claim_id<>?
                   AND (status IS NULL OR status IN ('NEED_INFO','HUMAN_REVIEW','PROCESSABLE'))""",
                tuple(
                    parameters[key]
                    for key in (
                        "employee_id",
                        "merchant_name",
                        "invoice_number",
                        "invoice_line_number",
                        "claim_id",
                    )
                ),
            ).fetchone()
            if owner is None:
                raise error from None
            connection.execute("RELEASE SAVEPOINT fresh_initial_admission")
            return InitialAdmissionResult(
                operation_id,
                AdmissionOutcome.DUPLICATE_CONFLICT,
                AdmissionReason.IDENTITY_ALREADY_OWNED,
            )
        assessment = assess_candidate_allowance(connection, candidate=prepared.claim)
        restricted = assessment.outcome is AllowanceOutcome.EXCEEDS_ALLOWANCE
        status = "POLICY_RESTRICTION" if restricted else None
        if restricted:
            with closing(
                connection.execute(
                    """UPDATE claims SET status='POLICY_RESTRICTION',
                   reason_code='INITIAL_ALLOWANCE_EXCEEDED', state_version=2
                   WHERE claim_id=? AND status IS NULL AND state_version=1
                   AND current_evidence_version=1""",
                    (parameters["claim_id"],),
                )
            ) as cursor:
                if cursor.rowcount != 1:
                    raise RuntimeError("Initial restriction did not update one claim.")
        result = InitialAdmissionResult(
            operation_id,
            AdmissionOutcome.POLICY_RESTRICTION
            if restricted
            else AdmissionOutcome.ADMITTED,
            AdmissionReason.INITIAL_ALLOWANCE_EXCEEDED
            if restricted
            else AdmissionReason.INITIAL_ADMISSION_PASSED,
            claim_id=parameters["claim_id"],
            revision_id=parameters["revision_id"],
            event_id=operation_id,
            initial_storage_event_id=parameters["event_id"],
            submitted_at=datetime.fromisoformat(parameters["submitted_at"]),
            original_submission_date=date.fromisoformat(
                parameters["original_submission_date"]
            ),
            status_after=status,
            claim_reason_code="INITIAL_ALLOWANCE_EXCEEDED" if restricted else None,
            evidence_version_after=1,
            state_version_after=2 if restricted else 1,
            counters=(0, 0, 0, 0),
            allowance=assessment,
        )
        connection.execute(
            """INSERT INTO claim_events (event_id,claim_id,occurred_at,event_kind,
               evidence_version,revision_id,from_status,to_status,details_json)
               VALUES (?,?,?,?,1,?,NULL,?,?)""",
            (
                operation_id,
                result.claim_id,
                parameters["submitted_at"],
                "INITIAL_CLAIM_RESTRICTED" if restricted else "INITIAL_CLAIM_ADMITTED",
                result.revision_id,
                status,
                _receipt_json(result, raw_evidence_json),
            ),
        )
        connection.execute("RELEASE SAVEPOINT fresh_initial_admission")
    except BaseException:
        if connection.in_transaction:
            try:
                connection.execute("ROLLBACK TO SAVEPOINT fresh_initial_admission")
                connection.execute("RELEASE SAVEPOINT fresh_initial_admission")
            except sqlite3.Error:
                pass  # Preserve the operation failure if SQLite cleanup also fails.
        raise
    return result


def _members(value, names):
    if type(value) is not dict or set(value) != set(names):
        raise ValueError("Invalid object members.")


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON member.")
        value[key] = item
    return value


def _reject_constant(value):
    raise ValueError("Nonstandard JSON constant.")


def _strict_json(text):
    if type(text) is not str:
        raise TypeError("JSON must be text.")
    return json.loads(
        text, object_pairs_hook=_unique_object, parse_constant=_reject_constant
    )


def _integer(value, expected=None):
    if type(value) is not int or (expected is not None and value != expected):
        raise ValueError("Invalid integer.")


def _capture_node(node, *, key=False):
    """Validate encoder-v1 grammar; return incompleteness, never decode objects."""
    if type(node) is not dict or type(node.get("type")) is not str:
        raise ValueError("Invalid evidence node.")
    tag = node["type"]
    if tag == "incomplete":
        _members(node, ("type", "reason", "python_type"))
        if (
            node["reason"]
            not in ("unsupported_type", "cyclic_reference", "non_string_key")
            or type(node["python_type"]) is not str
            or not node["python_type"].strip()
        ):
            raise ValueError("Invalid incomplete descriptor.")
        if (node["reason"] == "non_string_key") != key:
            raise ValueError("Invalid incomplete descriptor position.")
        return True
    if key:
        raise ValueError("Invalid encoded dictionary key.")
    if tag in ("null", "bool", "str", "int", "date"):
        _members(node, ("type", "value"))
        value = node["value"]
        if tag == "null":
            valid = value is None
        elif tag == "bool":
            valid = type(value) is bool
        else:
            valid = type(value) is str
            if valid and tag == "int":
                valid = re.fullmatch(r"0|-?[1-9][0-9]*", value) is not None
            elif valid and tag == "date":
                valid = date.fromisoformat(value).isoformat() == value
        if not valid:
            raise ValueError("Invalid evidence scalar.")
        return False
    if tag == "float":
        value = node.get("value")
        if type(value) is not str:
            raise ValueError("Invalid float evidence.")
        if value == "nan":
            _members(node, ("type", "value", "bits"))
            if (
                type(node["bits"]) is not str
                or re.fullmatch(r"[0-9a-f]{16}", node["bits"]) is None
                or not math.isnan(struct.unpack("!d", bytes.fromhex(node["bits"]))[0])
            ):
                raise ValueError("Invalid NaN bits.")
        else:
            _members(node, ("type", "value"))
            if value not in ("infinity", "-infinity"):
                number = float.fromhex(value)
                if not math.isfinite(number) or number.hex() != value:
                    raise ValueError("Invalid finite float.")
        return False
    if tag == "decimal":
        _members(node, ("type", "sign", "digits", "exponent"))
        _integer(node["sign"])
        digits, exponent = node["digits"], node["exponent"]
        if (
            node["sign"] not in (0, 1)
            or type(digits) is not list
            or any(type(digit) is not int or not 0 <= digit <= 9 for digit in digits)
        ):
            raise ValueError("Invalid Decimal digits.")
        if type(exponent) is not int and (
            type(exponent) is not str or exponent not in ("F", "n", "N")
        ):
            raise ValueError("Invalid Decimal exponent.")
        parts = Decimal((node["sign"], tuple(digits), exponent)).as_tuple()
        if (
            parts.sign != node["sign"]
            or list(parts.digits) != digits
            or parts.exponent != exponent
        ):
            raise ValueError("Noncanonical Decimal tuple.")
        return False
    if tag == "list":
        _members(node, ("type", "items"))
        if type(node["items"]) is not list:
            raise ValueError("Invalid list evidence.")
        incomplete = False
        for item in node["items"]:
            incomplete = _capture_node(item) or incomplete
        return incomplete
    if tag == "dict":
        _members(node, ("type", "entries"))
        if type(node["entries"]) is not list:
            raise ValueError("Invalid dictionary evidence.")
        seen, incomplete = set(), False
        for entry in node["entries"]:
            if type(entry) is not list or len(entry) != 2:
                raise ValueError("Invalid dictionary entry.")
            name, item = entry
            if type(name) is str:
                if name in seen:
                    raise ValueError("Duplicate evidence key.")
                seen.add(name)
            else:
                incomplete = _capture_node(name, key=True) or incomplete
            incomplete = _capture_node(item) or incomplete
        return incomplete
    raise ValueError("Unknown evidence tag.")


def _capture(text, *, initial=False):
    value = _strict_json(text)
    _members(value, ("format", "version", "value"))
    if value["format"] != "raw-evidence":
        raise ValueError("Invalid capture format.")
    _integer(value["version"], 1)
    incomplete = _capture_node(value["value"])
    if value["value"]["type"] != "dict":
        raise ValueError("Initial input must be a dictionary.")
    if initial:
        names = [entry[0] for entry in value["value"]["entries"]]
        required = {
            "employee_id",
            "merchant_name",
            "invoice_number",
            "invoice_date",
            "invoice_item_name",
            "invoice_item_amount",
            "requested_reimbursement",
            "reimbursement_category",
            "employee_justification",
        }
        # Accepted string-subclass keys can have incomplete key descriptors.
        # Do not pretend those descriptors identify a missing field or an extra.
        known = {name for name in names if type(name) is str}
        opaque = sum(type(name) is not str for name in names)
        if (
            len(names) not in (len(required), len(required) + 1)
            or known - (required | {"invoice_line_number"})
            or len(required - known) > opaque
        ):
            raise ValueError("Invalid accepted input shape.")
    return incomplete


def _money_text(value):
    if type(value) is not str:
        raise TypeError("Money snapshot must be text.")
    amount = Decimal(value)
    _paise(amount)
    if str(amount) != value:
        raise ValueError("Money snapshot must preserve Decimal text.")
    return amount


def _date_text(value):
    if type(value) is not str:
        raise TypeError("Date must be text.")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Noncanonical date.")
    return parsed


def _result_from_payload(value):
    _members(value, InitialAdmissionResult.__dataclass_fields__)
    if (
        type(value["replayed"]) is not bool
        or value["replayed"]
        or type(value["validation_issues"]) is not list
        or value["validation_issues"]
    ):
        raise ValueError("Invalid stored result flags.")
    _members(value["counters"], _COUNTERS)
    for count in value["counters"].values():
        _integer(count, 0)
    _members(
        value["allowance"],
        ("category", "period", "requested", "cap", "consumed", "remaining", "outcome"),
    )
    allowance = value["allowance"]
    period = allowance["period"]
    if period is not None:
        _members(period, ("kind", "year", "month"))
        period = AllowancePeriod(
            AllowancePeriodKind(period["kind"]), period["year"], period["month"]
        )
    assessment = AllowanceAssessment(
        ReimbursementCategory(allowance["category"]),
        period,
        _money_text(allowance["requested"]),
        *(
            _money_text(allowance[name]) if allowance[name] is not None else None
            for name in ("cap", "consumed", "remaining")
        ),
        AllowanceOutcome(allowance["outcome"]),
    )
    if type(value["submitted_at"]) is not str:
        raise TypeError("Submission timestamp must be text.")
    submitted = datetime.fromisoformat(value["submitted_at"])
    if submitted.isoformat(timespec="microseconds") != value["submitted_at"]:
        raise ValueError("Noncanonical timestamp.")
    fields = dict(value)
    fields.update(
        outcome=AdmissionOutcome(value["outcome"]),
        reason_code=AdmissionReason(value["reason_code"]),
        submitted_at=submitted,
        original_submission_date=_date_text(value["original_submission_date"]),
        counters=tuple(value["counters"][name] for name in _COUNTERS),
        allowance=assessment,
        validation_issues=(),
    )
    result = InitialAdmissionResult(**fields)
    if result.outcome not in (
        AdmissionOutcome.ADMITTED,
        AdmissionOutcome.POLICY_RESTRICTION,
    ):
        raise ValueError("Rejections cannot have receipts.")
    return result


def _one(connection, statement, parameters):
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        return cursor.execute(statement, parameters).fetchone()


def _historical_consistency(connection, event, result, raw):
    expected_kind = (
        "INITIAL_CLAIM_RESTRICTED" if result.status_after else "INITIAL_CLAIM_ADMITTED"
    )
    if (
        event["event_id"] != result.event_id
        or event["claim_id"] != result.claim_id
        or event["revision_id"] != result.revision_id
        or event["event_kind"] != expected_kind
        or event["from_status"] is not None
        or event["to_status"] != result.status_after
        or event["evaluation_id"] is not None
    ):
        raise ValueError("Admission event mismatch.")
    _integer(event["evidence_version"], 1)
    revision = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE revision_id=?",
        (result.revision_id,),
    )
    stored = _one(
        connection,
        "SELECT * FROM claim_events WHERE event_id=?",
        (result.initial_storage_event_id,),
    )
    if revision is None or stored is None:
        raise ValueError("Missing immutable admission history.")
    if (
        revision["claim_id"] != result.claim_id
        or revision["action_kind"] != "INITIAL"
        or revision["disposition"] != "ACCEPTED"
        or revision["raw_evidence_json"] != raw
        or _strict_json(revision["validation_details_json"]) != {}
    ):
        raise ValueError("Initial revision mismatch.")
    _integer(revision["evidence_version"], 1)
    stamp = result.submitted_at.isoformat(timespec="microseconds")
    if (
        event["occurred_at"] != stamp
        or revision["submitted_at"] != stamp
        or stored["occurred_at"] != stamp
    ):
        raise ValueError("Historical timestamp mismatch.")
    if (
        stored["claim_id"] != result.claim_id
        or stored["revision_id"] != result.revision_id
        or stored["event_kind"] != "INITIAL_CLAIM_STORED"
        or stored["from_status"] is not None
        or stored["to_status"] is not None
        or stored["evaluation_id"] is not None
    ):
        raise ValueError("Storage event mismatch.")
    _integer(stored["evidence_version"], 1)
    details = _strict_json(stored["details_json"])
    _members(details, ("state_version",))
    _integer(details["state_version"], 1)
    invoice = _date_text(revision["invoice_date"])
    requested, amount = (
        _money_text(revision["requested_reimbursement"]),
        _money_text(revision["invoice_item_amount"]),
    )
    if _paise(requested) <= 0 or _paise(amount) <= 0 or requested > amount:
        raise ValueError("Invalid initial monetary projections.")
    assessment = result.allowance
    if revision["reimbursement_category"] != assessment.category.value or revision[
        "requested_reimbursement"
    ] != str(assessment.requested):
        raise ValueError("Allowance snapshot/revision mismatch.")
    period = assessment.period
    if period is not None and (
        period.year != invoice.year
        or (
            period.kind is AllowancePeriodKind.MONTHLY and period.month != invoice.month
        )
    ):
        raise ValueError("Invoice period mismatch.")


def _corroborate_initial_receipt(connection, event):
    """Corroborate supported receipt facts; resource/internal failures escape."""
    receipt = _strict_json(event["details_json"])
    _members(receipt, ("format", "version", "request", "result"))
    if receipt["format"] != "initial-admission-receipt":
        raise ValueError("Invalid receipt format.")
    _integer(receipt["version"], 1)
    request = receipt["request"]
    _members(request, ("action_kind", "raw_evidence_json"))
    if request["action_kind"] != "INITIAL_ADMISSION":
        raise ValueError("Invalid receipt action.")
    incomplete = _capture(request["raw_evidence_json"], initial=True)
    result = _result_from_payload(receipt["result"])
    _historical_consistency(connection, event, result, request["raw_evidence_json"])
    return result, request["raw_evidence_json"], incomplete


def _read_initial_receipt(connection, event):
    try:
        result, raw, incomplete = _corroborate_initial_receipt(connection, event)
    except (
        KeyError,
        TypeError,
        ValueError,
        InvalidOperation,
        OverflowError,
        RecursionError,
    ):
        raise MalformedOperationReceipt(
            "Stored initial-admission receipt is malformed or inconsistent."
        ) from None
    return result, raw, incomplete


def admit_initial_claim(
    connection: sqlite3.Connection,
    *,
    operation_id: str,
    raw_input: dict[str, object],
    submitted_at: datetime,
) -> InitialAdmissionResult:
    """Admit a new initial operation or replay its immutable recorded outcome.

    Use connect_database() in caller-owned write_transaction() (BEGIN IMMEDIATE).
    Keep input stable through capture/preparation; returned writes are provisional
    until commit. Replay returns history only, never current execution authority.
    Rejected unrecorded operations are freshly evaluated on every call.
    """
    _validate_admission_arguments(connection, operation_id, raw_input, submitted_at)
    captured = encode_raw_evidence(raw_input)
    event = _one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (operation_id,)
    )
    if event is None:
        return _admit_fresh_captured(
            connection, operation_id, raw_input, submitted_at, captured
        )
    if event["event_kind"] not in (
        "INITIAL_CLAIM_ADMITTED",
        "INITIAL_CLAIM_RESTRICTED",
    ):
        raise OperationIdConflict("Operation ID already identifies another event.")
    result, original, incomplete = _read_initial_receipt(connection, event)
    if incomplete or _capture(captured):
        raise UnverifiableReplayConflict("Incomplete capture prevents proving replay.")
    if captured != original:
        raise OperationIdConflict("Operation ID already identifies different input.")
    return replace(result, replayed=True)
