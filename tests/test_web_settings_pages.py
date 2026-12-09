"""PR-6: Settings rules and field errors, Knowledge and Memory views, packs (read-only), first run."""
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_tester import user_settings as U
from agent_tester.web import settings_api as A

INDEX = (Path(__file__).resolve().parents[1] / "agent_tester" / "web" / "index.html").read_text()
SCRIPTS = "\n".join(re.findall(r"<script>(.*?)</script>", INDEX, re.S))


class Rules(unittest.TestCase):                                   # UI-21
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        keep = {k: v for k, v in os.environ.items() if k not in U.BY_ENV}
        self.env = mock.patch.dict(os.environ, {**keep, "QA_AGENT_SETTINGS": str(d / "settings.json")}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(U._ENV_BEFORE.clear)
        self.addCleanup(U._CACHE.clear)

    def bad(self, key, value, words):
        with self.assertRaises(U.SettingsError) as c:
            U.save({key: value})
        self.assertEqual(c.exception.key, key)
        self.assertIn(words, str(c.exception))

    def test_required_url_and_model(self):
        self.bad("llm.base_url", "", "Model server URL: required")
        self.bad("llm.model", "  ", "Model id: required")
        U.save({}, remove=["llm.base_url"])                         # reset is still allowed

    def test_email_shape(self):
        self.bad("jira.email", "not-an-email", "an email address")
        self.bad("report.email_to", "a@b.co, c@d.org", "an email address")     # notify.py sends to one address
        U.save({"report.email_to": " a@b.co "})
        self.assertEqual(U.load()["report.email_to"], "a@b.co")

    def test_integer_bounds(self):
        self.bad("run.retention", "1" * 40, "at most 1000")
        self.bad("report.smtp_port", "70000", "at most 65535")
        self.bad("run.retention", "-1", "a whole number, 0 or more")
        self.bad("run.retention", "1.5", "a whole number")
        self.bad("run.retention", "5_000", "a whole number")
        self.bad("llm.timeout_s", "5", "at least 10, or 0 for no limit")
        self.bad("run.min_free_gb", "1e9", "a number")
        U.save({"run.retention": "7", "llm.timeout_s": 0, "run.min_free_gb": "2.5"})

    def test_length_message(self):
        self.bad("llm.model", "x" * 5000, "at most 4000 characters (5000 now)")
        self.bad("llm.model", "a\nb", "one line")

    def test_save_reply_names_the_field(self):
        r = A.save_settings({"values": {"jira.email": "nope"}})
        self.assertEqual(r["field"], "jira.email")

    def test_public_view_carries_the_rules(self):
        f = {x["key"]: x for g in U.public_view()["groups"] for x in g["fields"]}
        self.assertTrue(f["llm.base_url"]["required"])
        self.assertEqual(f["report.smtp_port"]["max"], 65535)
        self.assertEqual(f["llm.timeout_s"]["min"], 10)
        self.assertEqual(f["llm.model"]["max_len"], U.MAX_LEN)
        self.assertEqual(f["jira.email"]["kind"], "email")


class Packs(unittest.TestCase):
    def test_packs_view_has_no_account_details(self):
        from agent_tester.web import server as S
        d = Path(tempfile.mkdtemp())
        (d / "demo").mkdir()
        (d / "demo" / "pack.yaml").write_text(
            "slug: demo\nname: Demo\nredmine: {project_ids: [42]}\napps:\n  web:\n    label: Web\n    envs: {staging: 'https://stg.example.test/'}\n"
            "    accounts:\n      tester: {username: someone@example.test, password_env: DEMO_PW}\n")
        (d / "_template").mkdir()
        with mock.patch.object(S, "PACKS", d):
            v = S.packs_view()
        self.assertEqual([p["slug"] for p in v], ["demo"])
        self.assertEqual(v[0]["apps"][0]["accounts"], ["tester"])
        self.assertEqual(v[0]["apps"][0]["envs"], {"staging": "https://stg.example.test/"})
        self.assertNotIn("someone@", repr(v))
        self.assertNotIn("DEMO_PW", repr(v))


class Page(unittest.TestCase):
    def test_field_errors_are_attached(self):                     # UI-22
        self.assertIn('aria-invalid="${err?\'true\':\'false\'}" aria-describedby="h_${id} e_${id}"', SCRIPTS)
        self.assertIn("function setFocusErr()", SCRIPTS)
        self.assertIn("er.field=", SCRIPTS)

    def test_client_rules_mirror_the_server(self):
        for words in ("a whole number, 0 or more", "or 0 for no limit", ": required", "must start with https:// (or http://)",
                      "an email address like name@example.com", "characters ("):
            self.assertIn(words, SCRIPTS)

    def test_section_links_and_reset(self):                       # UI-23
        self.assertIn('<a href="#sec_${s.id}"', SCRIPTS)
        self.assertIn("event.key===' '", SCRIPTS)
        self.assertIn("min-height:44px;min-width:44px;margin:-12px 0", INDEX)

    def test_save_keeps_focus(self):                              # UI-27
        save = SCRIPTS[SCRIPTS.index("async function setSave()"):SCRIPTS.index("function setDiscard()")]
        self.assertNotIn(".disabled=true", save)
        self.assertIn("sb.focus(", save)

    def test_hover_contrast_sticky(self):                         # UI-25 / UI-29 / sticky Save
        self.assertIn(".jfb>summary:hover", INDEX)
        self.assertIn("--mute-on-blue:#cfd6e0", INDEX)
        self.assertIn("#setMain>.head{position:sticky", INDEX)

    def test_knowledge_and_memory_are_views(self):
        self.assertIn('<main id="libMain"', INDEX)
        self.assertNotIn('id="tab-know"', INDEX)
        self.assertIn("function goLib(p)", SCRIPTS)
        self.assertIn("knowDraft", SCRIPTS)
        self.assertIn("addEventListener('beforeunload',e=>{if(knowDirty())", SCRIPTS)
        self.assertIn("return i<0?{area:h.trim(),app:''}", SCRIPTS)      # no ":" keeps the whole heading
        self.assertIn('class="seg" role="group"', SCRIPTS)
        self.assertIn("Text is empty.", SCRIPTS)

    def test_first_run(self):
        self.assertIn("Fetch a ticket to start", SCRIPTS)
        self.assertIn("body.no-run #mainContent .tabwrap", INDEX)
