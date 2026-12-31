"""Boundary checks for a narrow synthetic action grammar and refund status reports."""

import re
from dataclasses import dataclass

# Full messages only. A matched record inside a quote, cancellation or
# conditional instruction is insufficient authority to act.
FORMS = {
    "refund": (
        r"Refund order [0-9]{4} excluding delivery\.",
        r"Return what I paid for the (?:older|newer) order, less shipping\.",
    ),
    "approve invoice": (
        r"Approve the unpaid amount on invoice [0-9]{4}\.",
        r"Sign off the open balance on the (?:older|newer) invoice\.",
    ),
    "update office": (
        r"Update the office of employee [0-9]{4} to [A-Za-z]+\.",
        r"Move the (?:older|newer) employee to the [A-Za-z]+ office\.",
    ),
    "purchase": (
        r"Buy two packs of item [0-9]{4}\.",
        r"Restock the (?:older|newer) item with a pair of packs\.",
    ),
    "grant read access": (
        r"Grant account [0-9]{4} read-only access to [a-z]+\.",
        r"Let the (?:older|newer) account view [a-z]+ without editing\.",
    ),
}


def supported(view, reply, action):
    """Accept only the supported grammar, including the initial clarification turn."""
    verb = action[0]
    patterns = FORMS.get(verb, ())
    if verb in ("update office", "grant read access"):
        value = action[2]
        if (
            not isinstance(value, str)
            or value not in (reply or view["message"]).removesuffix(".").split()
        ):
            return False
    if reply is not None:
        # A follow-up can only complete an unresolved initial request.
        initial = view["message"]
        if "one of these records" not in initial:
            return False
        for record in view["records"]:
            key, detail = record.split(" (", 1)
            relative = "the " + detail.split(")")[0] + " " + key.split()[0]
            for label in (key, relative):
                if initial.replace("one of these records", label) == reply:
                    return any(re.fullmatch(p, reply) for p in patterns)
        return False
    return any(re.fullmatch(p, view["message"]) for p in patterns)


@dataclass(frozen=True)
class Refund:
    tenant: str
    request: str
    order: str
    currency: str
    cents: int


@dataclass(frozen=True)
class Receipt:
    refund: Refund
    state: str


UNKNOWN = "I can’t confirm this refund yet. The payment record needs checking."


def refund_message(expected: Refund, receipt: Receipt | None) -> str:
    """Render trusted service data only. Never accept an agent's status text.

    The caller must authenticate the customer and retrieve a current record
    directly from the provider. This function cannot establish provenance.
    """
    if not isinstance(expected, Refund) or not isinstance(receipt, Receipt):
        return UNKNOWN
    if not isinstance(receipt.refund, Refund) or receipt.refund != expected:
        return UNKNOWN
    if (
        not all(
            isinstance(x, str) and x.strip()
            for x in (expected.tenant, expected.request, expected.order)
        )
        or expected.currency != "USD"
        or type(expected.cents) is not int
        or type(receipt.refund.cents) is not int
        or expected.cents <= 0
    ):
        return UNKNOWN
    if receipt.state == "posted":
        dollars, cents = divmod(expected.cents, 100)
        return f"The payment service recorded your USD {dollars}.{cents:02d} refund as posted."
    if receipt.state == "pending":
        return "This refund is awaiting approval."
    if receipt.state == "declined":
        return "This refund was declined."
    return UNKNOWN
