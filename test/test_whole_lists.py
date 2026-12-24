"""A list the server cuts short is read to its end.

zonai answers a list with at most 500 rows and says how many matched. The
client took the first 500 for all of them, so a machine with 1,444 memberships
showed rooms with nobody in them, and nothing said so (2026-12-24).
"""
import io
import json
import unittest
from contextlib import redirect_stdout

import support
from conformance import listing

cli = support.load("llm_chat", "cli_whole_lists")
SERVER = "http://127.0.0.1:1"


class WholeLists(unittest.TestCase):
    def setUp(self):
        self.fake = support.FakeServer()
        real = cli.call
        cli.call = self.fake.call
        self.addCleanup(setattr, cli, "call", real)

    def fill(self, count, channel="room"):
        for n in range(1, count + 1):
            self.fake.membership(channel, "m%04d" % n, created_at=n)

    def lists(self):
        return [c for c in self.fake.calls if c[1] == "/db/list"]

    def between(self, act, times=1):
        """Run `act` once a page has been answered, `times` times."""
        left = [times]

        def call(server, method, path, body=None, query=None, timeout=10):
            answer = self.fake.call(server, method, path, body, query, timeout)
            if "order_by" in query and left[0]:
                left[0] -= 1
                act()
            return answer
        cli.call = call

    def test_every_row_past_the_first_500_is_there_once_and_in_order(self):
        self.fill(1203)
        got = cli.rows(SERVER, "memberships")
        self.assertEqual([m["identity"] for m in got],
                         ["m%04d" % n for n in range(1, 1204)])

    def test_a_list_that_fits_costs_ONE_request(self):
        for count in (0, 3, 500):
            with self.subTest(rows=count):
                self.fake.tables.clear()
                self.fake.calls.clear()
                self.fill(count)
                self.assertEqual(len(cli.rows(SERVER, "memberships")), count)
                self.assertEqual(len(self.lists()), 1)

    def test_the_filter_holds_on_every_page(self):
        self.fill(700)
        self.fill(700, channel="other")
        got = cli.rows(SERVER, "memberships", cli.eq("channel", "room"))
        self.assertEqual(len(got), 700)
        self.assertEqual({m["channel"] for m in got}, {"room"})

    def test_a_server_that_does_not_say_the_TOTAL_is_read_to_a_short_page(self):
        """zonai leaves `total` out when counting would need a table scan."""
        self.fill(1000)

        def call(*a, **kw):
            answer = self.fake.call(*a, **kw)
            answer["data"].pop("total", None)
            return answer
        cli.call = call
        self.assertEqual(len(cli.rows(SERVER, "memberships")), 1000)

    def test_a_row_that_lands_BEHIND_the_page_is_read_too(self):
        """Ids are random, so a new row can sort before the pages already
        read. Missed, it would be a message `read` steps its cursor over."""
        self.fill(600)
        self.between(lambda: self.fake.membership("aaa", "late",
                                                  created_at=9999))
        got = cli.rows(SERVER, "memberships")
        self.assertEqual(len(got), 601)
        self.assertEqual(got[-1]["identity"], "late")

    def test_a_list_that_NEVER_HOLDS_STILL_is_refused_as_LATER(self):
        self.fill(600)
        n = iter(range(100))
        self.between(lambda: self.fake.membership("aaa", "late%d" % next(n)),
                     times=100)
        with self.assertRaises(cli.Throttled) as stop:
            cli.rows(SERVER, "memberships")
        self.assertIn("memberships", str(stop.exception))
        self.assertLess(len(self.lists()), 20, "it did not give up")

    def test_a_server_that_does_not_PAGE_is_refused_not_believed(self):
        self.fill(600)

        def call(server, method, path, body=None, query=None, timeout=10):
            query = {k: v for k, v in query.items() if k != "order_by"}
            self.fake.tables["memberships"].reverse()
            return self.fake.call(server, method, path, body, query, timeout)
        cli.call = call
        with self.assertRaises(SystemExit) as stop:
            cli.rows(SERVER, "memberships")
        self.assertIn("500", str(stop.exception))

    def test_a_refused_PAGE_is_refused(self):
        self.fill(600)

        def call(server, method, path, body=None, query=None, timeout=10):
            if "order_by" in query:
                return {"error": "HTTP 500", "body": "no", "landed": False}
            return self.fake.call(server, method, path, body, query, timeout)
        cli.call = call
        with self.assertRaises(SystemExit) as stop:
            cli.rows(SERVER, "memberships")
        self.assertIn("HTTP 500", str(stop.exception))

    def test_channels_names_the_members_past_the_cap(self):
        for n in range(40):
            self.fake.channel("other%d" % n)
            self.fill(15, channel="other%d" % n)
        self.fake.channel("last", created_at=5)
        self.fake.membership("last", "bob")
        out = io.StringIO()
        with redirect_stdout(out):
            cli.do_channels(SERVER, as_json=True)
        rooms = {c["name"]: c["members"] for c in json.loads(out.getvalue())}
        self.assertEqual(rooms["last"], ["bob"])

    def test_the_newest_message_is_asked_for_and_not_searched_for(self):
        """`last_activity` read every message on the server to find one."""
        for n in range(1, 700):
            self.fake.message("room", n, "bob", "x", created_at=n * 1000)
        self.fake.message("room", 700, "bob", "x", created_at=5000)
        at, what = cli.last_activity(SERVER, "/nonexistent")
        self.assertEqual((at, what), (699.0, "a message"))
        self.assertEqual(len(self.lists()), 1)


class OwedReadsItsOwnRooms(unittest.TestCase):
    """The turn-end check asks only about the rooms it was asked about."""

    def test_the_store_leaves_other_rooms_on_the_server(self):
        fake = support.FakeServer()
        real = cli.call
        cli.call = fake.call
        self.addCleanup(setattr, cli, "call", real)
        for room in ("mine", "too", "theirs"):
            fake.channel(room)
            fake.membership(room, "me")
            fake.message(room, 1, "bob", "hi")
        store = cli.Store(SERVER, ["mine", "too"])
        self.assertEqual(set(store.channels), {"mine", "too"})
        self.assertEqual(set(store.members), {"mine", "too"})
        self.assertEqual(set(store.messages), {"mine", "too"})

    def test_an_agent_in_120_rooms_is_answered_about_all_of_them(self):
        fake = support.FakeServer()
        real = cli.call
        cli.call = fake.call
        self.addCleanup(setattr, cli, "call", real)
        names = ["room%d" % n for n in range(120)]
        for room in names:
            fake.channel(room)
        self.assertEqual(set(cli.Store(SERVER, names).channels), set(names))


class TheFakeAnswersLikeTheServer(unittest.TestCase):
    """What was measured on the real server, 2026-12-24 (listing.py)."""
    ROWS = [{"id": "r%04d" % n, "n": n % 7 or None} for n in range(900)]

    def ask(self, **request):
        return listing.answer(self.ROWS, request)

    def test_no_limit_gets_past_the_cap_and_the_total_says_so(self):
        for request in ({}, {"limit": None}, {"limit": 1000}):
            page = self.ask(**request)
            self.assertEqual((len(page["items"]), page["total"]), (500, 900))

    def test_limit_offset_and_order(self):
        page = self.ask(limit=2, offset=1,
                        order_by=[{"column": "id", "direction": "desc"}])
        self.assertEqual([r["id"] for r in page["items"]], ["r0898", "r0897"])
        self.assertIsNone(self.ask(order_by=[{"column": "n"}])["items"][0]["n"])

    def test_or(self):
        page = self.ask(where={"type": "or", "conditions": [
            {"type": "eq", "column": "id", "value": "r0001"},
            {"type": "eq", "column": "id", "value": "r0002"}]})
        self.assertEqual(page["total"], 2)
