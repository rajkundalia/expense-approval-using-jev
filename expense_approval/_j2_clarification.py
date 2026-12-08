"""Approved deterministic purpose questions; no generation or authority issuance."""

from types import MappingProxyType

from expense_approval.claim_input import ReimbursementCategory

CATALOG_REVISION = "j2-purpose-clarification-v1"
QUESTIONS = MappingProxyType(
    {
        ReimbursementCategory.WELLNESS: "Please explain how this purchase supports your personal fitness or wellbeing.",
        ReimbursementCategory.SMARTPHONE: "Please explain who will use this smartphone handset and its intended use.",
        ReimbursementCategory.BROADBAND: "Please explain what internet service this charge covers and where it is used.",
        ReimbursementCategory.MOBILE_BILL: "Please explain what cellular service this charge covers and whether the claimed charge includes any separately charged extras.",
        ReimbursementCategory.BUSINESS_HOTEL: "Please explain the business purpose of your overnight stay and why the stay was necessary.",
        ReimbursementCategory.BUSINESS_TRANSPORT: "Please explain the business purpose of your journey and why the travel was necessary.",
    }
)


def question_text(category: ReimbursementCategory) -> str:
    if type(category) is not ReimbursementCategory:
        raise TypeError("Question category requires ReimbursementCategory.")
    return QUESTIONS[category]
