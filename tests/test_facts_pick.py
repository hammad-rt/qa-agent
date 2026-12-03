import unittest
from pathlib import Path

from agent_tester.facts_pick import relevant, sections

FACTS = Path(__file__).resolve().parents[1] / "packs/savostore/facts.md"


class FactsPick(unittest.TestCase):
    def test_earn_case_gets_rewards_rules(self):
        f = FACTS.read_text()
        out = relevant(f, "E1 earn rewards Order Delivered wallet Savo Rewards Current Rewards Total Rewards")
        self.assertIn("FULLY paid", out)
        self.assertIn("## Business rules", out)
        self.assertLessEqual(len(out), 9000)
        # No environment-bound amount: the old "Production threshold: $150" line must stay gone.
        self.assertNotIn("$150", FACTS.read_text())
        self.assertNotIn("Production threshold:", FACTS.read_text())

    def test_unrelated_case_skips_rewards_detail(self):
        out = relevant(FACTS.read_text(), "Shipment Protection threshold parcel value")
        self.assertIn("Shipment Protection behaviour", out)

    def test_sections_and_limit(self):
        f = "# T\n\n## Business rules\n- a\n\n## Other zebra\n" + "zebra " * 3000
        self.assertEqual([h for h, _ in sections(f)], ["Business rules", "Other zebra"])
        out = relevant(f, "zebra zebra", limit=500)
        self.assertIn("Business rules", out)
        self.assertNotIn("Other zebra", out)

    def test_empty(self):
        self.assertEqual(relevant("", "x"), "")

    def test_shipment_protection_case_gets_mandatory_threshold_rule(self):
        out = relevant(
            FACTS.read_text(),
            "TC2 Shipment Value read-only shipment protection mandatory threshold "
            "declared value Admin Shipment Protection",
        )
        self.assertIn("Shipment Protection behaviour", out)
        self.assertIn("Admin > Shipment Protection", out)
        self.assertIn("Mandatory Shipment Protection Threshold (USD)", out)
        self.assertIn("above that threshold", out)
        self.assertIn("At or below the threshold", out)
        self.assertIn("do not assume an amount", out)
        # The rule lives in the area-selected Shipment Protection section (not only
        # the always-on Business rules block), so a lean shipment-protection case
        # still sees it under the default facts budget.
        section = next(body for head, body in sections(FACTS.read_text())
                       if head.startswith("Shipment Protection behaviour"))
        self.assertIn("Admin > Shipment Protection", section)
        self.assertIn(section, out)
        self.assertLessEqual(len(out), 9000)


if __name__ == "__main__":
    unittest.main()


class PackKnownMisses(unittest.TestCase):
    def test_known_misses_are_generic_and_picked_by_relevance(self):
        f = FACTS.read_text()
        out = relevant(f, "Express change panel opens from edit link")
        self.assertIn("Overlay, not reflow (#183212)", out)
        self.assertIn("not the spec", out)
        self.assertLessEqual(len(out), 9000)
        self.assertIn("Round trip and re-save (#186160)", relevant(f, "switch currency and back, re-save, reopen"))
        self.assertIn("Follow the number", relevant(f, "order total price in the email and invoice"))
        self.assertIn("Shipment Value (USD)", f)
        block = f[f.index("## Known misses to look for"):]
        import re
        self.assertIsNone(re.search(r"https?://|@|\$\d|(?<!#)\b\d{4,}\b", block))
