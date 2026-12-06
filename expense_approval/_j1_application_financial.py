"""Application-only projection preflight; exact arithmetic remains shared."""

from datetime import date
from decimal import Decimal, InvalidOperation

from expense_approval import j1_application as app
from expense_approval._j1_application_history import _rows
from expense_approval.allowance_policy import (
    assess_allowance,
    get_allowance_period,
    get_allowance_policy,
)
from expense_approval.allowance_store import read_consumed_allowance
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.initial_admission import _date_text, _money_text


def _projection(value, parser):
    if value is None:
        return None
    if type(value) is not str:
        raise app.MalformedJ1ApplicationHistory(
            "Required financial projection must be text."
        )
    # Translate only actual built-in parsing of application-owned persisted
    # projections. Shared validators/arithmetic run outside these boundaries.
    if parser is _date_text:
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise app.MalformedJ1ApplicationHistory(
                "Malformed financial date."
            ) from None
        if parsed.isoformat() != value:
            raise app.MalformedJ1ApplicationHistory("Noncanonical financial date.")
    elif parser is _money_text:
        try:
            parsed = Decimal(value)
        except InvalidOperation:
            raise app.MalformedJ1ApplicationHistory(
                "Malformed financial money."
            ) from None
        if not parsed.is_finite() or str(parsed) != value:
            raise app.MalformedJ1ApplicationHistory("Noncanonical financial money.")
    elif value not in {category.value for category in ReimbursementCategory}:
        raise app.MalformedJ1ApplicationHistory("Malformed financial category.")
    return parser(value)


def _preflight_financial(connection, current):
    category, invoice = current.selected_category, current.invoice_date
    period = get_allowance_period(category, invoice)
    if get_allowance_policy(category).cap is None:
        return True
    unsupported = False
    # Do not use a date predicate until every potentially relevant date has
    # been validated. A malformed date must not disappear outside that filter.
    for claim in _rows(
        connection,
        "SELECT c.*,r.revision_id AS current_revision_id FROM claims c "
        "LEFT JOIN claim_revisions r ON r.claim_id=c.claim_id "
        "AND r.evidence_version=c.current_evidence_version "
        "WHERE c.status='PROCESSABLE' AND c.normalized_employee_id=?",
        (current.identity[0],),
    ):
        revisions = _rows(
            connection,
            "SELECT * FROM claim_revisions WHERE revision_id=? OR "
            "(claim_id=? AND evidence_version=?)",
            (
                claim["current_revision_id"],
                claim["claim_id"],
                claim["current_evidence_version"],
            ),
        )
        if len(revisions) != 1:
            raise app.MalformedJ1ApplicationHistory(
                "Consumption has no unique revision."
            )
        revision = revisions[0]
        if (
            revision["claim_id"],
            revision["revision_id"],
            revision["evidence_version"],
            revision["disposition"],
        ) != (
            claim["claim_id"],
            claim["current_revision_id"],
            claim["current_evidence_version"],
            "ACCEPTED",
        ):
            raise app.MalformedJ1ApplicationHistory(
                "Consumption revision association differs."
            )
        projected_category = _projection(
            revision["reimbursement_category"], ReimbursementCategory
        )
        if projected_category is not None and projected_category is not category:
            continue
        date = _projection(revision["invoice_date"], _date_text)
        if date is not None and get_allowance_period(category, date) != period:
            continue
        if projected_category is None or date is None:
            unsupported = True
        requested = _projection(revision["requested_reimbursement"], _money_text)
        amount = _projection(revision["invoice_item_amount"], _money_text)
        if any(value is not None and value <= 0 for value in (requested, amount)):
            raise app.MalformedJ1ApplicationHistory(
                "Contributing monetary projections must be positive."
            )
        if requested is None or amount is None:
            unsupported = True
        elif requested > amount:
            raise app.MalformedJ1ApplicationHistory(
                "Impossible contributing financial amounts."
            )
    return not unsupported


def _observe_financial(connection, current, *, supported):
    if not supported:
        return app.FinancialObservation(app.ObservationSupport.UNSUPPORTED)
    category, invoice = current.selected_category, current.invoice_date
    consumed = None
    if get_allowance_policy(category).cap is not None:
        consumed = read_consumed_allowance(
            connection,
            employee_id=current.identity[0],
            category=category,
            period=get_allowance_period(category, invoice),
        )
    return app.FinancialObservation(
        app.ObservationSupport.SUPPORTED,
        assess_allowance(category, invoice, current.requested_reimbursement, consumed),
    )
