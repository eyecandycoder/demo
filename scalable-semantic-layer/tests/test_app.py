"""Learned profile (zero onboarding) and the chat app's HTTP API.  Run: python -m unittest discover -s tests -v"""
import json
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from semantic_layer.profile import Event, Profile  # noqa: E402
import server  # noqa: E402

OTD = "logistics.otd_pct"
PROMISE = "logistics.otd_promised_pct"


def ev(i, status="answered", group_by=(), filters=(), choices=None, metrics=(OTD,), domains=("logistics",)):
    return Event(user="u", ts=f"2026-01-01T00:00:{i:02d}", question=f"q{i}", status=status, domains=list(domains),
                 metrics=list(metrics), group_by=list(group_by), filters=[list(f) for f in filters],
                 choices=choices or {})


class TestProfile(unittest.TestCase):
    OPTIONS = [f"metric:{OTD}", f"metric:{PROMISE}"]

    def test_new_user_gets_no_defaults(self):
        p = Profile("u", [])
        self.assertEqual(p.term_default("on-time delivery", self.OPTIONS), (None, ""))
        self.assertIsNone(p.grouping_default())
        self.assertEqual(p.filter_chips([]), [])

    def test_remembered_meaning_wins(self):
        p = Profile("u", [ev(1, status="remember", choices={"On-Time Delivery": PROMISE})])
        pick, why = p.term_default("on-time delivery", self.OPTIONS)
        self.assertEqual(pick, f"metric:{PROMISE}")
        self.assertIn("remember", why)

    def test_same_choice_twice_in_a_row_becomes_default(self):
        once = Profile("u", [ev(1, choices={"on-time delivery": OTD})])
        self.assertIsNone(once.term_default("on-time delivery", self.OPTIONS)[0])
        twice = Profile("u", [ev(1, choices={"on-time delivery": OTD}), ev(2, choices={"on-time delivery": OTD})])
        self.assertEqual(twice.term_default("on-time delivery", self.OPTIONS)[0], f"metric:{OTD}")
        mixed = Profile("u", [ev(1, choices={"on-time delivery": OTD}), ev(2, choices={"on-time delivery": PROMISE})])
        self.assertIsNone(mixed.term_default("on-time delivery", self.OPTIONS)[0])

    def test_usual_grouping_needs_repetition_and_majority(self):
        two = Profile("u", [ev(i, group_by=["calendar.fiscal_month"]) for i in range(2)])
        self.assertIsNone(two.grouping_default())
        three = Profile("u", [ev(i, group_by=["calendar.fiscal_month"]) for i in range(3)])
        self.assertEqual(three.grouping_default(), "calendar.fiscal_month")
        minority = Profile("u", [ev(i, group_by=["calendar.fiscal_month"]) for i in range(3)]
                           + [ev(10 + i, group_by=["location.region"]) for i in range(4)])
        self.assertEqual(minority.grouping_default(), "location.region")

    def test_places_are_offered_not_applied(self):
        p = Profile("u", [ev(i, filters=[("location.region", "North")]) for i in range(2)])
        self.assertEqual(p.filter_chips([])[0]["label"], "Only North")
        self.assertEqual(p.filter_chips([["location.region", "North"]]), [])

    def test_events_round_trip_through_rows(self):
        e = ev(1, filters=[("location.region", "North")], choices={"demand": "demand_planning.forecast_units"})
        self.assertEqual(Event.from_row(e.row()), e)


class TestAppApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = server.App(local=True, domain_dirs="domains")
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cls.app))
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def call(self, path, body=None, user="tester@demo.co"):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, headers={"X-Forwarded-Email": user,
                                                                         "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())

    def test_page_and_status(self):
        with urllib.request.urlopen(self.base + "/", timeout=30) as r:
            self.assertIn(b"Semantic Layer Assistant", r.read())
        s = self.call("/api/status")
        self.assertEqual(s["mode"], "local")
        self.assertEqual(s["user"], "tester@demo.co")
        self.assertGreater(s["graph"]["nodes"], 0)

    def test_cross_domain_why_question(self):
        a = self.call("/api/ask", {"question": "Why did OTD drop in North in August?"}, user="why@demo.co")
        self.assertEqual(a["status"], "answered", a.get("text"))
        self.assertGreaterEqual(len(a["domains"]), 2)
        self.assertEqual(len(a["steps"]), 11)
        self.assertTrue(a["rows"])
        self.assertTrue(a["suggestions"])

    def test_clarify_then_remember_then_personalised(self):
        user = "clarify@demo.co"
        self.call("/api/profile/reset", {}, user=user)
        first = self.call("/api/ask", {"question": "Show on-time delivery by region"}, user=user)
        self.assertEqual(first["status"], "clarify")
        options = first["clarify"]["options"]
        self.assertGreaterEqual(len(options), 2)
        term, pick = first["clarify"]["term"], options[0]["metric"]
        second = self.call("/api/ask", {"question": "Show on-time delivery by region", "choices": {term: pick},
                                        "remember": True}, user=user)
        self.assertEqual(second["status"], "answered")
        third = self.call("/api/ask", {"question": "Show on-time delivery by region"}, user=user)
        self.assertEqual(third["status"], "answered")
        self.assertTrue(any("read as" in p for p in third["personalised"]), third["personalised"])
        prof = self.call("/api/profile", user=user)
        self.assertEqual(prof["questions"], 3)
        self.assertTrue(prof["meanings"])
        # another user is not affected
        other = self.call("/api/ask", {"question": "Show on-time delivery by region"}, user="someone-else@demo.co")
        self.assertEqual(other["status"], "clarify")

    def test_lookup_and_linkage(self):
        r = self.call("/api/lookup?q=OTD")
        self.assertTrue(r["results"])
        self.assertTrue(self.call("/api/linkage")["rows"])

    def test_empty_question_is_an_error_not_a_crash(self):
        self.assertIn("error", self.call("/api/ask", {"question": "  "}))


if __name__ == "__main__":
    unittest.main()
