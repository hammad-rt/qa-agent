import json, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace

from agent_tester.agents import tester as T


def _session(d):
    cls = next(c for c in vars(T).values() if isinstance(c, type) and hasattr(c, "_new_guidance"))
    s = cls.__new__(cls)
    s.state = SimpleNamespace(dir=Path(d))
    return s


class Guidance(unittest.TestCase):
    def test_each_note_delivered_once(self):
        with tempfile.TemporaryDirectory() as d:
            s = _session(d)
            self.assertIsNone(s._new_guidance())
            f = Path(d) / "guidance.jsonl"
            f.write_text(json.dumps({"text": "use the Contact details tab"}) + "\n")
            first = s._new_guidance()
            self.assertIn("use the Contact details tab", first)
            self.assertIn("does not lift approvals", first)
            self.assertIsNone(s._new_guidance())
            with open(f, "a") as h:
                h.write(json.dumps({"text": "the save button is at the bottom"}) + "\n")
            second = s._new_guidance()
            self.assertIn("save button", second)
            self.assertNotIn("Contact details", second)

    def test_new_session_sees_earlier_notes_with_caveat(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "guidance.jsonl").write_text(json.dumps({"text": "x"}) + "\n")
            self.assertIn("earlier case", _session(d)._new_guidance())


if __name__ == "__main__":
    unittest.main()


class HeldIsLoggable(unittest.TestCase):
    def test_action_log_accepts_held(self):
        from agent_tester.models import ActionLogEntry
        e = ActionLogEntry(seq=1, case_id="TC1", app="portal", tool="browser_click", approval="held",
                           outcome="user guidance delivered")
        self.assertEqual(e.approval, "held")


class GuidanceForAnotherCase(unittest.TestCase):
    def _s(self, d, case_id):
        s = _session(d)
        s.case_id = case_id
        plan = SimpleNamespace(cases=[SimpleNamespace(id=i) for i in ("TC0", "E1", "E10", "C7")])
        s.state = SimpleNamespace(dir=Path(d), plan=plan)
        return s

    def test_note_naming_a_case_waits_for_it(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "guidance.jsonl").write_text(
                json.dumps({"text": "before earning rewards in E1 set the earn % to 80"}) + "\n")
            self.assertIsNone(self._s(d, "TC0")._new_guidance())
            self.assertIsNone(self._s(d, "E10")._new_guidance())
            self.assertIn("80", self._s(d, "E1")._new_guidance())

    def test_general_note_goes_to_current_case(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "guidance.jsonl").write_text(json.dumps({"text": "you seem stuck"}) + "\n")
            self.assertIn("stuck", self._s(d, "TC0")._new_guidance())

    def test_unfitted_note_is_not_marked_seen(self):
        """A note that names another case stays pending on the same session."""
        with tempfile.TemporaryDirectory() as d:
            s = self._s(d, "TC3")
            s.state.plan.cases = [type("C", (), {"id": i})() for i in ("TC1", "TC2", "TC3")]
            (Path(d) / "guidance.jsonl").write_text(
                json.dumps({"text": "test TC2 again"}) + "\n")
            self.assertIsNone(s._new_guidance())
            self.assertNotIn(0, getattr(s, "_guide_delivered", set()))
            with open(Path(d) / "guidance.jsonl", "a") as h:
                h.write(json.dumps({"text": "you seem stuck"}) + "\n")
            second = s._new_guidance()
            self.assertIn("stuck", second)
            self.assertNotIn("TC2", second)
            self.assertNotIn(0, s._guide_delivered)
            self.assertIn(1, s._guide_delivered)
            s.case_id = "TC2"
            retry = s._new_guidance()
            self.assertIn("TC2", retry)
            self.assertIn(0, s._guide_delivered)


class GuidanceAck(unittest.TestCase):
    """PR 5: ids, status sidecar, case-lifetime keep, reads keep going, waits, UI view, redo batch."""

    def _s(self, d, case_id="TC1"):
        s = _session(d)
        s.case_id, s.app, s.current_step, s.brief = case_id, "portal", 2, {"case_id": case_id}
        plan = SimpleNamespace(cases=[SimpleNamespace(id=i) for i in ("TC1", "TC2", "TC5")])
        s.state = SimpleNamespace(dir=Path(d), plan=plan, data={})
        return s

    def _write(self, d, *rows):
        with open(Path(d) / "guidance.jsonl", "a") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def test_delivery_is_recorded_per_note_id(self):
        from agent_tester import guidance as G
        with tempfile.TemporaryDirectory() as d:
            s = self._s(d)
            self._write(d, {"id": "ga", "text": "use admin for CRM"})
            self.assertIn("use admin", s._new_guidance())
            n = G.read_state(d)["notes"]["ga"]
            self.assertEqual((n["status"], n["case_id"], n["step"]), ("delivered", "TC1", 2))
            self.assertTrue(n["delivered_at"])
            v = {x["id"]: x for x in G.view(d)["notes"]}
            self.assertEqual(v["ga"]["status"], "delivered")

    def test_a_note_for_a_later_case_is_held_and_says_so(self):
        from agent_tester import guidance as G
        with tempfile.TemporaryDirectory() as d:
            s = self._s(d)
            self._write(d, {"id": "gb", "text": "TC5: pick the second plan"})
            self.assertIsNone(s._new_guidance())
            self.assertEqual(G.view(d)["notes"][0]["status"], "held")

    def test_a_note_delivered_to_its_case_stays_delivered_in_later_cases(self):
        from agent_tester import guidance as G
        with tempfile.TemporaryDirectory() as d:
            s1 = self._s(d, "TC1")
            self._write(d, {"id": "gc", "text": "TC1: use the second tab"})
            self.assertIn("second tab", s1._new_guidance())
            s2 = self._s(d, "TC2")                          # the next case's session reads the same file
            self.assertIsNone(s2._new_guidance())
            n = G.read_state(d)["notes"]["gc"]
            self.assertEqual((n["status"], n["case_id"]), ("delivered", "TC1"))

    def test_notes_are_kept_for_the_whole_case_without_the_earlier_case_wording(self):
        from agent_tester import guidance as G
        with tempfile.TemporaryDirectory() as d:
            s = self._s(d)
            self._write(d, {"id": "gc", "text": "use admin for CRM"})
            s._new_guidance()
            self.assertEqual(G.live_for(s.state, "TC1"), ["use admin for CRM"])
            s2 = self._s(d)                    # a new turn of the same case
            s2.state = s.state
            self.assertIsNone(s2._new_guidance())          # not re-delivered with the old wording: it is in the instruction
            s3 = self._s(d, "TC2")             # the next case still gets it, with the caveat
            s3.state = s.state
            self.assertIn("earlier case", s3._new_guidance())

    def test_a_read_is_not_discarded_but_a_click_is(self):
        from agent_tester.agents.tester import TesterSession
        from agent_tester.run_state import RunState
        from agent_tester.tools.policy import from_pack
        from agent_tester.tools.screenshots import Evidence
        from agent_tester.preflight.pack_loader import load_pack
        import tests.test_core as TC
        with tempfile.TemporaryDirectory() as d:
            state = RunState(Path(d) / "run")
            pol = from_pack(load_pack(TC.PACK), "staging", approver=lambda *a: True)
            s = TesterSession("portal", {"case_id": "TC3"}, state, pol, Evidence(state.dir), max_calls=9, max_minutes=5)
            self._write(state.dir, {"id": "g1", "text": "go via Settings"})
            r = s.before_tool(SimpleNamespace(name="browser_snapshot"), {}, None)
            self.assertIsNone(r)                                    # the read keeps going
            self.assertIn("go via Settings", " ".join(s._guidance_notes))
            self._write(state.dir, {"id": "g2", "text": "then open Billing"})
            r = s.before_tool(SimpleNamespace(name="browser_click"), {"element": "Menu", "ref": "e1"}, None)
            self.assertIn("NOT run", r["error"])                    # a click that could contradict it is thrown back

    def test_waiting_reason_is_written_and_cleared(self):
        from agent_tester import guidance as G
        with tempfile.TemporaryDirectory() as d:
            st = SimpleNamespace(dir=Path(d))
            G.note_waiting(st, "your answer to a prompt")
            self.assertEqual(G.view(d)["waiting_on"], "your answer to a prompt")
            G.note_waiting(st, None)
            self.assertEqual(G.view(d)["waiting_on"], "")

    def test_the_page_endpoint_gives_each_note_an_id(self):
        from agent_tester.web import server
        with tempfile.TemporaryDirectory() as d:
            r = server.save_guide(Path(d), "hello")
            self.assertTrue(r["id"])
            self.assertEqual(json.loads((Path(d) / "guidance.jsonl").read_text())["id"], r["id"])
            self.assertEqual(server.guidance_view(Path(d))["notes"][0]["status"], "queued")

    def test_a_note_not_naming_the_redo_case_stays_out_of_the_batch(self):
        from agent_tester import guidance as G
        from agent_tester import guidance_redo as R
        with tempfile.TemporaryDirectory() as d:
            st = SimpleNamespace(dir=Path(d), data={}, plan=SimpleNamespace(cases=[SimpleNamespace(id="TC1")]))
            self._write(d, {"id": "g1", "text": "use admin for CRM"}, {"id": "g2", "text": "redo TC1"},
                        {"id": "g3", "text": "TC1 use another order"})
            hit = {"note_idx": 1, "cases": ["TC1"]}
            got = [t for _, t in R.accompanying_notes(st, st.plan, hit)]
            self.assertEqual(got, ["TC1 use another order"])
