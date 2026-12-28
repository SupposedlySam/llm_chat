"""With no session id, an undelivered wake goes to the project's own
`.llm_chat/wake.undelivered` (LEGACY-003).

The host runs its hooks with CLAUDE_CODE_SESSION_ID unset, which is how a
program with no session reaches them. The listener's post fails as in
test_wake_backoff: its inbox goes away between its look and its post. The
text must land in `<project>/.llm_chat/wake.undelivered`, no session
directory may hold one, and `doctor`, run with no session, names that file.
"""
import glob
import os

from .harness import proves
from .host import HostCase, new_listener, ready_listener, wait_until
from .test_wake_backoff import fail_the_next_post

NO_SESSION = {"CLAUDE_CODE_SESSION_ID": ""}


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


class TerminalUndeliveredTest(HostCase):
    rows_judged = ("LEGACY-003",)

    def armed_without_session(self, bob, state):
        """Stop, then wait until wake.alive in the project's own state names
        a new listener that is ready."""
        before = ready_listener(state)
        bob.stop()
        self.assertTrue(new_listener(state, before), "no listener armed "
                        "without a session: %s" % os.listdir(state))

    @proves("LEGACY-003")
    def test_with_no_session_the_text_goes_to_the_projects_own_file(self):
        room = self.opened()
        bob = self.host("bob", room, setup=False,
                        env={"CLAUDE_CODE_SESSION_ID": None})
        bob.ok("setup", room, env=NO_SESSION)
        state = os.path.join(self.project("bob"), ".llm_chat")
        self.armed_without_session(bob, state)
        fail_the_next_post(self, bob, room, "nobody's session")
        path = os.path.join(state, "wake.undelivered")
        saved = wait_until(lambda: "nobody's session" in read(path))
        self.assertTrue(saved, os.listdir(state))
        self.assertEqual(glob.glob(os.path.join(state, "sessions", "*",
                                                "wake.undelivered")), [])
        doctor = bob.cli("doctor", env=NO_SESSION).both
        self.assertIn("UNDELIVERED WAKES", doctor)
        self.assertIn(path, doctor)
