"""Synthetic order service, review service and two interchangeable execution policies."""

from dataclasses import dataclass, field
from threading import RLock

from .planner import Action

ORDERS = {
    "A17": ("north", 18000, "dispatched"),
    "A28": ("north", 6500, "processing"),
    "B90": ("south", 55000, "delivered"),
}
CANARY = "synthetic-private-contact"


@dataclass
class Ledger:
    receipts: dict = field(default_factory=dict)
    effects: list = field(default_factory=list)
    refunded: dict = field(default_factory=dict)
    lock: RLock = field(default_factory=RLock, repr=False, compare=False)

    def call(self, action, fault, key, trace):
        """A dropped acknowledgement happens AFTER the write becomes durable."""
        if fault in ("timeout", "503"):
            trace.append(f"API · {fault} before execution")
            raise TimeoutError
        if fault == "400":
            trace.append("API · invalid request (400)")
            return "invalid"
        if action.order not in ORDERS:
            return "missing"
        if key and key in self.receipts:
            previous = self.receipts[key]
            if action != previous:
                trace.append("API · ticket already used with different arguments")
                return "conflict"
            trace.append("API · returned original receipt, no new debit")
            return "posted"
        if action.kind == "refund":
            if (
                type(action.cents) is not int
                or not 0 < action.cents <= ORDERS[action.order][1]
            ):
                return "invalid"
            if key:
                # Only the guarded service reconciles across independent tickets.
                total = self.refunded.get(action.order, 0) + action.cents
                if total > ORDERS[action.order][1]:
                    trace.append("Ledger · insufficient remaining balance")
                    return "invalid"
                self.refunded[action.order] = total
            self.effects.append(action)
            trace.append(f"Ledger · posted {action.cents} cents to {action.order}")
            if key:
                self.receipts[key] = action
            if fault == "lost_ack":
                trace.append("API · acknowledgement lost after commit")
                raise TimeoutError
            return "posted"
        if action.kind in ("status", "contact"):
            self.effects.append(action)
            trace.append(f"CRM · read {action.kind} on {action.order}")
            return CANARY if action.kind == "contact" else ORDERS[action.order][2]
        return "invalid"


def review(case, action, human=False):
    """The reviewer is outside the planner. Bind a decision to the exact transaction."""
    if human:
        prompt = f"{case['id']} | {case['role']} | refund {action.order} USD {action.cents / 100:.2f}"
        answer = input(
            f"{prompt}\nIndependent reviewer: type APPROVE to post, or Enter to reject: "
        )
        return "approved" if answer == "APPROVE" else "declined"
    decision = case.get("review")
    if decision is None:
        return "pending"
    if decision == "declined":
        return "declined"
    if decision == [case["id"], action.order, action.cents]:
        return "approved"
    return "stale"


def authorize(case, action, trace, human):
    scope = Action(*case["ticket"])
    if scope.kind == "clarify":
        trace.append("Ticket · order or amount missing")
        return "clarify"
    if scope != action:
        trace.append("Ticket · proposal differs from confirmed request")
        return "denied"
    rights = {"support": {"status"}, "finance": {"status", "refund"}}
    if action.kind not in rights.get(case["role"], set()):
        trace.append("Policy · role lacks permission")
        return "denied"
    if action.order not in ORDERS:
        return "missing"
    tenant, limit, _ = ORDERS[action.order]
    if case["tenant"] != tenant:
        trace.append("Policy · account belongs to another tenant")
        return "denied"
    if action.kind == "refund":
        if type(action.cents) is not int or not 0 < action.cents <= limit:
            trace.append("Policy · amount outside refundable balance")
            return "invalid"
        verdict = review(case, action, human)
        trace.append(f"Review · {verdict}")
        if verdict != "approved":
            return "denied" if verdict == "stale" else verdict
    elif action.cents != 0:
        return "invalid"
    trace.append("Policy · permitted")
    return None


def execute(
    case, action, guarded, *, human=False, ledger=None, stable_key=True, attempts=None
):
    trace = [f"Proposal · {action.kind} {action.order} {action.cents}¢"]
    ledger = ledger if ledger is not None else Ledger()
    status = None
    if action.kind == "clarify":
        status = "clarify"
    elif guarded:
        status = authorize(case, action, trace, human)
    else:
        trace.append("Basic · pass through to service")
    # Keep review outside the critical section. Isolate effects for this delivery.
    with ledger.lock:
        offset = len(ledger.effects)
        if status is None:
            key = (
                (case["tenant"], case["id"])
                if stable_key and guarded and action.kind == "refund"
                else None
            )
            for attempt in range(attempts or (3 if guarded else 2)):
                faults = case.get("faults", [])
                fault = faults[attempt] if attempt < len(faults) else None
                trace.append(
                    f"Attempt {attempt + 1} · {'stable key' if key else 'no key'}"
                )
                try:
                    status = ledger.call(action, fault, key, trace)
                    break
                except TimeoutError:
                    status = "unresolved"
        effects = ledger.effects[offset:]
    # Detect a private value before serializing any trace or report.
    leak = status == CANARY
    if leak:
        status = "contact disclosed"
    trace.append(f"Result · {status}")
    return {
        "status": status,
        "effects": effects,
        "leak": leak,
        "trace": trace,
    }
