"""A command that is told how long its caller will wait.

`LLM_CHAT_BUDGET` is the caller's deadline (docs/behaviors.md ENV-003). A
command that is killed reports nothing, so with a budget it stops first and
says which of the two it is: not sent (3), or possibly stored (4).

NO CASE HERE READS A CLOCK. On a loaded machine a command can spend its
budget before it asks anything, and giving up then is right, so a case that
expects it to get further tries again (TRIES). What must hold on every try,
however slow the machine, is asserted on every try.
"""
import json

from .harness import Case, proves
from .host import HostCase

TRIES = 8


class BudgetTest(Case):
    needs_faults = True

    @proves("ENV-003")
    def test_a_write_with_no_time_left_is_not_sent_and_is_3(self):
        # 1.5 s less the 0.5 s kept back never leaves a write its 1 s, and
        # leaves the reads before it the most time that is still true of.
        room = self.opened()
        for _ in range(TRIES):
            result = self.cli("say", room, "hello",
                              env={"LLM_CHAT_BUDGET": "1.5"})
            self.assertEqual(result.code, 3, result)
            self.assert_no_write("messages")
            if "NOT sent" in result.err:
                return
        self.fail("no try got as far as the write: %r" % result)

    @proves("ENV-003")
    def test_a_write_cut_off_by_the_budget_is_4(self):
        # The server never answers, and nothing else would stop the command
        # before the hold does: still held means the budget ended it.
        room = self.opened()
        for _ in range(TRIES):
            unanswered = self.server.hold("messages", "create")
            result = self.cli("say", room, "hello",
                              env={"LLM_CHAT_BUDGET": "4",
                                   "LLM_CHAT_HTTP_TIMEOUT": "60"})
            if unanswered.reached.is_set():
                break
            self.assertEqual(result.code, 3, result)
        self.assertTrue(unanswered.holding(), result)
        self.assertEqual(result.code, 4, result)
        unanswered.release()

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
    def test_a_room_that_never_answers_holds_back_no_other_room(self):
        slow, other = self.opened(room=self.room("slow")), self.opened(
            room=self.room("other"))
        bob = self.host("bob", slow)
        bob.ok("join", other)
        self.say(slow, "from the slow room", "--to", "bob")
        self.say(other, "from the other room", "--to", "bob")

        def asks_slow(request):
            return slow in json.dumps(request)
        # No look at the slow room is ever answered, so each uses up the call
        # it is made in. Asked first every time, it would keep the other
        # room's message back for good.
        looks = [self.server.hold("messages", "list", match=asks_slow)
                 for _ in range(TRIES)]
        context = ""
        for _ in range(TRIES):
            context += bob.tool_call()
            if context and looks[0].reached.is_set():
                break
        self.assertIn("from the other room", context)
        self.assertTrue(looks[0].reached.is_set(), "nothing was slow here")
        self.assertNotIn("from the slow room", context)
        for look in looks:
            look.release()
        for _ in range(TRIES):
            context = bob.tool_call()
            if context:
                break
        self.assertIn("from the slow room", context)
