"""The bridges run on what the case gave them, and nothing else.

Each bridge is judged from what the fakes received: the Slack bridge's calls
all carry the bot token from the copy's slack.json (the fake answers any other
token `invalid_auth`), and the hub bridge's calls all carry the secret the
`security` stub prints (the fake hub refuses any other). The CLI they run
reaches the case's server and store. And this checkout's own `.llm_chat/`
holds no bridge file before or after.

The leash itself (a bridge's group dies with its runner) is proved with the
suite's own rules, in test_meta.py.
"""
import os

from .bridges import HUB_ROOM, HubCase
from .fakehub import SECRET
from .fakeslack import TOKEN
from .harness import ROOT, proves

OWN_STATE = os.path.join(ROOT, ".llm_chat")


def own_bridge_files():
    """{name: (size, mtime)} of every file in this checkout's own `.llm_chat/`
    that a bridge or its CLI calls could write."""
    try:
        names = os.listdir(OWN_STATE)
    except FileNotFoundError:
        return {}
    found = {}
    for name in names:
        if "slack" in name or "bridge" in name:
            st = os.stat(os.path.join(OWN_STATE, name))
            found[name] = (st.st_size, st.st_mtime_ns)
    return found


class IsolationTest(HubCase):
    def setUp(self):
        super().setUp()
        before = own_bridge_files()
        self.addCleanup(lambda: self.assertEqual(
            own_bridge_files(), before,
            "a bridge wrote into this checkout's own .llm_chat/"))

    @proves("SLACK-001")
    def test_the_slack_bridge_runs_on_the_copys_config_and_server(self):
        fake = self.slack()
        room = self.human_room(fake)
        self.start_slack()
        self.ok("say", room, "hello from the sandbox", agent="acme")
        self.wait_posts(fake, 1)
        self.assertTrue(any("hello from the sandbox" in t for t in fake.texts()))
        self.assertTrue(fake.calls)
        refused = [c for c in fake.calls
                   if isinstance(c.answer, dict)
                   and c.answer.get("error") == "invalid_auth"]
        self.assertEqual(refused, [], "a call carried a token other than %s"
                         % TOKEN)
        # The CLI the bridge ran reached the case's server: the claim it made
        # after posting is what empties the identity's waiting list there.
        self.wait(lambda: not self.ok("read", room, "--peek", "--json",
                                      agent="bob").json,
                  "the bridge's claim on the case's server")
        doctor = self.ok("doctor").out
        self.assertIn(self.a.checkout, doctor)

    @proves("HUB-001")
    def test_the_hub_bridge_reads_its_secret_through_the_command_given(self):
        hub = self.hub()
        self.bridged(hub)
        self.ok("say", HUB_ROOM, "hello hub", agent="acme")
        self.wait(lambda: any(m.get("text") == "hello hub"
                              for m in hub.messages(HUB_ROOM)),
                  "the message on the fake hub")
        with open(self.security_log) as f:
            asked = f.read()
        self.assertIn("find-generic-password -s llm-chat-hub -w", asked)
        refused = [c for c in hub.calls if c[2] is None]
        self.assertEqual(refused, [], "a call carried a secret other than %s"
                         % SECRET)
