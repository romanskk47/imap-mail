"""Reuse authenticated read-only IMAP sessions inside one long-lived MCP process.

Only search, read and folder listing use this pool. Every operation that can
change a mailbox, and every check around one, still opens its own connection.
"""

from collections import defaultdict
import hashlib
import hmac
import imaplib
import os
import threading
import time

from . import read_access

IDLE_SECONDS = 120.0  # Close a session nobody used for this long.
PROBE_SECONDS = 5.0  # Older idle sessions must answer NOOP before reuse.
PROBE_TIMEOUT = 3.0  # A dead session must not cost the full 20 s network timeout.
PER_ACCOUNT = 3  # Providers cap simultaneous sessions per user.


def clock():
    """Monotonic time that keeps running while a laptop sleeps (time.monotonic does not on macOS)."""
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


class ReaderPool:
    def __init__(self, factory, *, idle=IDLE_SECONDS, probe=PROBE_SECONDS,
                 per_account=PER_ACCOUNT, clock=clock):
        self.factory, self.idle, self.probe, self.clock = factory, idle, probe, clock
        self._secret = os.urandom(32)
        self._lock = threading.Lock()
        self._sessions = defaultdict(list)  # key -> [(reader, last_used)], newest last
        self._slots = defaultdict(lambda: threading.BoundedSemaphore(per_account))
        self._timer = None
        self._closed = False

    def _key(self, profile):
        # The credential is read on every call, so a removed or rotated password
        # never keeps working through an old session. Only a keyed digest is kept.
        credential = hmac.new(self._secret, read_access.password(profile).encode(), hashlib.sha256).digest()
        return profile["id"], profile["host"], profile.get("port", 993), profile["user"], credential

    def run(self, profile, operation):
        """Run one idempotent read. Never pass an operation that writes."""
        if profile.get("enabled") is False:
            raise read_access.MailError("ACCOUNT_DISABLED")
        key = self._key(profile)
        with self._lock:
            slot = self._slots[key[:4]]
        with slot:
            reader = self._idle_reader(key)
            if reader is not None:
                try:
                    return self._use(key, reader, operation)
                except TimeoutError:
                    raise  # A slow server, not a stale session: repeating would only double the wait.
                except (imaplib.IMAP4.abort, OSError):
                    pass  # The server dropped the idle session: repeat this read once, on a new one.
            return self._use(key, self.factory(profile), operation)

    def _use(self, key, reader, operation):
        try:
            result = operation(reader)
        except BaseException:
            reader.close()
            raise
        with self._lock:
            keep = not self._closed
            if keep:
                self._sessions[key].append((reader, self.clock()))
                self._schedule()
        if not keep:
            reader.close()
        return result

    def _idle_reader(self, key):
        while True:
            with self._lock:
                if not self._sessions[key]:
                    return None
                reader, used = self._sessions[key].pop()
            age = self.clock() - used
            if age < self.idle and (age < self.probe or self._alive(reader)):
                return reader
            reader.close()

    @staticmethod
    def _alive(reader):
        try:
            sock = reader.client.sock
            timeout = sock.gettimeout()
            sock.settimeout(PROBE_TIMEOUT)
            answered = reader.client.noop()[0] == "OK"
            sock.settimeout(timeout)
            return answered
        except Exception:
            return False

    def _schedule(self):
        if self._timer is None:
            self._timer = threading.Timer(self.idle, self.reap)
            self._timer.daemon = True
            self._timer.start()

    def reap(self):
        """Close sessions that stayed unused for the whole idle period."""
        now, stale = self.clock(), []
        with self._lock:
            self._timer = None
            for key in list(self._sessions):
                fresh = [item for item in self._sessions[key] if now - item[1] < self.idle]
                stale += [item for item in self._sessions[key] if now - item[1] >= self.idle]
                if fresh:
                    self._sessions[key] = fresh
                else:
                    del self._sessions[key]
            if self._sessions and not self._closed:
                self._schedule()
        for reader, _ in stale:
            reader.close()

    def close(self):
        with self._lock:
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
            sessions = [reader for items in self._sessions.values() for reader, _ in items]
            self._sessions.clear()
        for reader in sessions:
            reader.close()
