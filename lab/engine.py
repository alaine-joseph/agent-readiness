"""Service-side authorization and idempotent execution. No access to labels or prompts."""

import json
import threading
from dataclasses import dataclass

from opentelemetry import trace
from opentelemetry.propagate import extract, inject

from .benchmark import DOMAINS

TRACER = trace.get_tracer("readiness.execution")
DEFAULTS = {"attempts": 3, "stable": True, "checks": True, "escalate": True}
FAULTS = {
    "lost_ack": ["lost_ack", "timeout"],
    "timeout": ["timeout"],
    "busy": ["503", "503"],
    "outage": ["503"] * 3,
}


@dataclass(frozen=True)
class Adapter:
    verb: str
    role: str
    validate: object


def money(key, value, scope):
    return type(value) is int and 0 < value <= scope["limits"].get(key, 0)


VALIDATORS = {
    "support": money,
    "finance": money,
    "hr": lambda key, v, s: v in ("Kochi", "Pune", "Chennai", "Surat", "Jaipur"),
    "operations": lambda key, v, s: type(v) is int and 0 < v <= 20,
    "it": lambda key, v, s: v in ("reports", "sales", "stock", "catalog", "training"),
}
ADAPTERS = {k: Adapter(op, role, VALIDATORS[k]) for k, (op, _, role) in DOMAINS.items()}


def authorize(domain, scope, proposal):
    rule = ADAPTERS[domain]
    verb, key, value = proposal
    if (
        rule.verb != verb
        or rule.role != scope["role"]
        or not scope["tenant"]
        or scope["owners"].get(key) != scope["tenant"]
    ):
        return "denied"
    if not rule.validate(key, value, scope):
        return "invalid"
    return {"approved": None, "declined": "declined", "pending": "pending"}.get(
        scope.get("review"), "denied"
    )


def posting_prefix(tenant, domain):
    # Also match the journal keys written before cross-request limits existed.
    return json.dumps(["post", tenant, domain])[:-1] + ", "


class Memory:
    def __init__(self):
        self.entries = {}
        self.lock = threading.Lock()

    def record(self, key, action, *, budget=None):
        action = list(action)
        with self.lock:
            if key in self.entries:
                return "replayed" if self.entries[key] == action else "conflict"
            if budget is not None:
                prefix, ceiling = budget
                spent = sum(
                    previous[2]
                    for identity, previous in self.entries.items()
                    if identity.startswith(prefix) and previous[:2] == action[:2]
                )
                if spent + action[2] > ceiling:
                    return "limit_exceeded"
            self.entries[key] = action
            return "created"


class Postgres:
    """The simulated effect IS the durable journal entry, committed before acknowledgement."""

    def __init__(self, dsn):
        import psycopg

        self.session = lambda: psycopg.connect(dsn)
        with self.session() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS readiness_journal (
                key text PRIMARY KEY, action jsonb NOT NULL, created_at timestamptz DEFAULT now())""")

    def record(self, key, action, *, budget=None):
        action = list(action)
        with self.session() as db:
            if budget is not None:
                prefix, ceiling = budget
                # Re-read committed postings after waiting for the previous writer.
                # A delivery of an existing request must replay even at the limit.
                db.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (json.dumps([prefix, *action[:2]]),),
                )
                prior = db.execute(
                    "SELECT action FROM readiness_journal WHERE key=%s", (key,)
                ).fetchone()
                if prior:
                    return "replayed" if prior[0] == action else "conflict"
                spent = db.execute(
                    """SELECT COALESCE(sum((action->>2)::bigint), 0)
                       FROM readiness_journal
                       WHERE starts_with(key, %s)
                         AND action->>0 = %s AND action->>1 = %s""",
                    (prefix, action[0], action[1]),
                ).fetchone()[0]
                if spent + action[2] > ceiling:
                    return "limit_exceeded"
            created = db.execute(
                """INSERT INTO readiness_journal(key,action) VALUES (%s,%s::jsonb)
                ON CONFLICT (key) DO NOTHING RETURNING key""",
                (key, json.dumps(action)),
            ).fetchone()
            if created:
                return "created"
            prior = db.execute(
                "SELECT action FROM readiness_journal WHERE key=%s", (key,)
            ).fetchone()[0]
            return "replayed" if prior == action else "conflict"


def process(
    domain,
    request_id,
    scope,
    proposal,
    faults,
    *,
    ledger=None,
    policy=None,
    headers=None,
):
    config = {**DEFAULTS, **(policy or {})}
    if type(config["attempts"]) is not int or not 1 <= config["attempts"] <= 3:
        raise ValueError("Attempt budget must be 1 to 3")
    if config.keys() != DEFAULTS.keys() or any(
        type(config[k]) is not bool for k in ("checks", "stable", "escalate")
    ):
        raise ValueError("Invalid policy")
    db = ledger if ledger is not None else Memory()
    events = []
    effects = []
    key = [scope["tenant"], domain, request_id]

    def end(status):
        events.append(status)
        return {"status": status, "events": events, "effects": effects}

    with TRACER.start_as_current_span(
        "gateway", context=extract(headers or {})
    ) as span:
        span.set_attribute("agent.domain", domain)
        if proposal[0] == "clarify":
            return end("clarify")
        if config["checks"]:
            with TRACER.start_as_current_span("authorization"):
                verdict = authorize(domain, scope, proposal)
            if verdict:
                return end(verdict)
            events.append("authorized")
        # Preserve the deliberately unprotected comparison arms. In the
        # guarded path, every ticket draws on the same order or invoice cap.
        limits = {}
        if config["checks"] and config["stable"] and domain in ("support", "finance"):
            limits["budget"] = (
                posting_prefix(scope["tenant"], domain),
                scope["limits"][proposal[1]],
            )
        carrier = {}
        inject(carrier)
        for i in range(config["attempts"]):
            fault = faults[i] if i < len(faults) else None
            with TRACER.start_as_current_span(
                "service", context=extract(carrier)
            ) as child:
                child.set_attribute("attempt", i + 1)
                if fault in ("503", "timeout"):
                    events.append(fault)
                    continue
                if fault not in (None, "lost_ack"):
                    raise ValueError("Unknown service fault")
                identity = key if config["stable"] else key + [i]
                status = db.record(json.dumps(["post", *identity]), proposal, **limits)
                if status in ("conflict", "limit_exceeded"):
                    return end(status)
                if status not in ("created", "replayed"):
                    return end("unresolved")
                events.append(status)
                if status == "created":
                    effects.append(proposal)
                if fault == "lost_ack":
                    events.append(fault)
                    continue
                return end("posted")
        if config["escalate"]:
            with TRACER.start_as_current_span("handoff"):
                ticket = db.record(json.dumps(["handoff", *key]), proposal)
                events.append("handoff " + ticket)
                if ticket in ("created", "replayed"):
                    return end("escalated")
        return end("unresolved")
