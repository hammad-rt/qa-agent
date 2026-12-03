"""Tracker interface: id routing, run folder names with Jira keys, Redmine unchanged behind the protocol."""
import json
import tempfile
import unittest
from pathlib import Path

from agent_tester.models import TestPlan
from agent_tester.preflight.redmine import Redmine
from agent_tester.preflight.tracker import Tracker, parse_task_ref, task_of_run, tracker_of


class Routing(unittest.TestCase):
    def test_digits_go_to_redmine_keys_to_jira(self):
        self.assertEqual(parse_task_ref("186160"), ("redmine", 186160))
        self.assertEqual(parse_task_ref("#42"), ("redmine", 42))
        self.assertEqual(parse_task_ref("proj-123"), ("jira", "PROJ-123"))
        self.assertEqual(parse_task_ref("AB2_X-7"), ("jira", "AB2_X-7"))

    def test_flag_forces_and_rejects_wrong_shape(self):
        self.assertEqual(parse_task_ref("12", "redmine"), ("redmine", 12))
        with self.assertRaises(ValueError):
            parse_task_ref("PROJ-1", "redmine")
        with self.assertRaises(ValueError):
            parse_task_ref("12", "jira")
        with self.assertRaises(ValueError):
            parse_task_ref("hello")
        with self.assertRaises(ValueError):
            parse_task_ref("1", "gitlab")

    def test_tracker_of_stored_ids(self):
        self.assertEqual(tracker_of(7), "redmine")
        self.assertEqual(tracker_of("PROJ-7"), "jira")


class RunFolders(unittest.TestCase):
    def test_task_of_run(self):
        self.assertEqual(task_of_run("186160-20261203-145140"), "186160")
        self.assertEqual(task_of_run("PROJ-123-20261203-145140"), "PROJ-123")
        self.assertEqual(task_of_run("odd"), "odd")

    def test_web_summary_reads_jira_folder(self):
        from agent_tester.web import server
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "PROJ-9-20261203-101010"
            d.mkdir()
            (d / "state.json").write_text(json.dumps({"status": "paused"}))
            self.assertEqual(server.run_summary(d)["task"], "PROJ-9")


class Models(unittest.TestCase):
    def test_plan_keeps_int_and_accepts_key(self):
        self.assertEqual(TestPlan(task_id=7).task_id, 7)
        self.assertIsInstance(TestPlan.model_validate({"task_id": 7}).task_id, int)
        self.assertEqual(TestPlan(task_id="PROJ-1").task_id, "PROJ-1")
        self.assertEqual(TestPlan.model_validate({"task_id": "2"}).task_id, 2)
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            TestPlan.model_validate({"task_id": "abc"})


class RedmineBehindProtocol(unittest.TestCase):
    def test_redmine_is_a_tracker(self):
        rm = Redmine("https://r", "k")
        self.assertIsInstance(rm, Tracker)
        self.assertEqual(rm.kind, "redmine")


if __name__ == "__main__":
    unittest.main()
