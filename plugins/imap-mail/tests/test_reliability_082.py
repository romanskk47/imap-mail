"""Regression tests for 0.8.2 reliability, provider compatibility and state pruning."""

import datetime as dt
import email
from email import policy
from email.message import EmailMessage
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from imap_mail.core import DraftError
from imap_mail.rendering import SMTP_POLICY, signature_overlap
import test_core
import test_edit
import test_send


class GoDaddyEditCompatibilityTests(unittest.TestCase):
    setUp = test_edit.EditTests.setUp
    make_service = test_edit.EditTests.make_service
    json = test_edit.EditTests.json
    save_config = test_edit.EditTests.save_config
    error = test_edit.EditTests.error
    record = test_edit.EditTests.record
    draft = test_edit.EditTests.draft
    preview = test_edit.EditTests.preview
    apply = test_edit.EditTests.apply
    status = test_edit.EditTests.status
    raw = test_edit.EditTests.raw
    message = test_edit.EditTests.message

    def test_empty_message_id_search_falls_back_to_verified_appenduid(self):
        """GoDaddy returns empty on UID SEARCH HEADER Message-ID even with valid APPENDUID."""
        preview = self.preview()
        original_uid = test_edit.EditReader.uid

        def empty_msgid_search(reader, command, *args):
            if command == "SEARCH" and "HEADER" in args:
                return "OK", [b""]
            return original_uid(reader, command, *args)

        with patch.object(test_edit.EditReader, "uid", empty_msgid_search):
            result = self.apply(preview)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.server.append_calls, 1)
        self.assertEqual(self.server.expunge_calls, 1)
        self.assertNotIn("13", self.server.messages["Drafts"])
        self.assertEqual(len(self.server.messages["Drafts"]), 1)

    def test_imaplib_none_search_response_uses_appenduid_fallback(self):
        """imaplib returns [None] when a server sends no untagged SEARCH line."""
        preview = self.preview()
        original_uid = test_edit.EditReader.uid

        def none_msgid_search(reader, command, *args):
            if command == "SEARCH" and "HEADER" in args:
                return "OK", [None]
            return original_uid(reader, command, *args)

        with patch.object(test_edit.EditReader, "uid", none_msgid_search):
            result = self.apply(preview)
        self.assertEqual(result["status"], "verified")

    def test_empty_search_without_appenduid_still_fails_closed(self):
        preview = self.preview()
        self.server.missing_appenduid = True
        original_uid = test_edit.EditReader.uid

        def empty_msgid_search(reader, command, *args):
            if command == "SEARCH" and "HEADER" in args:
                return "OK", [b""]
            return original_uid(reader, command, *args)

        with patch.object(test_edit.EditReader, "uid", empty_msgid_search):
            result = self.apply(preview)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["error_code"], "DRAFT_EDIT_REPLACEMENT_NOT_UNIQUE")
        self.assertIn("13", self.server.messages["Drafts"])
        self.assertEqual(self.server.expunge_calls, 0)


class ReplayIndexAndPruneTests(unittest.TestCase):
    setUp = test_send.SendTests.setUp
    make_service = test_send.SendTests.make_service
    json = test_send.SendTests.json
    save_config = test_send.SendTests.save_config
    preview = test_send.SendTests.preview
    apply = test_send.SendTests.apply
    error = test_send.SendTests.error
    record = test_send.SendTests.record
    draft = test_send.SendTests.draft

    def _age_file(self, path, days=30):
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).timestamp()
        os.utime(path, (old, old))

    def _age_record(self, preview_id, days=30):
        state = self.root / "state"
        jpath = state / (preview_id + ".json")
        data = json.loads(jpath.read_text(encoding="utf-8"))
        data["created_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()
        jpath.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        jpath.chmod(0o600)
        self._age_file(jpath, days=days)

    def test_replay_check_does_not_read_historic_eml_files(self):
        source = self.draft()
        first = self.service.send_preview("one", draft=source)
        self.assertEqual(self.apply(first)["status"], "submission_accepted")
        # Delete the old .eml payload; replay protection must still work and not brick sends.
        (self.root / "state" / (first["preview_id"] + ".eml")).unlink()
        self.error("DRAFT_SOURCE_SEND_ALREADY_ATTEMPTED", lambda: self.service.send_preview("one", draft=source))
        # Unrelated send still succeeds cleanly.
        other = self.preview(subject="Another email")
        self.assertEqual(self.apply(other)["status"], "submission_accepted")

    def test_prune_removes_old_prepared_and_downloads_but_keeps_uncertain_and_replay_protection(self):
        # 1. Old unapplied prepared preview -> pruned
        old_prepared = self.preview(subject="Abandoned preview")
        self._age_record(old_prepared["preview_id"], days=30)
        # 2. Fresh prepared preview -> kept
        fresh_prepared = self.preview(subject="Fresh preview")
        # 3. Old completed draft send -> pruned only with include_completed=True, replay still blocked
        source = self.draft()
        old_sent = self.service.send_preview("one", draft=source)
        self.assertEqual(self.apply(old_sent)["status"], "submission_accepted")
        self._age_record(old_sent["preview_id"], days=30)
        # 4. Old uncertain send -> NEVER pruned
        self.server.data_timeout = True
        old_uncertain = self.preview(subject="Uncertain send")
        self.assertEqual(self.apply(old_uncertain)["status"], "uncertain")
        self.server.data_timeout = False
        self._age_record(old_uncertain["preview_id"], days=30)
        # 5. Old download directory -> pruned
        dl_dir = self.root / "state" / "downloads" / ("a" * 32)
        dl_dir.mkdir(parents=True, mode=0o700)
        dl_file = dl_dir / "attachment.pdf"
        dl_file.write_bytes(b"%PDF-1.4 synthetic")
        dl_file.chmod(0o600)
        self._age_file(dl_dir, days=30)

        dry = self.service.prune_state(max_age_days=14, include_completed=True, dry_run=True)
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(dry["removed_records"], 2)
        self.assertEqual(dry["removed_downloads"], 1)
        self.assertTrue((self.root / "state" / (old_prepared["preview_id"] + ".eml")).exists())

        pruned = self.service.prune_state(max_age_days=14, include_completed=True, dry_run=False)
        self.assertEqual(pruned["status"], "pruned")
        self.assertEqual(pruned["removed_records"], 2)
        self.assertEqual(pruned["removed_downloads"], 1)
        self.assertGreater(pruned["freed_bytes"], 0)
        self.assertFalse((self.root / "state" / (old_prepared["preview_id"] + ".json")).exists())
        self.assertFalse((self.root / "state" / (old_sent["preview_id"] + ".eml")).exists())
        self.assertFalse(dl_dir.exists())
        self.assertTrue((self.root / "state" / (fresh_prepared["preview_id"] + ".json")).exists())
        self.assertTrue((self.root / "state" / (old_uncertain["preview_id"] + ".json")).exists())
        # Replay protection for the pruned sent draft still holds via replay.index!
        self.error("DRAFT_SOURCE_SEND_ALREADY_ATTEMPTED", lambda: self.service.send_preview("one", draft=source))

    def test_cli_prune_command_works(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "imap_mail.py"
        result = subprocess.run(
            [sys.executable, str(script), "--config", str(self.config_path),
             "prune", "--max-age-days", "14", "--dry-run"],
            capture_output=True, text=True, check=True,
        )
        data = json.loads(result.stdout)
        self.assertEqual(data["status"], "dry_run")
        self.assertEqual(data["mailbox_writes"], 0)
        self.assertEqual(data["smtp_submissions"], 0)


class SendDiagnosticsAndComposeTests(unittest.TestCase):
    setUp = test_send.SendTests.setUp
    make_service = test_send.SendTests.make_service
    json = test_send.SendTests.json
    save_config = test_send.SendTests.save_config
    preview = test_send.SendTests.preview
    apply = test_send.SendTests.apply
    error = test_send.SendTests.error
    record = test_send.SendTests.record

    def test_refused_recipient_and_sender_report_safe_smtp_codes_without_server_text(self):
        preview = self.preview(cc=["bad@example.test"])
        self.server.refused.add("bad@example.test")
        result = self.apply(preview)
        self.assertEqual(result["error_code"], "SMTP_RECIPIENT_REFUSED")
        self.assertEqual(result["refused_recipients"], [{"address": "bad@example.test", "smtp_code": 550}])
        self.assertNotIn("private reply", json.dumps(result))

        preview2 = self.preview()
        self.server.sender_refused = True
        result2 = self.apply(preview2)
        self.assertEqual(result2["error_code"], "SMTP_SENDER_REFUSED")
        self.assertEqual(result2["smtp_code"], 550)
        self.assertNotIn("private reply", json.dumps(result2))

    def test_from_name_sets_display_name_while_keeping_bare_envelope_sender(self):
        self.entry["from_name"] = "Piotr Romański"
        self.save_config()
        preview = self.preview()
        self.assertEqual(preview["from"], "owner@example.test")
        result = self.apply(preview)
        self.assertEqual(result["status"], "submission_accepted")
        self.assertIn(("MAIL", "owner@example.test", []), self.server.smtp_commands)
        parsed = email.message_from_bytes(self.server.submitted[0], policy=policy.default)
        self.assertEqual(str(parsed["From"]), "Piotr Romański <owner@example.test>")

    def test_invalid_from_name_rejected(self):
        for bad in ("", "   ", "Bad <evil@example.test>", "Line\r\nInject"):
            self.entry["from_name"] = bad
            self.save_config()
            self.error("INVALID_FROM_NAME", self.preview)

    def test_reply_to_own_sent_message_derives_original_to_recipients(self):
        sent_msg = EmailMessage(policy=SMTP_POLICY)
        sent_msg["From"] = "owner@example.test"
        sent_msg["To"] = "Client <client@example.test>, owner@example.test"
        sent_msg["Subject"] = "Oferta"
        sent_msg["Date"] = "Mon, 07 Dec 2026 09:00:00 +0000"
        sent_msg["Message-ID"] = "<own-sent@example.test>"
        sent_msg.set_content("Wysyłam ofertę.")
        self.server.messages["Sent"]["55"] = sent_msg.as_bytes()
        preview = self.service.send_preview(
            "one",
            body_text="Przypominam się w sprawie oferty.",
            reply={"account": "one", "mailbox": "Sent", "uidvalidity": "11", "uid": "55"},
        )
        self.assertEqual(preview["to"], ["Client <client@example.test>"])
        self.assertEqual(preview["subject"], "Re: Oferta")

    def test_polish_closings_detected_and_signature_strip_never_empties_body(self):
        _, _, warnings = signature_overlap("Treść.\n\nZ poważaniem,\nPiotr", "Pozdrawiam,\nPiotr Romański")
        self.assertEqual(warnings, ["SIGNATURE_CLOSING_DUPLICATE_POSSIBLE"])
        _, _, warnings2 = signature_overlap("Treść.\n\nMiłego dnia,\nPiotr", "Pozdrawiam,\nPiotr Romański")
        self.assertEqual(warnings2, ["SIGNATURE_CLOSING_DUPLICATE_POSSIBLE"])
        sig_file = self.root / "sig.txt"
        sig_file.write_text("Pozdrawiam,\nPiotr", encoding="utf-8")
        self.entry["signature"] = {"plain": str(sig_file)}
        self.save_config()
        preview = self.preview(body_text="Pozdrawiam,\nPiotr")
        self.assertTrue(preview["rendered_body_text"].startswith("Pozdrawiam,\nPiotr"))


if __name__ == "__main__":
    unittest.main()
