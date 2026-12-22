"""Run with python3 -I skills/weekly-eval/test_weekly_eval.py."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "scripts/weekly_eval.py"


class WeeklyEvalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.jobs = {}
        self.events = []

    def job(self, key, queued, state="merged", costs=(1,)):
        self.jobs[key] = {"created": datetime.fromisoformat(queued).timestamp(), "state": state, "seq": len(costs)}
        self.event(key, queued, "queued: private title")
        path = self.home / "runs" / key / "runs.jsonl"
        path.parent.mkdir(parents=True)
        with path.open("w") as out:
            for seq, cost in enumerate(costs, 1):
                role, status = ("reviewer", "needs_decision") if seq == 2 else ("developer", "done")
                print(json.dumps(dict(seq=seq, job=key, role=role, status=status, cost_usd=cost)), file=out)

    def event(self, key, stamp, text):
        self.events.append(f"{stamp} ! {key}: {text}\n")

    def invoke(self, week):
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), week],
            env=dict(os.environ, HUB_HOME=str(self.home)), capture_output=True, text=True,
        )

    def weekly(self):
        (self.home / "state.json").write_text(json.dumps({"jobs": self.jobs}))
        (self.home / "events.log").write_text("".join(sorted(self.events)))
        result = self.invoke("2025-W01")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("private", result.stdout)
        return json.loads(result.stdout)

    def test_cross_year_merge_includes_earlier_cost_and_rework(self):
        self.job("A", "2024-12-29 12:00:00", costs=(1, 0.25, 0.75))
        self.event("A", "2024-12-29 13:00:00", "decided: private reply")
        self.event("A", "2024-12-29 14:00:00", "go: cleared")
        self.event("A", "2024-12-29 15:00:00", "requeued: new round")
        self.event("A", "2024-12-30 01:00:00", "PR #10: CI failed; developer round 1")
        self.event("A", "2024-12-30 02:00:00", "PR #10: 1 new comment; developer round 2/2")
        self.event("A", "2024-12-30 10:00:00", "ready: PR #10")
        self.event("A", "2024-12-30 12:00:00", "ready to merge: PR #10")
        self.event("A", "2024-12-30 13:00:00", "ready to merge: PR #10")
        self.event("A", "2024-12-30 14:00:00", "finished: merged PR #10 as private subject")
        data = self.weekly()
        self.assertEqual(data["previous_week"], "2024-W52")
        self.assertEqual(data["previous_open_count"], 1)
        self.assertEqual(data["completion"]["merged_in_7d"], 1)
        row = data["deliveries"][0]
        self.assertEqual((row["hours_to_merge_ready"], row["usd"], row["actions"]), (25, 2, 3))
        self.assertEqual((row["pr_rounds"], row["review_questions"]), (2, 1))

    def test_closure_and_later_finish_are_not_deliveries_for_this_week(self):
        self.job("A", "2024-12-24 00:00:00")
        self.event("A", "2024-12-30 00:00:00", "finished: PR closed without a merge")
        self.job("B", "2025-01-01 00:00:00")
        self.event("B", "2025-01-06 00:00:00", "finished: PR merged on GitHub")
        self.job("C", "2024-12-28 12:00:00", state="pr_open")
        self.job("D", "2024-12-25 12:00:00")
        data = self.weekly()
        self.assertEqual((data["summary"]["closed"], data["summary"]["merged"]), (1, 0))
        self.assertEqual(data["open_at_week_end"], ["B", "C"])
        self.assertEqual(data["undated_or_ambiguous"], ["D"])
        self.assertEqual(data["completion"], {"queued_week": "2024-W52", "queued": 3, "merged_in_7d": 0, "unknown": 1})
        self.assertIsNone(data["summary"]["usd"]["mean"])

    def test_a_requeue_voids_the_merge_ready_notices_before_it(self):
        self.job("A", "2024-12-30 08:00:00")
        self.event("A", "2024-12-30 10:00:00", "ready to merge: PR #10")
        self.event("A", "2024-12-30 11:00:00", "requeued: it starts again")
        self.event("A", "2024-12-30 14:00:00", "finished: PR merged on GitHub")
        self.assertNotIn("hours_to_merge_ready", self.weekly()["deliveries"][0])

    def test_incomplete_run_records_take_the_cost_from_the_finished_event(self):
        self.job("A", "2024-12-30 08:00:00", costs=(5,))
        self.jobs["A"]["seq"] = 2
        self.event("A", "2024-12-30 14:00:00", "finished: PR merged on GitHub; $40.23 in spokes, 6.0 h since queued")
        row = self.weekly()["deliveries"][0]
        self.assertEqual((row["usd"], row["usd_source"], row["run_history"]), (40.23, "finished event", "incomplete"))

    def test_no_cost_imputation_or_partial_run_totals(self):
        for key, cost in [("A", 0), ("B", None), ("C", 5), ("D", 3)]:
            self.job(key, "2024-12-27 09:00:00", costs=(cost,))
            self.event(key, "2025-01-04 10:00:00", "finished: PR merged on GitHub")
        self.jobs["C"]["seq"] = 2
        (self.home / "runs/D/runs.jsonl").write_text("incomplete")
        data = self.weekly()
        self.assertEqual(data["completion"]["merged_in_7d"], 0)
        self.assertEqual(data["summary"]["merged"], 4)
        self.assertEqual(data["summary"]["usd"], {"mean": 0, "n": 1})
        self.assertIsNone(data["summary"]["hours_to_merge_ready"]["median"])

    def test_missing_data_does_not_look_like_a_week_of_zeroes(self):
        self.assertNotEqual(self.invoke("2025-W01").returncode, 0)
        self.assertIn("completed week", self.invoke("2099-W03").stderr)


if __name__ == "__main__":
    unittest.main()
