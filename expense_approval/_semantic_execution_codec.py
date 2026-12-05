"""Allowlisted v1 value codecs; never import types named by stored data."""

import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from types import MappingProxyType

from expense_approval import allowance_policy as allowance
from expense_approval import historical_j1 as history
from expense_approval import revision_admission as revision
from expense_approval import revision_context as context
from expense_approval import semantic_prerequisites as prerequisite
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.semantic_execution import (
    ExecutionAdmission,
    ExecutionCapture,
    ExecutionEvidence,
    MalformedExecutionProvenance,
    UnsupportedExecutionProvenance,
)
from expense_approval.semantic_requests import ConstructedRequest, EvidenceAnchor
from expense_approval.semantic_responses import (
    InterpretedChoice,
    ReliabilityAssessment,
    ResponseInterpretationError,
)

# Frozen v1 wire tags, constructor mappings and derived findings. These literal
# contracts must not follow dataclass metadata, class names or future fields.
# A future incompatible value type needs an explicit adapter/new wire revision.
_V1_RECORDS = MappingProxyType(
    {
        "ExecutionAdmission": (
            ExecutionAdmission,
            (
                "evaluation_id",
                "evaluation_run_id",
                "admitted_at",
                "assessment",
                "evidence",
                "selected_j1_evaluation_id",
            ),
            (),
        ),
        "ExecutionCapture": (
            ExecutionCapture,
            (
                "evaluation_id",
                "claim_id",
                "completed_at",
                "response_json",
                "failure_code",
                "disposition",
                "observed_anchor",
                "interpretation_revision",
                "interpretation_json",
            ),
            (),
        ),
        "ExecutionEvidence": (
            ExecutionEvidence,
            (
                "identity",
                "invoice_date",
                "category",
                "invoice_item_amount",
                "requested_reimbursement",
                "original_submitted_at",
                "original_submission_date",
            ),
            (),
        ),
        "EvidenceAnchor": (
            EvidenceAnchor,
            ("claim_id", "revision_id", "evidence_version", "status", "state_version"),
            (),
        ),
        "ConstructedRequest": (
            ConstructedRequest,
            (
                "anchor",
                "selected_category",
                "question_kind",
                "question_revision",
                "model_version",
                "question_name",
                "instructions",
                "state",
                "criteria",
            ),
            ("_input_snapshot_json",),
        ),
        "InterpretedChoice": (
            InterpretedChoice,
            ("request", "response_json", "min_confidence", "min_probability_margin"),
            (
                "response_model",
                "chosen_label",
                "probabilities",
                "reliability",
                "interpretation_revision",
            ),
        ),
        "ReliabilityAssessment": (
            ReliabilityAssessment,
            ("confidence", "margin", "min_confidence", "min_probability_margin"),
            (),
        ),
        "SemanticPrerequisiteAssessment": (
            prerequisite.SemanticPrerequisiteAssessment,
            (
                "target_anchor",
                "question_kind",
                "mode",
                "min_confidence",
                "min_probability_margin",
                "outcome",
                "reason_code",
                "retry_evaluation_id",
                "examined_admission_event_ids",
                "examined_context_event_ids",
                "admission",
                "context",
                "retry",
                "blocking_claim_id",
                "allowance",
                "historical_j1",
                "request",
            ),
            (),
        ),
        "PrerequisiteAdmissionReference": (
            prerequisite.PrerequisiteAdmissionReference,
            (
                "event_id",
                "action",
                "original_after_anchor",
                "original_submitted_at",
                "original_submission_date",
                "counters",
            ),
            (),
        ),
        "PrerequisiteContextReference": (
            prerequisite.PrerequisiteContextReference,
            ("event_id", "context"),
            (),
        ),
        "PrerequisiteRetryReference": (
            prerequisite.PrerequisiteRetryReference,
            (
                "evaluation_id",
                "source_anchor",
                "question_kind",
                "question_revision",
                "model_version",
                "started_at",
                "completed_at",
                "write_disposition",
                "failure_kind",
                "failure_reason",
            ),
            (),
        ),
        "RevisionCounters": (
            revision.RevisionCounters,
            (
                "uncertain_item_corrections",
                "reliable_item_corrections",
                "category_corrections",
                "semantic_responses",
            ),
            (),
        ),
        "RevisionState": (
            revision.RevisionState,
            ("anchor", "reason_code", "counters", "question_event_id"),
            (),
        ),
        "RevisionContext": (
            context.RevisionContext,
            (
                "state",
                "mode",
                "obligation",
                "consumption",
                "previous_context_event_id",
                "last_semantic_decision_event_id",
            ),
            (),
        ),
        "ResponseObligation": (
            context.ResponseObligation,
            (
                "context_id",
                "action",
                "reason_code",
                "origin_event_id",
                "origin_anchor",
                "fields",
                "question_event_id",
                "question_revision",
                "question_text",
            ),
            (),
        ),
        "ResponseConsumption": (
            context.ResponseConsumption,
            ("obligation", "admission_event_id", "counter_before", "counter_after"),
            (),
        ),
        "AllowanceAssessment": (
            allowance.AllowanceAssessment,
            (
                "category",
                "period",
                "requested",
                "cap",
                "consumed",
                "remaining",
                "outcome",
            ),
            (),
        ),
        "AllowancePeriod": (allowance.AllowancePeriod, ("kind", "year", "month"), ()),
        "J1HistoryResolution": (
            history.J1HistoryResolution,
            (
                "target_anchor",
                "min_confidence",
                "min_probability_margin",
                "outcome",
                "reason_code",
                "selected_evaluation_id",
                "source_anchor",
                "evidence_interval",
                "interpreted_result",
                "historically_applicable",
                "reuse_eligible",
                "satisfies_j2_prerequisite",
            ),
            (),
        ),
        "J1EvidenceReference": (
            history.J1EvidenceReference,
            ("claim_id", "revision_id", "evidence_version"),
            (),
        ),
    }
)
_ENUMS = MappingProxyType(
    {
        "ReimbursementCategory": ReimbursementCategory,
        "PrerequisiteMode": prerequisite.PrerequisiteMode,
        "PrerequisiteOutcome": prerequisite.PrerequisiteOutcome,
        "PrerequisiteReason": prerequisite.PrerequisiteReason,
        "RevisionAction": revision.RevisionAction,
        "ContextMode": context.ContextMode,
        "RequestReason": context.RequestReason,
        "AllowancePeriodKind": allowance.AllowancePeriodKind,
        "AllowanceOutcome": allowance.AllowanceOutcome,
        "J1HistoryOutcome": history.J1HistoryOutcome,
        "J1HistoryReason": history.J1HistoryReason,
    }
)


def _pairs(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate execution document member.")
        result[name] = value
    return result


def _constant(value):
    raise ValueError("Nonstandard execution document number.")


def _object(text):
    if type(text) is not str:
        raise TypeError("Execution document requires text.")
    text.encode("utf-8")
    value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant)
    if type(value) is not dict:
        raise ValueError("Execution document requires an object.")
    return value


def _members(value, names):
    if type(value) is not dict or set(value) != set(names):
        raise ValueError("Invalid execution document members.")
    return value


def _json(value):
    return json.dumps(
        value, ensure_ascii=True, allow_nan=False, separators=(",", ":"), sort_keys=True
    )


def _encode(value):
    kind = type(value)
    if kind in (str, int, bool) or value is None:
        return value
    for tag, enum_type in _ENUMS.items():
        if kind is enum_type:
            return {"enum": tag, "value": value.value}
    if kind is tuple:
        return {"tuple": [_encode(item) for item in value]}
    if kind in (datetime, date, Decimal):
        return {
            "scalar": kind.__name__,
            "value": value.isoformat() if kind in (datetime, date) else str(value),
        }
    if kind is Fraction:
        return {
            "scalar": "Fraction",
            "numerator": str(value.numerator),
            "denominator": str(value.denominator),
        }
    for tag, (record_type, inputs, derived) in _V1_RECORDS.items():
        if kind is record_type:
            return {
                "record": tag,
                "fields": {
                    name: _encode(getattr(value, name)) for name in (*inputs, *derived)
                },
            }
    raise TypeError("Unsupported execution value type.")


def _decode(value):
    if type(value) in (str, int, bool) or value is None:
        return value
    if type(value) is not dict:
        raise ValueError("Invalid execution value encoding.")
    if "enum" in value:
        _members(value, ("enum", "value"))
        if type(value["enum"]) is not str or type(value["value"]) is not str:
            raise ValueError("Invalid enum encoding.")
        kind = _ENUMS.get(value["enum"])
        if kind is None:
            raise ValueError("Enum tag is outside the closed v1 grammar.")
        return kind(value["value"])
    if "tuple" in value:
        _members(value, ("tuple",))
        if type(value["tuple"]) is not list:
            raise ValueError("Invalid immutable sequence encoding.")
        return tuple(_decode(item) for item in value["tuple"])
    if "scalar" in value:
        if value["scalar"] == "Fraction":
            _members(value, ("scalar", "numerator", "denominator"))
            parts = [value[name] for name in ("numerator", "denominator")]
            if any(type(p) is not str or str(int(p)) != p for p in parts):
                raise ValueError("Invalid rational components.")
            n, d = map(int, parts)
            if d <= 0:
                raise ValueError("Invalid rational denominator.")
            result = Fraction(n, d)
            if (result.numerator, result.denominator) != (n, d):
                raise ValueError("Rational must be reduced.")
            return result
        _members(value, ("scalar", "value"))
        if type(value["value"]) is not str:
            raise ValueError("Invalid scalar text.")
        parser = {
            "datetime": datetime.fromisoformat,
            "date": date.fromisoformat,
            "Decimal": Decimal,
        }.get(value["scalar"])
        if parser is None:
            raise ValueError("Scalar tag is outside the closed v1 grammar.")
        return parser(value["value"])
    if "record" in value:
        _members(value, ("record", "fields"))
        if type(value["record"]) is not str or type(value["fields"]) is not dict:
            raise ValueError("Invalid record encoding.")
        contract = _V1_RECORDS.get(value["record"])
        if contract is None:
            raise ValueError("Record tag is outside the closed v1 grammar.")
        kind, inputs, derived = contract
        _members(value["fields"], (*inputs, *derived))
        decoded = {name: _decode(item) for name, item in value["fields"].items()}
        result = kind(**{name: decoded[name] for name in inputs})
        # Includes init=False derived interpretation findings and eager snapshot.
        if _json(_encode(result)) != _json(value):
            raise ValueError("Derived execution findings disagree.")
        return result
    raise ValueError("Unknown execution value encoding.")


def _encode_document(value, kind, name):
    if type(value) is not kind:
        raise TypeError("Execution codec requires its exact record type.")
    return _json({"format": name, "version": 1, "value": _encode(value)})


def _decode_document(text, kind, name):
    try:
        envelope = _object(text)
        if envelope.get("format") != name:
            raise UnsupportedExecutionProvenance(
                "Unsupported execution document format."
            )
        if type(envelope.get("version")) is not int:
            raise ValueError("Invalid execution document version.")
        if envelope["version"] != 1:
            raise UnsupportedExecutionProvenance(
                "Unsupported execution document version."
            )
        _members(envelope, ("format", "version", "value"))
        value = _decode(envelope["value"])
        if type(value) is not kind:
            raise ValueError("Execution document has the wrong record type.")
        return value
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        if isinstance(error, UnsupportedExecutionProvenance):
            raise
        raise MalformedExecutionProvenance("Malformed execution document.") from None


def encode_interpretation(value):
    """Encode v1 interpreter findings only; this never captures a completion."""
    if type(value) is InterpretedChoice:
        return _json({"status": "INTERPRETED", "result": _encode(value)})
    if type(value) is ResponseInterpretationError:
        return _json(
            {
                "status": "INTERPRETATION_ERROR",
                "kind": value.kind,
                "reason": value.reason,
            }
        )
    raise TypeError("Interpretation requires a result or controlled error.")


def _validate_interpretation(capture, admission):
    if capture.failure_code is not None:
        return
    if capture.interpretation_revision != "j1-j2-choice-v1":
        raise UnsupportedExecutionProvenance(
            "Unsupported historical interpretation revision."
        )
    assessment = admission.assessment
    try:
        result = InterpretedChoice(
            request=assessment.request,
            response_json=capture.response_json,
            min_confidence=assessment.min_confidence,
            min_probability_margin=assessment.min_probability_margin,
        )
    except ResponseInterpretationError as error:
        result = error
    if _json(_object(capture.interpretation_json)) != encode_interpretation(result):
        raise ValueError(
            "Historical interpretation contradicts response or thresholds."
        )
