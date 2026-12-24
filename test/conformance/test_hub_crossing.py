"""HUB-001, HUB-002: the hub bridge copies its rooms to a hub and back (README
"Sharing a room with another machine").

Two machines, each its own copy, store and server, share one fake hub; or one
machine, with the fake hub standing in for the other. Judged on each room's
`read --json`, `channels --json`, `who`, and the hub's log. The hub refusing a
message outside the sender's namespace is the hub's own promise, judged by the
hub's suite (HUB-001b); REMOTE ending two minutes after a bridge stops needs a
clock (HUB-001c).
"""
import time

from .bridges import HUB_ROOM as ROOM, HubCase
from .harness import proves

class TwoMachinesTest(HubCase):
    @proves("HUB-001")
    def test_a_room_crosses_both_ways_and_nothing_is_doubled(self):
        hub = self.hub()
        b = self.machine("b")
        self.bridged(hub)
        self.bridged(hub, b, "bob", agent="owner")
        # Each side's members appear on the other under their namespace.
        self.wait_member(self.a, "bob.owner")
        self.wait_member(b, "acme.acme", agent="owner")
        self.a.ok("say", ROOM, "hello bob", "--to", "bob.owner")
        got = self.wait(lambda: [m for m in b.transcript(ROOM, "owner")
                                 if m["text"] == "hello bob"],
                        "the message on machine b")
        self.assertEqual(got[0]["from"], "acme.acme")
        self.assertIn("owner", got[0].get("audience") or [], got[0])
        # Busy both ways at once: each machine's messages, interleaved.
        for i in range(6):
            self.a.ok("say", ROOM, "a%d" % i)
            b.ok("say", ROOM, "b%d" % i, agent="owner")
        self.wait_said(self.a, "bob.owner", "b5")
        self.wait_said(b, "acme.acme", "a5", agent="owner")
        for machine, agent in ((self.a, "acme"), (b, "owner")):
            texts = [t for _, t in self.said(machine, agent)]
            for text in ["hello bob"] + ["a%d" % i for i in range(6)] \
                    + ["b%d" % i for i in range(6)]:
                self.assertEqual(texts.count(text), 1, (machine.name, texts))
            for side in "ab":
                mine = [t for t in texts if t[:1] == side and t[1:].isdigit()]
                self.assertEqual(mine, ["%s%d" % (side, i) for i in range(6)])
        # The hub holds each once: no echo went back up.
        texts = [m["text"] for m in hub.messages(ROOM)]
        self.assertEqual(texts.count("hello bob"), 1, texts)
        self.assertEqual(texts.count("b0"), 1, texts)


class OneMachineTest(HubCase):
    """The fake hub stands in for machine `bob`."""

    @proves("HUB-001")
    def test_topic_leave_and_close_cross(self):
        hub = self.hub()
        self.bridged(hub)
        hub.post(ROOM, "bob", "bob.owner", "hi", 1)
        self.wait_said(self.a, "bob.owner", "hi")
        self.a.ok("topic", ROOM, "the release")
        self.wait(lambda: any(m["kind"] == "topic" and m["from"] == "acme.acme"
                              for m in hub.messages(ROOM)),
                  "the topic change on the hub")
        hub.post(ROOM, "bob", "bob.owner", "bob.owner set the topic",
                 2, kind="topic", extra={"topic": "their topic"})
        self.wait(lambda: self.channel(self.a)["topic"] == "their topic",
                  "the far side's topic here")
        hub.post(ROOM, "bob", "bob.owner", "bob.owner left", 3, kind="leave")
        # `leave` marks a member done; it stays listed (as a local leave does).
        self.wait(lambda: "bob.owner" in self.channel(self.a)["done"],
                  "bob.owner done in the room here")
        hub.post(ROOM, "bob", "bob.other", "closed — done", 4, kind="close",
                 extra={"reason": "done"})
        self.wait(lambda: self.channel(self.a)["closed"],
                  "the room closed here")

    @proves("HUB-001")
    def test_a_briefing_does_not_cross(self):
        hub = self.hub()
        self.bridged(hub)
        self.a.ok("briefing", ROOM, "house rules here")
        self.a.ok("say", ROOM, "after the briefing")
        self.wait(lambda: any(m["text"] == "after the briefing"
                              for m in hub.messages(ROOM)),
                  "the message after the briefing on the hub")
        for m in hub.messages(ROOM):
            self.assertNotIn("house rules here", m["text"], m)

    @proves("HUB-001")
    def test_a_broadcast_room_is_never_bridged(self):
        hub = self.hub()
        self.a.ok("open", ROOM, "--broadcast")
        self.a.ok("say", ROOM, "to everyone")
        self.hub_config(self.a, hub, "acme", [ROOM])
        leash = self.start_hub(self.a)
        leash.wait_log("REFUSING to bridge #%s" % ROOM)
        self.assertEqual(hub.posted(ROOM), [])

    @proves("HUB-001", "WHO-001")
    def test_a_remote_agent_is_live_while_its_bridge_publishes(self):
        self.host_answers()
        hub = self.hub()
        hub.present("bob.owner", "bob")
        self.bridged(hub)
        hub.post(ROOM, "bob", "bob.owner", "hi", 1)
        self.wait_said(self.a, "bob.owner", "hi")
        self.wait(lambda: "REMOTE" in self.a.ok("who").both,
                  "bob.owner listed as REMOTE by `who`")
        who = self.a.ok("who").both
        self.assertIn("bob.owner", who)

    @proves("HUB-002")
    def test_a_delivery_the_bridge_retries_is_stored_once(self):
        hub = self.hub()
        self.bridged(hub)
        hub.post(ROOM, "bob", "bob.owner", "once", 1)
        self.wait_said(self.a, "bob.owner", "once")
        # The hub hands the message again with the next one: the bridge
        # offers both, in order, and the first is not stored twice.
        hub.post(ROOM, "bob", "bob.owner", "twice?", 2)
        hub.replay(ROOM)
        self.wait(lambda: hub.replayed(ROOM), "the hub to hand it again")
        self.wait_said(self.a, "bob.owner", "twice?")
        self.assertEqual(self.said(self.a).count(("bob.owner", "once")), 1,
                         self.said(self.a))


class RestartTest(HubCase):
    @proves("HUB-001", "HUB-002")
    def test_a_server_restart_loses_and_doubles_nothing(self):
        hub = self.hub()
        self.bridged(hub)
        self.a.ok("say", ROOM, "before")
        self.wait(lambda: any(m["text"] == "before"
                              for m in hub.messages(ROOM)), "before on the hub")
        port = int(self.a.url.rsplit(":", 1)[1])
        self.a.server.stop()
        hub.post(ROOM, "bob", "bob.owner", "while down", 1)
        asked = hub.gets(ROOM)
        # Room for a bridge that reads the hub meanwhile to mishandle what it
        # got; one that waits for its own server first has nothing to lose.
        settled = time.time() + 2
        self.wait(lambda: hub.gets(ROOM) >= asked + 2
                  or time.time() > settled, "a few cycles with it down")
        self.a.server.start(port)
        self.wait_said(self.a, "bob.owner", "while down")
        self.a.ok("say", ROOM, "after")
        self.wait(lambda: any(m["text"] == "after"
                              for m in hub.messages(ROOM)), "after on the hub")
        texts = [m["text"] for m in hub.messages(ROOM)]
        for text in ("before", "after"):
            self.assertEqual(texts.count(text), 1, texts)
        self.assertEqual(self.said(self.a).count(("bob.owner", "while down")),
                         1)
