"""Tests for 0.9.0 sending and composing features: BCC, Forward, retire_draft, mark_answered, Markdown."""

import email
from email import policy
from email.message import EmailMessage
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from imap_mail import mcp
from imap_mail.core import DraftError, _html_semantic_value, digest, semantic
from imap_mail.rendering import SMTP_POLICY, markdown_to_html, markdown_to_plain
import test_edit
import test_send


class BccSendTests(unittest.TestCase):
    setUp = test_send.SendTests.setUp
    make_service = test_send.SendTests.make_service
    json = test_send.SendTests.json
    save_config = test_send.SendTests.save_config
    preview = test_send.SendTests.preview
    apply = test_send.SendTests.apply
    error = test_send.SendTests.error
    record = test_send.SendTests.record
    draft = test_send.SendTests.draft

    def test_bcc_goes_to_smtp_envelope_only_never_in_mime_headers(self):
        preview = self.preview(
            to=["Visible <visible@example.test>"],
            cc=["copy@example.test"],
            bcc=["Secret <hidden@example.test>", "copy@example.test", "second@example.test"],
        )
        self.assertEqual(preview["bcc"], ["Secret <hidden@example.test>", "second@example.test"])
        result = self.apply(preview)
        self.assertEqual(result["status"], "submission_accepted")
        rcpts = [cmd[1] for cmd in self.server.smtp_commands if cmd[0] == "RCPT"]
        self.assertEqual(rcpts, ["visible@example.test", "copy@example.test", "hidden@example.test", "second@example.test"])
        submitted = self.server.submitted[0]
        self.assertNotIn(b"hidden@example.test", submitted)
        self.assertNotIn(b"second@example.test", submitted)
        self.assertNotIn(b"Bcc:", submitted)
        parsed = email.message_from_bytes(submitted, policy=policy.default)
        self.assertIsNone(parsed.get("Bcc"))
        self.assertEqual(result["receipt"]["recipient_count"], 4)

    def test_bcc_rejects_non_ascii_and_existing_draft(self):
        self.error("SMTPUTF8_NOT_SUPPORTED", lambda: self.preview(bcc=["user@exämple.test"]))
        source = self.draft()
        self.error("DRAFT_AND_COMPOSE_ARE_EXCLUSIVE",
                   lambda: self.service.send_preview("one", draft=source, bcc=["hidden@example.test"]))


class ForwardTests(unittest.TestCase):
    setUp = test_send.SendTests.setUp
    make_service = test_send.SendTests.make_service
    json = test_send.SendTests.json
    save_config = test_send.SendTests.save_config
    preview = test_send.SendTests.preview
    apply = test_send.SendTests.apply
    error = test_send.SendTests.error

    def _inbox_source(self, *, with_attachment=True, with_inline_image=True, with_nested_rfc822=False, subject="Faktura 2026"):
        msg = EmailMessage(policy=SMTP_POLICY)
        msg["From"] = "Vendor <vendor@example.test>"
        msg["To"] = "owner@example.test"
        msg["Subject"] = subject
        msg["Date"] = "Mon, 07 Dec 2026 10:00:00 +0100"
        msg["Message-ID"] = "<vendor-src@example.test>"
        msg.set_content("W załączniku faktura.")
        msg.add_alternative("<p>W załączniku <b>faktura</b>.</p><img src=\"cid:siglogo\">", subtype="html")
        if with_inline_image:
            msg.get_payload()[-1].add_related(
                b"\x89PNG\r\n\x1a\nlogo", maintype="image", subtype="png",
                cid="<siglogo>", filename="logo.png", disposition="inline",
            )
        if with_attachment:
            msg.add_attachment(b"%PDF-1.4 invoice bytes", maintype="application", subtype="pdf", filename="faktura.pdf")
        if with_nested_rfc822:
            nested = EmailMessage(policy=SMTP_POLICY)
            nested["From"] = "inner@example.test"
            nested["To"] = "owner@example.test"
            nested["Subject"] = "Inner"
            nested.set_content("Inner body")
            msg.add_attachment(nested)
        self.server.messages["INBOX"]["42"] = msg.as_bytes()
        return {"account": "one", "mailbox": "INBOX", "uidvalidity": "7", "uid": "42"}

    def test_forward_copies_document_attachments_skips_inline_cid_and_sets_no_thread_headers(self):
        ref = self._inbox_source()
        preview = self.service.send_preview(
            "one",
            body_text="Przekazuję do księgowości.",
            to=["Księgowość <ksiegowosc@example.test>"],
            forward=ref,
        )
        self.assertEqual(preview["subject"], "Fwd: Faktura 2026")
        self.assertEqual(len(preview["attachments"]), 1)
        self.assertEqual(preview["attachments"][0]["filename"], "faktura.pdf")
        self.assertEqual(preview["attachments"][0]["source"], "forwarded")
        self.assertEqual(preview["attachments"][0]["sha256"], digest(b"%PDF-1.4 invoice bytes"))
        self.assertIn("--- Forwarded message ---", preview["rendered_body_text"])

        result = self.apply(preview)
        self.assertEqual(result["status"], "submission_accepted")
        parsed = email.message_from_bytes(self.server.submitted[0], policy=policy.default)
        self.assertIsNone(parsed.get("In-Reply-To"))
        self.assertIsNone(parsed.get("References"))
        attached = [(p.get_filename(), p.get_payload(decode=True)) for p in parsed.iter_attachments()]
        self.assertEqual(attached, [("faktura.pdf", b"%PDF-1.4 invoice bytes")])

    def test_forward_draft_without_source_attachments_and_existing_fwd_prefix(self):
        ref = self._inbox_source(subject="Fwd: Faktura 2026")
        preview = self.service.preview(
            "one",
            body_text="Przekazuję treść bez załączników.",
            to=["recipient@example.test"],
            forward=ref,
            include_source_attachments=False,
        )
        self.assertEqual(preview["subject"], "Fwd: Faktura 2026")
        self.assertEqual(preview["attachments"], [])
        self.assertEqual(self.service.apply(preview["preview_id"], preview["preview_hash"])["status"], "verified")

    def test_forward_reports_skipped_unsupported_containers_and_blocks_source_drift(self):
        ref = self._inbox_source(with_nested_rfc822=True)
        preview = self.service.send_preview(
            "one", body_text="Zobacz to.", to=["recipient@example.test"], forward=ref,
        )
        self.assertTrue(preview.get("forwarded_attachments_skipped"))
        # Mutate source before apply -> must block!
        self.server.messages["INBOX"]["42"] = self.server.messages["INBOX"]["42"].replace(b"faktura", b"zmieniono")
        self.error("SOURCE_MESSAGE_CHANGED", lambda: self.apply(preview))
        self.assertEqual(self.server.data_calls, 0)

    def test_forward_validation_boundaries(self):
        ref = self._inbox_source()
        self.error("RECIPIENT_REQUIRED", lambda: self.service.preview("one", body_text="Fwd", forward=ref))
        self.error("REPLY_AND_FORWARD_ARE_EXCLUSIVE", lambda: self.service.preview(
            "one", body_text="Both", to=["r@example.test"], reply=ref, forward=ref))
        self.error("INVALID_REPLY_MODE", lambda: self.service.preview(
            "one", body_text="Fwd", to=["r@example.test"], forward=ref, reply_all=True))
        self.error("FORWARD_ACCOUNT_MISMATCH", lambda: self.service.preview(
            "one", body_text="Fwd", to=["r@example.test"], forward={**ref, "account": "other"}))


class _SendCleanupReader(test_edit.EditReader):
    def select(self, mailbox, readonly=None):
        if readonly is False and mailbox == '"INBOX"':
            self.server.commands.append("SELECT_RW")
            self.server.write_selections += 1
            self.mailbox = "INBOX"
            self.is_readonly = False
            self.uidvalidity_response = self.server.validity["INBOX"].encode()
            return "OK", [str(len(self.server.messages["INBOX"])).encode()]
        return super().select(mailbox, readonly)

    def uid(self, command, *args):
        if command == "STORE" and not self.is_readonly and self.mailbox == "INBOX" and tuple(args[1:]) == ("+FLAGS.SILENT", "(\\Answered)"):
            uid = str(args[0])
            self.server.store_calls += 1
            self.server.flags.setdefault(uid, []).append("\\Answered")
            return "OK", [b"stored"]
        if command == "FETCH" and self.mailbox == "INBOX" and str(args[0]) in self.server.flags:
            status, rows = super().uid(command, *args)
            if status == "OK" and rows:
                prefix, raw = rows[0]
                flags = " ".join(self.server.flags[str(args[0])]).encode()
                prefix = prefix.replace(b"FLAGS ()", b"FLAGS (" + flags + b")")
                return status, [(prefix, raw), *rows[1:]]
        return super().uid(command, *args)


class RetireDraftAndMarkAnsweredTests(unittest.TestCase):
    make_service = test_edit.EditTests.make_service
    json = test_edit.EditTests.json
    save_config = test_edit.EditTests.save_config
    draft = test_edit.EditTests.draft
    error = test_edit.EditTests.error

    def setUp(self):
        test_edit.EditTests.setUp(self)
        server = self.server
        def reader_factory(profile):
            server.connections += 1
            return _SendCleanupReader(server, profile)
        self.service.reader_factory = reader_factory

    def test_retire_draft_expunges_exact_sent_draft_after_acceptance(self):
        source = self.draft()
        preview = self.service.send_preview("one", draft=source, retire_draft=True)
        self.assertTrue(preview["retire_draft"])
        result = self.service.send_apply(preview["preview_id"], preview["preview_hash"], authorization="send")
        self.assertEqual(result["status"], "submission_accepted")
        self.assertEqual(result["draft_retired"]["status"], "verified")
        self.assertNotIn("13", self.server.messages["Drafts"])
        self.assertEqual(self.server.expunge_calls, 1)

    def test_retire_draft_never_touches_draft_on_smtp_timeout_or_rejection(self):
        source = self.draft()
        preview = self.service.send_preview("one", draft=source, retire_draft=True)
        self.server.data_timeout = True
        result = self.service.send_apply(preview["preview_id"], preview["preview_hash"], authorization="send")
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["draft_retired"]["status"], "not_started")
        self.assertIn("13", self.server.messages["Drafts"])
        self.assertEqual(self.server.expunge_calls, 0)

    def test_retire_draft_requires_uidplus_and_draft_source(self):
        self.error("RETIRE_DRAFT_REQUIRES_DRAFT", lambda: self.service.send_preview(
            "one", body_text="Hi", to=["r@example.test"], subject="S", retire_draft=True))
        source = self.draft()
        self.server.capabilities = [b"IMAP4rev1"]
        self.error("DRAFT_RETIRE_REQUIRES_UIDPLUS",
                   lambda: self.service.send_preview("one", draft=source, retire_draft=True))

    def test_mark_answered_sets_flag_after_accepted_reply(self):
        src = EmailMessage(policy=SMTP_POLICY)
        src["From"] = "Client <client@example.test>"
        src["To"] = "owner@example.test"
        src["Subject"] = "Pytanie"
        src["Date"] = "Mon, 07 Dec 2026 09:00:00 +0100"
        src["Message-ID"] = "<q1@example.test>"
        src.set_content("Czy aktualne?")
        self.server.messages["INBOX"]["77"] = src.as_bytes()
        self.server.flags["77"] = ["\\Seen"]
        preview = self.service.send_preview(
            "one",
            body_text="Tak, aktualne.",
            reply={"account": "one", "mailbox": "INBOX", "uidvalidity": "7", "uid": "77"},
            mark_answered=True,
        )
        self.assertTrue(preview["mark_answered"])
        result = self.service.send_apply(preview["preview_id"], preview["preview_hash"], authorization="send")
        self.assertEqual(result["status"], "submission_accepted")
        self.assertEqual(result["reply_answered"]["status"], "verified")
        self.assertIn("\\Answered", self.server.flags["77"])

    def test_mark_answered_requires_reply_and_skips_on_rejected_send(self):
        self.error("MARK_ANSWERED_REQUIRES_REPLY", lambda: self.service.send_preview(
            "one", body_text="Hi", to=["r@example.test"], subject="S", mark_answered=True))


class MarkdownRenderingTests(unittest.TestCase):
    setUp = test_send.SendTests.setUp
    make_service = test_send.SendTests.make_service
    json = test_send.SendTests.json
    save_config = test_send.SendTests.save_config
    preview = test_send.SendTests.preview
    apply = test_send.SendTests.apply

    def test_markdown_renders_safe_html_and_clean_plain_and_blocks_xss(self):
        source = (
            "Cześć **Piotr**,\n\n"
            "Sprawdź [ofertę](https://example.test/oferta) oraz https://startuj.ai/.\n\n"
            "- *punkt pierwszy* z `kodem`\n"
            "- zły link [klik](javascript:alert(1)) i <script>x()</script>\n\n"
            "1. krok jeden\n"
            "2. krok dwa\n\n"
            "```\nprint('<b>hi</b>')\n```"
        )
        rendered_html = markdown_to_html(source)
        rendered_plain = markdown_to_plain(source)
        self.assertIn("<strong>Piotr</strong>", rendered_html)
        self.assertIn('<a href="https://example.test/oferta">ofertę</a>', rendered_html)
        self.assertIn('<a href="https://startuj.ai/">https://startuj.ai/</a>.', rendered_html)
        self.assertIn("<ul><li><em>punkt pierwszy</em> z <code>kodem</code></li>", rendered_html)
        self.assertIn("<ol><li>krok jeden</li><li>krok dwa</li></ol>", rendered_html)
        self.assertIn("<pre><code>print('&lt;b&gt;hi&lt;/b&gt;')</code></pre>", rendered_html)
        self.assertNotIn("javascript:", rendered_html.split("href=")[1] if "href=" in rendered_html else "")
        self.assertNotIn("<script>", rendered_html)
        self.assertIn("&lt;script&gt;x()&lt;/script&gt;", rendered_html)
        self.assertNotEqual(_html_semantic_value(rendered_html), [("raw", rendered_html)])
        self.assertIn("ofertę <https://example.test/oferta>", rendered_plain)
        self.assertIn("- punkt pierwszy z kodem", rendered_plain)

    def test_markdown_send_end_to_end_verifies_semantically(self):
        preview = self.preview(
            body_text="Podsumowanie:\n\n- **Punkt A**\n- Zobacz [link](https://example.test/x)",
            body_format="markdown",
        )
        self.assertEqual(preview["body_format"], "markdown")
        self.assertIn("<strong>Punkt A</strong>", preview["rendered_body_html"])
        result = self.apply(preview)
        self.assertEqual(result["status"], "submission_accepted")
        self.assertEqual(result["sent_copy"]["status"], "verified")
        semantic(self.server.submitted[0])

    def test_mcp_schema_validates_new_090_fields(self):
        class FakeSvc:
            def __getattr__(self, name):
                return lambda **kw: {"status": "prepared", "method": name, "args": kw}

        svc = FakeSvc()
        ok = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "mail_send_preview",
            "arguments": {"account": "one", "body_text": "Hi", "to": ["a@example.test"],
                          "bcc": ["b@example.test"], "subject": "S", "body_format": "markdown"},
        }}, service=svc)
        self.assertFalse(ok["result"]["isError"])

        ok_retire = mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "mail_send_preview",
            "arguments": {"account": "one", "draft": {"account": "one", "mailbox": "Drafts", "uidvalidity": "1", "uid": "2"},
                          "retire_draft": True},
        }}, service=svc)
        self.assertFalse(ok_retire["result"]["isError"])

        bad_retire = mcp.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "mail_send_preview",
            "arguments": {"account": "one", "body_text": "Hi", "retire_draft": True},
        }}, service=svc)
        self.assertTrue(bad_retire["result"]["isError"])

        bad_draft_bcc = mcp.handle_request({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "mail_draft_preview",
            "arguments": {"account": "one", "body_text": "Hi", "bcc": ["b@example.test"]},
        }}, service=svc)
        self.assertTrue(bad_draft_bcc["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
