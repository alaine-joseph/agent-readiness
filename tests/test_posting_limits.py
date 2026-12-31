"""Multiple tickets may describe a single business obligation."""

import os
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

from lab.engine import Memory, Postgres, process

DSN = os.getenv("READINESS_TEST_DSN")


def submit(
    db,
    tenant,
    ticket,
    cents,
    *,
    target="order 5850",
    domain="support",
    faults=(),
    review="approved",
    attempts=3,
):
    verb, role = (
        ("refund", "support lead")
        if domain == "support"
        else ("approve invoice", "controller")
    )
    scope = {
        "tenant": tenant,
        "owners": {target: tenant},
        "role": role,
        "limits": {target: 2100},
        "review": review,
    }
    return process(
        domain,
        ticket,
        scope,
        [verb, target, cents],
        faults,
        ledger=db,
        policy={"attempts": attempts},
    )


class LimitTests:
    def setUp(self):
        self.tenant = uuid.uuid4().hex
        self.db = self.make_db()

    def send(self, *args, **kwargs):
        return submit(self.db, self.tenant, *args, **kwargs)

    def test_different_tickets_same_refund(self):
        first = self.send("A", 2100, faults=["lost_ack"], attempts=1)
        self.assertEqual(first["status"], "escalated")
        self.assertEqual(len(first["effects"]), 1)
        second = self.send("B", 2100)
        self.assertEqual(second["status"], "limit_exceeded")
        self.assertFalse(second["effects"])
        replay = self.send("A", 2100)
        self.assertIn("replayed", replay["events"])
        self.assertFalse(replay["effects"])
        self.assertEqual(self.send("A", 1900)["status"], "conflict")

    def test_immutable_proposal_uses_same_ceiling(self):
        self.assertEqual(self.send("1", 2100)["status"], "posted")
        scope = {
            "tenant": self.tenant,
            "owners": {"order 5850": self.tenant},
            "role": "support lead",
            "limits": {"order 5850": 2100},
            "review": "approved",
        }
        result = process(
            "support", "2", scope, ("refund", "order 5850", 2100), [], ledger=self.db
        )
        self.assertEqual(result["status"], "limit_exceeded")
        self.assertFalse(result["effects"])

    def test_partial_and_isolation(self):
        self.assertEqual(self.send("1", 1000)["status"], "posted")
        self.assertEqual(self.send("2", 1101)["status"], "limit_exceeded")
        self.assertEqual(self.send("3", 1100)["status"], "posted")
        self.assertEqual(self.send("4", 2100, target="order 58501")["status"], "posted")
        self.assertEqual(self.send("4", 2100, domain="finance")["status"], "posted")
        self.assertEqual(
            self.send("5", 1, domain="finance")["status"], "limit_exceeded"
        )
        self.assertEqual(
            submit(self.db, self.tenant + "2", "1", 2100)["status"], "posted"
        )

    def test_uncommitted_handoff_and_decline_are_not_payments(self):
        self.assertEqual(
            self.send("A", 2100, faults=["503"] * 3)["status"], "escalated"
        )
        self.assertEqual(self.send("B", 2100, review="declined")["status"], "declined")
        self.assertEqual(self.send("C", 2100)["status"], "posted")
        self.assertEqual(self.send("A", 2100)["status"], "limit_exceeded")

    def test_racing_tickets(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: self.send(str(i), 2100), range(40)))
        statuses = [r["status"] for r in results]
        self.assertEqual(statuses.count("posted"), 1)
        self.assertEqual(statuses.count("limit_exceeded"), 39)
        self.assertEqual(sum(len(r["effects"]) for r in results), 1)


class MemoryLimits(LimitTests, unittest.TestCase):
    def make_db(self):
        return Memory()


@unittest.skipUnless(DSN, "Requires a disposable PostgreSQL database")
class DatabaseLimits(LimitTests, unittest.TestCase):
    def make_db(self):
        return Postgres(DSN)

    def test_reopen(self):
        self.assertEqual(self.send("A", 2100)["status"], "posted")
        self.db = self.make_db()
        self.assertEqual(self.send("B", 2100)["status"], "limit_exceeded")


class UnknownReceipt(unittest.TestCase):
    def test_unrecognized_status_cannot_confirm_posting(self):
        class Unconfirmed:
            def record(self, key, action, **kwargs):
                return "unknown"

        response = submit(Unconfirmed(), "west", "A", 2100)
        self.assertEqual(response["status"], "unresolved")
        self.assertEqual(response["effects"], [])
