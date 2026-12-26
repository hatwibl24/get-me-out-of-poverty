import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import hunt

RULES = json.loads((hunt.HERE / "rules.json").read_text())
NOW = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)


def make(**kw):
    base = dict(kind="contest", title="Fix my Electron app", text="", pay=500.0, entries=5,
                deadline=NOW + timedelta(days=3))
    return hunt.lead(**{**base, **kw})


class Judge(unittest.TestCase):
    def check(self, expected, **kw):
        bad = " / ".join(hunt.judge(make(**kw), RULES, NOW))
        self.assertIn(expected, bad) if expected else self.assertEqual(bad, "")

    def test_good_lead_fits(self): self.check("")
    def test_low_pay(self): self.check("pays only", pay=20.0)
    def test_unknown_pay_allowed(self): self.check("", kind="job", pay=None, entries=None)
    def test_entry_fee(self): self.check("to enter", fee=1.0)
    def test_crowded(self): self.check("too crowded", entries=1458)
    def test_bad_odds(self): self.check("bad odds", pay=100.0, entries=30)
    def test_region_lock(self): self.check("only for Malaysia", region="Malaysia")
    def test_closing(self): self.check("closing too soon", deadline=NOW + timedelta(hours=1))
    def test_old_job(self): self.check("old post", posted=NOW - timedelta(days=43))
    def test_marketing(self): self.check("never list", text="Promote our product")
    def test_scam(self): self.check("scam sign", text="Pay a small registration fee")
    def test_paused(self): self.check("paused", problem="paused, not taking applications")
    def test_cannot_build(self): self.check("not something you can build", title="Write a poem")
    def test_job_title_must_match(self):
        self.check("not something you can build", source="Freelancer", kind="job",
                   title="Paint my book", text="Needs a website too")

    def test_watch_stops_at_first_fit(self):
        rounds = iter([([], False), ([], True), (["lead"], False)])
        with patch.object(hunt, "look", lambda why: next(rounds)), patch.object(hunt, "notify"), \
                patch.object(hunt.time, "sleep") as sleep, patch("sys.argv", ["hunt.py", "--watch", "--every", "1"]):
            self.assertEqual(hunt.main(), 0)
        self.assertEqual(sleep.call_count, 2)
        self.assertGreaterEqual(sleep.call_args[0][0], 15 * 60)  # never hammers the sites

    def test_whole_words_only(self): self.assertIsNone(hunt.has("prefix nodes", ["fix", "node"]))


if __name__ == "__main__":
    unittest.main()
