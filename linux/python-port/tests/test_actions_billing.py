"""Parser and aggregation of the GitHub Actions spend tab. Fixtures are fictitious (year 2099,
exemplo-org/*). Run from linux/python-port: python3 -m unittest discover -s tests -v"""
import os
import tempfile
import unittest
from pathlib import Path

FIX = Path(__file__).resolve().parent / "fixtures"

# config.config_dir() creates its folder on import paths; keep it out of the real ~/.config
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="codenotch-test-")

from codenotch import actions_billing as ab  # noqa: E402


class ParseTests(unittest.TestCase):
    def imp(self, name):
        return ab.import_file(FIX / name, 1)

    def test_full_discount_nets_zero_and_quota_is_not_reported(self):
        s = self.imp("actions-full-discount.csv")
        self.assertEqual(s["net"], "0.00")
        self.assertEqual(s["gross"], "1.20")
        self.assertEqual(s["discount"], "1.20")
        self.assertIsNone(s["quota"])
        self.assertEqual(s["period"], {"start": "2099-02-01", "end": "2099-02-15"})
        self.assertEqual(s["quantities"], [{"unit": "minutes", "quantity": "150"}])

    def test_multiple_repositories_units_kept_apart(self):
        s = self.imp("actions-multi-repo.csv")
        self.assertEqual(s["currency"], "USD")
        self.assertEqual(s["actions_rows"], 5)
        self.assertEqual(s["ignored_rows"], 1)  # the Copilot row is not Actions
        self.assertEqual(s["net"], "1.36")  # 0 + 0.80 + 0.48 + 0 + 0.08, Copilot's 19.00 excluded
        self.assertEqual(s["gross"], "3.360504")  # a fraction of a cent is shown, not rounded away
        self.assertEqual({q["unit"]: q["quantity"] for q in s["quantities"]},
                         {"minutes": "390", "gigabyte-hours": "1.5"})
        self.assertEqual([(r["repository"], r["net"]) for r in s["repositories"]],
                         [("exemplo-org/app-alfa", "0.80"), ("exemplo-org/app-beta", "0.48"),
                          ("exemplo-org/app-gama", "0.08")])
        beta = [u for u in s["usage"] if u["repository"] == "exemplo-org/app-beta"]
        self.assertEqual([(u["sku"], u["unit"]) for u in beta],
                         [("actions_storage", "gigabyte-hours"), ("actions_windows", "minutes")])

    def test_reimport_replaces_instead_of_adding(self):
        with tempfile.TemporaryDirectory() as d:
            for _ in range(3):
                ab.save(self.imp("actions-multi-repo.csv"), Path(d))
            again = ab.load(Path(d))
        self.assertEqual(again["net"], "1.36")
        self.assertEqual(again["actions_rows"], 5)

    def test_bad_files_raise_and_keep_the_last_good_summary(self):
        with tempfile.TemporaryDirectory() as d:
            ab.save(self.imp("actions-full-discount.csv"), Path(d))
            for name in ("invalid.csv", "empty.csv", "no-actions.csv", "missing.csv"):
                with self.subTest(name), self.assertRaises(ab.BillingError):
                    ab.save(self.imp(name), Path(d))
            self.assertEqual(ab.load(Path(d))["period"]["start"], "2099-02-01")

    def test_invalid_amount_error_does_not_echo_the_cell(self):
        text = "date,product,sku,quantity,unit_type,net_amount\n2099-01-01,actions,a,1,minutes,SEGREDO\n"
        with self.assertRaises(ab.BillingError) as cm:
            ab.parse(text)
        self.assertNotIn("SEGREDO", str(cm.exception))
        self.assertIn("linha 2", str(cm.exception))

    def test_mixed_currencies_are_refused(self):
        text = ("date,product,quantity,unit_type,net_amount,currency\n"
                "2099-01-01,actions,1,minutes,1.00,USD\n2099-01-02,actions,1,minutes,1.00,EUR\n")
        with self.assertRaises(ab.BillingError):
            ab.parse(text)

    def test_gross_only_report_shows_no_net(self):
        s = ab.parse("date,product,quantity,unit_type,gross_amount\n2099-01-01,actions,10,minutes,0.08\n")
        self.assertIsNone(s["net"])
        self.assertIsNone(s["discount"])
        self.assertEqual(s["gross"], "0.08")
        self.assertFalse(s["has_discount"])


class NotchTests(unittest.TestCase):
    def setUp(self):
        self.summary = ab.import_file(FIX / "actions-multi-repo.csv", 1)

    def test_without_quota_there_is_no_ring_only_the_spend(self):
        snap = ab.snapshot(self.summary, None, 5)
        self.assertEqual((snap.status, snap.windows, snap.fetched_at), ("ok", [], 5))
        self.assertIn("Net spend US$ 1.36", snap.note)
        self.assertIn("quota not reported", snap.note)

    def test_quota_turns_minutes_into_a_derived_ring(self):
        from codenotch.rings import ring_window
        snap = ab.snapshot(self.summary, ab.Decimal(1000), 5)
        w = ring_window("actions", snap.windows, "automatic", "gemini")
        self.assertAlmostEqual(w.used, 0.39)  # 390 minutes; GB-hours never enter the ring
        self.assertTrue(w.derived)
        self.assertNotIn("quota not reported", snap.note)

    def test_no_import_means_absent_from_the_notch(self):
        self.assertEqual(ab.snapshot(None, ab.Decimal(1000), 5).status, "absent")

    def test_quota_comes_only_from_a_positive_whole_number(self):
        from codenotch import config
        for value, want in ((2000, 2000), (0, None), (-5, None), (True, None), ("2000", None), (None, None)):
            with self.subTest(value=value):
                config.config_path().write_text(ab.json.dumps({ab.QUOTA_KEY: value}))
                self.assertEqual(config.Config().get(ab.QUOTA_KEY), want)
                self.assertEqual(ab._quota(), want)


if __name__ == "__main__":
    unittest.main()
