"""Read-only revision context and applicability; no context issuer or admission.

Future outcome producers embed ``context_after`` in immutable event details.
CONTEXT_ESTABLISHED events establish context explicitly; admission events carry,
consume or retire it. Receipt replay and the surrounding receipt body are not
implemented here. Trusted database writers remain the provenance boundary.
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from expense_approval.claim_input import ClaimInput, ReimbursementCategory
from expense_approval.claim_store import get_claim
from expense_approval.initial_admission import _capture
from expense_approval.revision_admission import (
    ACTION_COUNTER,
    COUNTER_LIMITS,
    COUNTER_NAMES,
    PENDING_EVALUATION_REASON,
    RevisionAction,
    RevisionCounters,
    RevisionReason,
    RevisionState,
    _text,
)
from expense_approval.semantic_requests import (
    EvidenceAnchor,
    MalformedClaimEvidence,
    UnsupportedClaimEvidence,
    _extract_required_text,
    _read_evidence_fields,
)
from expense_approval.validation import parse_money

CONTEXT_ESTABLISHED = "CLAIM_ADMISSION_CONTEXT_ESTABLISHED"
REVISION_ADMITTED = "CLAIM_REVISION_ADMITTED"
REVISION_RESTRICTED = "CLAIM_REVISION_RESTRICTED"
SEMANTIC_QUESTION = "CLAIM_SEMANTIC_QUESTION_RECORDED"
_CONTEXT_EVENTS = (CONTEXT_ESTABLISHED, REVISION_ADMITTED, REVISION_RESTRICTED)
_J1_FIELDS = frozenset({"invoice_item_name", "reimbursement_category"})
_PURPOSE_FIELDS = _J1_FIELDS | {"employee_justification"}


class MalformedAdmissionContext(ValueError):
    """Recognized persisted context is malformed or contradicts immutable history."""


class ContextMode(StrEnum):
    NO_EMPLOYEE_ACTION = "NO_EMPLOYEE_ACTION"
    OPEN_EMPLOYEE_ACTION = "OPEN_EMPLOYEE_ACTION"
    AWAITING_EVALUATION = "AWAITING_EVALUATION"
    TERMINAL_RESTRICTION = "TERMINAL_RESTRICTION"


class RequestReason(StrEnum):
    J1_UNRELIABLE = "J1_UNRELIABLE"
    J1_INSUFFICIENT_INFORMATION = "J1_INSUFFICIENT_INFORMATION"
    J1_MIXED_ITEMS = "J1_MIXED_ITEMS"
    J1_CATEGORY_MISMATCH = "J1_CATEGORY_MISMATCH"
    SEMANTIC_CLARIFICATION = "SEMANTIC_CLARIFICATION"


_REQUEST_ACTIONS = {
    RequestReason.J1_UNRELIABLE: RevisionAction.UNCERTAIN_ITEM_RESPONSE,
    RequestReason.J1_INSUFFICIENT_INFORMATION: RevisionAction.RELIABLE_ITEM_RESPONSE,
    RequestReason.J1_MIXED_ITEMS: RevisionAction.RELIABLE_ITEM_RESPONSE,
    RequestReason.J1_CATEGORY_MISMATCH: RevisionAction.CATEGORY_RESPONSE,
    RequestReason.SEMANTIC_CLARIFICATION: RevisionAction.SEMANTIC_RESPONSE,
}


def _fields(reason: RequestReason, *, binding: bool = False) -> frozenset[str]:
    if reason is RequestReason.SEMANTIC_CLARIFICATION:
        return _PURPOSE_FIELDS if binding else frozenset({"employee_justification"})
    if reason is RequestReason.J1_MIXED_ITEMS:
        return _J1_FIELDS | {"invoice_item_amount"}
    return _J1_FIELDS


@dataclass(frozen=True, slots=True, repr=False)
class ResponseObligation:
    context_id: str
    action: RevisionAction
    reason_code: RequestReason
    origin_event_id: str
    origin_anchor: EvidenceAnchor
    fields: tuple[tuple[str, str], ...]
    question_event_id: str | None
    question_revision: str | None
    question_text: str | None

    def __post_init__(self) -> None:
        for identifier in (self.context_id, self.origin_event_id):
            _text(identifier)
        if type(self.action) is not RevisionAction:
            raise TypeError("Obligation requires a RevisionAction.")
        if type(self.reason_code) is not RequestReason:
            raise TypeError("Obligation requires a RequestReason.")
        if self.action is not _REQUEST_ACTIONS[self.reason_code]:
            raise ValueError("Obligation action and reason disagree.")
        if type(self.origin_anchor) is not EvidenceAnchor:
            raise TypeError("Obligation requires an EvidenceAnchor.")
        if self.origin_anchor.status not in ("NEED_INFO", "HUMAN_REVIEW"):
            raise ValueError("Obligation origin must be editable.")
        if type(self.fields) is not tuple:
            raise TypeError("Obligation fields must be immutable pairs.")
        names = []
        for pair in self.fields:
            if type(pair) is not tuple or len(pair) != 2:
                raise TypeError("Obligation fields must be immutable pairs.")
            for text in pair:
                _text(text)
            names.append(pair[0])
        if len(names) != len(set(names)) or set(names) != _fields(
            self.reason_code, binding=True
        ):
            raise ValueError("Obligation has an invalid field snapshot.")
        object.__setattr__(self, "fields", tuple(sorted(self.fields)))
        values = dict(self.fields)
        ReimbursementCategory(values["reimbursement_category"])
        if "invoice_item_amount" in values:
            parse_money(values["invoice_item_amount"])
        semantic = self.action is RevisionAction.SEMANTIC_RESPONSE
        for value in (
            self.question_event_id,
            self.question_revision,
            self.question_text,
        ):
            if semantic:
                _text(value)
            elif value is not None:
                raise ValueError("Only semantic obligations reference a question.")


@dataclass(frozen=True, slots=True, repr=False)
class ResponseConsumption:
    obligation: ResponseObligation
    admission_event_id: str
    counter_before: int
    counter_after: int

    def __post_init__(self) -> None:
        if type(self.obligation) is not ResponseObligation:
            raise TypeError("Consumption requires a ResponseObligation.")
        _text(self.admission_event_id)
        if type(self.counter_before) is not int or type(self.counter_after) is not int:
            raise TypeError("Consumption counts must be built-in integers.")
        name = ACTION_COUNTER[self.obligation.action]
        maximum = COUNTER_LIMITS[COUNTER_NAMES.index(name)]
        if not 0 <= self.counter_before < self.counter_after <= maximum:
            raise ValueError("Consumption has invalid count bounds.")
        if self.counter_after != self.counter_before + 1:
            raise ValueError("Consumption must count exactly once.")


@dataclass(frozen=True, slots=True, repr=False)
class RevisionContext:
    state: RevisionState
    mode: ContextMode
    obligation: ResponseObligation | None
    consumption: ResponseConsumption | None
    previous_context_event_id: str | None
    last_semantic_decision_event_id: str | None

    def __post_init__(self) -> None:
        if type(self.state) is not RevisionState or type(self.mode) is not ContextMode:
            raise TypeError("Invalid context state or mode.")
        for identifier in (
            self.previous_context_event_id,
            self.last_semantic_decision_event_id,
        ):
            if identifier is not None:
                _text(identifier)
        if (
            self.obligation is not None
            and type(self.obligation) is not ResponseObligation
        ):
            raise TypeError("Invalid obligation value.")
        if (
            self.consumption is not None
            and type(self.consumption) is not ResponseConsumption
        ):
            raise TypeError("Invalid consumption value.")
        if (self.obligation is not None) != (
            self.mode is ContextMode.OPEN_EMPLOYEE_ACTION
        ):
            raise ValueError("Only open context has an active obligation.")
        if (
            self.consumption is not None
            and self.mode is not ContextMode.AWAITING_EVALUATION
        ):
            raise ValueError("Only awaiting context has consumption.")
        if self.mode is ContextMode.TERMINAL_RESTRICTION:
            if (
                self.state.anchor.status != "POLICY_RESTRICTION"
                or self.state.reason_code != "REVISION_ALLOWANCE_EXCEEDED"
                or self.previous_context_event_id is None
            ):
                raise ValueError("Invalid terminal restriction context.")
        elif self.state.anchor.status not in ("NEED_INFO", "HUMAN_REVIEW"):
            raise ValueError("Nonterminal admission context must be editable.")
        if self.mode is ContextMode.NO_EMPLOYEE_ACTION and self.state.reason_code in {
            "FIELD_CORRECTION",
            PENDING_EVALUATION_REASON,
            *(reason.value for reason in RequestReason),
        }:
            raise ValueError(
                "A request or pending reason requires its corresponding mode."
            )
        if self.mode is ContextMode.AWAITING_EVALUATION:
            if self.state.reason_code != PENDING_EVALUATION_REASON:
                raise ValueError("Awaiting context requires its pending reason.")
        if self.obligation is not None:
            origin = self.obligation.origin_anchor
            if (
                origin.claim_id != self.state.anchor.claim_id
                or origin.evidence_version > self.state.anchor.evidence_version
                or origin.state_version > self.state.anchor.state_version
            ):
                raise ValueError("Obligation origin contradicts current context.")
            permitted_reasons = {self.obligation.reason_code.value}
            if self.obligation.action is not RevisionAction.SEMANTIC_RESPONSE:
                permitted_reasons.add("FIELD_CORRECTION")
            if self.state.reason_code not in permitted_reasons:
                raise ValueError("Open context must retain its request reason.")
        expected_question = (
            self.obligation.question_event_id if self.obligation else None
        )
        if self.state.question_event_id != expected_question:
            raise ValueError("Question pointer contradicts context mode.")
        if self.consumption is not None:
            origin = self.consumption.obligation.origin_anchor
            counter = ACTION_COUNTER[self.consumption.obligation.action]
            if (
                origin.claim_id != self.state.anchor.claim_id
                or origin.evidence_version >= self.state.anchor.evidence_version
                or origin.state_version >= self.state.anchor.state_version
                or getattr(self.state.counters, counter)
                != self.consumption.counter_after
            ):
                raise ValueError("Consumption contradicts context anchor or counters.")


def _members(value: Any, names: set[str]) -> dict[str, Any]:
    if type(value) is not dict or set(value) != names:
        raise ValueError("Context members do not match the versioned contract.")
    return value


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate JSON member.")
        result[name] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("Nonstandard JSON constant.")


def _json(text: str) -> Any:
    _text(text)
    return json.loads(
        text, object_pairs_hook=_unique_object, parse_constant=_reject_constant
    )


def _anchor(value: Any) -> EvidenceAnchor:
    _members(
        value,
        {"claim_id", "revision_id", "evidence_version", "status", "state_version"},
    )
    return EvidenceAnchor(**value)


def _obligation(value: Any) -> ResponseObligation:
    _members(
        value,
        {
            "context_id",
            "action",
            "reason_code",
            "origin_event_id",
            "origin_anchor",
            "fields",
            "question_event_id",
            "question_revision",
            "question_text",
        },
    )
    if type(value["fields"]) is not dict:
        raise ValueError("Invalid field snapshot.")
    return ResponseObligation(
        value["context_id"],
        RevisionAction(value["action"]),
        RequestReason(value["reason_code"]),
        value["origin_event_id"],
        _anchor(value["origin_anchor"]),
        tuple(value["fields"].items()),
        value["question_event_id"],
        value["question_revision"],
        value["question_text"],
    )


def _context(value: Any) -> RevisionContext:
    _members(
        value,
        {
            "format",
            "version",
            "claim_id",
            "anchor",
            "counters",
            "mode",
            "obligation",
            "consumption",
            "question_event_id",
            "previous_context_event_id",
            "last_semantic_decision_event_id",
        },
    )
    if (
        value["format"] != "revision-admission-context"
        or type(value["version"]) is not int
        or value["version"] != 1
    ):
        raise ValueError("Unsupported context format or version.")
    anchor = _members(
        value["anchor"],
        {
            "revision_id",
            "evidence_version",
            "state_version",
            "status",
            "reason_code",
        },
    )
    state = RevisionState(
        EvidenceAnchor(
            value["claim_id"],
            anchor["revision_id"],
            anchor["evidence_version"],
            anchor["status"],
            anchor["state_version"],
        ),
        anchor["reason_code"],
        RevisionCounters(**_members(value["counters"], set(COUNTER_NAMES))),
        value["question_event_id"],
    )
    consumption = value["consumption"]
    if consumption is not None:
        _members(
            consumption,
            {"obligation", "admission_event_id", "counter_before", "counter_after"},
        )
        consumption = ResponseConsumption(
            _obligation(consumption["obligation"]),
            consumption["admission_event_id"],
            consumption["counter_before"],
            consumption["counter_after"],
        )
    return RevisionContext(
        state,
        ContextMode(value["mode"]),
        None if value["obligation"] is None else _obligation(value["obligation"]),
        consumption,
        value["previous_context_event_id"],
        value["last_semantic_decision_event_id"],
    )


def parse_revision_context(text: str) -> RevisionContext:
    """Strict version-1 value parsing only; this does not prove provenance."""
    try:
        return _context(_json(text))
    except (TypeError, ValueError, KeyError, RecursionError):
        raise MalformedAdmissionContext("Invalid revision admission context.") from None


@dataclass(frozen=True, slots=True, repr=False)
class ContextLookup:
    event_id: str | None
    context: RevisionContext | None
    reason_code: RevisionReason | None

    def __post_init__(self) -> None:
        if (self.event_id is None) != (self.context is None):
            raise ValueError(
                "Context and authoritative event must be supplied together."
            )
        if self.event_id is not None:
            _text(self.event_id)
            if type(self.context) is not RevisionContext:
                raise TypeError("Lookup requires a RevisionContext.")
        if self.reason_code not in (
            None,
            RevisionReason.CONTEXT_UNAVAILABLE,
            RevisionReason.CONTEXT_MISMATCH,
            RevisionReason.CONTEXT_UNVERIFIABLE,
        ) or (self.reason_code is None and self.context is None):
            raise ValueError("Invalid context lookup result.")
        if (
            self.reason_code is not None
            and type(self.reason_code) is not RevisionReason
        ):
            raise TypeError("Lookup reason must use RevisionReason.")
        if (self.context is None) != (
            self.reason_code
            in (RevisionReason.CONTEXT_UNAVAILABLE, RevisionReason.CONTEXT_UNVERIFIABLE)
        ):
            raise ValueError("Lookup context presence contradicts its reason.")


def _one(
    connection: sqlite3.Connection, sql: str, values: tuple[Any, ...]
) -> sqlite3.Row | None:
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        return cursor.execute(sql, values).fetchone()


def _accepted_revision(
    connection: sqlite3.Connection, anchor: EvidenceAnchor
) -> sqlite3.Row:
    row = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE revision_id=?",
        (anchor.revision_id,),
    )
    if (
        row is None
        or row["claim_id"] != anchor.claim_id
        or row["evidence_version"] != anchor.evidence_version
        or row["disposition"] != "ACCEPTED"
    ):
        raise ValueError("Context does not identify accepted evidence.")
    return row


def _revision_fields(
    connection: sqlite3.Connection, anchor: EvidenceAnchor, names: frozenset[str]
) -> dict[str, str | Decimal]:
    row = _accepted_revision(connection, anchor)
    raw = _read_evidence_fields(row["raw_evidence_json"])
    _capture(row["raw_evidence_json"])
    result: dict[str, str | Decimal] = {}
    for name in names:
        if name == "invoice_item_amount":
            node = raw[name]
            if node["type"] == "incomplete":
                raise UnsupportedClaimEvidence("Item amount capture is incomplete.")
            if node["type"] in ("str", "int"):
                amount = parse_money(node["value"])
            elif node["type"] == "decimal":
                amount = parse_money(
                    Decimal((node["sign"], tuple(node["digits"]), node["exponent"]))
                )
            else:
                raise ValueError("Unsupported captured money type.")
            if amount != parse_money(row[name]):
                raise ValueError("Item amount projection contradicts evidence.")
            result[name] = amount
        elif name == "reimbursement_category":
            category = ReimbursementCategory(row[name]).value
            node = raw[name]
            if node["type"] == "incomplete":
                raise UnsupportedClaimEvidence("Category capture is incomplete.")
            if _extract_required_text(node, name="category") != category:
                raise ValueError("Category projection contradicts evidence.")
            result[name] = category
        else:
            result[name] = _extract_required_text(raw[name], name="revision field")
    return result


def _snapshot_fields(obligation: ResponseObligation) -> dict[str, str | Decimal]:
    return {
        name: parse_money(value) if name == "invoice_item_amount" else value
        for name, value in obligation.fields
    }


def _event_context_flat(
    connection: sqlite3.Connection, event_id: str
) -> tuple[sqlite3.Row, RevisionContext]:
    event = _one(connection, "SELECT * FROM claim_events WHERE event_id=?", (event_id,))
    if event is None or event["event_kind"] not in _CONTEXT_EVENTS:
        raise ValueError("Missing recognized context transition.")
    details = _json(event["details_json"])
    if type(details) is not dict or "context_after" not in details:
        raise ValueError("Recognized transition has no after-context.")
    if event["event_kind"] == CONTEXT_ESTABLISHED:
        _members(details, {"context_after"})
    context = _context(details["context_after"])
    anchor = context.state.anchor
    if (
        event["claim_id"] != anchor.claim_id
        or event["revision_id"] != anchor.revision_id
        or event["evidence_version"] != anchor.evidence_version
        or event["to_status"] != anchor.status
    ):
        raise ValueError("Context anchor contradicts its transition event.")
    if (
        event["event_kind"] != CONTEXT_ESTABLISHED
        and event["evaluation_id"] is not None
    ):
        raise ValueError("Admission context cannot create an evaluation association.")
    _accepted_revision(connection, anchor)
    return event, context


def _event_context(connection, event_id):
    from expense_approval._application_origin import check_context_dependency

    event = _one(connection, "SELECT * FROM claim_events WHERE event_id=?", (event_id,))
    if event is not None:
        details = _json(event["details_json"])
        check_context_dependency(
            connection,
            event,
            details.get("context_after") if type(details) is dict else None,
        )
    return _event_context_flat(connection, event_id)


def _direct_context_check(operation, *args, **kwargs):
    return operation(*args, **kwargs)


def _unsupported_context():
    raise UnsupportedClaimEvidence("Required context material is unsupported.")


class _UnsupportedContextFields(UnsupportedClaimEvidence):
    """Prerequisite-only partial facts; legacy field readers remain unchanged."""

    def __init__(self, supported, unsupported):
        self.supported_fields = tuple(supported.items())
        self.unsupported_fields = frozenset(unsupported)
        super().__init__("Unsupported required context fields.")


def _comparable_context_fields(connection, anchor, names, read_fields):
    try:
        return read_fields(connection, anchor, names), frozenset()
    except _UnsupportedContextFields as error:
        return dict(error.supported_fields), error.unsupported_fields
    except UnsupportedClaimEvidence:
        return {}, frozenset(names)


def _compare_context_fields(left, right, message):
    left_values, left_unsupported = left
    right_values, right_unsupported = right
    if any(
        left_values[name] != right_values[name]
        for name in left_values.keys() & right_values.keys()
    ) or (
        not left_unsupported and not right_unsupported and left_values != right_values
    ):
        raise ValueError(message)
    if left_unsupported or right_unsupported:
        raise UnsupportedClaimEvidence("Unsupported required context comparisons.")


def _verify_obligation_fields(connection, obligation, read_fields):
    values = _comparable_context_fields(
        connection,
        obligation.origin_anchor,
        _fields(obligation.reason_code, binding=True),
        read_fields,
    )
    _compare_context_fields(
        values,
        (_snapshot_fields(obligation), frozenset()),
        "Obligation snapshot contradicts origin evidence.",
    )


def _verify_active_context_fields(connection, context, read_fields):
    values = _comparable_context_fields(
        connection,
        context.state.anchor,
        _fields(context.obligation.reason_code, binding=True),
        read_fields,
    )
    _compare_context_fields(
        values,
        (_snapshot_fields(context.obligation), frozenset()),
        "Active request is not applicable to current evidence.",
    )


def _verify_obligation(
    connection: sqlite3.Connection,
    obligation: ResponseObligation,
    *,
    read_fields=None,
    event_reader=None,
    check=None,
) -> None:
    if read_fields is None:
        read_fields = _revision_fields
    if event_reader is None:
        event_reader = _event_context
    if check is None:
        check = _direct_context_check
    origin_event, origin = event_reader(connection, obligation.origin_event_id)
    if origin_event["event_kind"] != CONTEXT_ESTABLISHED or (
        origin is not None
        and (
            origin.obligation != obligation
            or origin.state.anchor != obligation.origin_anchor
        )
    ):
        raise ValueError("Obligation does not match its immutable origin.")
    if origin is None:
        check(_unsupported_context)
    check(_verify_obligation_fields, connection, obligation, read_fields)
    if obligation.action is RevisionAction.SEMANTIC_RESPONSE:
        question = _one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (obligation.question_event_id,),
        )
        if question is None or (
            question["event_kind"] != SEMANTIC_QUESTION
            or question["claim_id"] != obligation.origin_anchor.claim_id
            or question["revision_id"] != obligation.origin_anchor.revision_id
            or question["evidence_version"] != obligation.origin_anchor.evidence_version
        ):
            raise ValueError("Missing corresponding semantic question evidence.")
        details = _members(
            _json(question["details_json"]),
            {
                "format",
                "version",
                "question_revision",
                "text",
                "category",
                "evidence_anchor",
            },
        )
        if (
            details["format"] != "semantic-question"
            or type(details["version"]) is not int
            or details["version"] != 1
            or details["question_revision"] != obligation.question_revision
            or details["text"] != obligation.question_text
            or details["category"] != dict(obligation.fields)["reimbursement_category"]
            or _anchor(details["evidence_anchor"]) != obligation.origin_anchor
        ):
            raise ValueError("Question metadata contradicts obligation.")


def _verify_carried_fields(connection, current, after, read_fields):
    values = _comparable_context_fields(
        connection,
        after.anchor,
        _fields(current.obligation.reason_code, binding=True),
        read_fields,
    )
    _compare_context_fields(
        values,
        (_snapshot_fields(current.obligation), frozenset()),
        "Carried request evidence changed.",
    )


def _verify_preserved_fields(connection, consumed, before, after, read_fields):
    names = _fields(consumed.obligation.reason_code)
    # Acquire both sides even when the first has unavailable fields, so a known
    # mismatch or a recognized error on the other side cannot be concealed.
    old = _comparable_context_fields(connection, before.anchor, names, read_fields)
    new = _comparable_context_fields(connection, after.anchor, names, read_fields)
    _compare_context_fields(old, new, "Awaiting response fields cannot change.")


def _verify_supersession_fields(connection, before, after, read_fields):
    fields, old_unsupported = _comparable_context_fields(
        connection, before.anchor, _PURPOSE_FIELDS, read_fields
    )
    revised, new_unsupported = _comparable_context_fields(
        connection, after.anchor, _PURPOSE_FIELDS, read_fields
    )
    known = fields.keys() & revised.keys()
    if (
        "employee_justification" in known
        and fields["employee_justification"] != revised["employee_justification"]
    ) or (
        _J1_FIELDS <= known
        and all(fields[name] == revised[name] for name in _J1_FIELDS)
    ):
        raise ValueError("Purpose supersession requires only item/category change.")
    if old_unsupported or new_unsupported:
        raise UnsupportedClaimEvidence("Unsupported required supersession fields.")


def _verify_transition(
    connection: sqlite3.Connection,
    event: sqlite3.Row,
    current: RevisionContext,
    previous: RevisionContext,
    *,
    read_fields=None,
    check=None,
) -> None:
    if read_fields is None:
        read_fields = _revision_fields
    if check is None:
        check = _direct_context_check
    before, after = previous.state, current.state
    if (
        before.anchor.claim_id != after.anchor.claim_id
        or after.anchor.state_version <= before.anchor.state_version
        or event["from_status"] != before.anchor.status
    ):
        raise ValueError("Invalid context predecessor.")
    if event["event_kind"] == CONTEXT_ESTABLISHED:
        # Future guarded outcome producers may bind a new current anchor, but
        # cannot reset the claim's recorded counters or invent new consumption.
        if before.counters != after.counters:
            raise ValueError("Context establishment cannot reset counters.")
        if after.anchor.evidence_version < before.anchor.evidence_version or (
            after.anchor.evidence_version == before.anchor.evidence_version
            and after.anchor.revision_id != before.anchor.revision_id
        ):
            raise ValueError(
                "Outcome context cannot replace evidence with an older revision."
            )
        if (
            current.obligation is not None
            and current.obligation.origin_event_id != event["event_id"]
            and current.obligation != previous.obligation
        ):
            raise ValueError(
                "An outcome can carry only its predecessor's open obligation."
            )
        if (
            current.consumption is not None
            and current.consumption != previous.consumption
        ):
            raise ValueError("Outcome producer cannot invent response consumption.")
        return
    if after.anchor.state_version != before.anchor.state_version + 1:
        raise ValueError("Admission must advance state exactly once.")
    if (
        current.last_semantic_decision_event_id
        != previous.last_semantic_decision_event_id
    ):
        raise ValueError("Admission cannot establish a semantic decision.")
    if event["event_kind"] == REVISION_RESTRICTED:
        if (
            current.mode is not ContextMode.TERMINAL_RESTRICTION
            or before.anchor.revision_id != after.anchor.revision_id
            or before.anchor.evidence_version != after.anchor.evidence_version
            or before.counters != after.counters
        ):
            raise ValueError("Invalid restriction context transition.")
        return
    preserved_inability = (
        current.mode is ContextMode.NO_EMPLOYEE_ACTION
        and before.reason_code == after.reason_code == "EMPLOYEE_COMPONENT_INABILITY"
        and previous.mode is ContextMode.NO_EMPLOYEE_ACTION
    )
    if (
        current.mode
        not in (ContextMode.OPEN_EMPLOYEE_ACTION, ContextMode.AWAITING_EVALUATION)
        and not preserved_inability
    ) or (
        after.anchor.evidence_version != before.anchor.evidence_version + 1
        or after.anchor.revision_id == before.anchor.revision_id
        or after.anchor.status != before.anchor.status
    ):
        raise ValueError("Invalid admitted context transition.")
    if before.reason_code == "EMPLOYEE_COMPONENT_INABILITY":
        from expense_approval._employee_action_store import validate_revision_transition

        check(
            validate_revision_transition,
            connection,
            event,
            current,
            previous,
            read_fields,
        )
    counter = None
    if current.mode is ContextMode.OPEN_EMPLOYEE_ACTION:
        if (
            current.obligation != previous.obligation
            or current.obligation is None
            or before.reason_code != after.reason_code
        ):
            raise ValueError("Carried request must retain its obligation and reason.")
        check(_verify_carried_fields, connection, current, after, read_fields)
    elif current.consumption is not None:
        consumed = current.consumption
        if consumed == previous.consumption:
            check(
                _verify_preserved_fields,
                connection,
                consumed,
                before,
                after,
                read_fields,
            )
        else:
            counter = ACTION_COUNTER[consumed.obligation.action]
            if (
                previous.obligation != consumed.obligation
                or consumed.admission_event_id != event["event_id"]
                or consumed.counter_before != getattr(before.counters, counter)
                or consumed.counter_after != getattr(after.counters, counter)
            ):
                raise ValueError("Response consumption lacks its active predecessor.")
    elif previous.consumption is not None:
        raise ValueError("Ordinary admission cannot erase response consumption.")
    elif previous.obligation is not None:
        if previous.obligation.action is not RevisionAction.SEMANTIC_RESPONSE:
            raise ValueError("Ordinary admission cannot retire a J1 request.")
        check(_verify_supersession_fields, connection, before, after, read_fields)
    for name in COUNTER_NAMES:
        if getattr(after.counters, name) - getattr(before.counters, name) != int(
            name == counter
        ):
            raise ValueError("Context has an invalid counter transition.")


def _verify_context_record(
    connection,
    event,
    context,
    consumed_contexts,
    origins,
    *,
    root=False,
    read_fields=None,
    event_reader=None,
    check=None,
):
    """Check independent recognized-record invariants, including partial histories."""
    if read_fields is None:
        read_fields = _revision_fields
    if event_reader is None:
        event_reader = _event_context
    if check is None:
        check = _direct_context_check
    if root:
        if (
            event["event_kind"] != CONTEXT_ESTABLISHED
            or context.consumption is not None
        ):
            raise ValueError("Context history lacks an explicit establishment.")
        if (
            context.obligation is not None
            and context.obligation.origin_event_id != event["event_id"]
        ):
            raise ValueError("A root context must establish its own obligation.")

    obligations = [
        value
        for value in (
            context.obligation,
            context.consumption.obligation if context.consumption else None,
        )
        if value is not None
    ]
    for obligation in obligations:
        identifier = obligation.context_id
        if obligation is context.obligation and identifier in consumed_contexts:
            raise ValueError("Consumed employee action cannot be reopened.")
        if identifier in origins and origins[identifier] != obligation:
            raise ValueError("Context identity cannot change its provenance.")
        origins[identifier] = obligation
        _verify_obligation(
            connection,
            obligation,
            read_fields=read_fields,
            event_reader=event_reader,
            check=check,
        )
    if context.obligation is not None:
        check(_verify_active_context_fields, connection, context, read_fields)
    if context.consumption is not None:
        consumed_contexts.add(context.consumption.obligation.context_id)
        accepted_event, accepted = event_reader(
            connection, context.consumption.admission_event_id
        )
        if accepted_event["event_kind"] != REVISION_ADMITTED or (
            accepted is not None and accepted.consumption != context.consumption
        ):
            raise ValueError("Consumption does not identify its accepting event.")
        if accepted is None:
            check(_unsupported_context)
    if context.last_semantic_decision_event_id is not None:
        decision, decided = event_reader(
            connection, context.last_semantic_decision_event_id
        )
        if (
            decision["event_kind"] != CONTEXT_ESTABLISHED
            or decision["claim_id"] != context.state.anchor.claim_id
            or (
                decided is not None
                and (
                    decided.state.anchor.claim_id != context.state.anchor.claim_id
                    or decided.state.anchor.state_version
                    > context.state.anchor.state_version
                )
            )
        ):
            raise ValueError("Invalid semantic decision provenance.")
        if decided is None:
            check(_unsupported_context)
    if (
        event["event_kind"] == CONTEXT_ESTABLISHED
        and context.state.reason_code == "EMPLOYEE_COMPONENT_INABILITY"
    ):
        from expense_approval._employee_action_store import verify_origin

        check(verify_origin, connection, event["event_id"], context)
    from expense_approval._j2_application_origin import verify_recognized_origin

    j2_origin_proven = check(verify_recognized_origin, connection, event, context)
    if (
        event["event_kind"] == CONTEXT_ESTABLISHED
        and context.mode is ContextMode.AWAITING_EVALUATION
        and context.state.reason_code == PENDING_EVALUATION_REASON
        and not j2_origin_proven
    ):
        from expense_approval._application_origin import (
            verify_recovery_origin as _verify_recovery_origin,
        )

        check(_verify_recovery_origin, connection, event, context)


def _verify_history(
    connection: sqlite3.Connection, event_id: str, *, read_fields=None
) -> RevisionContext:
    if read_fields is None:
        read_fields = _revision_fields
    chain = []
    seen = set()
    current_id: str | None = event_id
    while current_id is not None:
        if current_id in seen:
            raise ValueError("Cyclic context history.")
        seen.add(current_id)
        event, context = _event_context(connection, current_id)
        chain.append((event, context))
        current_id = context.previous_context_event_id
    # Predecessors are assertions, not permission to select a convenient subset
    # of immutable history. Include every recognized transition up to this
    # anchor; legacy writes may leave gaps between their state coordinates.
    anchor = chain[0][1].state.anchor
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = None
        event_ids = cursor.execute(
            "SELECT event_id FROM claim_events WHERE claim_id=? AND event_kind IN (?, ?, ?)",
            (anchor.claim_id, *_CONTEXT_EVENTS),
        ).fetchall()
    recognized: list[tuple[int, str]] = []
    for (recognized_id,) in event_ids:
        raw = _one(
            connection, "SELECT * FROM claim_events WHERE event_id=?", (recognized_id,)
        )
        details = _json(raw["details_json"])
        envelope = details.get("context_after") if type(details) is dict else None
        coordinates = envelope.get("anchor") if type(envelope) is dict else None
        if (
            type(coordinates) is dict
            and type(coordinates.get("state_version")) is int
            and coordinates["state_version"] > anchor.state_version
        ):
            continue
        _, context = _event_context_flat(connection, recognized_id)
        version = context.state.anchor.state_version
        if version <= anchor.state_version:
            recognized.append((version, recognized_id))
    recognized.sort(key=lambda transition: transition[0])
    if [identifier for _, identifier in recognized] != [
        event["event_id"] for event, _ in reversed(chain)
    ]:
        raise ValueError("Context predecessors bypass recognized claim history.")
    consumed_contexts = set()
    origins = {}
    for index in range(len(chain) - 1, -1, -1):
        event, context = chain[index]
        if index != len(chain) - 1:
            _verify_transition(
                connection, event, context, chain[index + 1][1], read_fields=read_fields
            )
        _verify_context_record(
            connection,
            event,
            context,
            consumed_contexts,
            origins,
            root=index == len(chain) - 1,
            read_fields=read_fields,
        )
    return chain[0][1]


def read_active_revision_context(
    connection: sqlite3.Connection, *, claim_id: str, context_event_id: str
) -> ContextLookup:
    """Discover corroborated current context, then check the caller's assertion."""
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("Context reader requires a SQLite connection.")
    _text(claim_id)
    _text(context_event_id)
    lookup = read_current_revision_context(connection, claim_id=claim_id)
    if lookup.context is not None and lookup.event_id != context_event_id:
        return ContextLookup(
            lookup.event_id, lookup.context, RevisionReason.CONTEXT_MISMATCH
        )
    return lookup


def read_current_revision_context(
    connection: sqlite3.Connection, *, claim_id: str
) -> ContextLookup:
    """Discover current context without requiring a previously known event ID.

    Caller owns a transaction supplying one consistent snapshot. This reader
    neither writes nor grants current semantic execution authority. Missing or
    detached context returns a rejection reason; malformed recognized history
    raises. Database failures propagate. No event ordering by timestamp is used.
    """
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("Context reader requires a SQLite connection.")
    _text(claim_id)
    if not connection.in_transaction:
        raise ValueError("Context lookup requires a caller-owned snapshot transaction.")
    claim = get_claim(connection, claim_id)
    if claim is None:
        raise LookupError("Claim does not exist.")
    if claim["status"] in ("PROCESSABLE", "POLICY_RESTRICTION"):
        from expense_approval._pre_execution_allowance_store import terminal_retirement
        from expense_approval.pre_execution_allowance import (
            UnsupportedPreExecutionRestrictionHistory,
        )

        try:
            if terminal_retirement(connection, claim_id):
                return ContextLookup(None, None, RevisionReason.CONTEXT_UNAVAILABLE)
        except UnsupportedPreExecutionRestrictionHistory:
            return ContextLookup(None, None, RevisionReason.CONTEXT_UNVERIFIABLE)
        from expense_approval._final_processing_history import _terminal_retirement
        from expense_approval.final_processing import UnsupportedFinalProcessingHistory

        try:
            if _terminal_retirement(connection, claim_id):
                return ContextLookup(None, None, RevisionReason.CONTEXT_UNAVAILABLE)
        except UnsupportedFinalProcessingHistory:
            return ContextLookup(None, None, RevisionReason.CONTEXT_UNVERIFIABLE)
    try:
        with closing(connection.cursor()) as cursor:
            cursor.row_factory = sqlite3.Row
            events = cursor.execute(
                "SELECT * FROM claim_events WHERE claim_id=? AND event_kind IN (?, ?, ?)",
                (claim_id, *_CONTEXT_EVENTS),
            ).fetchall()
        candidates = []
        for event in events:
            _, context = _event_context(connection, event["event_id"])
            if context.state.anchor.state_version == claim["state_version"]:
                candidates.append(event["event_id"])
        if not candidates:
            return ContextLookup(None, None, RevisionReason.CONTEXT_UNAVAILABLE)
        if len(candidates) != 1:
            raise ValueError("Multiple authoritative context transitions.")
        authoritative_id = candidates[0]
        context = _verify_history(connection, authoritative_id)
        actual = RevisionState(
            EvidenceAnchor(
                claim_id,
                claim["current_revision_id"],
                claim["current_evidence_version"],
                claim["status"],
                claim["state_version"],
            ),
            claim["reason_code"],
            RevisionCounters(*(claim[name] for name in COUNTER_NAMES)),
            claim["outstanding_question_event_id"],
        )
        if context.state != actual:
            raise ValueError("Authoritative context contradicts current claim.")
        return ContextLookup(authoritative_id, context, None)
    except UnsupportedClaimEvidence:
        return ContextLookup(None, None, RevisionReason.CONTEXT_UNVERIFIABLE)
    except (
        TypeError,
        ValueError,
        KeyError,
        RecursionError,
        OverflowError,
        InvalidOperation,
        MalformedClaimEvidence,
    ):
        raise MalformedAdmissionContext(
            "Invalid persisted revision context history."
        ) from None


class Applicability(StrEnum):
    APPLICABLE = "APPLICABLE"
    ACTION_NOT_ALLOWED = "ACTION_NOT_ALLOWED"
    LIMIT_REACHED = "LIMIT_REACHED"


@dataclass(frozen=True, slots=True, repr=False)
class ActionAssessment:
    applicability: Applicability
    reason_code: RevisionReason | None
    supersedes_question: bool = False

    def __post_init__(self) -> None:
        if (
            type(self.applicability) is not Applicability
            or type(self.supersedes_question) is not bool
        ):
            raise TypeError("Invalid action assessment type.")
        if self.applicability is Applicability.APPLICABLE:
            if self.reason_code is not None:
                raise ValueError("Applicable action has no rejection reason.")
        else:
            if type(self.reason_code) is not RevisionReason or self.supersedes_question:
                raise ValueError("Invalid rejected action assessment.")
            permitted = (
                {RevisionReason.RESPONSE_OPPORTUNITY_EXHAUSTED}
                if self.applicability is Applicability.LIMIT_REACHED
                else {
                    RevisionReason.ACTION_CONTEXT_MISMATCH,
                    RevisionReason.PROTECTED_FIELDS_CHANGED,
                }
            )
            if self.reason_code not in permitted:
                raise ValueError("Assessment reason contradicts applicability.")


def _assess_counted_action_eligibility(
    *, context: RevisionContext, action: RevisionAction
) -> ActionAssessment:
    """Check declared response eligibility without examining candidate fields.

    Value checks only: callers establish authoritative context through the
    reader. Shared by fresh admission preflight and validated applicability.
    """
    if type(context) is not RevisionContext or type(action) is not RevisionAction:
        raise TypeError("Eligibility requires exact context and action types.")
    if action is RevisionAction.ORDINARY_CORRECTION:
        raise ValueError("Counted eligibility requires a response action.")
    obligation = context.obligation
    if obligation is None or obligation.action is not action:
        return ActionAssessment(
            Applicability.ACTION_NOT_ALLOWED, RevisionReason.ACTION_CONTEXT_MISMATCH
        )
    counter = ACTION_COUNTER[action]
    maximum = COUNTER_LIMITS[COUNTER_NAMES.index(counter)]
    if getattr(context.state.counters, counter) == maximum:
        return ActionAssessment(
            Applicability.LIMIT_REACHED,
            RevisionReason.RESPONSE_OPPORTUNITY_EXHAUSTED,
        )
    return ActionAssessment(Applicability.APPLICABLE, None)


def assess_revision_action(
    *,
    context: RevisionContext,
    action: RevisionAction,
    current: ClaimInput,
    candidate: ClaimInput,
) -> ActionAssessment:
    """Apply the complete field/context matrix to supplied validated evidence.

    Pure applicability is not admission or provenance. Callers must bind current
    evidence/context through the reader and complete deterministic validation.
    Intent of unchanged responses and explicit inability reports remain trusted
    caller responsibilities. No counters, questions or lifecycle state change.
    """
    if type(context) is not RevisionContext or type(action) is not RevisionAction:
        raise TypeError("Action assessment requires exact context and action types.")
    if type(current) is not ClaimInput or type(candidate) is not ClaimInput:
        raise TypeError("Action assessment requires validated ClaimInput values.")
    changed = {
        name
        for name in ClaimInput.model_fields
        if getattr(current, name) != getattr(candidate, name)
    }
    obligation = context.obligation
    if obligation is not None:
        supplied = {
            name: getattr(current, name).value
            if name == "reimbursement_category"
            else getattr(current, name)
            for name in _fields(obligation.reason_code, binding=True)
        }
        if supplied != _snapshot_fields(obligation):
            raise ValueError("Supplied current evidence contradicts the open context.")
    if action is not RevisionAction.ORDINARY_CORRECTION:
        return _assess_counted_action_eligibility(context=context, action=action)
    if context.mode is ContextMode.TERMINAL_RESTRICTION:
        return ActionAssessment(
            Applicability.ACTION_NOT_ALLOWED, RevisionReason.ACTION_CONTEXT_MISMATCH
        )
    protected = frozenset()
    if obligation is not None:
        protected = _fields(obligation.reason_code)
    elif context.consumption is not None:
        protected = _fields(context.consumption.obligation.reason_code)
    if changed & protected:
        return ActionAssessment(
            Applicability.ACTION_NOT_ALLOWED, RevisionReason.PROTECTED_FIELDS_CHANGED
        )
    supersedes = (
        obligation is not None
        and obligation.action is RevisionAction.SEMANTIC_RESPONSE
        and bool(changed & _J1_FIELDS)
    )
    return ActionAssessment(Applicability.APPLICABLE, None, supersedes)
