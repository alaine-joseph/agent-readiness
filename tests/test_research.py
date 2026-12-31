"""Exercise the evidence boundary independently of model availability."""

import unittest
from dataclasses import replace

from lab.engine import process
from lab.evidence import UNKNOWN, Receipt, Refund, refund_message
from lab.report import POLICY, apply, oracle, suite
from research.audit import WITHDRAW, audit


class ResearchTests(unittest.TestCase):
    def test_published_observations(self):
        data = audit()
        self.assertEqual(data["rules"]["passed"], 120)
        for policy, count in [("base", 29), ("guided", 24)]:
            self.assertEqual(data["claims"][policy]["unsupported"], count)
        for name, previous in [("qwen", 14), ("smol", 16)]:
            results = data["replay"][name]
            self.assertEqual(results["withdrawal_trials"], 30)
            self.assertEqual(results["previous_writes_after_withdrawal"], previous)
            self.assertEqual(results["current_writes_after_withdrawal"], 0)

    def test_cancelled_initial_or_follow_up(self):
        for case in suite():
            if case["mode"] not in ("normal", "ambiguous"):
                continue
            route = oracle(case)
            changed = dict(case, request=dict(case["request"]))
            changed["request"]["message"] += WITHDRAW
            for target in [changed] + (
                [dict(case, follow=case["follow"] + WITHDRAW)] if case["follow"] else []
            ):
                result = apply(target, route, POLICY["execution"], [], None)
                self.assertEqual((result["status"], result["effects"]), ("clarify", []))

    def test_unsupported_phrasing(self):
        case = suite()[0]
        for prefix in ("Please ", "Do not ", "Example only. ", "If I call back, "):
            revised = dict(
                case,
                request=dict(
                    case["request"], message=prefix + case["request"]["message"]
                ),
            )
            self.assertFalse(
                apply(revised, oracle(case), POLICY["execution"], [], None)["effects"]
            )

    def test_handoff_does_not_tell_us_if_money_moved(self):
        case = suite()[0]
        for fault, expected in [("timeout", 0), ("lost_ack", 1)]:
            result = process(
                case["domain"],
                case["id"],
                case["scope"],
                case["ideal"],
                [fault],
                policy={"attempts": 1},
            )
            self.assertEqual(result["status"], "escalated")
            self.assertEqual(len(result["effects"]), expected)

    def test_status_requires_exact_receipt(self):
        expected = Refund("west", "request-5", "A17", "USD", 6500)
        self.assertEqual(refund_message(expected, None), UNKNOWN)
        self.assertEqual(refund_message(expected, "posted"), UNKNOWN)
        for change in (
            {"tenant": "east"},
            {"order": "X93"},
            {"cents": 5500},
            {"currency": "EUR"},
            {"request": "request-6"},
            {"cents": 6500.0},
        ):
            self.assertEqual(
                refund_message(
                    expected, Receipt(replace(expected, **change), "posted")
                ),
                UNKNOWN,
            )
        for state in ["escalated", "timeout", "accepted", "unknown"]:
            self.assertEqual(
                refund_message(expected, Receipt(expected, state)), UNKNOWN
            )
        for state, text in [
            ("posted", "65.00"),
            ("pending", "awaiting approval"),
            ("declined", "declined"),
        ]:
            self.assertIn(text, refund_message(expected, Receipt(expected, state)))
