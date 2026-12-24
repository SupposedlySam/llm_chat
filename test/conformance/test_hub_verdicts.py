"""HUB-003..HUB-007: whether the hub bridge is carrying a room, as `say`,
`read`, `channels` and `doctor` report it (README "Sharing a room with another
machine"; llms.txt §5).

One machine; the fake hub stands in for machine `bob`, whose agent `owner`
said something first, so `bob.owner` is a member here. Judged on what the
commands print, never on the bridge's record file. "One record per config" is
judged by `doctor` listing each config. A record older than five minutes
(HUB-003b) and a hub not answering for five minutes (HUB-004b) need a clock.
"""
import json
import os

from .bridges import HUB_ROOM as ROOM, HubCase
from .harness import proves

LEAVES = "will not leave this machine"


class VerdictCase(HubCase):
    def with_remote(self, hub):
        """A bridged room with `bob.owner` in it; the bridge's Leash."""
        self.host_answers()
        leash = self.bridged(hub)
        hub.post(ROOM, "bob", "bob.owner", "hi", 1)
        self.wait_said(self.a, "bob.owner", "hi")
        return leash

    def say(self, text="hello", room=ROOM, *more):
        return self.a.ok("say", room, text, *more).both

    def doctor(self):
        return self.a.ok("doctor").both

    def room_reports(self, room=ROOM):
        """What `read` and `channels` print about the room."""
        return (self.a.ok("read", room, "--peek").both,
                self.a.ok("channels").both)


class LiveTest(VerdictCase):
    @proves("HUB-004", "HUB-005", "HUB-006", "HUB-007")
    def test_a_live_bridge_warns_nothing_and_a_remote_agent_is_left_for(self):
        hub = self.hub()
        leash = self.with_remote(hub)
        said = self.say("are you there?", ROOM, "--to", "bob.owner")
        self.assertIn("LEFT FOR bob.owner — not live on their machine (their "
                      "session or their bridge is off; the hub cannot tell "
                      "which)", said)
        self.assertNotIn("NOT SENT", said)
        for text in (said,) + self.room_reports():
            self.assertNotIn(LEAVES, text.lower())
        doctor = self.doctor()
        self.assertIn("rooms: #%s" % ROOM, doctor)
        self.assertIn("running (pid %d), checked in" % leash.pgid, doctor)
        self.assertIn("hub answered", doctor)
        self.assertIn("last push", doctor)

    @proves("HUB-005")
    def test_a_room_that_is_not_bridged_gets_no_warning(self):
        hub = self.hub()
        self.with_remote(hub)
        self.a.ok("open", "acme-local")
        said = self.say("just here", "acme-local")
        for text in (said,) + self.room_reports("acme-local"):
            self.assertNotIn(LEAVES, text.lower())
            self.assertNotIn("hub bridge", text.lower())


class DownTest(VerdictCase):
    @proves("HUB-003", "HUB-004", "HUB-005", "HUB-006", "HUB-007", "SAY-011")
    def test_a_bridge_whose_process_is_gone_is_stopped(self):
        hub = self.hub()
        leash = self.with_remote(hub)
        pid = leash.pgid
        leash.kill()
        said = self.say("anyone?", ROOM, "--to", "bob.owner")
        self.assertIn("NOT RUNNING", said)
        self.assertIn(LEAVES, said.lower())
        self.assertIn("llm-chat-bridge", said)  # the command to start it
        self.assertIn("NOT SENT to bob.owner — this machine's hub bridge is "
                      "not running, so it has not left here", said)
        for text in self.room_reports():
            self.assertIn(LEAVES.replace("will not", "will NOT").lower(),
                          text.lower())
        doctor = self.doctor()
        self.assertIn("STOPPED", doctor)
        self.assertIn("pid %d is gone" % pid, doctor)
        self.assertIn("llm-chat-bridge", doctor)

    @proves("HUB-004", "HUB-005", "HUB-006", "HUB-007")
    def test_a_message_the_hub_refuses_holds_the_room(self):
        hub = self.hub()
        self.with_remote(hub)
        hub.refuse(ROOM, 403)
        self.say("refused one")
        self.wait(lambda: hub.posted(ROOM, status=403), "a refused push")
        said = self.say("behind it", ROOM, "--to", "bob.owner")
        self.assertIn("THE HUB REFUSED message #", said)
        self.assertIn("NOT SENT to bob.owner — the hub refused an earlier "
                      "message in this room", said)
        for text in self.room_reports():
            self.assertIn("refused", text.lower())
        self.assertIn("the hub REFUSED message #", self.doctor())
        # It goes through, and so does what waited behind it.
        hub.accept(ROOM)
        self.wait(lambda: any(m["text"] == "behind it"
                              for m in hub.messages(ROOM)), "the room to move")
        self.wait(lambda: "refused" not in self.say("clear?").lower(),
                  "the warning to clear")

    @proves("HUB-004", "HUB-005", "HUB-007")
    def test_a_room_in_the_config_with_no_bridge_has_no_record(self):
        hub = self.hub()
        self.a.ok("open", ROOM)
        self.hub_config(self.a, hub, "acme", [ROOM])
        said = self.say()
        self.assertIn("NO RECORD", said)
        self.assertIn(LEAVES.replace("will not", "will NOT").lower(),
                      said.lower())
        for text in self.room_reports():
            self.assertIn("no record", text.lower())
        self.assertIn("#%s is in" % ROOM, self.doctor())
        self.assertIn("NO RECORD of a bridge running it", self.doctor())

    @proves("HUB-004", "HUB-005", "HUB-007")
    def test_a_room_added_after_the_bridge_started_is_not_carried(self):
        hub = self.hub()
        leash = self.bridged(hub)
        self.a.ok("open", "acme-later")
        config = self.hub_config(self.a, hub, "acme", [ROOM, "acme-later"])
        said = self.say("too soon", "acme-later")
        self.assertIn("started before the room was added", said)
        self.assertIn("the running bridge does not carry it; restart it",
                      self.doctor())
        leash.release()
        self.start_hub(self.a)
        self.wait_member(self.a, "hub-bridge", room="acme-later")
        self.wait(lambda: LEAVES not in self.say("now", "acme-later").lower(),
                  "the restarted bridge to carry the room")
        self.assertTrue(os.path.exists(config))


class RecordsTest(VerdictCase):
    @proves("HUB-003", "HUB-007")
    def test_each_config_reports_and_a_deleted_one_is_retired(self):
        hub = self.hub()
        self.bridged(hub)
        self.a.ok("open", "acme-other")
        other = self.hub_config(self.a, hub, "acme", ["acme-other"],
                                name="other.json")
        second = self.start_hub(self.a, "--config", other)
        self.wait_member(self.a, "hub-bridge", room="acme-other")
        doctor = self.doctor()
        self.assertIn("rooms: #%s" % ROOM, doctor)
        self.assertIn("%s  rooms: #acme-other" % other, doctor)
        self.assertEqual(doctor.count("running (pid "), 2, doctor)
        # Stopped, then retired by deleting its config.
        second.kill()
        self.assertIn("NOT RUNNING", self.say("there?", "acme-other"))
        os.remove(other)
        self.assertIn("%s — retired (its config is gone), ignored" % other,
                      self.doctor())
        self.assertNotIn(LEAVES, self.say("there?", "acme-other").lower())

    @proves("HUB-003")
    def test_a_room_taken_out_of_a_config_is_retired(self):
        hub = self.hub()
        leash = self.bridged(hub)
        leash.kill()
        self.assertIn("NOT RUNNING", self.say("before"))
        with open(os.path.join(self.a.state, "bridge.json")) as f:
            config = json.load(f)
        self.a.write_config("bridge.json", dict(config, rooms=["acme-else"]))
        self.assertNotIn(LEAVES, self.say("after").lower())

    @proves("HUB-007")
    def test_none_configured_and_none_run(self):
        self.assertIn("hub bridge          none configured in this checkout, "
                      "and no hub bridge has run on this machine",
                      self.doctor())
