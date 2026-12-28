"""`version` (what this repo runs) and `fingerprint` (a hash of a copy's hooks).

`version --json` is judged with the server's port closed, since it promises
to work with no server running. A copy that is not a git clone has no commit
to report, so its `commit` is `null`, the documented "could not tell"; in a
throwaway clone (local origin, sandbox only) it is the clone's HEAD.

A "copy" for `fingerprint --of` is the directory the program was copied
into whole, which is what the docs call the clone.
"""
import json
import os

from .harness import Case, checkout, closed_port, copy_program, proves


def touch_every_text_file(root):
    """Append a newline to every UTF-8 text file under `root`."""
    for top, _, names in os.walk(root):
        for name in names:
            path = os.path.join(top, name)
            if os.path.islink(path):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    f.read()
            except (UnicodeDecodeError, OSError):
                continue
            with open(path, "a", encoding="utf-8") as f:
                f.write("\n")


class VersionTest(Case):
    def setUp(self):
        super().setUp()
        self.gone = "http://[::1]:%d" % closed_port()

    def record(self, *flags):
        r = self.cli("version", "--json", *flags, server=self.gone)
        self.assertEqual(r.code, 0, r)
        lines = [ln for ln in r.out.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, r)
        return json.loads(lines[0])

    @proves("VER-001")
    def test_works_with_no_server_and_says_null_for_what_it_cannot_tell(self):
        record = self.record()
        self.assertIn("commit", record)
        self.assertIsNone(record["commit"])
        self.assertIs(record["wired"], False)
        self.assertIn("rewire_needed", record)
        self.assertIn("server_restart_needed", record)
        # the server is gone, so whether it needs a restart cannot be told
        self.assertIsNone(record["server_restart_needed"])
        plain = self.cli("version", server=self.gone)
        self.assertEqual(plain.code, 0, plain)
        self.assertTrue(plain.out.strip())

    @proves("VER-001")
    def test_wired_after_setup(self):
        self.ok("setup", self.room())
        record = self.record()
        self.assertIs(record["wired"], True)
        self.assertIs(record["rewire_needed"], False)

    @proves("VER-001")
    def test_a_clone_reports_its_commit(self):
        _, clone, self.program = self.clone_program()
        head = self.git("rev-parse", "HEAD", cwd=clone).stdout.strip()
        self.assertEqual(self.record()["commit"], head)

    @proves("VER-002")
    def test_has_says_whether_this_copy_holds_a_commit(self):
        _, clone, self.program = self.clone_program()
        head = self.git("rev-parse", "HEAD", cwd=clone).stdout.strip()
        self.assertIs(self.record("--has", head)["has"], True)
        self.assertIs(self.record("--has", "0" * 39 + "1")["has"], False)
        self.assertNotIn("has", self.record())
        named = self.cli("version", "--json", "--has", "stable",
                         server=self.gone)
        self.assertEqual(named.code, 1, named)


class FingerprintTest(Case):
    def fingerprint(self, *args, program=None):
        if program:
            r = self.run_program([program, "fingerprint"] + list(args))
        else:
            r = self.cli("fingerprint", *args)
        self.assertEqual(r.code, 0, r)
        return r.out.strip()

    @proves("FP-001")
    def test_a_short_hash_the_same_every_time(self):
        first = self.fingerprint()
        self.assertRegex(first, r"^[0-9a-f]{16}$")
        self.assertEqual(self.fingerprint(), first)

    @proves("FP-001")
    def test_of_hashes_another_copy(self):
        other = copy_program(os.path.join(self.sandbox, "other"))
        root = checkout(other)
        own = self.fingerprint(program=other)
        self.assertEqual(self.fingerprint("--of", root), own)
        touch_every_text_file(root)
        changed = self.fingerprint(program=other)
        self.assertNotEqual(changed, own)
        self.assertEqual(self.fingerprint("--of", root), changed)
        self.assertNotEqual(self.fingerprint(), changed)
