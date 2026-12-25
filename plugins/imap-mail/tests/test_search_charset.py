"""Search terms with non-ASCII letters, checked on the bytes a real imaplib client sends."""

import imaplib
from pathlib import Path
import re
import socket
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from imap_mail.read_access import HEADERS, MailError, Reader  # noqa: E402


class WireServer(threading.Thread):
    """Strict server: rejects a bare charset and 8-bit text outside a literal, as real servers do."""

    def __init__(self):
        super().__init__(daemon=True)
        self.ascii_only, self.subjects = False, {}
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port, self.searches = self.listener.getsockname()[1], []

    def run(self):
        connection, _ = self.listener.accept()
        with connection, connection.makefile("rwb", buffering=0) as wire:
            wire.write(b"* PREAUTH [CAPABILITY IMAP4rev1] ready\r\n")
            while line := wire.readline():
                tag, command = line.rstrip(b"\r\n").split(b" ", 1)
                literal = re.search(rb"\{(\d+)\}$", command)
                if literal:
                    wire.write(b"+ go\r\n")
                    command = command[: literal.start()] + b"<" + wire.read(int(literal[1])) + b">"
                    wire.readline()
                if command.startswith((b"EXAMINE", b"SELECT")):
                    wire.write(b"* 3 EXISTS\r\n* OK [UIDVALIDITY 7] ok\r\n" + tag + b" OK [READ-ONLY] done\r\n")
                elif command.startswith(b"UID SEARCH"):
                    self.searches.append(command)
                    if self.ascii_only and b"CHARSET" in command:
                        wire.write(tag + b" NO [BADCHARSET (US-ASCII)] unsupported\r\n")
                        continue
                    found = b" ".join(str(uid).encode() for uid in self.subjects)
                    bad = b"SEARCH UTF-8" in command or not re.sub(rb"<[^>]*>", b"", command).isascii()
                    wire.write(tag + b" BAD syntax\r\n" if bad else b"* SEARCH " + found + b"\r\n" + tag + b" OK done\r\n")
                elif command.startswith(b"UID FETCH"):
                    for uid in command.split()[2].decode().split(","):
                        raw = f"Subject: {self.subjects[int(uid)]}\r\n\r\n".encode()
                        item = "BODY[HEADER.FIELDS (" + " ".join(h.upper() for h in HEADERS) + ")]<0>"
                        head = f'* {uid} FETCH (UID {uid} FLAGS () INTERNALDATE "24-Dec-2026 10:00:00 +0100" {item} '
                        wire.write(head.encode() + b"{%d}\r\n" % len(raw) + raw + b")\r\n")
                    wire.write(tag + b" OK done\r\n")
                elif command.startswith(b"LOGOUT"):
                    wire.write(b"* BYE\r\n" + tag + b" OK\r\n")
                    return
                else:
                    wire.write(b"* CAPABILITY IMAP4rev1\r\n" + tag + b" OK done\r\n")


class SearchCharsetTests(unittest.TestCase):
    def setUp(self):
        self.server = WireServer()
        self.addCleanup(self.server.listener.close)
        self.server.start()
        self.reader = object.__new__(Reader)
        self.reader.profile, self.reader.client = {"id": "a"}, imaplib.IMAP4("127.0.0.1", self.server.port, timeout=5)
        self.addCleanup(self.reader.close)

    def sent(self, **arguments):
        self.assertEqual(0, self.reader.search("INBOX", **arguments)["matched"])
        return self.server.searches[-1].decode()

    def test_polish_letters_use_charset_and_literal(self):
        self.assertEqual("UID SEARCH CHARSET UTF-8 SUBJECT <płatności>", self.sent(query="płatności"))

    def test_other_filters_stay_before_the_literal(self):
        sent = self.sent(query="przewoźnik", field="TEXT", since="2026-12-01", before_uid=90)
        self.assertRegex(sent, r"^UID SEARCH CHARSET UTF-8 SINCE \S+ UID 1:89 TEXT <przewoźnik>$")

    def test_ascii_and_empty_searches_are_unchanged(self):
        self.assertEqual('UID SEARCH SUBJECT "faktura 12"', self.sent(query="faktura 12"))
        self.assertEqual("UID SEARCH ALL", self.sent())

    def test_a_polish_search_does_not_leak_into_the_next_one(self):
        self.sent(query="zamówienia")
        self.assertEqual('UID SEARCH FROM "dpd"', self.sent(query="dpd", field="FROM"))

    def test_ascii_only_server_narrows_subjects_to_the_full_word(self):
        self.server.ascii_only = True
        self.server.subjects = {5: "Nowe zamówienie 12", 6: "Przedstawienie w szkole", 7: "ZAMÓWIENIE pilne"}
        found = self.reader.search("INBOX", query="zamówienie")
        self.assertEqual('UID SEARCH SUBJECT "wienie"', self.server.searches[-1].decode())
        self.assertEqual((["7", "5"], 2), ([m["uid"] for m in found["messages"]], found["matched"]))
        self.assertNotIn("searched_part_only", found)

    def test_ascii_only_server_labels_a_body_search_as_partial(self):
        self.server.ascii_only = True
        self.server.subjects = {6: "Przedstawienie"}
        self.assertEqual("wienie", self.reader.search("INBOX", query="zamówienie", field="TEXT")["searched_part_only"])

    def test_ascii_only_server_refuses_a_term_without_a_usable_part(self):
        self.server.ascii_only = True
        with self.assertRaisesRegex(MailError, "SEARCH_CHARSET_UNSUPPORTED"):
            self.reader.search("INBOX", query="żółć")


if __name__ == "__main__":
    unittest.main()
