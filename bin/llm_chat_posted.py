"""The text of a wake whose messages are claimed, until the session has it.

A wake is posted into the session's inbox (or handed over by exit 2) and its
messages are claimed right after. Nothing answers that hand-over: a host may
take the post and HOLD it for an approval nobody gives, or close it unread. So
from the claim until the session has shown the wake, `wake.posted` is the only
copy of those messages, and this module is the only thing that settles it.

WHAT COUNTS AS THE SESSION HAVING IT. Every wake ends with an id of its own
(`stamp`), and Claude Code writes what a session receives to the session's
transcript. The id appearing there after the post is the receipt. Nothing else
is: a tool call or a turn end used to count, and in a session that was already
busy those happen whether or not the wake arrived, so the only copy of a held
wake was deleted by the very work it was waiting behind.

OR THE HOST SAYS SO ITSELF. A host running another kind of session has no
Claude transcript to show a wake in, and every wake it took was parked and
reported as undelivered. It can name a file of its own (LLM_CHAT_WAKE_RECEIPTS)
and write the id there once the wake is safe with it. That file can only add a
yes: without the id in it, the transcript answers as if no file were named.

`receipt` has three answers, and the third is not a no:

  True    the id is in the transcript, or in the host's file: the session has
          the text, or gets it from its host.
  False   the transcript is readable and the id is not in it: not there yet.
  None    cannot tell: no transcript path, no file, or a wake kept by an
          older version. Weaker evidence may then settle whether the wake
          LANDED, but never deletes the text: it is parked.

WHEN NO MORE TRIES ARE COMING, a False is not an ending. The session is still
owed the messages, and they are claimed, so nothing at the server says so: 42
of 42 held posts were dropped by their host after 300 s, while `pending`
answered 0 (#60). The text is then SET ASIDE in a file of its own beside
wake.posted, `wake.held.<id>`, and stays owed: `pending` counts its messages,
and the session's next tool call hands them over. Only a None is parked in
wake.undelivered, because handing over a text the session may well have is
telling it everything twice.

Two processes use this: the wake hook (its listener, watcher and Stop hook)
and the delivery hook, which hands a text the transcript never showed to the
next tool call. Standalone scripts import it by putting their own directory on
sys.path; `wiring_fingerprint` in the CLI hashes it with the hooks.
"""
import glob
import json
import os
import re
import secrets
import time

# How long a post may take to show in the transcript before a tool call or a
# new listener treats it as not arriving. Claude Code writes the line when it
# receives the post; the margin is for a slow disk, not for a slow turn.
ARRIVAL_SEC = 5

HELD_PREFIX = "wake.held."

# LAST IN THE TEXT. Of 4,904 arrivals in this machine's transcripts, all but
# three attachment records kept the wake's last line whole. ASCII, so JSON
# escaping cannot split it.
_ID = re.compile(r"\(wake ([0-9a-f]{16})\)\s*\Z")


def stamp(text):
    """`text` with an id of its own as the last line."""
    return "%s\n(wake %s)" % (text, secrets.token_hex(8))


def own_tmp(path):
    """A scratch path no other process will write. See the CLI's copy for the
    full reasoning; the short version is that `path + ".tmp"` is named after
    the DESTINATION, so two writers share one temp file and the loser's bytes
    survive in a complete, valid, stale file."""
    return "%s.tmp.%d" % (path, os.getpid())


def block(text, channel, identity, messages):
    """One room's part of a wake: what the session reads, and which messages
    it carries, so that `pending` can count them while they are owed."""
    return {"text": text, "channel": channel, "identity": identity,
            "messages": [{"seq": m.get("seq"), "from": m.get("from"),
                          "audience": m.get("audience")} for m in messages]}


def block_text(part):
    """What the session reads of a block. One kept by an older version is the
    text alone."""
    return part["text"] if isinstance(part, dict) else part


def same_request(a, b):
    """Are two request times the same wake? They pass through JSON and argv."""
    return abs(float(a or 0) - float(b or 0)) <= 0.5


def _private(path, mode):
    """Open `path` for writing as 0600 when it is created: these files hold
    message text, and the rest of this machine's users have no business with
    it."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | mode, 0o600),
                     "w")


def _size(path):
    try:
        return os.path.getsize(path)
    except (OSError, TypeError):
        return 0


PARKED = "parked"     # `settle`: the text went to wake.undelivered
HELD = "held"         # `settle`: set aside, for the next tool call


class PostedWake:
    """`wake.posted`: at most one text, for one request. Beside it, where a
    text goes when nothing more will be tried: `wake.held.<id>`, one file per
    wake the session never received, and `wake.undelivered`, for one nobody
    can tell about."""

    def __init__(self, path, undelivered):
        self.path, self.undelivered = path, undelivered

    # what is kept
    def read(self, at=None):
        """The record, if there is one and it is for the request `at` (any
        request when `at` is None); else None."""
        try:
            with open(self.path) as f:
                record = json.load(f)
            if not isinstance(record, dict) or not record.get("text"):
                return None
            if at is not None and not same_request(record.get("at"), at):
                return None
            return record
        except (OSError, ValueError, TypeError):
            return None

    def keep(self, at, text, transcript=None, blocks=(), tries=1,
             first_at=None, replaces=None, receipts=None):
        """Keep `text` for the request made at `at`, BEFORE it is handed over.

        An earlier wake still here is settled first: replacing it would delete
        the only copy of its messages. Unless this text carries it again:
        `replaces` names that request, and this record is written over it.

        `blocks`, `tries` and `first_at` are what a listener needs to go on
        with the chain of tries another one began. `receipts` is the host's
        own file, kept here because whoever settles the wake is another
        process."""
        if replaces is None or self.read(replaces) is None:
            self.settle()
        found = _ID.search(text)
        self._write({
            "at": at, "text": text, "id": found and found.group(1),
            "transcript": transcript,
            # Where the transcript ended before the post, so the search reads
            # only what came after it.
            "from": _size(transcript),
            "receipts": receipts,
            "blocks": list(blocks), "tries": tries,
            "first_at": first_at or at, "claimed": False})

    def claimed(self, at):
        """The messages of the request `at` are now claimed at the server.

        Until then this copy is not the only one: the server still has them
        waiting, and a tool call delivers them from there. Handing this copy
        over as well would show them twice (DELIV-003c, a listener that died
        inside its post)."""
        record = self.read(at)
        if record:
            self._write(dict(record, claimed=True))

    def _write(self, record):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = own_tmp(self.path)
            with _private(tmp, os.O_TRUNC) as f:
                json.dump(record, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def receipt(self, at=None):
        """Does the session have this wake? True, False, or None: see above."""
        record = self.read(at)
        if not record or not record.get("id"):
            return None
        return self._signed_for(record) or self._shown(record)

    @staticmethod
    def _signed_for(record):
        """Is the wake's id in the file its host writes receipts to? Read
        whole: the host may trim it at any time, so no offset holds."""
        try:
            with open(record["receipts"], "rb") as f:
                return record["id"].encode() in f.read()
        except (OSError, KeyError, ValueError, TypeError):
            return False

    @staticmethod
    def _shown(record):
        """Does the transcript show the wake? None if it cannot be read."""
        if not record.get("transcript"):
            return None
        try:
            start = int(record.get("from") or 0)
            with open(record["transcript"], "rb") as f:
                # Shorter than it was: rewritten, so look at all of it.
                if os.fstat(f.fileno()).st_size >= start:
                    f.seek(start)
                return record["id"].encode() in f.read()
        except (OSError, ValueError, TypeError):
            return None

    def not_arrived(self, now):
        """The record of a claimed wake the transcript should show by now and
        does not, for a tool call to hand over; else None."""
        record = self.read()
        if (record and now - float(record.get("at") or 0) >= ARRIVAL_SEC
                and record.get("claimed") and record.get("blocks")
                and self.receipt() is False):
            return record
        return None

    def set_aside(self):
        """The wakes set aside beside this one, each in the same shape."""
        return [PostedWake(path, self.undelivered) for path in glob.glob(
            os.path.join(glob.escape(os.path.dirname(self.path)),
                         HELD_PREFIX + "*"))]

    def owed(self, now):
        """[(box, record)] of every wake the session should have by now and
        does not, oldest first. `pending` counts them and a tool call hands
        them over, so both go by this one list.

        One set aside that ARRIVED after all is deleted on the way: a host may
        let a held post in long after the tries ended."""
        found = []
        for box in self.set_aside() + [self]:
            record = box.not_arrived(now)
            if record:
                found.append((box, record))
            elif box is not self and box.receipt() is True:
                box.drop(None)
        return sorted(found, key=lambda pair: float(pair[1]["at"]))

    def owed_messages(self, now, channel, identity):
        """The messages those wakes carry for `identity` in `channel`. A block
        kept by an older version does not say, so it counts for no room."""
        return [m for _, record in self.owed(now)
                for part in record["blocks"] if isinstance(part, dict)
                and (part["channel"], part["identity"]) == (channel, identity)
                for m in part["messages"]]

    # settling it
    def drop(self, at):
        """The session has the text (or a newer copy carries it): delete it."""
        self._take(at, None)

    def park(self, at=None):
        """Move the text to wake.undelivered. True if a text was moved."""
        return self._take(at, self.save)

    def settle(self, at=None):
        """Nothing more will be tried. Drop the text if the session has it,
        set it aside if the session certainly does not, and park it if nobody
        can tell. HELD, PARKED, or None when nothing was kept.

        One never CLAIMED is parked too: its messages still wait at the
        server, and a tool call delivers them from there."""
        arrived = self.receipt(at)
        if arrived is True:
            self.drop(at)
            return None
        if arrived is False:
            record = self.read(at) or {}
            if record.get("claimed") and record.get("blocks"):
                return HELD if self._set_aside(record["id"]) else None
        return PARKED if self.park(at) else None

    def _set_aside(self, wake_id):
        """Move the file to one of its own. True if this call moved it."""
        try:
            os.rename(self.path, os.path.join(os.path.dirname(self.path),
                                              HELD_PREFIX + wake_id))
            return True
        except OSError:
            return False          # somebody else settled it first

    def save(self, text):
        """Append `text` to wake.undelivered. True if it was written."""
        try:
            os.makedirs(os.path.dirname(self.undelivered), exist_ok=True)
            with _private(self.undelivered, os.O_APPEND) as f:
                f.write("--- %s\n%s\n"
                        % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
            return True
        except OSError:
            return False

    def _take(self, at, save):
        """Remove the file, giving its text to `save` first when there is one.
        True if `save` took a text.

        TAKEN BY RENAME, so a watcher, a listener and a hook settling the same
        file at once cannot both park it: the loser finds nothing to rename.
        """
        record = self.read(at)
        if record is None and (at is not None or not os.path.exists(self.path)):
            return False
        taken = own_tmp(self.path) + ".taken"
        try:
            os.rename(self.path, taken)
        except OSError:
            return False          # somebody else settled it first
        if save and record and not save(record["text"]):
            # Could not park it: put it back rather than delete the only copy.
            try:
                os.rename(taken, self.path)
            except OSError:
                pass
            return False
        try:
            os.remove(taken)
        except OSError:
            pass
        return bool(save and record)


class RewakeNote:
    """`wake.rewake`: which request is waiting for its turn, and who made it."""

    def __init__(self, path):
        self.path = path

    def read(self):
        """The note, or None."""
        try:
            with open(self.path) as f:
                note = json.load(f)
            float(note.get("at") or 0)
            return note
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def write(self, at, **more):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = own_tmp(self.path)
            with open(tmp, "w") as f:
                json.dump(dict({"at": at, "pid": os.getpid()}, **more), f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def is_for(self, at):
        note = self.read()
        return bool(note) and same_request(note.get("at"), at)

    def hand(self, at):
        """Say a tool call handed over the text of the request `at`: the wake
        itself did not land, and there is nothing left to post again."""
        note = self.read()
        if note and same_request(note.get("at"), at):
            self.write(note["at"], pid=note.get("pid"), handed=True)

    def clear(self, at=None):
        """Remove the note, or only the one for `at`."""
        if at is not None and not self.is_for(at):
            return
        try:
            os.remove(self.path)
        except OSError:
            pass
