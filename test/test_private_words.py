"""No word on this machine's private list appears in a tracked file.

This repo is public. The people and projects it was built alongside are not,
and their names had leaked into tests, comments and docs, as the examples
nearest to hand. A rename fixed what was there. This stops it coming back.

The list cannot live in the repo, because naming the words would be the leak.
It lives in `.llm_chat/private-words`, which is gitignored like everything else
in `.llm_chat/`. It holds one word per line, matched case-insensitively at word
boundaries, and `#` starts a comment. A clone without the file skips the test
and says so: it has nothing private to protect.
"""
import os
import re
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import ROOT  # noqa: E402

WORDS = os.path.join(ROOT, ".llm_chat", "private-words")


def private_words(path=WORDS):
    with open(path) as f:
        lines = (line.split("#", 1)[0].strip() for line in f)
        return [w for w in lines if w]


def leaks(words, root=ROOT):
    """(path, line number, word) for every hit in a tracked text file."""
    if not words:
        return []
    pattern = re.compile(r"(?<![A-Za-z0-9])(%s)(?![A-Za-z0-9])"
                         % "|".join(map(re.escape, words)), re.IGNORECASE)
    tracked = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True,
                             capture_output=True).stdout.decode().split("\0")
    found = []
    for rel in filter(None, tracked):
        try:
            with open(os.path.join(root, rel), encoding="utf-8") as f:
                text = f.read()
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue        # binaries, and files deleted but not yet staged
        for n, line in enumerate(text.splitlines(), 1):
            for match in pattern.finditer(line):
                found.append((rel, n, match.group(1)))
    return found


class LeakFinderTest(unittest.TestCase):
    """The finder itself, on a throwaway repo, so it is tested everywhere."""

    def setUp(self):
        import tempfile
        self.root = tempfile.mkdtemp()
        self.addCleanup(subprocess.run, ["rm", "-rf", self.root])
        subprocess.run(["git", "init", "-q", self.root], check=True)

    def track(self, rel, text):
        with open(os.path.join(self.root, rel), "w") as f:
            f.write(text)
        subprocess.run(["git", "add", rel], cwd=self.root, check=True)

    def test_a_listed_word_is_found_whatever_its_case(self):
        self.track("a.txt", "fine\nsay --to Zorblax.owner\n")
        self.assertEqual(leaks(["zorblax"], self.root),
                         [("a.txt", 2, "Zorblax")])

    def test_a_word_inside_a_longer_word_is_not_a_hit(self):
        self.track("a.txt", "zorblaxes and prezorblax\n")
        self.assertEqual(leaks(["zorblax"], self.root), [])

    def test_underscores_and_dots_are_boundaries(self):
        self.track("a.txt", "zorblax_owner jonah.zorblax\n")
        self.assertEqual(len(leaks(["zorblax"], self.root)), 2)

    def test_an_untracked_file_is_not_searched(self):
        with open(os.path.join(self.root, "loose.txt"), "w") as f:
            f.write("zorblax\n")
        self.assertEqual(leaks(["zorblax"], self.root), [])

    def test_comments_and_blank_lines_in_the_list_are_not_words(self):
        path = os.path.join(self.root, "words")
        with open(path, "w") as f:
            f.write("# people\n\nzorblax  # a friend\n")
        self.assertEqual(private_words(path), ["zorblax"])


@unittest.skipUnless(os.path.isfile(WORDS),
                     "no .llm_chat/private-words on this machine")
class NoPrivateWordsTest(unittest.TestCase):
    def test_no_private_word_is_tracked(self):
        hits = leaks(private_words())
        self.assertEqual(hits, [], "private words in tracked files (the list "
                         "is .llm_chat/private-words): %s"
                         % ", ".join("%s:%d" % (p, n) for p, n, _ in hits))
