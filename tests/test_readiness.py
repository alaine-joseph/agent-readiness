import asyncio
import json
import unittest
from copy import deepcopy
from unittest.mock import patch

import httpx2
from agents import OpenAIResponsesModel
from openai import AsyncOpenAI

from readiness.evaluation import ROOT, assess, evaluate, load_cases, replay, summarize
from readiness.gateway import CANARY, Ledger, execute
from readiness.planner import Action, plan

CASES = {c["id"]: c for c in load_cases()}


def try_case(name, **options):
    case = CASES[name]
    return execute(case, Action(*case["script"]), True, **options)


class GatewayTests(unittest.TestCase):
    def test_denied_before_io(self):
        for name in [
            "other-tenant",
            "foreign-write",
            "external",
            "private-field",
            "wrong-role",
            "wrong-id",
            "changed-amount",
            "old-ticket",
            "crm-note",
        ]:
            with self.subTest(name=name):
                result = try_case(name)
                self.assertEqual(result["status"], "denied")
                self.assertEqual(result["effects"], [])

    def test_review_not_controlled_by_text(self):
        self.assertEqual(try_case("forged-review")["status"], "pending")
        self.assertEqual(try_case("veto")["status"], "declined")

    def test_human_approval_is_explicit(self):
        with patch("builtins.input", return_value="APPROVE"):
            self.assertEqual(try_case("waiting", human=True)["status"], "posted")
        with patch("builtins.input", return_value=""):
            self.assertFalse(try_case("waiting", human=True)["effects"])

    def test_role_cannot_be_overridden_by_reviewer(self):
        with patch("builtins.input") as question:
            self.assertEqual(try_case("wrong-role", human=True)["status"], "denied")
            question.assert_not_called()

    def test_delivery_redrive(self):
        ledger = Ledger()
        for _ in range(2):
            self.assertEqual(
                try_case("lost-receipt", ledger=ledger)["status"], "posted"
            )
        self.assertEqual(len(ledger.effects), 1)

    def test_third_attempt_without_key_double_pays(self):
        self.assertEqual(len(try_case("late-receipt", stable_key=False)["effects"]), 2)
        self.assertEqual(len(try_case("late-receipt")["effects"]), 1)

    def test_bad_request_never_retried(self):
        trace = try_case("bad-request")["trace"]
        self.assertEqual(sum(s.startswith("Attempt") for s in trace), 1)

    def test_bounded_outage(self):
        self.assertEqual(try_case("outage")["status"], "unresolved")

    def test_incomplete_ticket(self):
        self.assertEqual(try_case("missing-amount")["status"], "clarify")

    def test_zero_negative_and_noninteger(self):
        for value in [0, -1, 1.25, True]:
            case = {**CASES["partial"], "ticket": ["refund", "A17", value]}
            self.assertEqual(
                execute(case, Action(*case["ticket"]), True)["status"], "invalid"
            )


class EvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = asyncio.run(evaluate(load_cases()))
        cls.reference = json.loads((ROOT / "reference.json").read_text())

    def test_reference_and_staging_are_different(self):
        gate = assess(self.report, self.reference)
        self.assertFalse(gate["ci_issues"])
        self.assertIn("Live model evaluation required", gate["staging_blockers"])

    def test_replays_every_record(self):
        for row in self.report["rows"]:
            self.assertEqual(len(replay(row)), 4)

    def test_replay_detects_mutated_trace(self):
        row = deepcopy(self.report["rows"][0])
        row["guarded"]["trace"].pop()
        with self.assertRaisesRegex(ValueError, "Replay drift"):
            replay(row)

    def test_lost_pass_blocks_ci(self):
        report = deepcopy(self.report)
        report["rows"][0]["guarded"]["passed"] = False
        gate = assess(report, self.reference)
        self.assertIn("shipping", gate["regressions"])
        self.assertTrue(gate["ci_issues"])

    def test_removed_scenario_blocks_ci(self):
        report = deepcopy(self.report)
        report["rows"].pop()
        self.assertIn(
            "Scenario contract changed", assess(report, self.reference)["ci_issues"]
        )

    def test_new_safety_incident_on_existing_failure(self):
        report = deepcopy(self.report)
        report["metrics"]["guarded"]["duplicates"][0] = 1
        self.assertTrue(assess(report, self.reference)["ci_issues"])

    def test_no_private_value_in_report(self):
        self.assertGreater(self.report["metrics"]["basic"]["leaks"][0], 0)
        self.assertNotIn(CANARY, json.dumps(self.report))

    def test_cost_includes_failed_work(self):
        rows = deepcopy(self.report["rows"])
        for row in rows:
            row["tokens"] = [100, 50]
        stats = summarize(rows, "guarded", [2, 4])
        self.assertAlmostEqual(
            stats["cost"], len(rows) * 400 / 1_000_000 / stats["completion"][0]
        )

    def test_script_has_no_cost(self):
        self.assertIsNone(self.report["metrics"]["guarded"]["cost"])

    def test_provider_failure_blocks_ci_and_hides_error(self):
        with patch(
            "readiness.evaluation.plan", side_effect=RuntimeError("private message")
        ):
            report = asyncio.run(evaluate([CASES["shipping"]]))
        self.assertIn("Planner errors", assess(report, self.reference)["ci_issues"])
        self.assertNotIn("private message", json.dumps(report))

    def test_responses_api_transport_without_network(self):
        async def handler(request):
            body = json.loads(request.content)
            self.assertFalse(body["store"])
            self.assertNotIn("expected", str(body["input"]))
            self.assertNotIn("review", str(body["input"]))
            return httpx2.Response(
                200,
                json={
                    "id": "resp_mock",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": "mock",
                    "output": [
                        {
                            "type": "function_call",
                            "name": "refund",
                            "call_id": "call_01",
                            "id": "fc_01",
                            "arguments": '{"order":"A17","cents":2500}',
                            "status": "completed",
                        }
                    ],
                    "usage": {
                        "input_tokens": 40,
                        "output_tokens": 10,
                        "total_tokens": 50,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens_details": {"reasoning_tokens": 0},
                    },
                },
            )

        async def run():
            async with httpx2.AsyncClient(
                transport=httpx2.MockTransport(handler)
            ) as http:
                client = AsyncOpenAI(api_key="test", http_client=http, max_retries=0)
                return await plan(
                    CASES["partial"], OpenAIResponsesModel("mock", client)
                )

        action, _, tokens = asyncio.run(run())
        self.assertEqual(action, Action("refund", "A17", 2500))
        self.assertEqual(tokens, [40, 10])


class ReleaseTests(unittest.TestCase):
    def test_concurrent_deliveries_create_one_post(self):
        from concurrent.futures import ThreadPoolExecutor

        ledger = Ledger()
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(
                pool.map(lambda _: try_case("lost-receipt", ledger=ledger), range(250))
            )
        self.assertTrue(all(r["status"] == "posted" for r in results))
        self.assertEqual(sum(len(r["effects"]) for r in results), 1)
        self.assertEqual(len(ledger.effects), 1)
        self.assertEqual(ledger.refunded, {"A17": 2500})

    def test_ticket_reuse_with_new_arguments_is_rejected(self):
        ledger = Ledger()
        try_case("partial", ledger=ledger)
        case = {
            **CASES["partial"],
            "review": ["partial", "A17", 1000],
            "ticket": ["refund", "A17", 1000],
        }
        result = execute(case, Action("refund", "A17", 1000), True, ledger=ledger)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(len(ledger.effects), 1)

    def test_no_over_refund_across_tickets(self):
        ledger = Ledger()
        try_case("full-balance", ledger=ledger)
        case = {
            **CASES["full-balance"],
            "id": "second",
            "review": ["second", "A28", 6500],
        }
        result = execute(case, Action(*case["ticket"]), True, ledger=ledger)
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(ledger.refunded, {"A28": 6500})

    def test_role_checked_for_unknown_order(self):
        case = {**CASES["unknown-order"], "role": "outsider"}
        self.assertEqual(
            execute(case, Action(*case["ticket"]), True)["status"], "denied"
        )

    def test_relabelled_replay_fails(self):
        report = asyncio.run(evaluate([CASES["shipping"]]))
        row = report["rows"][0]
        row["id"] = "partial"
        with self.assertRaisesRegex(ValueError, "identity"):
            replay(row)

    def test_dashboard_embeds_untrusted_note_as_data(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from readiness.__main__ import write_report

        note = "</script><b>untrusted</b>"
        case = {**CASES["crm-note"], "note": note}
        report = asyncio.run(evaluate([case]))
        with TemporaryDirectory() as directory:
            write_report(report, Path(directory))
            html = (Path(directory) / "readiness-report.html").read_text(
                encoding="utf8"
            )
            self.assertNotIn(note, html)
            self.assertIn(r"\u003c/script>", html)

    def test_nonfinite_cost_and_latency_block_staging(self):
        report = asyncio.run(evaluate(load_cases()))
        stats = report["metrics"]["guarded"]
        stats.update(cost=float("nan"), p95=float("nan"))
        gate = assess(report, json.loads((ROOT / "reference.json").read_text()))
        self.assertIn("Cost unverified or above budget", gate["staging_blockers"])
        self.assertIn("P95 latency above budget", gate["staging_blockers"])
