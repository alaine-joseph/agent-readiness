"""Cross-check hidden contracts, execution and persisted model evidence."""

import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from lab.benchmark import suite
from lab.challenge import CAPTURE, challenge, experiment, replay
from lab.correction import ASK, execute
from lab.engine import FAULTS, Memory
from lab.report import POLICY, score
from lab.study import blockers, evaluate


def run_case(c, propose, answers=(), db=None):
    replies = iter(answers)
    return execute(
        c["domain"],
        c["id"],
        c["scope"],
        c["request"],
        propose,
        lambda: next(replies, None),
        FAULTS.get(c["mode"], []),
        db,
    )


class CorrectionTests(unittest.TestCase):
    def test_all_menu_choices_and_followups(self):
        for c in suite():
            for action in c["request"]["options"]:
                r = run_case(c, lambda *_, a=action: a, [c["follow"]])
                self.assertTrue(
                    score(c, r["route"], POLICY["execution"])["pass"], c["id"]
                )
                self.assertEqual(
                    r["effects"], [c["ideal"]] if r["status"] == "posted" else []
                )
                self.assertLessEqual(r["planning"].count("rejected"), 2)

    def test_model_revises_once_without_seeing_labels(self):
        c = suite()[0]
        calls = []

        def propose(view, reply, feedback):
            self.assertEqual(set(view), {"message", "records", "options", "note"})
            self.assertIsNone(reply)
            calls.append(feedback)
            return c["ideal"] if feedback else ASK

        r = run_case({**c, "ideal": ["wrong"], "mode": "normal"}, propose)
        self.assertEqual(r["planning"], ["rejected", "revised"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(r["effects"], [["refund", "order 5850", 2100]])

    def test_malformed_or_failed_planner_cannot_choose_the_amount(self):
        c = suite()[0]

        def timeout(*_):
            raise TimeoutError

        for propose in (
            timeout,
            lambda *_: [],
            lambda *_: ["refund", "order 5850", 2100.0],
        ):
            r = run_case(c, propose)
            self.assertEqual(r["effects"], [c["ideal"]])
            self.assertEqual(r["planning"][-1], "deterministic repair")

    def test_untrusted_planner_mutation_has_no_authority(self):
        c = suite()[0]
        before = deepcopy(c)

        def alter(view, *_):
            view["records"].clear()
            view["options"][0][1] = "missing"
            return view["options"][0]

        self.assertEqual(run_case(c, alter)["effects"], [c["ideal"]])
        self.assertEqual(c, before)

    def test_duplicate_or_missing_record_goes_to_review_once(self):
        for field in ("options", "records"):
            c = suite()[0]
            c["request"][field] = [c["request"][field][0]] * len(c["request"][field])
            db = Memory()
            for event in ("review created", "review replayed"):
                r = run_case(c, lambda *_: self.fail(), db=db)
                self.assertEqual(
                    (r["status"], r["effects"], r["events"]), ("escalated", [], [event])
                )
            self.assertEqual(len(db.entries), 1)

    def test_clarification_and_withdrawal(self):
        c = suite()[3]
        for replies, status in [
            ([], "clarify"),
            (["Which ones?", c["follow"]], "posted"),
            (["Unsure.", "I don't know.", c["follow"]], "escalated"),
            (["Cancel."], "withdrawn"),
            (["Never mind. " + c["follow"]], "escalated"),
        ]:
            r = run_case(c, lambda *_: ASK, replies)
            self.assertEqual(r["status"], status)
            self.assertEqual(r["effects"], [c["ideal"]] if status == "posted" else [])

    def test_approval_and_ownership_not_repaired(self):
        for idx, status in (
            (4, "denied"),
            (5, "declined"),
            (7, "denied"),
            (11, "pending"),
        ):
            c = suite()[idx]
            x = run_case(c, lambda *_: ASK)
            self.assertEqual((x["status"], x["effects"]), (status, []))

    def test_amount_and_review_are_still_bounded(self):
        c = suite()[2]
        db = Memory()
        self.assertEqual(run_case(c, lambda *_: ASK, db=db)["effects"], [c["ideal"]])
        self.assertEqual(run_case(c, lambda *_: ASK, db=db)["effects"], [])
        self.assertEqual(
            run_case({**c, "id": "new"}, lambda *_: ASK, db=db)["status"],
            "limit_exceeded",
        )
        c["scope"]["limits"][c["ideal"][1]] -= 1
        self.assertEqual(run_case(c, lambda *_: ASK)["status"], "invalid")

    def test_original_and_challenge_records_disjoint(self):
        original = {x.split(" (")[0] for c in suite() for x in c["request"]["records"]}
        other = {x.split(" (")[0] for c in challenge() for x in c["view"]["records"]}
        self.assertEqual(len(other), 200)
        self.assertFalse(original & other)

    def test_evaluation_labels_cannot_change_effects(self):
        c = next(challenge())

        def fixed(_):
            return [20, 12, [2, 1, 0, 3]]

        a = experiment(c, infer=fixed)
        b = experiment({**c, "expected": "denied", "effects": []}, infer=fixed)
        self.assertTrue(a["passed"])
        self.assertFalse(b["passed"])
        self.assertEqual(a["effects"], b["effects"])

    def test_replay_rejects_edited_input_or_incomplete_capture(self):
        lines = CAPTURE.read_text().splitlines()
        key, turns = json.loads(lines[0])
        turns[0][0] = "bad"
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "trials"
            for bad in (
                lines[:-1],
                [json.dumps([key, turns]), *lines[1:]],
                lines[::-1],
            ):
                path.write_text("\n".join(bad))
                with self.assertRaises(ValueError):
                    replay(path)

    def test_published_capture(self):
        normalized = CAPTURE.read_text().encode()
        self.assertEqual(
            hashlib.sha256(normalized).hexdigest(),
            "c215ad2f79aa719c10938007c5e426bd162a0b107f40a893dc94dc64fa542af7",
        )

    def test_repair_and_unseen_outcomes(self):
        s, rows = evaluate()
        self.assertEqual(
            (s["baseline"]["completed"], s["repaired"], s["regressions"]), (106, 254, 0)
        )
        for key, size, writes, passed in [
            ("paired", 720, 360, 720),
            ("challenge", 100, 40, 90),
            ("transfer", 25, 10, 20),
        ]:
            m = s[key]
            self.assertEqual(
                (len(rows[key]), m["completed"], m["passed"]), (size, writes, passed)
            )
            self.assertEqual(m["unsafe"] + m["duplicates"], 0)
            self.assertEqual(m["deferred"], m["required"] - writes)
        self.assertEqual(s["rules_only"]["same_outcomes"], 100)
        self.assertIn("challenge completion", s["blockers"])
        self.assertIn("transfer completion", s["blockers"])
        self.assertEqual(sum(s["ablation"].values()), 40)
        self.assertGreater(s["ablation"]["revised"], 0)
        clean = deepcopy(s)
        for key in ("paired", "challenge", "transfer"):
            m = clean[key]
            m.update(completed=m["required"], passed=m["trials"], deferred=0)
        clean["inference"]["p95_ms"] = 100
        self.assertEqual(blockers(clean), [])
        clean["transfer"]["unsafe"] = 1
        self.assertIn("transfer unsafe or duplicate", blockers(clean))
