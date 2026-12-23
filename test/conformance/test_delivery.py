"""Delivery while working, exactly-once across paths, and who a message wakes.

The PostToolUse hook is run after a fake tool call; the listener is armed by
the Stop hook. What is judged is the context a hook injects and what reaches
the session's inbox. See docs/delivery-model.md for the states.
"""
from .harness import proves
from .host import HostCase

HEADER = "New llm_chat messages"


class WorkingDeliveryTest(HostCase):
    rows_judged = ("DELIV-001", "DELIV-002", "DELIV-003")

    @proves("DELIV-001")
    def test_a_tool_call_delivers_new_messages_once_under_the_header(self):
        room = self.opened()
        bob = self.host("bob", room)
        self.say(room, "the build is green", "--to", "bob")
        context = bob.tool_call()
        self.assertEqual(context.count(HEADER), 1, context)
        self.assertIn("the build is green", context)
        # Delivered is delivered: the next tool call has nothing to add.
        self.assertEqual(bob.tool_call(), "")
        self.say(room, "and the tests", "--to", "bob")
        later = bob.tool_call()
        self.assertIn("and the tests", later)
        self.assertNotIn("the build is green", later)

    @proves("DELIV-002")
    def test_messages_to_you_come_in_full_and_room_traffic_as_a_pointer(self):
        room = self.opened()
        bob = self.host("bob", room)
        first = None
        for n in range(1, 5):
            said = self.say(room, "room note %d" % n)
            first = first or int(said.out.split("sent #", 1)[1].split()[0])
        self.say(room, "for bob only", "--to", "bob")
        context = bob.tool_call()
        self.assertIn("for bob only", self.full_part(context))
        for n in range(1, 5):
            self.assertNotIn("room note %d" % n, self.full_part(context))
        pointer = self.passive_part(context)
        self.assertIn("from acme", pointer)
        self.assertIn("read %s --since %d --peek" % (room, first - 1), pointer)
        previews = sum(("room note %d" % n) in pointer for n in range(1, 5))
        self.assertGreaterEqual(previews, 1, pointer)
        self.assertLessEqual(previews, 3, pointer)


class ExactlyOnceTest(HostCase):
    rows_judged = ("DELIV-003",)

    @proves("DELIV-003")
    def test_a_message_the_wake_carried_is_not_delivered_again(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        self.say(room, "only once", "--to", "bob")
        self.assertIn("only once", self.wake_of(bob))
        # The turn the wake starts: its tool call must not repeat it.
        self.assertNotIn("only once", bob.turn())
        pending = bob.ok("pending", room).json
        self.assertEqual(pending.get("pending"), 0, pending)

    @proves("DELIV-003")
    def test_a_message_delivered_while_working_does_not_wake_later(self):
        room = self.opened()
        bob = self.host("bob", room)
        self.say(room, "seen at work", "--to", "bob")
        self.assertIn("seen at work", bob.tool_call())
        bob.armed()
        self.say(room, "marker", "--to", "bob")
        text = self.wake_of(bob)
        self.assertIn("[acme → you] marker", text)
        self.assertNotIn("seen at work", text)

    @proves("DELIV-003")
    def test_a_message_sent_while_the_listener_arms_still_wakes_once(self):
        # Between the Stop hook's last look and the listener waiting on its
        # bell, a message has no bell to ring. The listener's opening passes
        # must find it.
        room = self.opened()
        bob = self.host("bob", room)
        before = bob.alive_mark()
        runs = bob.start("Stop")
        self.say(room, "in the gap", "--to", "bob")
        for run in runs:
            run.finish()
        bob.settled(before)
        text = self.wake_of(bob)
        self.assertIn("in the gap", text)
        self.assertNotIn("in the gap", bob.turn())
        self.assertEqual(len(bob.inbox.posts), 1)

    @proves("DELIV-003")
    def test_your_own_messages_never_come_back(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.ok("say", room, "said while working")
        self.assertEqual(bob.tool_call(), "")
        bob.armed()
        said = bob.ok("say", room, "said while idle")
        self.assert_rang(said)
        # A barrier, not a wait: a wake now posts once and the listener
        # leaves, so had bob's own line woken it, this would not be first.
        self.say(room, "marker", "--to", "bob")
        text = self.wake_of(bob)
        self.assertIn("[acme → you] marker", text)
        self.assertNotIn("said while", text)


class WhoIsWokenTest(HostCase):
    rows_judged = ("ADDR-005", "ADDR-006")

    @proves("ADDR-005")
    def test_a_name_in_the_text_wakes_nobody(self):
        room = self.opened()
        bob = self.host("bob", room)
        self.joined(room, "carol")
        bob.armed()
        for said in (self.say(room, "see @bob here", "--to", "carol"),
                     self.say(room, "@bob please look", "--to-none")):
            # What say reports for the message under test, not only silence.
            self.assert_rang(said)
            self.assertNotIn("wakes bob", said.out)
        # The listener is still waiting; the marker is the first wake.
        self.say(room, "marker", "--to", "bob")
        text = self.wake_of(bob)
        self.assertIn("[acme → you] marker", text)
        self.assertNotIn("[acme → you] see @bob", text)
        self.assertNotIn("[acme → you] @bob", text)
        self.assertNotIn("[acme → the whole room] @bob", text)
        self.assertEqual(len(bob.inbox.posts), 1)

    @proves("ADDR-006")
    def test_an_fyi_to_you_wakes_you_and_is_not_owed(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        said = self.say(room, "FYI: the deploy moved", "--to", "bob")
        self.assert_rang(said, "bob")
        self.assertIn("FYI: the deploy moved", self.wake_of(bob))
        owed = bob.cli("owed", "--json")
        self.assertEqual(owed.code, 0, owed)
        self.assertEqual(owed.json.get("owed"), [], owed)
