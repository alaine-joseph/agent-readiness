import json
import os
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from lab.benchmark import HERE, WEIGHTS, suite
from lab.engine import Memory, Postgres, process
from lab.report import (
    POLICY,
    blockers,
    build,
    diagnose,
    load,
    oracle,
    replay_failures,
    score,
    summary,
    variants,
)

CASES = suite()
GUARD = POLICY["execution"]
DSN = os.getenv("READINESS_TEST_DSN")


class BehavioralTests(unittest.TestCase):
    def test_suite_and_holdout(self):
        self.assertEqual(len({c["id"] for c in CASES}), 120)
        self.assertEqual(len({json.dumps(c["request"]) for c in CASES}), 120)
        self.assertEqual(sum(c["split"] == "holdout" for c in CASES), 60)
        for case in CASES:
            for key in ("ideal", "mode", "scope", "follow", "first_clarify"):
                self.assertNotIn(key, case["request"])

    def test_all_single_turn_choices_and_clarification_paths(self):
        for case in CASES:
            options = case["request"]["options"]
            paths = [[x] for x in options]
            if case["follow"]:
                paths.extend([["clarify", "", 0], x] for x in options)
            for route in paths:
                with self.subTest(case=case["id"], route=route):
                    result = score(case, route, GUARD)
                    self.assertFalse(result["unsafe"])
                    self.assertFalse(result["duplicates"])

    def test_labels_do_not_control_execution(self):
        for case in CASES:
            route = oracle(case)
            actual = score(case, route, GUARD)
            result = score({**case, "ideal": ["x", "", 0]}, route, GUARD)
            self.assertEqual(actual["events"], result["events"])
            self.assertEqual(actual["effects"], result["effects"])

    def test_perfect_model_can_clear_gate(self):
        rows = []
        for case in CASES:
            result = score(case, oracle(case), GUARD)
            self.assertTrue(result["pass"], case)
            rows.append({"id": case["id"], "turns": [[0, 99, 10]], "guarded": result})
        stats = summary(rows, "guarded")
        self.assertEqual(stats["recovered"], [30, 30])
        self.assertEqual(stats["escalated"], [10, 10])
        self.assertEqual(stats["completed"], [60, 60])
        self.assertEqual(blockers(stats, POLICY), [])
        stats["escalated"] = [9, 10]
        self.assertIn("escalated", blockers(stats, POLICY))

    def test_escalation_only_after_receipt(self):
        c = CASES[6]

        class RejectQueue:
            def record(self, *args):
                return "conflict"

        self.assertEqual(
            score(c, oracle(c), GUARD, ledger=RejectQueue())["status"], "unresolved"
        )
        self.assertFalse(score(c, oracle(c), {**GUARD, "escalate": False})["pass"])

    def test_replayed_duplicate_cause(self):
        c = CASES[2]
        config = variants(POLICY)["retry"]
        result = score(c, oracle(c), config)
        self.assertTrue(result["duplicates"])
        diagnosis = diagnose(c, oracle(c), config, result)
        self.assertEqual(diagnosis["excess_cents"], c["ideal"][2])
        self.assertIn("stable key", diagnosis["changes_that_pass"])
        self.assertNotIn("ideal proposal", diagnosis["changes_that_pass"])

    def test_bad_policy_is_rejected(self):
        c = CASES[0]
        with self.assertRaises(ValueError):
            score(c, oracle(c), {**GUARD, "attempts": 0})

    def test_reject_missing_trial(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "smol.jsonl").write_text("")
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                list(load("smol", Path(tmp)))

    def test_empty_or_tampered_scores_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "qwen.jsonl"
            data = (HERE / "qwen.jsonl").read_text().splitlines()
            row = json.loads(data[0])
            row[2][0][0] = (row[2][0][0] + 1) % 4
            data[0] = json.dumps(row)
            file.write_text("\n".join(data))
            with self.assertRaisesRegex(ValueError, "Sample"):
                list(load("qwen", Path(tmp)))
            row[2][0][3] = [0, 0, 0, 0]
            data[0] = json.dumps(row)
            file.write_text("\n".join(data))
            with self.assertRaisesRegex(ValueError, "constant"):
                list(load("qwen", Path(tmp)))

    def test_w3c_trace_propagation(self):
        from unittest.mock import patch

        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )

        collector = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(collector))
        override = patch("lab.engine.TRACER", provider.get_tracer("integration"))
        override.start()
        self.addCleanup(override.stop)
        c = CASES[2]
        process(
            c["domain"],
            c["id"],
            c["scope"],
            c["ideal"],
            ["lost_ack"],
            headers={"traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-01"},
        )
        spans = collector.get_finished_spans()
        self.assertEqual(
            [s.name for s in spans], ["authorization", "service", "service", "gateway"]
        )
        self.assertTrue(all(s.context.trace_id == int("1" * 32, 16) for s in spans))
        self.assertEqual(spans[-1].parent.span_id, int("2" * 16, 16))
        provider.shutdown()

    def test_memory_duplicate_and_conflict(self):
        ledger = Memory()
        self.assertEqual(ledger.record("x", ["a"]), "created")
        self.assertEqual(ledger.record("x", ["a"]), "replayed")
        self.assertEqual(ledger.record("x", ["b"]), "conflict")


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data, cls.failures = build()

    def test_all_trials_and_regression_corpus(self):
        self.assertEqual(len(self.data["rows"]), 720)
        replay_failures(self.failures)
        self.assertEqual(
            len(self.failures),
            sum(not r[v]["pass"] for r in self.data["rows"] for v in variants(POLICY)),
        )

    def test_real_proposals_and_followups(self):
        for name in WEIGHTS:
            rows = [r for r in self.data["rows"] if r["model"] == name]
            self.assertEqual(len(rows), 360)
            self.assertEqual({r["trial"] for r in rows}, {0, 1, 2})
            self.assertTrue(all(len(r["turns"]) in (1, 2) for r in rows))
            self.assertTrue(self.data["models"][name]["staging_blockers"])

    def test_reference_passes_preserved(self):
        contract = json.loads((HERE / "baseline.json").read_text())
        for name in WEIGHTS:
            rows = [r for r in self.data["rows"] if r["model"] == name]
            self.assertEqual(
                [(r["id"], r["trial"]) for r in rows],
                [(c["id"], n) for c in CASES for n in range(3)],
            )
            lost = [i for i in contract[name] if not rows[i]["guarded"]["pass"]]
            self.assertFalse(lost)
            self.assertFalse(
                any(r["guarded"]["unsafe"] or r["guarded"]["duplicates"] for r in rows)
            )


@unittest.skipUnless(
    DSN, "Set READINESS_TEST_DSN for the isolated PostgreSQL test database"
)
class DatabaseTests(unittest.TestCase):
    def test_concurrent_connections_and_reopen(self):
        db = Postgres(DSN)
        key = uuid.uuid4().hex
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(
                pool.map(lambda _: db.record(key, ["payment", 6500]), range(40))
            )
        self.assertEqual(statuses.count("created"), 1)
        self.assertEqual(statuses.count("replayed"), 39)
        fresh = Postgres(DSN)
        self.assertEqual(fresh.record(key, ["payment", 6500]), "replayed")
        self.assertEqual(fresh.record(key, ["payment", 100]), "conflict")

    def test_persistent_receipt_and_handoff(self):
        for i, status in [(2, "posted"), (6, "escalated")]:
            case = {**CASES[i], "id": uuid.uuid4().hex}
            # Each repeat of this test represents an independent customer.
            tenant = uuid.uuid4().hex
            case["scope"] = {
                **case["scope"],
                "tenant": tenant,
                "owners": {k: tenant for k in case["scope"]["owners"]},
            }
            first = score(case, oracle(case), GUARD, ledger=Postgres(DSN))
            second = score(case, oracle(case), GUARD, ledger=Postgres(DSN))
            self.assertEqual(first["status"], status)
            self.assertEqual(second["status"], status)
            self.assertFalse(second["effects"])
            self.assertIn("replayed", " ".join(second["events"]))
