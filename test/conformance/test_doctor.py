"""`doctor`, and what it (and the delivery hook) say about the wiring.

Judged by what the report names, not its wording: the server's address, the
room and who posts there, each hook the repo has registered (by the name of
the program its command runs, read from the settings setup wrote), and the
copy the hooks use when doctor runs from another one. The report never names
this checkout's programs or its state, and running it leaves that state alone.

Not judged (DOC-001b): the server's bind, its store and the listener's
process, which need the real server and the real machine.

LEGACY-007, the half about older hook scripts: a repo wired from copy A,
whose hook scripts then change (every text file gets a newline, and the
fingerprint is checked to differ first). Doctor and the delivery hook must
then say so, naming both fingerprints, and give A's re-wire command. The
SERVER IS OLDER half needs a real older server (LEGACY-007b).
"""
import json
import os

from .harness import DEFAULT_EXE, ROOT, Case, checkout, copy_program, proves
from .host import HostCase
from .test_setup import snapshot
from .test_version import touch_every_text_file

OWN_STATE = os.path.join(ROOT, ".llm_chat")
OWN_PROGRAMS = os.path.dirname(DEFAULT_EXE)


def written_about(words, root, before):
    """Files under `root` that changed since `before` and name any of `words`.

    Not every change: an agent live in this checkout writes its own marks here
    every few seconds."""
    found = []
    for path, state in snapshot(root).items():
        if before.get(path) == state:
            continue
        try:
            with open(path, errors="replace") as f:
                text = path + f.read()
        except OSError:
            continue        # already gone again, so nobody left it here
        if any(word in text for word in words):
            found.append(path)
    return found


def hook_programs(case, agent="acme"):
    """The program each registered hook command runs, by file name."""
    path = os.path.join(case.project(agent), ".claude", "settings.local.json")
    with open(path) as f:
        data = json.load(f)
    found = set()
    for groups in (data.get("hooks") or {}).values():
        for group in groups:
            for hook in group.get("hooks") or []:
                for word in (hook.get("command") or "").split():
                    word = word.strip("'\"")
                    if os.path.isabs(word) and os.path.isfile(word) \
                            and os.path.basename(word) != "python3":
                        found.add(os.path.basename(word))
    return found


def rewire_command(copy_root, case, agent="acme"):
    return "%s %s" % (os.path.join(copy_root, "install.sh"), case.project(agent))


class DoctorTest(Case):
    def setUp(self):
        super().setUp()
        self.program = copy_program(os.path.join(self.sandbox, "a"))
        self.room_name = self.room()
        self.ok("setup", self.room_name)

    def doctor(self, program=None):
        # lsof is in /usr/bin on Linux and /usr/sbin on a Mac. Doctor says more
        # when it finds it, so both are on the PATH and both judge one report.
        env = {"PATH": self.env()["PATH"] + ":/usr/sbin"}
        if program:
            r = self.run_program([program, "--server", self.url, "doctor"],
                                 env=env)
        else:
            r = self.cli("doctor", env=env)
        self.assertEqual(r.code, 0, r)
        return r.out + r.err

    @proves("DOC-001")
    def test_names_the_server_the_room_who_posts_and_each_hook(self):
        before = snapshot(OWN_STATE)
        report = self.doctor()
        self.assertIn(self.url, report)
        self.assertIn(self.room_name, report)
        self.assertIn("acme", report)
        programs = hook_programs(self)
        self.assertTrue(programs)
        for name in programs:
            self.assertIn(name, report)
        self.assertIn("bridge", report.lower())
        # this checkout is not what it describes, and is left alone. Its folder
        # may be named: the case's server runs in it, and doctor says where a
        # server keeps its store
        self.assertNotIn(OWN_PROGRAMS + os.sep, report)
        self.assertNotIn(OWN_STATE, report)
        self.assertEqual(written_about((self.room_name, self.sandbox),
                                       OWN_STATE, before), [])

    @proves("DOC-001")
    def test_warns_when_run_from_another_copy_than_the_hooks_use(self):
        mine = checkout(self.program)
        self.assertNotIn(os.path.join(self.sandbox, "b"), self.doctor())
        other = copy_program(os.path.join(self.sandbox, "b"))
        report = self.doctor(program=other)
        self.assertIn(mine, report)

    @proves("LEGACY-007")
    def test_says_when_the_repo_was_wired_from_older_scripts(self):
        mine = checkout(self.program)
        other = copy_program(os.path.join(self.sandbox, "b"))
        command = rewire_command(mine, self)
        self.assertNotIn(command, self.doctor(program=other))
        old = self.ok("fingerprint").out.strip()
        touch_every_text_file(mine)
        new = self.ok("fingerprint").out.strip()
        self.assertNotEqual(old, new)
        # from the copy the hooks run: it names both
        report = self.doctor()
        self.assertIn(old, report)
        self.assertIn(new, report)
        # from another copy: it names both and gives the copy's re-wire command
        report = self.doctor(program=other)
        self.assertIn(old, report)
        self.assertIn(new, report)
        self.assertIn(command, report)


class DeliveryDriftTest(HostCase):
    @proves("LEGACY-007")
    def test_the_delivery_hook_says_once_when_the_scripts_changed(self):
        self.program = copy_program(os.path.join(self.sandbox, "a"))
        host = self.host("acme")
        mine = checkout(self.program)
        old = self.ok("fingerprint").out.strip()
        self.assertNotIn(old, host.tool_call())
        touch_every_text_file(mine)
        new = self.ok("fingerprint").out.strip()
        self.assertNotEqual(old, new)
        said = host.tool_call()
        self.assertIn(old, said)
        self.assertIn(new, said)
        self.assertIn(rewire_command(mine, self), said)
        # once a session, not on every tool call
        self.assertNotIn(new, host.tool_call())
