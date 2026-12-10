"""Closed final receipt v1 grammar, layered on frozen existing wire values."""

from decimal import InvalidOperation
from types import MappingProxyType

from expense_approval import final_processing as app
from expense_approval._j2_application_codec import _decode as _decode_existing
from expense_approval._j2_application_codec import _encode as _encode_existing
from expense_approval._semantic_execution_codec import _json, _members, _object
from expense_approval.j2_application import UnsupportedJ2ApplicationHistory
from expense_approval.semantic_execution import UnsupportedExecutionProvenance

_RECORDS = MappingProxyType(
    {
        "FinalProcessingCommand": (
            app.FinalProcessingCommand,
            (
                "operation_id",
                "handoff_operation_id",
                "target",
                "min_confidence",
                "min_probability_margin",
                "occurred_at",
            ),
        ),
        "CandidateInventory": (
            app.CandidateInventory,
            (
                "target",
                "stage",
                "presence",
                "completeness",
                "selection_support",
                "candidates",
                "selected_evaluation_id",
                "member_evaluation_ids",
            ),
        ),
        "FinalAuthorityAssessment": (
            app.FinalAuthorityAssessment,
            (
                "support",
                "blocker",
                "evidence_admission_event_id",
                "saved_j1_evaluation_id",
                "current_j1",
            ),
        ),
        "FinalProcessingRecord": (
            app.FinalProcessingRecord,
            (
                "command",
                "outcome",
                "reason",
                "before",
                "after",
                "handoff",
                "context_before",
                "context_after",
                "evidence",
                "source_inventory",
                "authority",
                "duplicate_support",
                "blocking_claim_id",
                "financial",
                "retired_context_event_id",
                "terminal_decision_event_id",
                "result_inventory",
            ),
        ),
    }
)
_ENUMS = MappingProxyType(
    {
        "FinalOutcome": app.FinalOutcome,
        "PopulationPresence": app.PopulationPresence,
        "SelectionSupport": app.SelectionSupport,
    }
)


def _encode(value):
    for tag, (kind, names) in _RECORDS.items():
        if type(value) is kind:
            # Preserve the exact closed Slice 1 representation for old receipts.
            names = tuple(
                name
                for name in names
                if not (
                    (name == "result_inventory" and value.result_inventory is None)
                    or (
                        name == "member_evaluation_ids"
                        and not value.member_evaluation_ids
                    )
                )
            )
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
            names = tuple(
                name
                for name in names
                if not (
                    name in ("result_inventory", "member_evaluation_ids")
                    and name not in value["fields"]
                )
            )
            _members(value["fields"], names)
            return kind(**{name: _decode(value["fields"][name]) for name in names})
        if value.get("enum") in _ENUMS:
            _members(value, ("enum", "value"))
            if type(value["value"]) is not str:
                raise ValueError("Enum value requires text.")
            return _ENUMS[value["enum"]](value["value"])
        if "tuple" in value:
            _members(value, ("tuple",))
            if type(value["tuple"]) is not list:
                raise ValueError("Tuple requires an array.")
            return tuple(_decode(item) for item in value["tuple"])
    return _decode_existing(value)


def _encode_receipt(record):
    if type(record) is not app.FinalProcessingRecord:
        raise TypeError("Final receipt requires its exact record type.")
    return _json(
        {"format": "final-processing-receipt", "version": 1, "record": _encode(record)}
    )


def _decode_receipt(text):
    try:
        envelope = _object(text)
        if type(envelope.get("version")) is not int:
            raise ValueError("Receipt version requires an integer.")
        if (
            envelope.get("format") != "final-processing-receipt"
            or envelope["version"] != 1
        ):
            raise app.UnsupportedFinalProcessingHistory(
                "Unsupported final receipt revision."
            )
        _members(envelope, ("format", "version", "record"))
        record = _decode(envelope["record"])
        if type(record) is not app.FinalProcessingRecord or _json(
            envelope
        ) != _encode_receipt(record):
            raise ValueError("Receipt is outside the closed grammar.")
        return record
    except app.UnsupportedFinalProcessingHistory:
        raise
    except (UnsupportedJ2ApplicationHistory, UnsupportedExecutionProvenance):
        raise app.UnsupportedFinalProcessingHistory(
            "Required nested receipt revision is unsupported."
        ) from None
    except (TypeError, ValueError, KeyError, InvalidOperation):
        raise app.MalformedFinalProcessingHistory("Malformed final receipt.") from None
