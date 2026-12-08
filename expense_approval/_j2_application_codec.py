"""Closed v1 application receipt values; no history reads or context callbacks."""

from decimal import InvalidOperation
from types import MappingProxyType

from expense_approval import j2_application as app
from expense_approval._semantic_execution_codec import (
    _decode as _decode_existing,
)
from expense_approval._semantic_execution_codec import (
    _encode as _encode_existing,
)
from expense_approval._semantic_execution_codec import (
    _json,
    _members,
    _object,
)
from expense_approval.decision_policy import (
    PolicyAction,
    PolicyReason,
    PolicyRecommendation,
)

_RECORDS = MappingProxyType(
    {
        "J2SemanticQuestion": (
            app.J2SemanticQuestion,
            ("event_id", "catalog_revision", "category", "text", "anchor"),
        ),
        "J2ApplicationCommand": (
            app.J2ApplicationCommand,
            (
                "operation_id",
                "evaluation_id",
                "target",
                "min_confidence",
                "min_probability_margin",
                "occurred_at",
            ),
        ),
        "FinancialObservation": (app.FinancialObservation, ("support", "assessment")),
        "ContextObservation": (
            app.ContextObservation,
            ("support", "event_id", "context"),
        ),
        "J2CandidateObservation": (
            app.J2CandidateObservation,
            (
                "evaluation_id",
                "target",
                "evaluation_run_id",
                "question_revision",
                "model_version",
                "input_snapshot_json",
                "started_at",
                "completed_at",
                "write_disposition",
                "admission_present",
                "capture_present",
            ),
        ),
        "J2ApplicationSelection": (
            app.J2ApplicationSelection,
            ("target", "candidates", "selected_evaluation_id"),
        ),
        "J2ApplicationAssessment": (
            app.J2ApplicationAssessment,
            (
                "target",
                "outcome",
                "blocker",
                "source_status",
                "financial",
                "evidence_admission_event_id",
                "blocking_claim_id",
                "saved_j1_evaluation_id",
                "current_j1",
            ),
        ),
        "J2ApplicationFailure": (app.J2ApplicationFailure, ("kind", "reason")),
        "PolicyRecommendation": (PolicyRecommendation, ("action", "reason")),
        "J2ApplicationRecord": (
            app.J2ApplicationRecord,
            (
                "command",
                "outcome",
                "reason",
                "before",
                "after",
                "context_before",
                "context_after",
                "selection",
                "assessment",
                "recommendation",
                "failure",
                "issued_context_event_id",
                "retired_context_event_id",
                "prior_semantic_decision_event_id",
                "terminal_decision_event_id",
                "recorded_handoff_anchor",
                "canonical_operation_id",
                "issued_question",
            ),
        ),
    }
)
_ENUMS = MappingProxyType(
    {
        "ApplicationOutcome": app.ApplicationOutcome,
        "ObservationSupport": app.ObservationSupport,
        "AssessmentOutcome": app.AssessmentOutcome,
        "ApplicationBlocker": app.ApplicationBlocker,
        "ExecutionProvenanceStatus": app.ExecutionProvenanceStatus,
        "PolicyAction": PolicyAction,
        "PolicyReason": PolicyReason,
    }
)


def _encode(value):
    for tag, (kind, names) in _RECORDS.items():
        if type(value) is kind:
            return {
                "record": tag,
                "fields": {name: _encode(getattr(value, name)) for name in names},
            }
    for tag, kind in _ENUMS.items():
        if type(value) is kind:
            return {"enum": tag, "value": value.value}
    if type(value) is tuple:
        return {"tuple": [_encode(item) for item in value]}
    return _encode_existing(value)


def _decode(value):
    if type(value) is dict:
        if value.get("record") in _RECORDS:
            _members(value, ("record", "fields"))
            kind, names = _RECORDS[value["record"]]
            _members(value["fields"], names)
            if (
                kind is app.J2SemanticQuestion
                and value["fields"]["catalog_revision"] != app.CATALOG_REVISION
            ):
                raise app.UnsupportedJ2ApplicationHistory(
                    "Required question catalog revision is unsupported."
                )
            return kind(**{name: _decode(value["fields"][name]) for name in names})
        if value.get("enum") in _ENUMS:
            _members(value, ("enum", "value"))
            if type(value["value"]) is not str:
                raise ValueError("Invalid application enum value.")
            return _ENUMS[value["enum"]](value["value"])
        if "tuple" in value:
            _members(value, ("tuple",))
            if type(value["tuple"]) is not list:
                raise ValueError("Invalid application tuple.")
            return tuple(_decode(item) for item in value["tuple"])
    return _decode_existing(value)


def _encode_receipt(record):
    app._exact(record, app.J2ApplicationRecord)
    return _json(
        {"format": "j2-application-receipt", "version": 1, "record": _encode(record)}
    )


def _decode_receipt(text):
    try:
        envelope = _object(text)
        if type(envelope.get("version")) is not int:
            raise ValueError("Receipt version requires an integer.")
        if (
            envelope.get("format") != "j2-application-receipt"
            or envelope["version"] != 1
        ):
            raise app.UnsupportedJ2ApplicationHistory(
                "Unsupported application receipt revision."
            )
        _members(envelope, ("format", "version", "record"))
        record = _decode(envelope["record"])
        app._exact(record, app.J2ApplicationRecord)
        if _json(envelope) != _encode_receipt(record):
            raise ValueError("Receipt is not in the closed canonical value grammar.")
        return record
    except (TypeError, ValueError, KeyError, InvalidOperation) as error:
        if isinstance(error, app.UnsupportedJ2ApplicationHistory):
            raise
        raise app.MalformedJ2ApplicationHistory(
            "Malformed application receipt."
        ) from None
