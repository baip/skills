"""Offline tests for scan.py's page watch, hand-offs and outcomes: python3 -I test_scan.py

Pages are served from a local http.server, so no funding site is contacted. Tests that render
with Playwright run only when Playwright and its Chromium are installed."""
import argparse
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("scan", HERE / "scan.py")
scan = importlib.util.module_from_spec(_spec)
sys.argv = [sys.argv[0]] + sys.argv[1:]
_spec.loader.exec_module(scan)

TODAY = dt.date(2027, 1, 10)
FILLER = ("This program supports research in materials science and chemical engineering. "
          "Proposals should describe the scientific approach, the team and the expected outcomes. ") * 4


def page(title, body):
    return f"<html><head><title>{title}</title></head><body><main>{body}</main></body></html>"


PAGES = {}   # path -> (status, body); tests change these between runs
ROBOTS = "User-agent: *\nDisallow: /private\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/robots.txt":
            status, body = 200, ROBOTS
        else:
            status, body = PAGES.get(self.path, (404, "<html><body>not here</body></html>"))
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


SERVER = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
BASE = f"http://127.0.0.1:{SERVER.server_address[1]}"
threading.Thread(target=SERVER.serve_forever, daemon=True).start()


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def channel(cid, path, handler="page", **kw):
    ch = {"id": cid, "name": cid, "means": "page" if handler == "page" else handler, "handler": handler,
          "url": BASE + path, "covers": "test page", "frequency": "each scan"}
    ch.update(kw)
    return ch


def profile(*channels, **fetching):
    return {"meta": {"owner": "test"}, "keywords": {"tier_a": ["materials"], "tier_b": [], "tier_c": []},
            "queries": {"api": []}, "fetching": fetching, "thresholds": {}, "channel": list(channels)}


class Base(unittest.TestCase):
    def setUp(self):
        scan._today = lambda: TODAY
        scan._now = lambda: dt.datetime(2027, 1, 10, 9, 0, 0)
        scan._NET.update(any_success=False, down_hosts=set(), refused_hosts={}, chain_completed=set())
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        PAGES.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def run_scan(self, prof, state=True, days=8):
        args = argparse.Namespace(state=(self.dir / "state.json") if state else None, since_days=days,
                                  details=False, detail_limit=0, include_seen=False,
                                  out_dir=self.dir / "out", profile_path=Path("test-profile"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = scan.cmd_scan(prof, args)
        summary = json.loads(buf.getvalue())
        files = sorted((self.dir / "out").glob("funding-scan-*.json"))
        items = json.loads(files[-1].read_text()) if files else []
        return code, summary, items

    def state(self):
        return json.loads((self.dir / "state.json").read_text())


class PageWatch(Base):
    def test_stateless_hands_text_to_agent(self):
        PAGES["/p"] = (200, page("Prog", FILLER + "<p>Applications due March 15, 2027.</p>"))
        _, summary, items = self.run_scan(profile(channel("p", "/p")), state=False)
        [entry] = summary["agent_checks"]
        self.assertEqual(entry["kind"], "read")
        self.assertTrue(Path(entry["path"]).exists())
        self.assertGreater(entry["size"], 300)
        self.assertIn("March 15, 2027", Path(entry["path"]).read_text())
        self.assertEqual([i["doc_type"] for i in items], ["page shows an upcoming deadline"])

    def test_first_watch_then_quiet(self):
        PAGES["/p"] = (200, page("Prog", FILLER))
        _, _, items = self.run_scan(profile(channel("p", "/p")))
        self.assertEqual(items[0]["doc_type"], "page now watched")
        self.assertIn(items[0]["bucket"], ("possible", "strong"))  # never sinks to low
        _, summary, items = self.run_scan(profile(channel("p", "/p")))
        self.assertEqual(items, [])
        self.assertEqual(summary["agent_checks"], [])
        self.assertTrue(any("page unchanged" in m for m in summary["log"]))

    def test_change_is_quoted(self):
        PAGES["/p"] = (200, page("Prog", FILLER))
        self.run_scan(profile(channel("p", "/p")))
        PAGES["/p"] = (200, page("Prog", FILLER + "<p>A new track for computational catalysis opens.</p>"))
        _, _, items = self.run_scan(profile(channel("p", "/p")))
        self.assertEqual(items[0]["doc_type"], "page changed")
        self.assertIn("computational catalysis", items[0]["text"])

    def test_timestamps_and_counters_do_not_count(self):
        PAGES["/p"] = (200, page("Prog", FILLER + "<p>Viewed 1,204 times. Refreshed 10:32 am, 5 minutes ago.</p>"
                                 "<p>Last updated December 19, 2026.</p>"))
        self.run_scan(profile(channel("p", "/p")))
        PAGES["/p"] = (200, page("Prog", FILLER + "<p>Viewed 1,377 times. Refreshed 4:05 pm, 2 hours ago.</p>"
                                 "<p>Last updated December 20, 2026.</p>"))
        _, _, items = self.run_scan(profile(channel("p", "/p")))
        self.assertEqual(items, [])

    def test_year_amount_number_and_deadline_changes_count(self):
        cases = [("<p>2026 Call for Proposals</p>", "<p>2027 Call for Proposals</p>"),
                 ("<p>Awards of up to $300,000 each.</p>", "<p>Awards of up to $500,000 each.</p>"),
                 ("<p>See solicitation NSF 26-501.</p>", "<p>See solicitation NSF 27-501.</p>"),
                 ("<p>Letters of intent due March 15, 2027.</p>", "<p>Letters of intent due March 6, 2027.</p>")]
        for i, (before, after) in enumerate(cases):
            cid = f"p{i}"
            PAGES[f"/{cid}"] = (200, page("Prog", FILLER + before))
            self.run_scan(profile(channel(cid, f"/{cid}")))
            PAGES[f"/{cid}"] = (200, page("Prog", FILLER + after))
            _, _, items = self.run_scan(profile(channel(cid, f"/{cid}")))
            self.assertEqual(len(items), 1, after)
            self.assertIn(after[3:-4], items[0]["text"])
        self.assertIn("New deadline dates: 2027-03-06", items[0]["text"])

    def test_a_b_a_is_not_lost(self):
        a, b = page("Prog", FILLER + "<p>Round one open.</p>"), page("Prog", FILLER + "<p>Round two open.</p>")
        for body, expect in ((a, "page now watched"), (b, "page changed"), (a, "page changed")):
            PAGES["/p"] = (200, body)
            _, _, items = self.run_scan(profile(channel("p", "/p")))
            self.assertEqual([i["doc_type"] for i in items], [expect])

    def test_churn_is_flagged_not_hidden(self):
        PAGES["/p"] = (200, page("Prog", FILLER + "<p>Headline 0 alpha</p>"))
        self.run_scan(profile(channel("p", "/p")))
        for word in ("beta", "gamma", "delta"):
            PAGES["/p"] = (200, page("Prog", FILLER + f"<p>Headline {word}</p>"))
            _, _, items = self.run_scan(profile(channel("p", "/p")))
        self.assertEqual(items[0]["doc_type"], "page changed (changes on most runs)")

    def test_html_comments_are_not_text(self):
        PAGES["/p"] = (200, page("Prog", FILLER + "<!-- 2022-04-14 deleted by someone -->"))
        _, _, items = self.run_scan(profile(channel("p", "/p")))
        self.assertNotIn("deleted by", items[0]["text"])


class ThinPages(Base):
    def test_shell_is_thin_not_failed(self):
        shell = "<html><head><title>App</title><script>" + "x" * 5000 + "</script></head><body><div id=\"root\"></div></body></html>"
        PAGES["/app"] = (200, shell)
        prof = profile(channel("app", "/app"))
        _, summary, items = self.run_scan(prof)
        self.assertEqual(items, [])
        self.assertEqual(summary["thin_channels"], ["app"])
        self.assertEqual(summary["failed_channels"], [])
        self.assertEqual(summary["agent_checks"][0]["kind"], "browse")
        self.assertIn('handler = "browser"', summary["agent_checks"][0]["reason"])
        st = self.state()
        self.assertEqual(st["last_run"]["app"], TODAY.isoformat())
        self.assertNotIn("fp", st["pages"]["app"])
        _, summary, _ = self.run_scan(prof)
        self.assertEqual([(f["id"], f["kind"]) for f in summary["failing_channels"]], [("app", "thin")])
        PAGES["/app"] = (200, page("App", FILLER))
        _, summary, items = self.run_scan(prof)
        self.assertEqual(items[0]["doc_type"], "page now watched")
        self.assertEqual(self.state()["pages"]["app"]["thin_streak"], 0)

    def test_thin_keeps_last_good_snapshot(self):
        PAGES["/p"] = (200, page("Prog", FILLER))
        self.run_scan(profile(channel("p", "/p")))
        good = self.state()["pages"]["p"]["fp"]
        PAGES["/p"] = (200, page("Prog", "<p>Loading…</p>"))
        self.run_scan(profile(channel("p", "/p")))
        rec = self.state()["pages"]["p"]
        self.assertEqual((rec["fp"], rec["thin_streak"]), (good, 1))

    def test_filled_next_root_is_not_thin(self):
        PAGES["/n"] = (200, page("Next", f'<div id="__next">{FILLER}</div>'))
        _, summary, items = self.run_scan(profile(channel("n", "/n")))
        self.assertEqual(summary["thin_channels"], [])
        self.assertEqual(items[0]["doc_type"], "page now watched")

    def test_noscript_marker_with_little_text(self):
        body = ("<noscript>Please enable JavaScript to view this site.</noscript>"
                "<p>" + "Our funding programs. " * 20 + "</p>")
        PAGES["/n"] = (200, page("Shell", body))
        _, summary, _ = self.run_scan(profile(channel("n", "/n")))
        self.assertEqual(summary["thin_channels"], ["n"])


class StateAndMerging(Base):
    def test_old_snapshot_rebaselines_quietly(self):
        PAGES["/p"] = (200, page("Prog", FILLER))
        (self.dir / "state.json").write_text(json.dumps(
            {"seen": {}, "last_run": {}, "page_fingerprints": {"x": "1"},
             "pages": {"p": {"fp": "0123456789abcdef", "lines": ["aaaa"], "seen": "2026-12-01"}}}))
        _, summary, items = self.run_scan(profile(channel("p", "/p")))
        self.assertEqual(items, [])
        self.assertTrue(any("new baseline" in m for m in summary["log"]))
        st = self.state()
        self.assertEqual(st["pages"]["p"]["v"], scan.PAGE_SCHEME)
        self.assertNotIn("page_fingerprints", st)

    def test_handler_switch_rebaselines_quietly(self):
        PAGES["/p"] = (200, page("Prog", FILLER))
        self.run_scan(profile(channel("p", "/p")))
        st = self.state()
        st["pages"]["p"]["how"] = "rendered"
        (self.dir / "state.json").write_text(json.dumps(st))
        _, _, items = self.run_scan(profile(channel("p", "/p")))
        self.assertEqual(items, [])

    def test_watch_items_are_not_merged(self):
        PAGES["/a"] = (200, page("Funding Opportunities for Researchers Page", FILLER + "<p>NSF 26-501</p>"))
        PAGES["/b"] = (200, page("Funding Opportunities for Researchers Page", FILLER + "<p>Other.</p>"))
        _, _, items = self.run_scan(profile(channel("a", "/a"), channel("b", "/b")))
        self.assertEqual(sorted(i["channel"] for i in items), ["a", "b"])

    def test_network_down_empties_hand_offs(self):
        scan.playwright_available = lambda: False
        try:
            dead = {"id": "dead", "name": "dead", "means": "page", "handler": "page",
                    "url": f"http://127.0.0.1:{closed_port()}/x", "covers": "x"}
            prof = profile(dead, channel("js", "/js", handler="browser"))
            code, summary, _ = self.run_scan(prof)
        finally:
            scan.playwright_available = _playwright_available
        self.assertEqual(code, 2)
        self.assertTrue(summary["network_down"])
        self.assertEqual((summary["agent_checks"], summary["user_checks"]), ([], []))

    def test_robots_skip_goes_to_user(self):
        PAGES["/private"] = (200, page("Private", FILLER))
        prof = profile(channel("priv", "/private"), respect_robots=True)
        _, summary, items = self.run_scan(prof)
        self.assertEqual(items, [])
        self.assertEqual([e["kind"] for e in summary["user_checks"]], ["user"])
        self.assertEqual(summary["agent_checks"], [])

    def test_playwright_missing_is_a_browse_hand_off(self):
        scan.playwright_available = lambda: False
        try:
            _, summary, _ = self.run_scan(profile(channel("js", "/js", handler="browser")))
        finally:
            scan.playwright_available = _playwright_available
        self.assertEqual([e["kind"] for e in summary["agent_checks"]], ["browse"])
        self.assertEqual(summary["failed_channels"], [])

    def test_pages_folders_cleaned_only_when_marked(self):
        out = self.dir / "out"
        marked, other = out / "funding-scan-2027-01-01-pages", out / "funding-scan-2027-01-02-pages"
        for f in (marked, other):
            f.mkdir(parents=True)
            (f / "old.txt").write_text("x")
        (marked / scan.PAGES_MARKER).write_text("")
        PAGES["/p"] = (200, page("Prog", FILLER))
        self.run_scan(profile(channel("p", "/p")), state=False)
        self.assertFalse(marked.exists())
        self.assertTrue((other / "old.txt").exists())
        self.assertTrue((out / f"funding-scan-{TODAY.isoformat()}-pages" / "p.txt").exists())


class WebListing(Base):
    def listing(self, links):
        return page("Listing", "<h3>January 2, 2026</h3>" + links + "<p>" + "padding " * 300 + "</p>")

    def test_quiet_week_is_not_a_hand_off(self):
        PAGES["/l"] = (200, self.listing('<a href="/opp/1">Research grant opportunity number one</a>'))
        ch = channel("l", "/l", handler="web", link_pattern="/opp/")
        _, summary, items = self.run_scan(profile(ch), days=8)
        self.assertEqual(items, [])
        self.assertEqual(summary["agent_checks"], [])

    def test_no_match_at_all_is_a_hand_off(self):
        PAGES["/l"] = (200, self.listing('<a href="/about">About this office and its staff</a>'))
        ch = channel("l", "/l", handler="web", link_pattern="/opp/")
        _, summary, _ = self.run_scan(profile(ch))
        self.assertEqual([e["kind"] for e in summary["agent_checks"]], ["browse"])
        ch["may_be_empty"] = True
        _, summary, _ = self.run_scan(profile(ch))
        self.assertEqual(summary["agent_checks"], [])


class PlanAndCheck(Base):
    def test_check_reports_text_not_state(self):
        PAGES["/p"] = (200, page("Prog", FILLER))
        args = argparse.Namespace(channel=None, blocked=False)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scan.cmd_check(profile(channel("p", "/p")), args)
        self.assertIn("WATCHABLE", buf.getvalue())
        self.assertIn("characters in", buf.getvalue())

    def test_plan_warns_about_missing_covers(self):
        ch = channel("p", "/p")
        ch["covers"] = ""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scan.cmd_plan(profile(ch), argparse.Namespace())
        self.assertIn("Page watches with no covers text", buf.getvalue())


_playwright_available = scan.playwright_available


def _chromium_ok() -> bool:
    if not _playwright_available():
        return False
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch().close()
        return True
    except Exception:  # noqa: BLE001
        return False


@unittest.skipUnless(_chromium_ok(), "Playwright with Chromium is not installed")
class Rendered(Base):
    def test_browser_without_fields_is_a_watch(self):
        PAGES["/r"] = (200, page("Rendered", FILLER + '<nav><a href="/x">Navigation link text here</a></nav>'))
        _, summary, items = self.run_scan(profile(channel("r", "/r", handler="browser", wait_ms=0)))
        self.assertEqual([i["doc_type"] for i in items], ["page now watched"])
        self.assertEqual(self.state()["pages"]["r"]["how"], "rendered")

    def test_rendered_404_fails(self):
        _, summary, items = self.run_scan(profile(channel("r", "/missing", handler="browser", wait_ms=0)))
        self.assertEqual((items, summary["failed_channels"]), ([], ["r"]))

    def test_rendered_challenge_fails_as_blocked(self):
        PAGES["/c"] = (200, "<html><head><title>Just a moment...</title></head><body>checking</body></html>")
        _, summary, _ = self.run_scan(profile(channel("c", "/c", handler="browser", wait_ms=0)))
        self.assertEqual(summary["failed_channels"], ["c"])
        self.assertEqual(summary["blocked_channels"], ["c"])


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=1)
