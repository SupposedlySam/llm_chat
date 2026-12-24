"""SLACK-005: when Slack's answer is lost, the bridge looks before posting
again, so a message is neither lost nor posted twice.

The fake Slack stores a post and then drops the connection (`lose_answer`),
or stores it and holds the answer while the bridge is killed (`hold_answer`).
Judged by how many bot posts carry the text, the bridge's log
(`ALREADY IN SLACK`, `RESENT`), and the order of the fake's calls: a look
that failed is followed by no post.

Also here, the design's lost-or-doubled cases for the Slack bridge: a bridge
killed between Slack taking a post and the claim, a `say` into the room killed
after it landed, the server restarted under the bridge, and a room deleted and
opened again.
"""
from .bridges import BridgeCase
from .harness import proves


class LookBeforePostingTest(BridgeCase):
    def carrying(self, fake, text):
        return [m for m in fake.texts() if text in m]

    def lost_once(self, mode):
        fake = self.slack()
        fake.metadata(mode)
        room = self.human_room(fake)
        fake.lose_answer("chat.postMessage")
        self.ok("say", room, "said once")
        self.ok("say", room, "said after")
        leash = self.start_slack()
        self.wait(lambda: self.carrying(fake, "said after"), "the next post")
        self.assertEqual(len(self.carrying(fake, "said once")), 1, fake.texts())
        self.assertIn("ALREADY IN SLACK", leash.log())
        return fake

    @proves("SLACK-005")
    def test_a_lost_answer_is_found_by_its_stamp(self):
        fake = self.lost_once("accept")
        stamped = [c for c in fake.posts()
                   if (c.body or {}).get("metadata")]
        self.assertTrue(stamped, "no post carried metadata")
        meta = stamped[0].body["metadata"]
        self.assertEqual(meta.get("event_type"), "llm_chat_relay")
        self.assertEqual(set(meta.get("event_payload") or {}) & {"room", "seq"},
                         {"room", "seq"})

    @proves("SLACK-005")
    def test_a_lost_answer_is_found_by_its_text_when_the_stamp_is_refused(self):
        self.lost_once("refuse")

    @proves("SLACK-005")
    def test_a_lost_answer_is_found_by_its_text_when_no_stamp_is_visible(self):
        self.lost_once("strip")

    @proves("SLACK-005")
    def test_a_look_that_fails_posts_nothing(self):
        fake = self.slack()
        room = self.human_room(fake)
        fake.lose_answer("chat.postMessage")
        # Two looks refused before the first post (the look at startup) and
        # two after the lost one. A look asks to see the stamps.
        refused = {"before": 0, "after": 0}

        def a_look_to_refuse(query):
            if query.get("include_all_metadata") != "true":
                return False
            when = "after" if any(c.method == "chat.postMessage"
                                  for c in list(fake.calls)) else "before"
            if refused[when] >= 2:
                return False
            refused[when] += 1
            return True
        fake.refuse("conversations.history", "internal_error", times=4,
                    when=a_look_to_refuse)
        self.ok("say", room, "said once")
        leash = self.start_slack()
        leash.wait_log("ALREADY IN SLACK")
        self.assertEqual(refused, {"before": 2, "after": 2})
        last_look = None
        for call in list(fake.calls):
            if call.method == "conversations.history" and \
                    call.params.get("include_all_metadata") == "true":
                last_look = call
            elif call.method == "chat.postMessage":
                self.assertTrue(last_look and isinstance(last_look.answer, dict)
                                and last_look.answer.get("ok"),
                                "posted while it could not look")
                last_look = None
        self.assertEqual(len(self.carrying(fake, "said once")), 1)

    @proves("SLACK-005")
    def test_a_post_that_did_not_land_is_resent_after_the_look(self):
        fake = self.slack()
        room = self.human_room(fake)
        fake.fail("chat.postMessage", 503)
        self.ok("say", room, "said once")
        leash = self.start_slack()
        leash.wait_log("RESENT")
        self.assertEqual(len(self.carrying(fake, "said once")), 1)
        methods = [c.method for c in fake.calls
                   if c.method != "conversations.replies"]
        first = methods.index("chat.postMessage")
        self.assertEqual(methods[first + 1], "conversations.history",
                         "it posted again without looking: %s" % methods)


class KilledAndRestartedTest(BridgeCase):
    @proves("SLACK-005")
    def test_a_bridge_killed_before_its_claim_does_not_post_twice(self):
        fake = self.slack()
        room = self.human_room(fake)
        reached = fake.hold_answer("chat.postMessage")
        self.ok("say", room, "said once")
        first = self.start_slack()
        self.assertTrue(reached.wait(30), "the post never reached Slack")
        first.kill()
        second = self.start_slack()
        second.wait_log("ALREADY IN SLACK")
        self.ok("say", room, "said after")
        self.wait(lambda: any("said after" in t for t in fake.texts()),
                  "the next post")
        self.assertEqual(len([t for t in fake.texts() if "said once" in t]), 1)

    @proves("SLACK-002")
    def test_a_relay_killed_after_its_say_landed_stores_it_once(self):
        fake = self.slack()
        room = self.human_room(fake)
        hold = self.server.hold("messages", "create", after_apply=True)
        first = self.start_slack()
        first.wait_log("bridging")
        fake.person_says("from the phone")
        self.wait(hold.holding, "the relay's say to reach the server")
        first.kill()
        hold.release()
        self.start_slack()
        fake.person_says("and then this")
        said = [m.get("text") for m in self.wait(
            lambda: (lambda t: any(m.get("text") == "and then this"
                                   for m in t) and t)(self.a.transcript(room)),
            "the next message in the room")]
        self.assertEqual(said.count("from the phone"), 1, said)

    @proves("SLACK-002", "SLACK-003")
    def test_a_server_restart_loses_and_doubles_nothing(self):
        fake = self.slack()
        room = self.human_room(fake)
        leash = self.start_slack()
        leash.wait_log("bridging")
        self.server.stop()
        fake.person_says("while it was down")
        leash.wait_log("could not relay")
        self.server.start(int(self.server.url.rsplit(":", 1)[1]))
        self.ok("say", room, "after it came back")
        self.wait(lambda: any("after it came back" in t for t in fake.texts()),
                  "the agent's message in Slack")
        said = [m.get("text") for m in self.wait(
            lambda: (lambda t: any(m.get("text") == "while it was down"
                                   for m in t) and t)(self.a.transcript(room)),
            "the human's message in the room")]
        self.assertEqual(said.count("while it was down"), 1, said)
        self.assertEqual(len([t for t in fake.texts()
                              if "after it came back" in t]), 1)


class ReopenedRoomTest(BridgeCase):
    @proves("SLACK-006")
    def test_a_deleted_room_stops_the_bridge_and_a_reopened_one_is_read_anew(self):
        fake = self.slack()
        # No stamp is visible, so a look compares text and the new room's
        # messages are not mistaken for the old room's posts (that case is
        # SLACK-005b, in test_questionable).
        fake.metadata("strip")
        room = self.human_room(fake)
        for text in ("old one", "old two", "old three"):
            self.ok("say", room, text)
        leash = self.start_slack()
        self.wait_posts(fake, 3)
        self.ok("delete", room, "--yes")
        leash.wait_exit()
        self.human_room(fake)
        # Below the old room's last seq: a saved place kept from the old
        # room would pass over both.
        self.ok("say", room, "new one")
        self.ok("say", room, "new two")
        self.start_slack()
        self.wait_posts(fake, 5)
        self.assertEqual([t for t in fake.texts() if "new " in t][:2],
                         [t for t in fake.texts() if "new one" in t] +
                         [t for t in fake.texts() if "new two" in t])
