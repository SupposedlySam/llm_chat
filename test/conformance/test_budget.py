"""A command that is told how long its caller will wait.

`LLM_CHAT_BUDGET` is the caller's deadline (docs/behaviors.md ENV-003). A
command that is killed reports nothing, so with a budget it stops first and
says which of the two it is: not sent (3), or possibly stored (4).
"""
import json
import time

from .harness import Case, proves
from .host import HostCase


class BudgetTest(Case):
    needs_faults = True

    @proves("ENV-003")
    def test_a_write_with_no_time_left_is_not_sent_and_is_3(self):
        room = self.opened()
        result = self.cli("say", room, "hello", env={"LLM_CHAT_BUDGET": "1"})
        self.assertEqual(result.code, 3, result)
        self.assertIn("NOT sent", result.err)
        self.assert_no_write("messages")

    @proves("ENV-003")
    def test_a_write_cut_off_by_the_budget_is_4_and_inside_it(self):
        room = self.opened()
        self.server.delay("messages", "create", 5, times=1)
        began = time.monotonic()
        result = self.cli("say", room, "hello", env={"LLM_CHAT_BUDGET": "3"})
        self.assertLess(time.monotonic() - began, 3.0, result)
        self.assertEqual(result.code, 4, result)

    @proves("ENV-003")
    def test_a_budget_that_is_no_number_is_ignored_and_zero_is_spent(self):
        room = self.opened()
        for budget, code in (("abc", 0), ("-1", 0), ("inf", 0), ("0", 3)):
            result = self.cli("say", room, "with %s" % budget,
                              env={"LLM_CHAT_BUDGET": budget})
            self.assertEqual(result.code, code, result)


class CountOnlyMovesForwardTest(Case):
    needs_faults = True

    @proves("SAY-017")
    def test_a_count_update_that_lands_late_does_not_set_it_back(self):
        # The first send gives up on its count update while the server still
        # has it. The second send moves the count to 2. Then the first one's
        # update, which says 1, is let go.
        room = self.opened()
        late = self.server.hold(
            "channels", "update",
            match=lambda r: any((u.get("object") or {}).get("message_count") == 1
                                for u in r.get("updates") or []))
        self.ok("say", room, "first", env={"LLM_CHAT_HTTP_TIMEOUT": "1"})
        self.assertTrue(late.holding(), "the first count update is not held")
        self.ok("say", room, "second")
        self.assertEqual(self.room_info(room)["message_count"], 2)
        late.release()
        self.assertTrue(late.judged.wait(5), "the late update never ran")
        self.assertEqual(self.room_info(room)["message_count"], 2)


class DeliveryDeadlineTest(HostCase):
    @proves("DELIV-007")
    def test_a_room_the_hook_had_no_time_for_goes_first_next_time(self):
        slow, other = self.opened(room=self.room("slow")), self.opened(
            room=self.room("other"))
        bob = self.host("bob", slow)
        bob.ok("join", other)
        self.say(slow, "from the slow room", "--to", "bob")
        self.say(other, "from the other room", "--to", "bob")

        def asks_slow(request):
            return slow in json.dumps(request)
        # Both looks at the slow room, so the second call shows the order.
        first = self.server.hold("messages", "list", match=asks_slow)
        again = self.server.hold("messages", "list", match=asks_slow)
        for turn, held in ((1, first), (2, again)):
            began = time.monotonic()
            context = bob.tool_call()
            self.assertLess(time.monotonic() - began, 10.0, "over the limit")
            self.assertTrue(held.holding(), "the slow room was not asked")
            (self.assertNotIn if turn == 1 else self.assertIn)(
                "from the other room", context)
        first.release()
        again.release()
        self.assertIn("from the slow room", bob.tool_call())
