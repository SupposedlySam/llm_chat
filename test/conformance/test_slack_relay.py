"""The Slack bridge relays one room both ways (README "Reaching a human").

Judged on the fake Slack's wire and the room's `read --json`: who a Slack
message wakes is the audience the room stores for it.
"""
import os

from .bridges import BridgeCase, wait_until
from .fakeslack import CHANNEL, TOKEN
from .harness import proves

NONE, ALL = "-", "*"


def by_text(transcript, text):
    found = [m for m in transcript if text in (m.get("text") or "")]
    return found[0] if found else None


class RelayTest(BridgeCase):
    @proves("SLACK-001", "SLACK-003")
    def test_check_sends_nothing_and_claims_nothing(self):
        fake = self.slack()
        room = self.human_room(fake)
        self.ok("say", room, "waiting for the human")
        result = self.a.run("llm-chat-slack", "--check")
        self.assertEqual(result.code, 0, result)
        self.assertIn("#%s" % room, result.out)
        self.assertEqual(fake.posts(), [], "--check posted")
        # Nothing was claimed: the bridge started afterwards still posts it.
        leash = self.start_slack()
        posts = self.wait_posts(fake, 1)
        self.assertIn("waiting for the human", posts[0]["text"])
        self.assertIn("acme", posts[0]["text"])
        leash.wait_log("bridging")

    @proves("SLACK-001")
    def test_who_a_slack_message_wakes(self):
        fake = self.slack()
        room = self.human_room(fake, members=("acme", "build",
                                              "refactor-agent"))
        self.ok("say", room, "may I deploy?")
        self.start_slack()
        post = self.wait_posts(fake, 1)[0]
        said = {
            "top level note": None,
            "a reply in the thread": post["ts"],
            "<!here> everyone stop": None,
            "build, are you there?": None,
            "refactor agent, please look": None,
            "I think the build is stuck": None,
        }
        for text, thread in said.items():
            fake.person_says(text, thread_ts=thread)
        transcript = self.wait(
            lambda: (lambda t: all(by_text(t, s) for s in said) and t)(
                self.a.transcript(room)),
            what="every Slack message in the room")
        audience = {text: by_text(transcript, text).get("audience")
                    for text in said}
        self.assertEqual(audience, {
            "top level note": NONE,
            "a reply in the thread": "acme",
            "<!here> everyone stop": ALL,
            "build, are you there?": "build",
            "refactor agent, please look": "refactor-agent",
            "I think the build is stuck": NONE,
        })
        for text in said:
            self.assertEqual(by_text(transcript, text)["from"], "bob")

    @proves("SLACK-001")
    def test_llm_chat_list_is_answered_in_slack_and_not_relayed(self):
        fake = self.slack()
        room = self.human_room(fake, members=("acme", "build"))
        self.start_slack()
        asked = fake.person_says("@llm_chat list")
        fake.person_says("after the list")
        self.wait(lambda: by_text(self.a.transcript(room), "after the list"),
                   what="the message after the list in the room")
        answers = self.wait_posts(fake, 1)
        self.assertEqual(answers[0].get("thread_ts"), asked)
        for name in ("acme", "build"):
            self.assertIn(name, answers[0]["text"])
        self.assertIsNone(by_text(self.a.transcript(room), "@llm_chat list"))


class SayReportsTheBridgeTest(BridgeCase):
    """SAY-013: in a room named for a person, `say` says whether a bridge
    really carries it. The fragments asserted are the ones llms.txt §5
    quotes; case is ignored where `say` and `doctor` capitalise differently."""

    def said(self, room, text="hello"):
        return self.ok("say", room, text).both.lower()

    @proves("SAY-013")
    def test_not_configured(self):
        """A config that names no room: nothing carries it. (With no
        slack.json at all this implementation says CANNOT TELL instead,
        which the docs do not list: SAY-013b.)"""
        fake = self.slack()
        self.a.write_config("slack.json", {"identity": "bob", "slack": {
            "bot_token": TOKEN, "channel": CHANNEL, "api_base": fake.api}})
        room = self.opened(room="acme_human")
        self.assertIn("nothing here leaves llm_chat", self.said(room))
        self.assertIn("no bridge configured — nothing here leaves llm_chat",
                      self.doctor_line(room))

    def doctor_line(self, room):
        """`doctor`'s line for #room, lower-cased."""
        out = self.ok("doctor").both.lower()
        lines = [l for l in out.splitlines() if l.strip().startswith("#" + room)]
        self.assertTrue(lines, out)
        return lines[0]

    @proves("SAY-013")
    def test_configured_for_another_room(self):
        fake = self.slack()
        self.slack_config(fake, "other_human")
        room = self.opened(room="acme_human")
        self.assertIn("not this room", self.said(room))
        self.assertIn("other_human", self.said(room))

    @proves("SAY-013")
    def test_configured_with_no_record_then_live_then_stopped(self):
        fake = self.slack()
        room = self.human_room(fake)
        self.assertIn("no record", self.said(room, "before"))
        leash = self.start_slack()
        self.wait_posts(fake, 1)
        live = self.said(room, "while it runs")
        for fragment in ("no record", "not getting through", "stopped "
                         "checking in", "not this room"):
            self.assertNotIn(fragment, live)
        leash.kill()
        self.assertIn("stopped checking in", self.said(room, "after"))

    @proves("SAY-013")
    def test_a_room_not_named_for_a_person_gets_no_report(self):
        fake = self.slack()
        self.slack_config(fake, "acme_human")
        room = self.opened(room="acme-work")
        said = self.said(room)
        for fragment in ("bridge", "slack", "no record"):
            self.assertNotIn(fragment, said)


class ConfigIsTheCheckoutsTest(BridgeCase):
    @proves("SLACK-001")
    def test_with_no_config_check_names_where_to_write_it(self):
        self.slack()
        result = self.a.run("llm-chat-slack", "--check")
        self.assertEqual(result.code, 1, result)
        self.assertIn(os.path.join(self.a.checkout, ".llm_chat", "slack.json"),
                      result.both)
