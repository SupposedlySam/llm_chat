"""The folder a mutation sweep copies the repo into, and who removes it.

A killed sweep left its folder behind: four of them, 17 GB, found by another
agent when the disk was down to 8% free (2026-12-24). So a sweep that is told
to stop removes its own, and the next one removes what a dead one left.
"""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import sweep_folder  # noqa: E402

# A sweep reduced to its folder: make one, start a shard that holds it, say
# where it is, and wait to be stopped.
SWEEP = """
import subprocess, sys
sys.path.insert(0, %r)
import sweep_folder
with sweep_folder.SweepFolder(%r) as folder:
    shard = folder.start([sys.executable, "-c", "import time; time.sleep(60)"])
    print(folder.path, shard.pid, flush=True)
    shard.wait()
"""


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def until(check, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


class SweepFolderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = tmp.name

    def sweep(self):
        run = subprocess.Popen(
            [sys.executable, "-c", SWEEP % (HERE, self.base)],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(run.stdout.close)
        self.addCleanup(run.wait)
        self.addCleanup(run.kill)
        path, shard = run.stdout.readline().split()
        self.addCleanup(lambda: alive(int(shard))
                        and os.kill(int(shard), signal.SIGKILL))
        return run, path, int(shard)

    def left_behind(self, name="llm_chat-sweep-old", lock=True, age=3600):
        path = os.path.join(self.base, name)
        os.makedirs(os.path.join(path, "repo0"))
        if lock:
            open(os.path.join(path, sweep_folder.LOCK_NAME), "w").close()
        then = time.time() - age
        os.utime(path, (then, then))
        return path

    def test_a_sweep_that_ends_removes_its_folder(self):
        with sweep_folder.SweepFolder(self.base) as folder:
            self.assertTrue(os.path.isdir(folder.path))
        self.assertEqual(os.listdir(self.base), [])

    def test_a_sweep_told_to_stop_removes_its_folder_and_its_shards(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                run, path, shard = self.sweep()
                self.assertTrue(os.path.isdir(path))
                run.send_signal(sig)
                self.assertEqual(run.wait(10), 128 + sig)
                self.assertFalse(os.path.exists(path))
                self.assertTrue(until(lambda: not alive(shard)),
                                "a shard outlived the sweep")

    def test_the_signal_handlers_are_put_back(self):
        before = signal.getsignal(signal.SIGTERM)
        with sweep_folder.SweepFolder(self.base):
            self.assertNotEqual(signal.getsignal(signal.SIGTERM), before)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_a_killed_sweeps_folder_goes_once_its_last_shard_has(self):
        run, path, shard = self.sweep()
        run.kill()
        run.wait()
        then = time.time() - 3600
        os.utime(path, (then, then))
        # Its shard is still running in there.
        self.assertEqual(sweep_folder.remove_abandoned(self.base), [])
        self.assertTrue(os.path.isdir(path))
        os.kill(shard, signal.SIGKILL)
        self.assertTrue(until(
            lambda: sweep_folder.remove_abandoned(self.base) == [path]))
        self.assertFalse(os.path.exists(path))

    def test_the_next_sweep_removes_what_a_dead_one_left(self):
        old = self.left_behind()
        with sweep_folder.SweepFolder(self.base):
            self.assertFalse(os.path.exists(old))

    def test_a_running_sweeps_folder_is_left_alone(self):
        with sweep_folder.SweepFolder(self.base) as folder:
            then = time.time() - 3600
            os.utime(folder.path, (then, then))
            self.assertEqual(sweep_folder.remove_abandoned(self.base), [])
            self.assertTrue(os.path.isdir(folder.path))

    def test_a_folder_just_made_is_left_alone(self):
        """Its sweep may not have taken the lock yet."""
        new = self.left_behind(age=0)
        self.assertEqual(sweep_folder.remove_abandoned(self.base), [])
        self.assertTrue(os.path.isdir(new))

    def test_a_folder_with_no_lock_goes_after_a_day(self):
        """An older sweep.py made it, and that one could still be running."""
        recent = self.left_behind("llm_chat-sweep-a", lock=False)
        old = self.left_behind("llm_chat-sweep-b", lock=False, age=2 * 86400)
        self.assertEqual(sweep_folder.remove_abandoned(self.base), [old])
        self.assertTrue(os.path.isdir(recent))

    def test_a_folder_another_sweep_removes_meanwhile_is_no_error(self):
        """Two sweeps start together: both see the folder, one removes it."""
        old = self.left_behind()

        def removed_first(path):
            shutil.rmtree(path)
            raise FileNotFoundError(path)

        with mock.patch.object(sweep_folder.os.path, "getmtime",
                               removed_first):
            self.assertEqual(sweep_folder.remove_abandoned(self.base), [])
        self.assertFalse(os.path.exists(old))

    def test_only_sweep_folders_are_removed(self):
        other = self.left_behind("llm_chat-suite-project")
        target = self.left_behind("elsewhere")
        link = os.path.join(self.base, "llm_chat-sweep-link")
        os.symlink(target, link)
        self.assertEqual(sweep_folder.remove_abandoned(self.base), [])
        self.assertTrue(os.path.isdir(other))
        self.assertTrue(os.path.isdir(target))


if __name__ == "__main__":
    unittest.main()
