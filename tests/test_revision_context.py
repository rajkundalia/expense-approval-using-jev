"""Context producer/admission records below are fixtures, never production issuers."""

import json
import sqlite3
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from expense_approval.claim_changes import correct_claim
from expense_approval.claim_input import ClaimInput
from expense_approval.claim_store import get_claim, insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_admission import (
    ACTION_COUNTER,
    COUNTER_NAMES,
    PENDING_EVALUATION_REASON,
    RevisionAction,
    RevisionCounters,
    RevisionReason,
    RevisionState,
)
from expense_approval.revision_context import (
    CONTEXT_ESTABLISHED,
    REVISION_ADMITTED,
    REVISION_RESTRICTED,
    SEMANTIC_QUESTION,
    Applicability,
    ContextMode,
    MalformedAdmissionContext,
    RequestReason,
    ResponseConsumption,
    ResponseObligation,
    RevisionContext,
    assess_revision_action,
    parse_revision_context,
    read_active_revision_context,
)
from expense_approval.semantic_requests import EvidenceAnchor

NOW = datetime(2026, 10, 31, 12, tzinfo=timezone.utc)
ACTIONS = {
    RequestReason.J1_UNRELIABLE: RevisionAction.UNCERTAIN_ITEM_RESPONSE,
    RequestReason.J1_INSUFFICIENT_INFORMATION: RevisionAction.RELIABLE_ITEM_RESPONSE,
    RequestReason.J1_MIXED_ITEMS: RevisionAction.RELIABLE_ITEM_RESPONSE,
    RequestReason.J1_CATEGORY_MISMATCH: RevisionAction.CATEGORY_RESPONSE,
    RequestReason.SEMANTIC_CLARIFICATION: RevisionAction.SEMANTIC_RESPONSE,
}


def payload(**changes):
    return {
        "employee_id": "emp-1",
        "merchant_name": "Shop",
        "invoice_number": "invoice",
        "invoice_date": "2026-10-01",
        "invoice_item_name": "Running shoes",
        "invoice_item_amount": "1200",
        "requested_reimbursement": "1000",
        "reimbursement_category": "WELLNESS",
        "employee_justification": "For running",
        **changes,
    }


def open_context(
    reason=RequestReason.J1_UNRELIABLE,
    *,
    claim="claim",
    revision="revision",
    event="context",
    question="question",
):
    names = {"invoice_item_name", "reimbursement_category"}
    if reason is RequestReason.J1_MIXED_ITEMS:
        names.add("invoice_item_amount")
    if reason is RequestReason.SEMANTIC_CLARIFICATION:
        names.add("employee_justification")
    anchor = EvidenceAnchor(claim, revision, 1, "NEED_INFO", 2)
    semantic = reason is RequestReason.SEMANTIC_CLARIFICATION
    obligation = ResponseObligation(
        event,
        ACTIONS[reason],
        reason,
        event,
        anchor,
        tuple((name, payload()[name]) for name in sorted(names)),
        question if semantic else None,
        "purpose-v1" if semantic else None,
        "Please explain the purpose." if semantic else None,
    )
    return RevisionContext(
        RevisionState(
            anchor,
            "SEMANTIC_CLARIFICATION" if semantic else "FIELD_CORRECTION",
            RevisionCounters(0, 0, 0, 0),
            question if semantic else None,
        ),
        ContextMode.OPEN_EMPLOYEE_ACTION,
        obligation,
        None,
        None,
        event,
    )


def document(context):
    """Fixture encoding of the approved context envelope, not an issuer API."""

    def obligation(value):
        if value is None:
            return None
        result = asdict(value)
        result["fields"] = dict(value.fields)
        return result

    state = context.state
    anchor = asdict(state.anchor)
    anchor.pop("claim_id")
    anchor["reason_code"] = state.reason_code
    consumed = None
    if context.consumption:
        consumed = asdict(context.consumption)
        consumed["obligation"] = obligation(context.consumption.obligation)
    return {
        "format": "revision-admission-context",
        "version": 1,
        "claim_id": state.anchor.claim_id,
        "anchor": anchor,
        "counters": asdict(state.counters),
        "mode": context.mode,
        "obligation": obligation(context.obligation),
        "consumption": consumed,
        "question_event_id": state.question_event_id,
        "previous_context_event_id": context.previous_context_event_id,
        "last_semantic_decision_event_id": context.last_semantic_decision_event_id,
    }


def awaiting(context, *, consumed):
    counts = context.state.counters
    consumption = None
    if consumed:
        counter = ACTION_COUNTER[context.obligation.action]
        counts = replace(counts, **{counter: 1})
        consumption = ResponseConsumption(context.obligation, "accepted", 0, 1)
    return RevisionContext(
        replace(
            context.state,
            anchor=replace(
                context.state.anchor,
                revision_id="accepted-revision",
                evidence_version=2,
                state_version=3,
            ),
            reason_code=PENDING_EVALUATION_REASON,
            counters=counts,
            question_event_id=None,
        ),
        ContextMode.AWAITING_EVALUATION,
        None,
        consumption,
        "context",
        context.last_semantic_decision_event_id,
    )


@pytest.mark.parametrize("reason", list(RequestReason))
@pytest.mark.parametrize("action", list(RevisionAction))
def test_action_context_pairing_and_unchanged_explicit_responses(reason, action):
    context = open_context(reason)
    current = ClaimInput.model_validate(payload())
    result = assess_revision_action(
        context=context, action=action, current=current, candidate=current
    )
    assert result.applicability is (
        Applicability.APPLICABLE
        if action in (RevisionAction.ORDINARY_CORRECTION, ACTIONS[reason])
        else Applicability.ACTION_NOT_ALLOWED
    )
    assert context.state.counters == RevisionCounters(0, 0, 0, 0)


FIELD_CHANGES = {
    "employee_id": "emp-2",
    "merchant_name": "Other",
    "invoice_number": "other",
    "invoice_line_number": 2,
    "invoice_date": "2026-10-02",
    "requested_reimbursement": "900",
    "invoice_item_amount": "1500",
    "invoice_item_name": "Gym shoes",
    "reimbursement_category": "SMARTPHONE",
    "employee_justification": "For daily workouts",
}


@pytest.mark.parametrize("reason", list(RequestReason))
@pytest.mark.parametrize("field,new", FIELD_CHANGES.items())
def test_complete_ordinary_field_matrix(reason, field, new):
    context = open_context(reason)
    protected = {"invoice_item_name", "reimbursement_category"}
    if reason is RequestReason.J1_MIXED_ITEMS:
        protected.add("invoice_item_amount")
    if reason is RequestReason.SEMANTIC_CLARIFICATION:
        protected = {"employee_justification"}
    result = assess_revision_action(
        context=context,
        action=RevisionAction.ORDINARY_CORRECTION,
        current=ClaimInput.model_validate(payload()),
        candidate=ClaimInput.model_validate(payload(**{field: new})),
    )
    assert result.applicability is (
        Applicability.ACTION_NOT_ALLOWED
        if field in protected
        else Applicability.APPLICABLE
    )
    assert result.supersedes_question == (
        reason is RequestReason.SEMANTIC_CLARIFICATION
        and field in {"invoice_item_name", "reimbursement_category"}
    )


@pytest.mark.parametrize("reason", list(RequestReason))
def test_multifield_response_uses_only_active_action_and_no_local_counter_mutation(
    reason,
):
    context = open_context(reason)
    result = assess_revision_action(
        context=context,
        action=context.obligation.action,
        current=ClaimInput.model_validate(payload()),
        candidate=ClaimInput.model_validate(payload(**FIELD_CHANGES)),
    )
    assert result.applicability is Applicability.APPLICABLE
    assert context.state.counters == RevisionCounters(0, 0, 0, 0)
    ordinary = assess_revision_action(
        context=context,
        action=RevisionAction.ORDINARY_CORRECTION,
        current=ClaimInput.model_validate(payload()),
        candidate=ClaimInput.model_validate(payload(**FIELD_CHANGES)),
    )
    assert ordinary.reason_code is RevisionReason.PROTECTED_FIELDS_CHANGED


@pytest.mark.parametrize(
    "reason,maximum",
    [
        (
            r,
            2
            if r
            in (
                RequestReason.J1_CATEGORY_MISMATCH,
                RequestReason.SEMANTIC_CLARIFICATION,
            )
            else 1,
        )
        for r in RequestReason
    ],
)
def test_limits_reject_without_referral_or_mutation(reason, maximum):
    context = open_context(reason)
    counter = ACTION_COUNTER[context.obligation.action]
    context = replace(
        context,
        state=replace(
            context.state,
            counters=replace(context.state.counters, **{counter: maximum}),
        ),
    )
    result = assess_revision_action(
        context=context,
        action=context.obligation.action,
        current=ClaimInput.model_validate(payload()),
        candidate=ClaimInput.model_validate(payload()),
    )
    assert result.applicability is Applicability.LIMIT_REACHED
    assert context.state.anchor.status == "NEED_INFO"
    assert result.reason_code is RevisionReason.RESPONSE_OPPORTUNITY_EXHAUSTED


@pytest.mark.parametrize("reason", list(RequestReason))
@pytest.mark.parametrize("consumed", [False, True])
def test_r1_awaiting_distinctions_and_repeated_unrelated_corrections(reason, consumed):
    context = awaiting(open_context(reason), consumed=consumed)
    current = ClaimInput.model_validate(payload())
    for field, value in FIELD_CHANGES.items():
        result = assess_revision_action(
            context=context,
            action=RevisionAction.ORDINARY_CORRECTION,
            current=current,
            candidate=ClaimInput.model_validate(payload(**{field: value})),
        )
        protected = (
            {"employee_justification"}
            if reason is RequestReason.SEMANTIC_CLARIFICATION
            else {"invoice_item_name", "reimbursement_category"}
        )
        if reason is RequestReason.J1_MIXED_ITEMS:
            protected.add("invoice_item_amount")
        assert result.applicability is (
            Applicability.ACTION_NOT_ALLOWED
            if consumed and field in protected
            else Applicability.APPLICABLE
        )
    response = assess_revision_action(
        context=context, action=ACTIONS[reason], current=current, candidate=current
    )
    assert response.reason_code is RevisionReason.ACTION_CONTEXT_MISMATCH


def test_value_representation_changes_are_not_field_changes():
    context = open_context(RequestReason.J1_MIXED_ITEMS)
    result = assess_revision_action(
        context=context,
        action=RevisionAction.ORDINARY_CORRECTION,
        current=ClaimInput.model_validate(payload()),
        candidate=ClaimInput.model_validate(
            payload(invoice_item_amount=Decimal("1200.00"))
        ),
    )
    assert result.applicability is Applicability.APPLICABLE
    with pytest.raises(TypeError):
        assess_revision_action(
            context=context,
            action=[RevisionAction.CATEGORY_RESPONSE],
            current=ClaimInput.model_validate(payload()),
            candidate=ClaimInput.model_validate(payload()),
        )


@pytest.mark.parametrize("reason", list(RequestReason))
def test_strict_context_roundtrip_immutability_and_no_provenance_claim(reason):
    context = open_context(reason)
    assert parse_revision_context(json.dumps(document(context))) == context
    with pytest.raises(FrozenInstanceError):
        context.mode = ContextMode.AWAITING_EVALUATION
    assert "Running shoes" not in repr(context.obligation)
    with pytest.raises(ValueError):
        replace(context, obligation=None)


@pytest.mark.parametrize(
    "path,value",
    [
        (("version",), True),
        (("version",), 2),
        (("format",), "unknown"),
        (("mode",), "UNKNOWN"),
        (("anchor", "state_version"), True),
        (("counters", "semantic_responses"), 3),
        (("obligation", "action"), "ORDINARY_CORRECTION"),
        (("obligation", "origin_anchor", "claim_id"), "other"),
        (("obligation", "fields", "invoice_item_name"), ""),
        (("obligation", "question_event_id"), "unexpected"),
        (("question_event_id",), "unexpected"),
        (("extra",), 1),
    ],
)
def test_malformed_envelope_members_types_and_relationships(path, value):
    wire = document(open_context())
    target = wire
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(MalformedAdmissionContext):
        parse_revision_context(json.dumps(wire))


@pytest.mark.parametrize(
    "text",
    [
        '{"version":1,"version":1}',
        "NaN",
        "[]",
        "{}",
        json.dumps(document(open_context())).replace(
            '"state_version": 2', '"state_version": 2, "state_version": 2'
        ),
    ],
)
def test_duplicate_members_and_nonstandard_json_fail(text):
    with pytest.raises(MalformedAdmissionContext):
        parse_revision_context(text)


@pytest.fixture
def connection(tmp_path):
    path = tmp_path / "contexts.sqlite3"
    initialize_database(path)
    with connect_database(path) as connected:
        yield connected


def insert_context_event(
    connection,
    event_id,
    context,
    *,
    kind=CONTEXT_ESTABLISHED,
    from_status=None,
    mutate=None,
):
    details = {"context_after": document(context)}
    if mutate:
        mutate(details)
    anchor = context.state.anchor
    connection.execute(
        """INSERT INTO claim_events (event_id,claim_id,occurred_at,event_kind,evidence_version,revision_id,from_status,to_status,details_json)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            event_id,
            anchor.claim_id,
            NOW.isoformat(),
            kind,
            anchor.evidence_version,
            anchor.revision_id,
            from_status,
            anchor.status,
            json.dumps(details),
        ),
    )


def seed(
    connection,
    reason=RequestReason.J1_UNRELIABLE,
    *,
    mutate=None,
    question_change=None,
    raw_input=None,
):
    with write_transaction(connection):
        claim = insert_initial_claim(
            connection,
            raw_input=payload() if raw_input is None else raw_input,
            submitted_at=NOW,
        )
        row = get_claim(connection, claim)
        event, question = str(uuid4()), str(uuid4())
        context = open_context(
            reason,
            claim=claim,
            revision=row["current_revision_id"],
            event=event,
            question=question,
        )
        if context.obligation.question_event_id:
            details = {
                "format": "semantic-question",
                "version": 1,
                "question_revision": context.obligation.question_revision,
                "text": context.obligation.question_text,
                "category": "WELLNESS",
                "evidence_anchor": asdict(context.obligation.origin_anchor),
            }
            if question_change:
                details.update(question_change)
            connection.execute(
                """INSERT INTO claim_events (event_id,claim_id,occurred_at,event_kind,evidence_version,revision_id,details_json) VALUES (?,?,?,?,?,?,?)""",
                (
                    question,
                    claim,
                    NOW.isoformat(),
                    SEMANTIC_QUESTION,
                    1,
                    row["current_revision_id"],
                    json.dumps(details),
                ),
            )
        connection.execute(
            "UPDATE claims SET status='NEED_INFO', reason_code=?, state_version=2, outstanding_question_event_id=? WHERE claim_id=?",
            (context.state.reason_code, context.state.question_event_id, claim),
        )
        insert_context_event(connection, event, context, mutate=mutate)
    return event, context


def fixture_admission(
    connection, event_id, previous, *, changes=None, consume=False, supersede=False
):
    """Seed a future admitted record using legacy storage and explicit fixture SQL."""
    with write_transaction(connection):
        raw = payload(**(changes or {}))
        changed = correct_claim(
            connection,
            claim_id=previous.state.anchor.claim_id,
            operation_id=str(uuid4()),
            action_kind="ORDINARY_CORRECTION",
            expected_status=previous.state.anchor.status,
            expected_evidence_version=previous.state.anchor.evidence_version,
            expected_state_version=previous.state.anchor.state_version,
            raw_input=raw,
            occurred_at=NOW,
        )
        anchor = replace(
            previous.state.anchor,
            revision_id=changed.revision_id,
            evidence_version=changed.evidence_version_after,
            state_version=changed.state_version_after,
        )
        consumption = previous.consumption
        counters = previous.state.counters
        obligation = previous.obligation
        mode = previous.mode
        reason = previous.state.reason_code
        question = previous.state.question_event_id
        if consume:
            counter = ACTION_COUNTER[obligation.action]
            before = getattr(counters, counter)
            consumption = ResponseConsumption(obligation, event_id, before, before + 1)
            counters = replace(counters, **{counter: before + 1})
        if consume or supersede or obligation is None:
            mode, obligation, question = ContextMode.AWAITING_EVALUATION, None, None
            reason = PENDING_EVALUATION_REASON
        current = RevisionContext(
            RevisionState(anchor, reason, counters, question),
            mode,
            obligation,
            consumption,
            previous_event_id(connection, previous),
            previous.last_semantic_decision_event_id,
        )
        connection.execute(
            "UPDATE claims SET reason_code=?, outstanding_question_event_id=?, uncertain_item_corrections=?, reliable_item_corrections=?, category_corrections=?, semantic_responses=? WHERE claim_id=?",
            (
                reason,
                question,
                *(getattr(counters, name) for name in COUNTER_NAMES),
                anchor.claim_id,
            ),
        )
        insert_context_event(
            connection,
            event_id,
            current,
            kind=REVISION_ADMITTED,
            from_status=previous.state.anchor.status,
        )
    return current


def previous_event_id(connection, context):
    for event_id, details in connection.execute(
        "SELECT event_id, details_json FROM claim_events WHERE event_kind IN (?,?)",
        (REVISION_ADMITTED, CONTEXT_ESTABLISHED),
    ):
        if json.loads(details).get("context_after") == document(context):
            return event_id
    raise AssertionError("Fixture predecessor is missing")


def lookup(connection, event_id, context):
    return read_active_revision_context(
        connection, claim_id=context.state.anchor.claim_id, context_event_id=event_id
    )


@pytest.mark.parametrize("reason", list(RequestReason))
def test_lookup_checks_origin_evidence_and_preserves_connection_and_transaction(
    connection, reason
):
    event, context = seed(connection, reason)
    with write_transaction(connection):
        changed = connection.total_changes
        connection.row_factory = lambda cursor, row: dict(
            zip((column[0] for column in cursor.description), row, strict=True)
        )
        row_factory = connection.row_factory
        trace = []
        connection.set_trace_callback(trace.append)
        result = lookup(connection, event, context)
        connection.set_trace_callback(None)
        assert result.context == context
        assert result.reason_code is None
        assert connection.total_changes == changed
        assert connection.row_factory is row_factory
        assert connection.in_transaction
        assert all(sql.startswith("SELECT") for sql in trace)


def test_context_assertion_cannot_select_older_context(connection):
    event, context = seed(connection)
    next_event = str(uuid4())
    latest = fixture_admission(
        connection, next_event, context, changes={"requested_reimbursement": "900"}
    )
    with write_transaction(connection):
        result = lookup(connection, event, latest)
        assert result.reason_code is RevisionReason.CONTEXT_MISMATCH
        assert result.event_id == next_event
        assert result.context.state.reason_code == "FIELD_CORRECTION"


@pytest.mark.parametrize("reason", list(RequestReason))
def test_consumed_context_and_repeated_unrelated_corrections_keep_provenance(
    connection, reason
):
    event, context = seed(connection, reason)
    accepted_id = str(uuid4())
    accepted = fixture_admission(connection, accepted_id, context, consume=True)
    latest_id = str(uuid4())
    latest = fixture_admission(
        connection, latest_id, accepted, changes={"requested_reimbursement": "900"}
    )
    with write_transaction(connection):
        result = lookup(connection, latest_id, latest)
        assert result.context.consumption.admission_event_id == accepted_id
        assert result.context.state.counters == accepted.state.counters
        assert result.context.state.question_event_id is None
        assert result.context.last_semantic_decision_event_id == event


def test_purpose_supersession_without_consumption_allows_later_ordinary_purpose_edit(
    connection,
):
    event, context = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
    first = fixture_admission(
        connection,
        str(uuid4()),
        context,
        changes={"invoice_item_name": "Gym shoes"},
        supersede=True,
    )
    second_id = str(uuid4())
    second = fixture_admission(
        connection, second_id, first, changes={"employee_justification": "For workouts"}
    )
    with write_transaction(connection):
        result = lookup(connection, second_id, second)
        assert result.context.mode is ContextMode.AWAITING_EVALUATION
        assert result.context.consumption is None
        assert result.context.state.counters.semantic_responses == 0


def test_intervening_legacy_storage_correction_detaches_context_without_changing_storage_contract(
    connection,
):
    event, context = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
    with write_transaction(connection):
        corrected = correct_claim(
            connection,
            claim_id=context.state.anchor.claim_id,
            operation_id=str(uuid4()),
            action_kind="ORDINARY_CORRECTION",
            expected_status="NEED_INFO",
            expected_evidence_version=1,
            expected_state_version=2,
            raw_input=payload(invoice_item_name="New shoes"),
            occurred_at=NOW,
        )
        assert corrected.outcome == "ACCEPTED"
        current = get_claim(connection, context.state.anchor.claim_id)
        assert (
            current["outstanding_question_event_id"] == context.state.question_event_id
        )
        assert current["semantic_responses"] == 0
        assert (
            lookup(connection, event, context).reason_code
            is RevisionReason.CONTEXT_UNAVAILABLE
        )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("context_after"),
        lambda d: d["context_after"]["obligation"]["fields"].update(
            invoice_item_name="Forged item"
        ),
        lambda d: d["context_after"].update(previous_context_event_id="missing"),
        lambda d: d["context_after"]["obligation"].update(origin_event_id="missing"),
        lambda d: d["context_after"].update(last_semantic_decision_event_id="missing"),
        lambda d: d["context_after"]["anchor"].update(evidence_version=2),
        lambda d: d["context_after"].update(
            previous_context_event_id=d["context_after"]["obligation"][
                "origin_event_id"
            ]
        ),
    ],
)
def test_malformed_recognized_history_never_falls_back(connection, mutate):
    event, context = seed(connection, mutate=mutate)
    with write_transaction(connection):
        changes = connection.total_changes
        with pytest.raises(MalformedAdmissionContext):
            lookup(connection, event, context)
        assert connection.total_changes == changes


def test_forged_question_text_is_rejected(
    connection,
):
    event, context = seed(
        connection,
        RequestReason.SEMANTIC_CLARIFICATION,
        question_change={"text": "Different question"},
    )
    with write_transaction(connection):
        with pytest.raises(MalformedAdmissionContext):
            lookup(connection, event, context)


def test_multiple_authoritative_events_are_rejected(connection):
    other, valid = seed(connection)
    with write_transaction(connection):
        insert_context_event(connection, str(uuid4()), valid)
        with pytest.raises(MalformedAdmissionContext):
            lookup(connection, other, valid)


def test_current_claim_disagreement_is_integrity_error(connection):
    event, context = seed(connection)
    with write_transaction(connection):
        connection.execute(
            "UPDATE claims SET reason_code='changed' WHERE claim_id=?",
            (context.state.anchor.claim_id,),
        )
        with pytest.raises(MalformedAdmissionContext):
            lookup(connection, event, context)


def test_terminal_restriction_has_explicit_envelope_and_no_candidate_evidence(
    connection,
):
    event, previous = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
    restricted_id = str(uuid4())
    restricted = RevisionContext(
        replace(
            previous.state,
            anchor=replace(
                previous.state.anchor, state_version=3, status="POLICY_RESTRICTION"
            ),
            reason_code="REVISION_ALLOWANCE_EXCEEDED",
            question_event_id=None,
        ),
        ContextMode.TERMINAL_RESTRICTION,
        None,
        None,
        event,
        previous.last_semantic_decision_event_id,
    )
    with write_transaction(connection):
        connection.execute(
            "UPDATE claims SET status='POLICY_RESTRICTION', reason_code='REVISION_ALLOWANCE_EXCEEDED', state_version=3, outstanding_question_event_id=NULL WHERE claim_id=?",
            (previous.state.anchor.claim_id,),
        )
        insert_context_event(
            connection,
            restricted_id,
            restricted,
            kind=REVISION_RESTRICTED,
            from_status="NEED_INFO",
        )
        assert lookup(connection, restricted_id, restricted).context == restricted
        assert (
            connection.execute(
                "SELECT count(*) FROM claim_revisions WHERE claim_id=?",
                (previous.state.anchor.claim_id,),
            ).fetchone()[0]
            == 1
        )
    bad = document(restricted)
    bad["mode"] = "NO_EMPLOYEE_ACTION"
    with pytest.raises(MalformedAdmissionContext):
        parse_revision_context(json.dumps(bad))


def test_lookup_requires_snapshot_and_propagates_database_failures(connection):
    event, context = seed(connection)
    with pytest.raises(ValueError):
        lookup(connection, event, context)
    with write_transaction(connection):
        with pytest.raises(LookupError):
            read_active_revision_context(
                connection, claim_id="missing", context_event_id=event
            )
    connection.close()
    with pytest.raises(sqlite3.ProgrammingError):
        lookup(connection, event, context)


def test_incomplete_required_capture_is_unverifiable_not_a_fabricated_snapshot(
    connection,
):
    class ItemText(str):
        pass

    event, context = seed(
        connection, raw_input=payload(invoice_item_name=ItemText("Running shoes"))
    )
    with write_transaction(connection):
        result = lookup(connection, event, context)
        assert result.reason_code is RevisionReason.CONTEXT_UNVERIFIABLE
        assert result.context is None


def test_legacy_fixture_event_is_not_a_context_producer(connection):
    with write_transaction(connection):
        claim = insert_initial_claim(connection, raw_input=payload(), submitted_at=NOW)
        event = str(uuid4())
        connection.execute(
            "UPDATE claims SET status='NEED_INFO', reason_code='FIELD_CORRECTION', state_version=2 WHERE claim_id=?",
            (claim,),
        )
        connection.execute(
            "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,details_json) VALUES (?,?,?,'QUESTION_FIXTURE','{}')",
            (event, claim, NOW.isoformat()),
        )
        result = read_active_revision_context(
            connection, claim_id=claim, context_event_id=event
        )
        assert result.reason_code is RevisionReason.CONTEXT_UNAVAILABLE


@pytest.mark.parametrize("reason", list(RequestReason))
def test_fabricated_extra_response_cannot_pass_as_awaiting_ordinary_correction(
    connection, reason
):
    event, context = seed(connection, reason)
    accepted = fixture_admission(connection, str(uuid4()), context, consume=True)
    forbidden = (
        "employee_justification"
        if reason is RequestReason.SEMANTIC_CLARIFICATION
        else "invoice_item_name"
    )
    extra_id = str(uuid4())
    extra = fixture_admission(
        connection, extra_id, accepted, changes={forbidden: "A further response"}
    )
    with write_transaction(connection):
        with pytest.raises(MalformedAdmissionContext):
            lookup(connection, extra_id, extra)


def test_outcome_producer_cannot_reopen_a_consumed_obligation(connection):
    event, context = seed(connection)
    accepted_id = str(uuid4())
    accepted = fixture_admission(connection, accepted_id, context, consume=True)
    reopened_id = str(uuid4())
    reopened = replace(
        context,
        state=replace(
            context.state,
            anchor=replace(accepted.state.anchor, state_version=4),
            counters=accepted.state.counters,
        ),
        previous_context_event_id=accepted_id,
    )
    with write_transaction(connection):
        connection.execute(
            "UPDATE claims SET state_version=4, reason_code='FIELD_CORRECTION' WHERE claim_id=?",
            (context.state.anchor.claim_id,),
        )
        insert_context_event(connection, reopened_id, reopened, from_status="NEED_INFO")
        with pytest.raises(MalformedAdmissionContext):
            lookup(connection, reopened_id, reopened)


def test_no_employee_action_context_and_ordinary_awaiting_chain(connection):
    def no_action(details):
        value = details["context_after"]
        value["mode"] = "NO_EMPLOYEE_ACTION"
        value["obligation"] = None
        value["anchor"]["reason_code"] = "TECHNICAL_FAILURE"

    event, opened = seed(connection, mutate=no_action)
    no_action_context = replace(
        opened,
        state=replace(opened.state, reason_code="TECHNICAL_FAILURE"),
        mode=ContextMode.NO_EMPLOYEE_ACTION,
        obligation=None,
    )
    with write_transaction(connection):
        connection.execute(
            "UPDATE claims SET reason_code='TECHNICAL_FAILURE' WHERE claim_id=?",
            (opened.state.anchor.claim_id,),
        )
        assert lookup(connection, event, no_action_context).context == no_action_context
    first = fixture_admission(
        connection,
        str(uuid4()),
        no_action_context,
        changes={"invoice_item_name": "Gym shoes"},
    )
    latest_id = str(uuid4())
    latest = fixture_admission(
        connection, latest_id, first, changes={"employee_justification": "For workouts"}
    )
    with write_transaction(connection):
        assert lookup(connection, latest_id, latest).context.consumption is None
    current = ClaimInput.model_validate(payload())
    for action in RevisionAction:
        result = assess_revision_action(
            context=no_action_context,
            action=action,
            current=current,
            candidate=ClaimInput.model_validate(payload(**FIELD_CHANGES)),
        )
        assert result.applicability is (
            Applicability.APPLICABLE
            if action is RevisionAction.ORDINARY_CORRECTION
            else Applicability.ACTION_NOT_ALLOWED
        )


def test_pure_assessment_rejects_mismatching_supplied_current_evidence():
    with pytest.raises(ValueError):
        assess_revision_action(
            context=open_context(),
            action=RevisionAction.UNCERTAIN_ITEM_RESPONSE,
            current=ClaimInput.model_validate(
                payload(invoice_item_name="Different evidence")
            ),
            candidate=ClaimInput.model_validate(payload()),
        )


@pytest.mark.parametrize(
    "before,after", [(True, 1), (0, True), (0, 2), (1, 1), (-1, 0)]
)
def test_consumption_counts_are_exact_once_and_within_individual_domain(before, after):
    with pytest.raises((TypeError, ValueError)):
        ResponseConsumption(open_context().obligation, "acceptance", before, after)


def fixture_reestablishment(
    connection,
    previous,
    *,
    predecessor,
    context_id=None,
    counters=None,
    carry_obligation=None,
):
    """Fixture-only outcome establishment, including a fresh semantic question."""
    event_id = str(uuid4())
    earlier = previous.obligation or previous.consumption.obligation
    anchor = replace(
        previous.state.anchor, state_version=previous.state.anchor.state_version + 1
    )
    question_id = (
        str(uuid4()) if earlier.action is RevisionAction.SEMANTIC_RESPONSE else None
    )
    obligation = carry_obligation or replace(
        earlier,
        context_id=event_id if context_id is None else context_id,
        origin_event_id=event_id,
        origin_anchor=anchor,
        question_event_id=question_id,
    )
    if carry_obligation is not None:
        question_id = carry_obligation.question_event_id
    context = RevisionContext(
        RevisionState(
            anchor,
            "SEMANTIC_CLARIFICATION" if question_id else "FIELD_CORRECTION",
            previous.state.counters if counters is None else counters,
            question_id,
        ),
        ContextMode.OPEN_EMPLOYEE_ACTION,
        obligation,
        None,
        predecessor,
        event_id,
    )
    with write_transaction(connection):
        if question_id and carry_obligation is None:
            connection.execute(
                """INSERT INTO claim_events (
                    event_id,claim_id,occurred_at,event_kind,evidence_version,
                    revision_id,details_json
                ) VALUES (?,?,?,?,?,?,?)""",
                (
                    question_id,
                    anchor.claim_id,
                    NOW.isoformat(),
                    SEMANTIC_QUESTION,
                    anchor.evidence_version,
                    anchor.revision_id,
                    json.dumps(
                        {
                            "format": "semantic-question",
                            "version": 1,
                            "question_revision": obligation.question_revision,
                            "text": obligation.question_text,
                            "category": dict(obligation.fields)[
                                "reimbursement_category"
                            ],
                            "evidence_anchor": asdict(anchor),
                        }
                    ),
                ),
            )
        connection.execute(
            """UPDATE claims SET state_version=?, reason_code=?,
                outstanding_question_event_id=?, uncertain_item_corrections=?,
                reliable_item_corrections=?, category_corrections=?,
                semantic_responses=? WHERE claim_id=?""",
            (
                anchor.state_version,
                context.state.reason_code,
                question_id,
                *(getattr(context.state.counters, name) for name in COUNTER_NAMES),
                anchor.claim_id,
            ),
        )
        insert_context_event(
            connection, event_id, context, from_status=previous.state.anchor.status
        )
    return event_id, context


@pytest.mark.parametrize(
    "reason", [RequestReason.J1_CATEGORY_MISMATCH, RequestReason.SEMANTIC_CLARIFICATION]
)
@pytest.mark.parametrize("reset_counter", [False, True])
def test_disconnected_establishment_cannot_bypass_consumed_history(
    connection, reason, reset_counter
):
    _, opened = seed(connection, reason)
    accepted = fixture_admission(connection, str(uuid4()), opened, consume=True)
    event_id, disconnected = fixture_reestablishment(
        connection,
        accepted,
        predecessor=None,
        context_id=None if reset_counter else opened.obligation.context_id,
        counters=RevisionCounters(0, 0, 0, 0) if reset_counter else None,
    )
    with write_transaction(connection):
        with pytest.raises(MalformedAdmissionContext):
            lookup(connection, event_id, disconnected)


@pytest.mark.parametrize(
    "reason", [RequestReason.J1_CATEGORY_MISMATCH, RequestReason.SEMANTIC_CLARIFICATION]
)
def test_establishment_cannot_skip_recognized_consumption(connection, reason):
    root_id, opened = seed(connection, reason)
    accepted = fixture_admission(connection, str(uuid4()), opened, consume=True)
    # The selected root has the same counts as this fabricated establishment,
    # hiding both the intervening consumption and the reused obligation identity.
    event_id, skipped = fixture_reestablishment(
        connection,
        accepted,
        predecessor=root_id,
        counters=opened.state.counters,
        carry_obligation=opened.obligation,
    )
    with write_transaction(connection):
        with pytest.raises(MalformedAdmissionContext):
            lookup(connection, event_id, skipped)


def test_establishment_cannot_skip_recognized_transition_without_counter_change(
    connection,
):
    root_id, opened = seed(connection, RequestReason.J1_CATEGORY_MISMATCH)
    carried = fixture_admission(
        connection, str(uuid4()), opened, changes={"requested_reimbursement": "900"}
    )
    event_id, skipped = fixture_reestablishment(
        connection, carried, predecessor=root_id
    )
    with write_transaction(connection):
        with pytest.raises(MalformedAdmissionContext):
            lookup(connection, event_id, skipped)


@pytest.mark.parametrize(
    "reason", [RequestReason.J1_CATEGORY_MISMATCH, RequestReason.SEMANTIC_CLARIFICATION]
)
def test_establishment_can_reanchor_after_consumption_with_a_new_identity(
    connection, reason
):
    _, opened = seed(connection, reason)
    accepted_id = str(uuid4())
    accepted = fixture_admission(connection, accepted_id, opened, consume=True)
    event_id, fresh = fixture_reestablishment(
        connection, accepted, predecessor=accepted_id
    )
    with write_transaction(connection):
        assert lookup(connection, event_id, fresh).context == fresh


@pytest.mark.parametrize("prior_context", [False, True])
def test_establishment_allows_legacy_state_gaps_without_skipping_context(
    connection, prior_context
):
    root_id, opened = seed(connection, RequestReason.J1_CATEGORY_MISMATCH)
    if not prior_context:
        # First establishment after legacy writes: use a separate claim whose
        # history has never contained a recognized context transition.
        with write_transaction(connection):
            claim = insert_initial_claim(
                connection,
                raw_input=payload(invoice_number="legacy-only"),
                submitted_at=NOW,
            )
            row = get_claim(connection, claim)
            connection.execute(
                "UPDATE claims SET status='NEED_INFO', reason_code='FIELD_CORRECTION', state_version=2 WHERE claim_id=?",
                (claim,),
            )
        opened = open_context(
            RequestReason.J1_CATEGORY_MISMATCH,
            claim=claim,
            revision=row["current_revision_id"],
            event="not-a-persisted-context",
        )
    with write_transaction(connection):
        changed = correct_claim(
            connection,
            claim_id=opened.state.anchor.claim_id,
            operation_id=str(uuid4()),
            action_kind="ORDINARY_CORRECTION",
            expected_status="NEED_INFO",
            expected_evidence_version=1,
            expected_state_version=2,
            raw_input=payload(invoice_number="legacy-reanchored"),
            occurred_at=NOW,
        )
        legacy_state = replace(
            opened.state,
            anchor=replace(
                opened.state.anchor,
                revision_id=changed.revision_id,
                evidence_version=changed.evidence_version_after,
                state_version=changed.state_version_after,
            ),
        )
    event_id, fresh = fixture_reestablishment(
        connection,
        replace(opened, state=legacy_state),
        predecessor=root_id if prior_context else None,
    )
    with write_transaction(connection):
        assert lookup(connection, event_id, fresh).context == fresh
        assert fresh.state.anchor.state_version == 4
