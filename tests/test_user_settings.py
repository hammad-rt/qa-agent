"""Per-user settings file: precedence, masking, permissions, round trip, and the call sites that read it."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_tester import user_settings as U


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "cfg" / "settings.json"
        keep = {k: v for k, v in os.environ.items() if k not in U.BY_ENV}   # start with no setting in the env
        self.env = mock.patch.dict(os.environ, {**keep, "QA_AGENT_SETTINGS": str(self.path)}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(U._ENV_BEFORE.clear)
        self.addCleanup(U._CACHE.clear)


class Precedence(Base):
    def test_file_beats_env_beats_default(self):
        self.assertEqual(U.get("LLM_MODEL"), "gemma4")                        # default
        os.environ["LLM_MODEL"] = "from-env"
        self.assertEqual(U.get("LLM_MODEL"), "from-env")                      # env / .env
        U.save({"llm.model": "from-file"})
        self.assertEqual(U.get("LLM_MODEL"), "from-file")                     # settings file
        U.save({}, remove=["llm.model"])
        self.assertEqual(U.get("LLM_MODEL"), "from-env")                      # reset: back to env
        self.assertEqual(os.environ["LLM_MODEL"], "from-env")

    def test_no_file_means_env_only_unchanged(self):
        os.environ["REDMINE_API_KEY"] = "envkey-1234567890"
        self.assertFalse(self.path.exists())
        self.assertEqual(U.get("REDMINE_API_KEY"), "envkey-1234567890")
        from agent_tester.config import Settings
        with mock.patch("agent_tester.config.ROOT", self.dir):
            self.assertEqual(Settings.load().redmine_api_key, "envkey-1234567890")

    def test_dotenv_then_file_overlay(self):
        from agent_tester import config
        (self.dir / ".env").write_text("LLM_BASE_URL=http://dotenv.test/v1\nLLM_MODEL=dotenv-model\n")
        U.save({"llm.model": "file-model"})
        os.environ.pop("LLM_MODEL", None)
        U._ENV_BEFORE.clear()
        config.load_dotenv(self.dir / ".env")
        self.assertEqual(os.environ["LLM_MODEL"], "file-model")
        self.assertEqual(os.environ["LLM_BASE_URL"], "http://dotenv.test/v1")

    def test_off_ignores_file(self):
        U.save({"llm.model": "file-model"})
        os.environ["QA_AGENT_SETTINGS"] = "off"
        self.assertEqual(U.get("LLM_MODEL"), os.environ.get("LLM_MODEL", "gemma4"))
        with self.assertRaises(U.SettingsError):
            U.save({"llm.model": "x"})


class FileAndMasking(Base):
    def test_round_trip_types_and_0600(self):
        U.save({"jira.url": "https://acme.atlassian.net/", "jira.allow_post": True, "llm.max_tokens": "4096",
                "jira.api_token": "tok-abcdefghijklmnop", "run.min_free_gb": "2.5"})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        raw = json.loads(self.path.read_text())
        self.assertEqual(raw["jira"]["url"], "https://acme.atlassian.net")
        self.assertIs(raw["jira"]["allow_post"], True)
        self.assertEqual(raw["llm"]["max_tokens"], 4096)
        U._CACHE.clear()
        self.assertEqual(U.load()["run.min_free_gb"], 2.5)
        self.assertEqual(U.get("JIRA_ALLOW_POST"), "1")

    def test_blank_secret_keeps_stored_value(self):
        U.save({"redmine.api_key": "rk-abcdefghijklmnop"})
        U.save({"redmine.api_key": "", "redmine.url": "https://tracker.example.test"})
        self.assertEqual(U.load()["redmine.api_key"], "rk-abcdefghijklmnop")

    def test_public_view_never_contains_secret_values(self):
        os.environ["LLM_API_KEY"] = "env-llm-secret-123456"
        U.save({"jira.api_token": "tok-abcdefghijklmnop", "redmine.api_key": "rk-abcdefghijklmnop",
                "report.smtp_app_password": "smtp-abcdefghijk"})
        view = U.public_view()
        text = json.dumps(view)
        for secret in ("tok-abcdefghijklmnop", "rk-abcdefghijklmnop", "smtp-abcdefghijk", "env-llm-secret-123456"):
            self.assertNotIn(secret, text)
        fields = {f["key"]: f for g in view["groups"] for f in g["fields"]}
        self.assertTrue(fields["jira.api_token"]["set"])
        self.assertNotIn("value", fields["jira.api_token"])
        self.assertEqual(fields["jira.api_token"]["source"], "settings")
        self.assertEqual(fields["llm.api_key"]["source"], "env")
        self.assertFalse(fields["jira.pat_token"]["set"])

    def test_file_secrets_are_redacted(self):
        from agent_tester import redact
        U.save({"jira.pat_token": "pat-zyxwvutsrqponm"})
        os.environ.pop("JIRA_PAT_TOKEN", None)                 # only in the file
        self.assertNotIn("pat-zyxwvutsrqponm", redact.scrub_secrets("auth pat-zyxwvutsrqponm here"))

    def test_validation(self):
        for bad in ({"jira.url": "ftp://x"}, {"jira.mode": "soap"}, {"llm.max_tokens": "lots"},
                    {"llm.model": "a\nb"}, {"nope.key": 1}, {"run.retention": "-1"}):
            with self.assertRaises(U.SettingsError):
                U.save(bad)
        self.assertFalse(self.path.exists())

    def test_every_field_has_a_unique_env_name_and_secrets_are_redactable_names(self):
        from agent_tester.redact import SECRET_ENV_HINTS
        self.assertEqual(len(U.BY_ENV), len(U.FIELDS))
        for f in U.FIELDS:
            if f.secret:
                self.assertTrue(any(h in f.env for h in SECRET_ENV_HINTS), f.env)


class CallSitesReadTheFile(Base):
    def test_redmine_jira_llm_settings_and_job_model(self):
        from agent_tester.config import Settings, job_model
        os.environ.update({"REDMINE_URL": "https://env.example.test", "LLM_MODEL": "env-model"})
        U.save({"redmine.url": "https://file.example.test", "redmine.api_key": "rk-abcdefghijklmnop",
                "jira.url": "https://acme.atlassian.net", "jira.email": "qa@example.test",
                "jira.api_token": "tok-abcdefghijklmnop", "jira.allow_post": True,
                "llm.base_url": "http://llm.example.test/v1", "llm.model": "file-model",
                "llm.vision_model": "vision-file", "run.max_minutes_per_case": 9})
        with mock.patch("agent_tester.config.ROOT", self.dir):
            s = Settings.load()
        self.assertEqual((s.redmine_url, s.redmine_api_key), ("https://file.example.test", "rk-abcdefghijklmnop"))
        self.assertEqual((s.jira_url, s.jira_email, s.jira_allow_post), ("https://acme.atlassian.net",
                                                                         "qa@example.test", True))
        self.assertEqual(s.jira_api_token, "tok-abcdefghijklmnop")
        self.assertEqual((s.llm_base_url, s.llm_model, s.max_minutes_per_case),
                         ("http://llm.example.test/v1", "file-model", 9))
        self.assertEqual(job_model(s, "vision")[1], "vision-file")
        self.assertEqual(job_model(s, "planner")[1], "file-model")

    def test_llm_max_tokens_from_file(self):
        U.save({"llm.max_tokens": 1234, "llm.json_mode": False})
        captured = {}

        class FakeLite:
            def __init__(self, **k):
                captured.update(k)
        from agent_tester.agents import llm
        from agent_tester.config import Settings
        with mock.patch("google.adk.models.lite_llm.LiteLlm", FakeLite), \
             mock.patch("agent_tester.config.ROOT", self.dir):
            llm.model(Settings.load(), json_mode=True)
        self.assertEqual(captured["max_tokens"], 1234)
        self.assertNotIn("response_format", captured)

    def test_default_path_follows_xdg(self):
        os.environ.pop("QA_AGENT_SETTINGS")
        os.environ["XDG_CONFIG_HOME"] = str(self.dir / "xdg")
        self.assertEqual(U.settings_path(), self.dir / "xdg" / "qa-agent" / "settings.json")


if __name__ == "__main__":
    unittest.main()
