"""The temporary folder a mutation sweep copies the repo into.

`with SweepFolder() as folder:` makes one and removes it on the way out, also
when the sweep is told to stop (SIGTERM, SIGHUP). SIGKILL leaves no way out, so
making a folder first removes any that a dead sweep left.

ALIVE IS A LOCK, NOT A PID. The sweep holds a lock on a file in its folder, and
every shard inherits it, so the lock is free only when the last of them has
gone, however they went. A pid can be reused, and a killed sweep's shards go
on working in the folder for a while without it.
"""
import fcntl
import glob
import os
import shutil
import signal
import subprocess
import tempfile
import time

PREFIX = "llm_chat-sweep-"
LOCK_NAME = "alive.lock"
# A folder this new may belong to a sweep that has not taken its lock yet.
SETTLE_SEC = 60
# One with no lock at all came from a version before the lock. That sweep may
# still be running, and none takes a day.
NO_LOCK_SEC = 86400


def abandoned(path, now):
    """True when no sweep is using the folder at `path`."""
    if os.path.islink(path) or not os.path.isdir(path):
        return False
    try:
        age = now - os.path.getmtime(path)
    except FileNotFoundError:
        return False        # another sweep removed it since the check above
    try:
        with open(os.path.join(path, LOCK_NAME)) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return age > SETTLE_SEC
    except FileNotFoundError:
        return age > NO_LOCK_SEC
    except OSError:
        return False        # held, or not ours to open


def remove_abandoned(base=None):
    """Remove every sweep folder nothing is using, and return their paths."""
    base = base or tempfile.gettempdir()
    gone = []
    for path in sorted(glob.glob(os.path.join(glob.escape(base),
                                              PREFIX + "*"))):
        try:
            if abandoned(path, time.time()):
                shutil.rmtree(path, ignore_errors=True)
                gone.append(path)
        except OSError:
            pass            # somebody else removed it first
    return gone


class SweepFolder:
    STOPS = (signal.SIGTERM, signal.SIGHUP)

    def __init__(self, base=None):
        self.base = base
        self.path = None
        self.shards = []

    def __enter__(self):
        remove_abandoned(self.base)
        self.handlers = {sig: signal.signal(sig, self.stop)
                         for sig in self.STOPS}
        self.path = tempfile.mkdtemp(prefix=PREFIX, dir=self.base)
        self.lock = open(os.path.join(self.path, LOCK_NAME), "w")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        return self

    def start(self, argv, **kw):
        """Start a shard that keeps the folder in use for as long as it runs."""
        shard = subprocess.Popen(argv, pass_fds=(self.lock.fileno(),), **kw)
        self.shards.append(shard)
        return shard

    @staticmethod
    def stop(sig, _frame):
        raise SystemExit(128 + sig)

    def __exit__(self, *_):
        for shard in self.shards:
            if shard.poll() is None:
                shard.terminate()
                shard.wait()
        shutil.rmtree(self.path, ignore_errors=True)
        self.lock.close()
        for sig, handler in self.handlers.items():
            signal.signal(sig, handler)
