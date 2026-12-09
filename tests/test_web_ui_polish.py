"""UI-31..33 (QA recheck of 234ed98): list replies, phone Home landmark, focusable scroll regions."""
import re
import unittest
from pathlib import Path

INDEX = (Path(__file__).resolve().parents[1] / "agent_tester" / "web" / "index.html").read_text()
SCRIPTS = "\n".join(re.findall(r"<script>(.*?)</script>", INDEX, re.S))


class Polish(unittest.TestCase):
    def test_list_replies_are_checked(self):                       # UI-31
        self.assertIn("function asList(x,what){if(!Array.isArray(x))", SCRIPTS)
        for needle in ("asList(await api('/api/runs'),'runs list')", "asList(await api('/api/jobs'),'jobs list')",
                       "asList(await api('/api/knowledge')", "asList(await api('/api/memory')", "const lines=arr(t.lines)",
                       "d.shots=arr(d.shots)"):
            self.assertIn(needle, SCRIPTS)
        self.assertNotRegex(SCRIPTS, r"await api\('/api/(runs|jobs)'\);")

    def test_scroll_regions_are_focusable(self):                   # UI-33
        self.assertEqual(SCRIPTS.count('class="tscroll" tabindex="0" role="region" aria-label='), 2)
        self.assertNotIn('class="tscroll">', SCRIPTS)
