"""Session reuse and overlapping reads in the MCP process; no real mailbox."""

import contextlib
import imaplib
import io
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from imap_mail import mcp, read_access  # noqa: E402
from imap_mail.reader_pool import ReaderPool  # noqa: E402

PROFILE = {"id": "a", "host": "mail.invalid", "user": "a@example.invalid", "password": "one"}


class FakeSocket:
    def gettimeout(self):
        return 20

    def settimeout(self, value):
        pass


class FakeReader:
    def __init__(self, log):
        self.log, self.client, self.closed, self.alive, self.sock = log, self, False, True, FakeSocket()
        log.append("open")

    def noop(self):
        self.log.append("noop")
        if not self.alive:
            raise imaplib.IMAP4.abort("gone")
        return "OK", [b""]

    def close(self):
        self.closed = True
        self.log.append("close")


class PoolTests(unittest.TestCase):
    def setUp(self):
        self.log, self.now, self.readers = [], 0.0, []
        self.pool = ReaderPool(self.open, clock=lambda: self.now)
        self.addCleanup(self.pool.close)

    def open(self, profile):
        self.readers.append(FakeReader(self.log))
        return self.readers[-1]

    def run_read(self, profile=PROFILE, operation=lambda reader: reader):
        return self.pool.run(profile, operation)

    def test_second_read_reuses_the_session(self):
        self.assertIs(self.run_read(), self.run_read())
        self.assertEqual(["open"], self.log)

    def test_idle_session_is_probed_and_replaced_when_dead(self):
        first = self.run_read()
        self.now = 30
        self.assertIs(first, self.run_read())
        self.assertEqual(["open", "noop"], self.log)
        first.alive, self.now = False, 60
        self.assertIsNot(first, self.run_read())
        self.assertTrue(first.closed)

    def test_session_is_closed_after_the_idle_period(self):
        first = self.run_read()
        self.now = 121
        self.pool.reap()
        self.assertTrue(first.closed)
        self.assertIsNot(first, self.run_read())

    def test_dropped_session_repeats_the_read_once_on_a_new_one(self):
        first = self.run_read()

        def read(reader):
            if reader is first:
                raise imaplib.IMAP4.abort("socket error: EOF")
            return "mail"
        self.assertEqual("mail", self.run_read(operation=read))
        self.assertEqual(["open", "close", "open"], self.log)

    def test_new_session_errors_and_timeouts_are_not_repeated(self):
        def fail(error):
            def read(reader):
                raise error
            return read
        with self.assertRaises(imaplib.IMAP4.abort):
            self.run_read(operation=fail(imaplib.IMAP4.abort("x")))
        self.assertEqual(["open", "close"], self.log)
        self.run_read()
        with self.assertRaises(TimeoutError):
            self.run_read(operation=fail(TimeoutError()))
        self.assertEqual(2, len(self.readers))

    def test_failed_read_never_returns_its_session_to_the_pool(self):
        def refuse(reader):
            raise read_access.MailError("MAILBOX_UNAVAILABLE")
        with self.assertRaises(read_access.MailError):
            self.run_read(operation=refuse)
        self.assertTrue(self.readers[0].closed)

    def test_rotated_missing_or_disabled_credentials_never_use_an_old_session(self):
        first = self.run_read()
        self.assertIsNot(first, self.run_read({**PROFILE, "password": "two"}))
        without = {key: value for key, value in PROFILE.items() if key != "password"}
        for profile in (without, {**PROFILE, "enabled": False}):
            with self.assertRaises(read_access.MailError):
                self.run_read(profile)

    def test_accounts_do_not_share_sessions(self):
        self.assertIsNot(self.run_read(), self.run_read({**PROFILE, "id": "b", "user": "b@example.invalid"}))

    def test_simultaneous_sessions_per_account_are_capped(self):
        pool = ReaderPool(self.open, per_account=2)
        self.addCleanup(pool.close)
        active, peak, lock, gate = [0], [0], threading.Lock(), threading.Event()

        def read(reader):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                if active[0] == 2:
                    gate.set()
            gate.wait(5)
            with lock:
                active[0] -= 1
        threads = [threading.Thread(target=pool.run, args=(PROFILE, read)) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(2, peak[0])


class Service:
    reader_factory = None

    def __init__(self):
        self.together, self.log = threading.Barrier(2, timeout=5), []

    def search(self, account, mailbox, **kwargs):
        print("library noise must not reach the protocol")
        self.together.wait()  # Passes only when two searches overlap.
        self.log.append("search")
        return {"account": account}

    def accounts(self):
        self.log.append("accounts")
        return {}


class ServerTests(unittest.TestCase):
    def serve(self, calls, service):
        lines = "".join(json.dumps({"jsonrpc": "2.0", "id": number, "method": "tools/call",
                                    "params": {"name": name, "arguments": arguments}}) + "\n"
                        for number, (name, arguments) in enumerate(calls))
        output = io.StringIO()
        with patch.object(mcp, "make_service", return_value=service), patch.object(sys, "stdin", io.StringIO(lines)), \
                contextlib.redirect_stdout(output):
            mcp.main([])
        return {message["id"]: message["result"] for message in map(json.loads, output.getvalue().splitlines())}

    def test_reads_overlap_and_other_tools_wait_for_them(self):
        service = Service()
        search = ("mail_search", {"account": "a", "mailbox": "INBOX"})
        answers = self.serve([search, search, ("mail_accounts", {}), search, search], service)
        self.assertEqual({0, 1, 2, 3, 4}, set(answers))
        self.assertFalse(any(answer["isError"] for answer in answers.values()))
        self.assertEqual(["search", "search", "accounts", "search", "search"], service.log)

    def test_only_reads_that_change_nothing_may_overlap(self):
        self.assertEqual({"mail_folders", "mail_search", "mail_read"}, mcp.PARALLEL_READS)
        for tool in mcp.TOOLS:
            if tool["name"] in mcp.PARALLEL_READS:
                self.assertTrue(tool["annotations"]["readOnlyHint"], tool["name"])

    def test_malformed_tool_name_is_answered(self):
        service = Service()
        line = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": ["x"]}}) + "\n"
        output = io.StringIO()
        with patch.object(mcp, "make_service", return_value=service), patch.object(sys, "stdin", io.StringIO(line)), \
                contextlib.redirect_stdout(output):
            mcp.main([])
        self.assertEqual(-32602, json.loads(output.getvalue())["error"]["code"])


if __name__ == "__main__":
    unittest.main()
