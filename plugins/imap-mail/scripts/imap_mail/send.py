"""Explicitly authorized TLS SMTP submission of frozen, reviewed MIME messages.

SMTP has no idempotency primitive. A durable journal is written before DATA;
after that point this adapter never repeats submission, even on lost replies.
Sent copies are a separate outcome, not evidence of delivery or acceptance.
"""

from contextlib import contextmanager
import datetime as dt
import email
from email import policy
import html
import json
import os
import re
import smtplib
import ssl
import tempfile
import uuid

from . import read_access
from .fetch_response import FetchError, fetch_records, requested_fetch
from .download import attachment_save, parse_mime
from .rendering import SMTP_POLICY, html_to_text
from .core import (DraftError, DraftService, MESSAGE_ID, MAX_RAW, MAX_BODY, PREVIEW_ID, STABLE_ID,
                   addresses, bare_address, digest, header, private_read, profile_identity,
                   public, semantic, text_part, write_json, write_new)


SMTP_TIMEOUT = 30
UPLOAD_TIMEOUT = 60
READ_BODY_LIMIT = 60_000


class _SendComposer(DraftService):
    """Use the common MIME author without granting/depending on draft APPEND."""

    def __init__(self, sender):
        super().__init__(sender.config_path, sender.state_override, sender.reader_factory)
        self.sender = sender

    def _account(self, config, account, write=False, profiles=None):
        return self.sender._send_account(config, account, profiles)

    def _drafts(self, reader, entry):
        # The common author stores these draft-only fields; send_preview removes
        # them before exposing or binding the reviewed send operation.
        return "not_applicable_for_send", "1"


def smtp_factory(settings, context, timeout):
    """Return a TLS-protected SMTP session; never fall back to plaintext."""
    client = None
    try:
        if settings["security"] == "ssl":
            client = smtplib.SMTP_SSL(settings["host"], settings["port"],
                                      context=context, timeout=timeout)
            code, _ = client.ehlo()
            if code != 250:
                raise DraftError("SMTP_EHLO_FAILED")
        else:
            client = smtplib.SMTP(settings["host"], settings["port"], timeout=timeout)
            code, _ = client.ehlo()
            if code != 250 or not client.has_extn("starttls"):
                raise DraftError("SMTP_STARTTLS_REQUIRED")
            code, _ = client.starttls(context=context)
            if code != 220:
                raise DraftError("SMTP_STARTTLS_FAILED")
            code, _ = client.ehlo()
            if code != 250:
                raise DraftError("SMTP_EHLO_FAILED")
        return client
    except Exception:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        raise


class SendService(DraftService):
    def __init__(self, config_path=None, state_dir=None, reader_factory=None,
                 smtp_factory=None):
        super().__init__(config_path, state_dir, reader_factory)
        self.smtp_factory = smtp_factory or globals()["smtp_factory"]

    @public
    def read(self, account, mailbox, uidvalidity, uid):
        """Read complete MIME with PEEK, then bound only its text presentation.

        Some providers convert stored MIME when serving a message, and corrupt
        partial BODY ranges or keep a stale RFC822.SIZE. The full-body reader
        validates the literal and independently proves EOF when size differs.
        Reading does not require draft/SMTP permissions and creates no journal.
        """
        config = self._config()
        _, profile = self._account(config, account, write=False)
        raw, flags = self._read_only(
            profile, lambda reader: self._full_raw(reader, mailbox, uidvalidity, uid))
        try:
            mime = parse_mime(raw)
            message, files = mime.message, mime.attachments
            body, body_type = "", None
            for subtype in ("plain", "html"):
                part = mime.body_part(subtype)
                if part is None:
                    continue
                candidate = part.get_content()
                if not isinstance(candidate, str):
                    raise ValueError("Undecodable MIME text")
                candidate = candidate.replace("\r\n", "\n").replace("\r", "\n")
                if subtype == "html":
                    # Keep line breaks, lists, link targets and <pre> code.
                    candidate = html_to_text(candidate)
                if candidate.strip():
                    body, body_type = candidate, part.get_content_type()
                    break
        except DraftError:
            raise
        except Exception:
            raise DraftError("MALFORMED_MESSAGE_MIME") from None
        headers = {name: str(message.get(name, ""))[:4000]
                   for name in (*read_access.HEADERS, "Cc")}
        return {**read_access.identity(profile), "mailbox": mailbox,
                "uidvalidity": str(uidvalidity), "uid": str(uid), **headers,
                "flags": flags, "internal_date": None, "internal_date_available": False,
                "body": body[:READ_BODY_LIMIT], "body_type": body_type,
                "body_characters": len(body), "body_truncated": len(body) > READ_BODY_LIMIT,
                "truncated": len(body) > READ_BODY_LIMIT,
                "raw_bytes": len(raw), "content_sha256": digest(raw), "mime_complete": True,
                "attachments": [item["filename"] for item in files],
                "attachment_details": list(files),
                "attachment_manifest_complete": mime.attachment_manifest_complete,
                "unsupported_parts": list(mime.unsupported_parts),
                "attachments_read": False, "contentTrust": "untrusted email"}

    def attachment_save(self, account, message, part_index, expected_sha256):
        return attachment_save(self, account, message, part_index, expected_sha256)

    def _send_account(self, config, account, profiles=None):
        entry, profile = self._account(config, account, profiles=profiles)
        if config.get("broker_config") or os.environ.get("MAIL_BROKER_CONFIG"):
            raise DraftError("BROKER_SEND_ADAPTER_REQUIRED")
        aliases = entry.get("from_addresses")
        if not isinstance(aliases, list) or not aliases:
            raise DraftError("FROM_ALLOWLIST_REQUIRED")
        for address in aliases:
            bare_address(address)
        if entry.get("default_from") not in aliases:
            raise DraftError("DEFAULT_FROM_NOT_ALLOWED")
        if entry.get("from_name") is not None:
            from_name = entry.get("from_name")
            if (not isinstance(from_name, str) or not from_name.strip() or len(from_name) > 200 or
                    any(ord(c) < 32 or ord(c) == 127 or c in "<>" for c in from_name)):
                raise DraftError("INVALID_FROM_NAME")
        if not isinstance(entry.get("signature"), dict):
            raise DraftError("SIGNATURE_CONFIGURATION_REQUIRED")
        return entry, profile

    @public
    def accounts(self):
        result = super().accounts()
        config = self._config(missing_ok=True)
        if config is None:
            return result
        profiles = self._profiles(config)
        for row in result["accounts"]:
            row.update(send_enabled=False, send_ready=False, send_connection="not_checked", send_issues=[])
            entry = config["accounts"].get(row["account"], {})
            if not isinstance(entry, dict) or entry.get("send_enabled") is not True:
                continue
            row["send_enabled"] = True
            try:
                entry, profile = self._send_account(config, row["account"], profiles)
                self._smtp_settings(entry, profile)
                self._signature(entry)
                row["send_ready"] = True
            except Exception as exc:
                row["send_issues"] = [exc.code if isinstance(exc, DraftError) else "SEND_CONFIGURATION_INVALID"]
        return result

    def _smtp_settings(self, entry, profile):
        if entry.get("send_enabled") is not True:
            raise DraftError("SEND_NOT_AUTHORIZED")
        settings = entry.get("smtp")
        required = {"host", "port", "security", "use_imap_credentials", "sent_copy"}
        if not isinstance(settings, dict) or set(settings) != required:
            raise DraftError("INVALID_SMTP_CONFIGURATION")
        host = settings["host"]
        # No URL, whitespace, shell/protocol syntax or implicit target discovery.
        if (not isinstance(host, str) or len(host) > 253 or
                not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host) or
                any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                    for label in host.split("."))):
            raise DraftError("INVALID_SMTP_HOST")
        if type(settings["port"]) is not int or not 1 <= settings["port"] <= 65535:
            raise DraftError("INVALID_SMTP_PORT")
        if settings["security"] not in ("ssl", "starttls"):
            raise DraftError("SMTP_TLS_REQUIRED")
        if settings["use_imap_credentials"] is not True:
            raise DraftError("SMTP_CREDENTIAL_REUSE_NOT_AUTHORIZED")
        if settings["sent_copy"] not in ("server", "append"):
            raise DraftError("INVALID_SENT_COPY_POLICY")
        # Username is not configurable separately: it is pinned to this account.
        return {**settings, "username": profile["user"]}

    def _sent(self, reader, entry):
        selectable = [f for f in reader.folders()["folders"] if f.get("selectable", True)]
        special = [f["name"] for f in selectable
                   if f.get("kind") == "sent" or "\\Sent" in f.get("flags", [])]
        if len(special) != 1:
            raise DraftError("SENT_FOLDER_AMBIGUOUS" if special else "SENT_FOLDER_UNAVAILABLE")
        name = special[0]
        override = entry.get("sent_mailbox")
        if override is not None and header(override) != name:
            raise DraftError("SENT_FOLDER_CONFLICT")
        header(name)
        validity, _ = reader.select(name)
        if not STABLE_ID.fullmatch(str(validity)):
            raise DraftError("SENT_UIDVALIDITY_UNAVAILABLE")
        return name, str(validity)

    @contextmanager
    def _smtp(self, settings, profile):
        client = None
        try:
            client = self.smtp_factory(settings, ssl.create_default_context(), SMTP_TIMEOUT)
            client.login(profile["user"], read_access.password(profile))
            yield client
        finally:
            if client is not None:
                try:
                    client.quit()
                except Exception:
                    try:
                        client.close()
                    except Exception:
                        pass

    @public
    def send_check(self, account):
        """Login/read-only readiness only: never MAIL, RCPT, DATA or APPEND."""
        result = {"account": account, "status": "needs_attention", "connection": False,
                  "smtp_connection": False, "smtp_submissions": 0, "mailbox_writes": 0}
        try:
            config = self._config()
            entry, profile = self._send_account(config, account)
            settings = self._smtp_settings(entry, profile)
            self._signature(entry)
            with self._reader(profile) as reader:
                result["connection"] = True
                folder, validity = self._sent(reader, entry)
            with self._smtp(settings, profile):
                result["smtp_connection"] = True
            result.update(status="ready", identity=profile_identity(profile), smtp=settings,
                          sent_mailbox=folder, sent_uidvalidity=validity, issues=[])
        except Exception as exc:
            code = exc.code if isinstance(exc, DraftError) else "SEND_CHECK_FAILED"
            result.update(error_code=code, issues=[code])
        return result

    @public
    def check_configuration(self, account, smtp):
        """Validate an explicitly human-confirmed SMTP proposal without saving it.

        Internal setup API, not an MCP override: the caller must first obtain
        human confirmation of the host and credential reuse in its local form.
        """
        result = {"account": account, "status": "needs_attention", "connection": False,
                  "smtp_connection": False, "smtp_submissions": 0, "mailbox_writes": 0}
        try:
            config = self._config()
            entry, profile = self._send_account(config, account)
            proposed = {**entry, "send_enabled": True, "smtp": smtp}
            settings = self._smtp_settings(proposed, profile)
            self._signature(proposed)
            with self._reader(profile) as reader:
                result["connection"] = True
                folder, validity = self._sent(reader, proposed)
            with self._smtp(settings, profile):
                result["smtp_connection"] = True
            result.update(status="ready", identity=profile_identity(profile), smtp=settings,
                          sent_mailbox=folder, sent_uidvalidity=validity, issues=[])
        except Exception as exc:
            code = exc.code if isinstance(exc, DraftError) else "SEND_CHECK_FAILED"
            result.update(error_code=code, issues=[code])
        return result

    def _full_raw(self, reader, mailbox, uidvalidity, uid):
        """Freeze full MIME, avoiding provider corruption of partial BODY ranges."""
        header(mailbox)
        if not STABLE_ID.fullmatch(str(uidvalidity)) or not STABLE_ID.fullmatch(str(uid)):
            raise DraftError("INVALID_MESSAGE_REFERENCE")
        actual, _ = reader.select(mailbox)
        if str(actual) != str(uidvalidity):
            raise DraftError("UIDVALIDITY_CHANGED")
        return self._fetch_full_raw(reader, uid)

    def _fetch_full_raw(self, reader, uid):
        """Fetch from the already selected mailbox without changing its mode."""
        status, rows = reader.client.uid("FETCH", str(uid), "(UID RFC822.SIZE FLAGS BODY.PEEK[])")
        try:
            records = fetch_records(rows if status == "OK" else [])
            if len([record for record in records if record.literal is not None]) != 1:
                raise FetchError("MESSAGE_UNAVAILABLE")
            record = requested_fetch(records, uid, "")
        except FetchError as exc:
            raise DraftError(exc.code) from None
        raw = record.literal
        if record.size is None or record.flags is None:
            raise DraftError("FETCH_IDENTITY_MISMATCH")
        if len(raw) > MAX_RAW:
            raise DraftError("MESSAGE_TOO_LARGE_OR_INCOMPLETE")
        if record.size != len(raw):
            # Known providers retain pre-conversion RFC822.SIZE. A full FETCH
            # still declares the received literal size; independently prove EOF
            # rather than silently trusting either size or a truncated literal.
            status, probe_rows = reader.client.uid("FETCH", str(uid),
                f"(UID BODY.PEEK[]<{len(raw)}.1>)")
            try:
                probes = fetch_records(probe_rows if status == "OK" else [])
                empty = len(probes) == 1 and requested_fetch(probes, uid, "", len(raw)).literal == b""
            except FetchError:
                empty = False
            if not empty:
                raise DraftError("MESSAGE_TOO_LARGE_OR_INCOMPLETE")
        return raw, list(record.flags)

    def _existing_mime(self, raw, entry):
        message = email.message_from_bytes(raw, policy=policy.default)
        allowed = {"from", "to", "cc", "subject", "date", "message-id", "in-reply-to",
                   "references", "mime-version", "content-type", "content-transfer-encoding",
                   "content-disposition", "x-mailer", "x-uniform-type-identifier",
                   "x-universally-unique-identifier", "x-apple-windows-friendly",
                   "x-apple-auto-saved"}
        if any(name.casefold() not in allowed for name in message.keys()):
            raise DraftError("UNSUPPORTED_DRAFT_HEADERS")
        for name in allowed:
            if len(message.get_all(name, [])) > 1:
                raise DraftError("AMBIGUOUS_DRAFT_HEADERS")
        if any(part.defects for part in message.walk()):
            raise DraftError("MALFORMED_DRAFT_MIME")
        parts = []
        text_size = 0
        for index, part in enumerate(message.walk()):
            if part.is_multipart():
                if part.get_content_type() not in ("multipart/mixed", "multipart/alternative", "multipart/related"):
                    raise DraftError("UNSUPPORTED_DRAFT_MIME")
                parts.append({"index": index, "type": part.get_content_type()})
                continue
            payload = part.get_payload(decode=True) or b""
            summary = {"index": index, "type": part.get_content_type(),
                       "disposition": part.get_content_disposition(), "filename": part.get_filename(),
                       "cid": str(part.get("Content-ID", "")), "bytes": len(payload), "sha256": digest(payload)}
            if part.get_content_maintype() == "text" and part.get_content_disposition() != "attachment":
                if part.get_content_type() not in ("text/plain", "text/html"):
                    raise DraftError("UNSUPPORTED_DRAFT_MIME")
                content = part.get_content()
                text_size += len(content)
                if text_size > MAX_BODY:
                    raise DraftError("DRAFT_BODY_TOO_LARGE_FOR_REVIEW")
                summary["content"] = content
            elif part.get_content_disposition() != "attachment" and part.get_content_maintype() != "image":
                raise DraftError("UNSUPPORTED_DRAFT_MIME")
            parts.append(summary)
        sender = addresses(str(message.get("From", "")))
        if len(sender) != 1 or sender[0]["address"] not in entry["from_addresses"]:
            raise DraftError("FROM_NOT_ALLOWED")
        selected_from = bare_address(sender[0]["address"])
        recipients = addresses(str(message.get("To", "")))
        copies = addresses(str(message.get("Cc", ""))) if message.get("Cc") else []
        if not recipients:
            raise DraftError("RECIPIENT_REQUIRED")
        subject = header(str(message.get("Subject", "")))
        if not subject.strip():
            raise DraftError("SUBJECT_REQUIRED")
        message_id = str(message.get("Message-ID", ""))
        if not MESSAGE_ID.fullmatch(message_id):
            raise DraftError("DRAFT_MESSAGE_ID_REQUIRED")
        html_part = message.get_body(preferencelist=("html",))
        rendered_html = html_part.get_content() if html_part is not None else None
        files = []
        for part in message.walk():
            if not part.is_multipart() and (part.get_content_disposition() == "attachment" or part.get_filename()):
                data = part.get_payload(decode=True) or b""
                files.append({"filename": part.get_filename(), "type": part.get_content_type(),
                              "bytes": len(data), "sha256": digest(data),
                              "disposition": part.get_content_disposition(),
                              "cid": str(part.get("Content-ID", ""))})
        return {"from": selected_from, "to": [a["formatted"] for a in recipients],
                "cc": [a["formatted"] for a in copies], "subject": subject,
                "body_text": text_part(message), "rendered_body_text": text_part(message),
                "rendered_body_html": rendered_html,
                "signature": {"mode": "existing_draft", "preserved": True},
                "attachments": files, "reply": None, "reply_all": False,
                "mime_parts": parts, "message_id": message_id, "preserved_existing_draft": True}

    def _source_key(self, source):
        return tuple(source.get(k) for k in ("account", "mailbox", "uidvalidity", "uid"))

    def _replay_entry(self, record, st):
        immutable = record["immutable"]
        previous = immutable.get("draft_source")
        return {
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
            "operation": immutable.get("operation", "draft"),
            "account": immutable["review"]["account"],
            "review_message_id": immutable["review"]["message_id"],
            "draft_source": list(self._source_key(previous)) if previous else None,
            "source_message_id": previous.get("message_id") if previous else None,
            "state": record.get("state"),
            "smtp_attempted": record.get("smtp_attempted") is True,
            "append_attempted": record.get("append_attempted") is True,
        }

    def _write_replay_index(self, path, payload):
        fd, temporary = tempfile.mkstemp(prefix=".replay-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _replay_index(self, root):
        """Maintain a compact private replay index without reading historic .eml files."""
        index_path = root / "replay.index"
        records = {}
        dirty = False
        if index_path.exists():
            try:
                loaded = json.loads(private_read(index_path, 8 * 1024 * 1024))
                if isinstance(loaded, dict) and loaded.get("version") == 1 and isinstance(loaded.get("records"), dict):
                    records = loaded["records"]
                else:
                    dirty = True
            except Exception:
                records = {}
                dirty = True
        for path in root.glob("*.json"):
            pid = path.stem
            if not PREVIEW_ID.fullmatch(pid):
                continue
            st = path.stat()
            cached = records.get(pid)
            if (isinstance(cached, dict) and not cached.get("pruned") and
                    cached.get("mtime_ns") == st.st_mtime_ns and cached.get("size") == st.st_size):
                continue
            _, other = self._load_meta(root, pid)
            records[pid] = self._replay_entry(other, st)
            dirty = True
        if dirty:
            try:
                self._write_replay_index(index_path, {"version": 1, "records": records})
            except OSError:
                pass  # Index is an acceleration cache; verified records are still in memory.
        return records

    def _prevent_source_replay(self, root, source, preview_id=None, message_id=None, *, _records=None):
        if not source:
            return
        records = self._replay_index(root) if _records is None else _records
        target_key = list(self._source_key(source))
        for pid, entry in records.items():
            if pid == preview_id:
                continue
            if entry.get("operation") != "send":
                continue
            if not (entry.get("smtp_attempted") is True or entry.get("state") == "attempted"):
                continue
            same_source = entry.get("draft_source") == target_key
            same_message = (message_id is not None and
                            entry.get("account") == source["account"] and
                            entry.get("review_message_id") == message_id)
            if same_source or same_message:
                raise DraftError("DRAFT_SOURCE_SEND_ALREADY_ATTEMPTED")

    def _send_uidplus_available(self, reader):
        status, rows = reader.client.capability()
        if status != "OK" or not isinstance(rows, list):
            raise DraftError("DRAFT_RETIRE_CAPABILITY_CHECK_FAILED")
        caps = {item.upper() for row in rows if isinstance(row, bytes) for item in row.split()}
        if b"UIDPLUS" not in caps:
            raise DraftError("DRAFT_RETIRE_REQUIRES_UIDPLUS")

    @public
    def send_preview(self, account, body_text=None, from_address=None, to=None, cc=None,
                     subject=None, attachments=None, reply=None, reply_all=False, draft=None,
                     bcc=None, forward=None, include_source_attachments=True, body_format="plain",
                     retire_draft=False, mark_answered=False):
        config = self._config()
        entry, profile = self._send_account(config, account)
        settings = self._smtp_settings(entry, profile)
        if not isinstance(retire_draft, bool):
            raise DraftError("INVALID_RETIRE_DRAFT")
        if not isinstance(mark_answered, bool):
            raise DraftError("INVALID_MARK_ANSWERED")
        if not isinstance(include_source_attachments, bool):
            raise DraftError("INVALID_FORWARD_OPTIONS")
        if body_format not in ("plain", "markdown"):
            raise DraftError("INVALID_BODY_FORMAT")
        source = None
        bcc_list = []
        if draft is not None:
            if (any(v is not None for v in (body_text, from_address, to, cc, bcc, subject, attachments, reply, forward))
                    or reply_all is not False or mark_answered is not False
                    or body_format != "plain" or include_source_attachments is not True):
                raise DraftError("DRAFT_AND_COMPOSE_ARE_EXCLUSIVE")
            required = {"mailbox", "uidvalidity", "uid"}
            if not isinstance(draft, dict) or set(draft) not in (required, required | {"account"}):
                raise DraftError("INVALID_DRAFT_REFERENCE")
            if draft.get("account", account) != account:
                raise DraftError("DRAFT_ACCOUNT_MISMATCH")
            with self._reader(profile) as reader:
                folder, validity = self._drafts(reader, entry)
                if draft["mailbox"] != folder or str(draft["uidvalidity"]) != validity:
                    raise DraftError("DRAFTS_FOLDER_CHANGED")
                if retire_draft:
                    self._send_uidplus_available(reader)
                raw, flags = self._full_raw(reader, folder, validity, draft["uid"])
                normalized = {flag.casefold() for flag in flags}
                if "\\draft" not in normalized or "\\deleted" in normalized:
                    raise DraftError("DRAFT_FLAG_NOT_CONFIRMED")
            source = {"account": account, "mailbox": folder, "uidvalidity": validity,
                      "uid": str(draft["uid"]), "content_sha256": digest(raw)}
            review = {"account": account, "identity": profile_identity(profile),
                      "drafts_mailbox": folder, "drafts_uidvalidity": validity,
                      **self._existing_mime(raw, entry)}
            preview_id = uuid.uuid4().hex
            immutable = {"preview_id": preview_id, "review": review, "mime_sha256": digest(raw),
                         "account_config_sha256": digest(entry)}
            record = {"version": 1, "immutable": immutable, "state": "prepared",
                      "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), "receipt": None}
        else:
            if retire_draft:
                raise DraftError("RETIRE_DRAFT_REQUIRES_DRAFT")
            if mark_answered and reply is None:
                raise DraftError("MARK_ANSWERED_REQUIRES_REPLY")
            if bcc is not None:
                parsed_bcc = addresses(bcc)
                if not all(a["address"].isascii() for a in parsed_bcc):
                    raise DraftError("SMTPUTF8_NOT_SUPPORTED")
                bcc_list = parsed_bcc
            result = _SendComposer(self).preview(
                account, body_text, from_address, to, cc, subject,
                attachments, reply, reply_all, forward=forward,
                include_source_attachments=include_source_attachments,
                body_format=body_format)
            preview_id = result["preview_id"]
            record = raw = None
        with self._lock(config) as root:
            if record is None:
                path, record, raw = self._load(root, preview_id)
                entry, profile = self._send_prebound(self._config(), record)
                # Generate transport-safe new MIME before freezing it. Existing
                # drafts remain byte-for-byte unchanged and negotiate 8BITMIME.
                raw = email.message_from_bytes(raw, policy=policy.default).as_bytes(
                    policy=SMTP_POLICY.clone(cte_type="7bit"))
                fd, temporary = tempfile.mkstemp(prefix=".send-mime-", dir=root)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, root / (preview_id + ".eml"))
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
                record["immutable"]["mime_sha256"] = digest(raw)
            else:
                path = root / (preview_id + ".json")
            self._prevent_source_replay(root, source, message_id=record["immutable"]["review"]["message_id"])
            with self._reader(profile) as reader:
                folder, validity = self._sent(reader, entry)
            immutable = record["immutable"]
            review = immutable["review"]
            # Deduplicate Bcc against visible To/Cc; never place Bcc into MIME headers.
            visible = {a["address"].casefold() for a in addresses(review["to"]) + addresses(review["cc"])}
            effective_bcc = [a["formatted"] for a in bcc_list if a["address"].casefold() not in visible]
            immutable.update(operation="send", smtp=settings,
                             sent={"mailbox": folder, "uidvalidity": validity}, draft_source=source)
            if effective_bcc:
                immutable["bcc"] = effective_bcc
                review["bcc"] = effective_bcc
            if retire_draft:
                immutable["retire_draft"] = True
                review["retire_draft"] = True
            if mark_answered:
                immutable["mark_answered"] = True
                review["mark_answered"] = True
            review.pop("drafts_mailbox", None)
            review.pop("drafts_uidvalidity", None)
            review.update(operation="send", smtp=settings, sent_mailbox=folder,
                          sent_uidvalidity=validity, draft_source=source)
            record["preview_hash"] = digest(immutable)
            record["smtp_attempted"] = False
            record["sent_copy"] = {"mode": settings["sent_copy"], "status": "not_started"}
            if retire_draft:
                record["draft_retired"] = {"status": "not_started"}
            if mark_answered:
                record["reply_answered"] = {"status": "not_started"}
            self._send_prebound(self._config(), record)
            if source:
                write_new(root / (preview_id + ".eml"), raw)
            write_json(path, record)
        return {"status": "prepared", "preview_id": preview_id, "preview_hash": record["preview_hash"],
                **review, "smtp_submissions": 0, "mailbox_writes": 0}

    def _send_bound(self, config, record):
        immutable = record["immutable"]
        if immutable.get("operation") != "send" or immutable["review"].get("operation") != "send":
            raise DraftError("SEND_PREVIEW_REQUIRED")
        entry, profile = self._send_prebound(config, record)
        settings = self._smtp_settings(entry, profile)
        if settings != immutable["smtp"] or settings != immutable["review"]["smtp"]:
            raise DraftError("SMTP_CONFIGURATION_CHANGED")
        return entry, profile, settings

    def _send_prebound(self, config, record):
        immutable = record["immutable"]
        review = immutable["review"]
        entry, profile = self._send_account(config, review["account"])
        if profile_identity(profile) != review["identity"]:
            raise DraftError("ACCOUNT_IDENTITY_CHANGED")
        if digest(entry) != immutable["account_config_sha256"]:
            raise DraftError("ACCOUNT_CONFIGURATION_CHANGED")
        if review["from"] not in entry["from_addresses"]:
            raise DraftError("FROM_NOT_ALLOWED")
        return entry, profile

    def _verify_sources(self, reader, entry, record):
        immutable, review = record["immutable"], record["immutable"]["review"]
        folder, validity = self._sent(reader, entry)
        if {"mailbox": folder, "uidvalidity": validity} != immutable["sent"]:
            raise DraftError("SENT_FOLDER_CHANGED")
        source = immutable.get("draft_source")
        if source:
            if source["account"] != review["account"]:
                raise DraftError("DRAFT_ACCOUNT_MISMATCH")
            drafts_folder, drafts_validity = self._drafts(reader, entry)
            if source["mailbox"] != drafts_folder or source["uidvalidity"] != drafts_validity:
                raise DraftError("DRAFTS_FOLDER_CHANGED")
            raw, flags = self._full_raw(reader, source["mailbox"], source["uidvalidity"], source["uid"])
            normalized = {flag.casefold() for flag in flags}
            if "\\draft" not in normalized or "\\deleted" in normalized:
                raise DraftError("DRAFT_FLAG_NOT_CONFIRMED")
            if digest(raw) != source["content_sha256"]:
                raise DraftError("DRAFT_SOURCE_CHANGED")
        if review["reply"]:
            source = review["reply"]
            if source.get("account", review["account"]) != review["account"]:
                raise DraftError("REPLY_ACCOUNT_MISMATCH")
            raw, _ = self._raw(reader, source["mailbox"], source["uidvalidity"], source["uid"])
            if digest(raw) != source["content_sha256"]:
                raise DraftError("SOURCE_MESSAGE_CHANGED")
        if review.get("forward"):
            source = review["forward"]
            if source.get("account", review["account"]) != review["account"]:
                raise DraftError("FORWARD_ACCOUNT_MISMATCH")
            raw, _ = self._raw(reader, source["mailbox"], source["uidvalidity"], source["uid"])
            if digest(raw) != source["content_sha256"]:
                raise DraftError("SOURCE_MESSAGE_CHANGED")

    def _send_result(self, record):
        result = {"status": record["state"], "operation": "send",
                  "preview_id": record["immutable"]["preview_id"], "preview_hash": record["preview_hash"],
                  "account": record["immutable"]["review"]["account"],
                  "message_id": record["immutable"]["review"]["message_id"],
                  "smtp_attempted": record.get("smtp_attempted", False),
                  "submission_accepted": record["state"] == "submission_accepted", "delivered": False,
                  "receipt": record.get("receipt"), "sent_copy": record.get("sent_copy"),
                  "smtp_submissions": 0, "mailbox_writes": 0}
        if record.get("error_code"):
            result["error_code"] = record["error_code"]
        if record.get("smtp_code") is not None:
            result["smtp_code"] = record["smtp_code"]
        if record.get("refused_recipients"):
            result["refused_recipients"] = record["refused_recipients"]
        if record.get("journal_error_code"):
            result["journal_error_code"] = record["journal_error_code"]
        if record.get("draft_retired") is not None:
            result["draft_retired"] = record["draft_retired"]
        if record.get("reply_answered") is not None:
            result["reply_answered"] = record["reply_answered"]
        return result

    def _persist_outcome(self, path, record):
        try:
            write_json(path, record)
            return True
        except Exception:
            # An already observed SMTP 250 remains acceptance even if the disk
            # fills up. The durable pre-DATA intent still forbids any resubmit.
            record["journal_error_code"] = "SEND_OUTCOME_PERSISTENCE_FAILED"
            return False

    def _safe_observe_sent(self, path, record, raw, entry, profile):
        try:
            self._observe_sent(path, record, raw, entry, profile)
        except Exception:
            record["sent_copy"].update(status="uncertain", error_code="SENT_COPY_STATUS_UNAVAILABLE")
            self._persist_outcome(path, record)

    def _observe_sent_with_reader(self, reader, record, raw, entry):
        copy = record["sent_copy"]
        review = record["immutable"]["review"]
        if copy.get("appenduid_invalid"):
            raise DraftError("APPENDUID_INVALID")
        folder, validity = self._sent(reader, entry)
        if {"mailbox": folder, "uidvalidity": validity} != record["immutable"]["sent"]:
            raise DraftError("SENT_FOLDER_CHANGED")
        mapping = copy.get("mapping")
        if mapping:
            if mapping["uidvalidity"] != validity:
                raise DraftError("SENT_UIDVALIDITY_CHANGED")
            uid = mapping["uid"]
        else:
            status, rows = reader.client.uid("SEARCH", None, "HEADER", "Message-ID",
                                             reader.client._quote(review["message_id"]))
            matches = (rows[0] or b"").split() if status == "OK" and rows else []
            if status != "OK":
                raise DraftError("SENT_LOOKUP_FAILED")
            if not matches:
                raise DraftError("SENT_NOT_FOUND")
            if len(matches) != 1 or not STABLE_ID.fullmatch(matches[0].decode("ascii")):
                raise DraftError("SENT_NOT_FOUND_UNIQUELY")
            uid = matches[0].decode("ascii")
        saved, flags = self._full_raw(reader, folder, validity, uid)
        normalized = {flag.casefold() for flag in flags}
        if "\\deleted" in normalized or "\\draft" in normalized:
            raise DraftError("SENT_COPY_NOT_ACTIVE")
        if semantic(saved) != semantic(raw):
            raise DraftError("SENT_CONTENT_MISMATCH")
        copy.update(status="verified", receipt={"account": review["account"], "mailbox": folder,
                    "uidvalidity": validity, "uid": uid, "message_id": review["message_id"],
                    "semantic_sha256": digest(semantic(saved)), "flags": flags})
        copy.pop("error_code", None)

    def _observe_sent(self, path, record, raw, entry, profile):
        copy = record["sent_copy"]
        try:
            with self._reader(profile) as reader:
                self._observe_sent_with_reader(reader, record, raw, entry)
        except Exception as exc:
            copy["status"] = "uncertain" if copy.get("append_attempted") else "not_observed"
            copy["error_code"] = exc.code if isinstance(exc, DraftError) else "SENT_READBACK_FAILED"
        write_json(path, record)

    def _copy_sent(self, path, record, raw, entry, profile):
        copy = record["sent_copy"]
        if copy["mode"] != "append":
            self._observe_sent(path, record, raw, entry, profile)
            return
        # Check if the provider already auto-saved a copy and, if not, perform
        # the single authorized Sent APPEND on the same IMAP session before
        # doing an independent readback in a fresh session.
        should_readback = False
        try:
            with self._reader(profile) as reader:
                try:
                    self._observe_sent_with_reader(reader, record, raw, entry)
                    write_json(path, record)
                    return
                except DraftError as exc:
                    if exc.code != "SENT_NOT_FOUND":
                        copy["status"] = "uncertain" if copy.get("append_attempted") else "not_observed"
                        copy["error_code"] = exc.code
                        write_json(path, record)
                        return
                folder, validity = self._sent(reader, entry)
                if {"mailbox": folder, "uidvalidity": validity} != record["immutable"]["sent"]:
                    raise DraftError("SENT_FOLDER_CHANGED")
                copy.update(status="attempted", append_attempted=True)
                copy.pop("error_code", None)
                write_json(path, record)  # Durable before one permitted Sent APPEND.
                should_readback = True
                sock = getattr(reader.client, "sock", None)
                if sock is not None:
                    sock.settimeout(UPLOAD_TIMEOUT)
                status, data = reader.client.append(reader.client._quote(read_access.utf7_encode(folder)),
                                                   "(\\Seen)", None, raw)
                if status != "OK":
                    raise DraftError("SENT_APPEND_NOT_CONFIRMED")
                try:
                    copy["mapping"] = self._appenduid(reader.client, data)
                except DraftError:
                    copy["appenduid_invalid"] = True
                    raise
                write_json(path, record)
        except Exception as exc:
            copy["status"] = "uncertain" if copy.get("append_attempted") else "not_observed"
            copy["error_code"] = exc.code if isinstance(exc, DraftError) else (
                "SENT_APPEND_RESPONSE_UNCERTAIN" if copy.get("append_attempted") else "SENT_READBACK_FAILED")
            write_json(path, record)
        if should_readback:
            self._observe_sent(path, record, raw, entry, profile)

    def _retire_sent_draft(self, path, record, entry, profile):
        """Retire the exact sent draft UID after durable SMTP acceptance.

        Never degrades submission_accepted. Never deletes if the draft changed.
        """
        retired = record.setdefault("draft_retired", {"status": "not_started"})
        source = record["immutable"].get("draft_source")
        if not source or retired.get("status") == "verified" or retired.get("attempted"):
            return 0
        writes = 0
        try:
            with self._reader(profile) as writer:
                folder, validity = self._drafts(writer, entry)
                if folder != source["mailbox"] or validity != source["uidvalidity"]:
                    raise DraftError("DRAFTS_FOLDER_CHANGED")
                self._send_uidplus_available(writer)
                status, _ = writer.client.select(
                    writer.client._quote(read_access.utf7_encode(folder)), readonly=False)
                _, values = writer.client.response("UIDVALIDITY")
                values = [v for v in (values or []) if isinstance(v, bytes)]
                if status != "OK" or values != [validity.encode()] or getattr(writer.client, "is_readonly", False):
                    raise DraftError("DRAFT_RETIRE_WRITE_SELECTION_FAILED")
                raw, flags = self._fetch_full_raw(writer, source["uid"])
                if digest(raw) != source["content_sha256"]:
                    raise DraftError("DRAFT_SOURCE_CHANGED")
                if "\\draft" not in {f.casefold() for f in flags}:
                    raise DraftError("DRAFT_FLAG_NOT_CONFIRMED")
                retired.update(status="attempted", attempted=True)
                write_json(path, record)
                writes += 1
                status, _ = writer.client.uid("STORE", source["uid"], "+FLAGS.SILENT", "(\\Deleted)")
                if status != "OK":
                    raise DraftError("DRAFT_RETIRE_NOT_CONFIRMED")
                writes += 1
                status, _ = writer.client.uid("EXPUNGE", source["uid"])
                if status != "OK":
                    raise DraftError("DRAFT_RETIRE_EXPUNGE_NOT_CONFIRMED")
            with self._reader(profile) as check:
                folder, validity = self._drafts(check, entry)
                if folder != source["mailbox"] or validity != source["uidvalidity"]:
                    raise DraftError("DRAFTS_FOLDER_CHANGED")
                status, rows = check.client.uid("SEARCH", None, "UID", source["uid"])
                present = (rows[0] or b"").split() if status == "OK" and rows and rows[0] else []
                if status != "OK" or source["uid"].encode("ascii") in present:
                    raise DraftError("DRAFT_RETIRE_STILL_PRESENT")
            retired.update(status="verified", retired_uid=source["uid"], mailbox=source["mailbox"])
            retired.pop("error_code", None)
        except Exception as exc:
            code = exc.code if isinstance(exc, DraftError) else "DRAFT_RETIRE_FAILED"
            retired["status"] = "conflict" if code in {"DRAFT_SOURCE_CHANGED", "DRAFTS_FOLDER_CHANGED"} else "uncertain"
            retired["error_code"] = code
        self._persist_outcome(path, record)
        return writes

    def _mark_replied_answered(self, path, record, entry, profile):
        """Set \\Answered on the verified replied-to message after durable SMTP acceptance."""
        answered = record.setdefault("reply_answered", {"status": "not_started"})
        source = record["immutable"]["review"].get("reply")
        if not source or answered.get("status") == "verified" or answered.get("attempted"):
            return 0
        writes = 0
        try:
            with self._reader(profile) as writer:
                status, _ = writer.client.select(
                    writer.client._quote(read_access.utf7_encode(source["mailbox"])), readonly=False)
                _, values = writer.client.response("UIDVALIDITY")
                values = [v for v in (values or []) if isinstance(v, bytes)]
                if status != "OK" or values != [source["uidvalidity"].encode()] or getattr(writer.client, "is_readonly", False):
                    raise DraftError("REPLY_ANSWERED_SELECTION_FAILED")
                raw, _ = self._fetch_full_raw(writer, source["uid"])
                if digest(raw) != source["content_sha256"]:
                    raise DraftError("SOURCE_MESSAGE_CHANGED")
                answered.update(status="attempted", attempted=True)
                write_json(path, record)
                writes += 1
                status, _ = writer.client.uid("STORE", source["uid"], "+FLAGS.SILENT", "(\\Answered)")
                if status != "OK":
                    raise DraftError("REPLY_ANSWERED_NOT_CONFIRMED")
            with self._reader(profile) as check:
                _, flags = self._full_raw(check, source["mailbox"], source["uidvalidity"], source["uid"])
                if "\\answered" not in {f.casefold() for f in flags}:
                    raise DraftError("REPLY_ANSWERED_NOT_CONFIRMED")
            answered.update(status="verified", uid=source["uid"], mailbox=source["mailbox"])
            answered.pop("error_code", None)
        except Exception as exc:
            code = exc.code if isinstance(exc, DraftError) else "REPLY_ANSWERED_FAILED"
            answered["status"] = "conflict" if code == "SOURCE_MESSAGE_CHANGED" else "uncertain"
            answered["error_code"] = code
        self._persist_outcome(path, record)
        return writes

    def _envelope(self, record, raw):
        review = record["immutable"]["review"]
        message = email.message_from_bytes(raw, policy=policy.default)
        if message.get("Bcc") or any(name.casefold().startswith("resent-") for name in message.keys()):
            raise DraftError("UNSUPPORTED_SEND_HEADERS")
        sender = bare_address(review["from"])
        recipients = addresses(review["to"]) + addresses(review["cc"]) + addresses(record["immutable"].get("bcc"))
        envelope = list(dict.fromkeys(a["address"] for a in recipients))
        if not envelope:
            raise DraftError("RECIPIENT_REQUIRED")
        if not all(value.isascii() for value in [sender, *envelope]):
            raise DraftError("SMTPUTF8_NOT_SUPPORTED")
        if not raw.split(b"\r\n\r\n", 1)[0].isascii():
            raise DraftError("SMTPUTF8_NOT_SUPPORTED")
        return sender, envelope

    def _mail_options(self, client, raw):
        if raw.isascii():
            return []
        if not client.has_extn("8bitmime"):
            raise DraftError("SMTP_8BITMIME_REQUIRED")
        return ["BODY=8BITMIME"]

    @public
    def send_apply(self, preview_id, preview_hash, authorization=None):
        if authorization != "send":
            raise DraftError("SEND_AUTHORIZATION_REQUIRED")
        config = self._config()
        with self._lock(config) as root:
            path, record, raw = self._load(root, preview_id)
            if not isinstance(preview_hash, str) or preview_hash != record["preview_hash"]:
                raise DraftError("PREVIEW_HASH_MISMATCH")
            entry, profile, settings = self._send_bound(config, record)
            if record["state"] != "prepared":
                if record["state"] in ("attempted", "uncertain"):
                    record["state"] = "uncertain"
                if record["state"] in ("submission_accepted", "uncertain"):
                    self._safe_observe_sent(path, record, raw, entry, profile)
                return self._send_result(record)
            self._prevent_source_replay(root, record["immutable"].get("draft_source"), preview_id,
                                        record["immutable"]["review"]["message_id"])
            semantic(raw)
            sender, recipients = self._envelope(record, raw)
            with self._reader(profile) as reader:
                self._verify_sources(reader, entry, record)
            with self._smtp(settings, profile) as client:
                self._send_bound(self._config(), record)
                advertised_size = getattr(client, "esmtp_features", {}).get("size", "")
                if (isinstance(advertised_size, str) and advertised_size.isdigit() and
                        len(raw) > int(advertised_size)):
                    raise DraftError("SMTP_MESSAGE_TOO_LARGE")
                # All recipients must be accepted before DATA. No partial send.
                mail_options = self._mail_options(client, raw)
                code, _ = client.mail(sender, options=mail_options) if mail_options else client.mail(sender)
                if code != 250:
                    record.update(state="not_submitted", error_code="SMTP_SENDER_REFUSED", smtp_code=int(code))
                    write_json(path, record)
                    return self._send_result(record)
                refused = []
                for recipient in recipients:
                    code, _ = client.rcpt(recipient)
                    if code not in (250, 251):
                        refused.append({"address": recipient, "smtp_code": int(code)})
                if refused:
                    try:
                        client.rset()
                    except Exception:
                        pass
                    record.update(state="not_submitted", error_code="SMTP_RECIPIENT_REFUSED",
                                  refused_recipients=refused)
                    write_json(path, record)
                    return self._send_result(record)
                # Recheck configuration/source after slow SMTP preflight, still before DATA.
                self._send_bound(self._config(), record)
                with self._reader(profile) as reader:
                    self._verify_sources(reader, entry, record)
                record.update(state="attempted", smtp_attempted=True,
                              attempted_at=dt.datetime.now(dt.timezone.utc).isoformat())
                write_json(path, record)
                outcome_durable = False
                try:
                    sock = getattr(client, "sock", None)
                    if sock is not None:
                        sock.settimeout(UPLOAD_TIMEOUT)
                    code, _ = client.data(raw)
                except Exception:
                    record.update(state="uncertain", error_code="SMTP_DATA_RESPONSE_UNCERTAIN")
                else:
                    if code == 250:
                        record.update(state="submission_accepted", receipt={
                            "message_id": record["immutable"]["review"]["message_id"],
                            "smtp_host": settings["host"], "recipient_count": len(recipients),
                            "accepted_at": dt.datetime.now(dt.timezone.utc).isoformat()})
                        record.pop("error_code", None)
                    else:
                        record.update(state="submission_rejected", error_code="SMTP_DATA_REJECTED",
                                      smtp_code=int(code))
                # Acceptance persists before QUIT or any Sent-copy mutation.
                outcome_durable = self._persist_outcome(path, record)
            extra_writes = 0
            if record["state"] == "submission_accepted":
                if outcome_durable:
                    try:
                        self._copy_sent(path, record, raw, entry, profile)
                    except Exception:
                        record["sent_copy"].update(status="uncertain", error_code="SENT_COPY_STATUS_UNAVAILABLE")
                        self._persist_outcome(path, record)
                    if record["immutable"].get("retire_draft"):
                        extra_writes += self._retire_sent_draft(path, record, entry, profile)
                    if record["immutable"].get("mark_answered"):
                        extra_writes += self._mark_replied_answered(path, record, entry, profile)
                else:
                    record["sent_copy"].update(status="not_started", error_code="SEND_RECEIPT_NOT_DURABLE")
            elif record["state"] == "uncertain":
                self._safe_observe_sent(path, record, raw, entry, profile)
            result = self._send_result(record)
            result["smtp_submissions"] = 1
            result["mailbox_writes"] = int(record["sent_copy"].get("append_attempted", False)) + extra_writes
            return result

    @public
    def send_status(self, preview_id):
        config = self._config()
        with self._lock(config) as root:
            path, record, raw = self._load(root, preview_id)
            entry, profile, _ = self._send_bound(config, record)
            if record["state"] in ("attempted", "uncertain"):
                record["state"] = "uncertain"
            if record["state"] in ("submission_accepted", "uncertain"):
                self._safe_observe_sent(path, record, raw, entry, profile)
            return self._send_result(record)

    @public
    def prune_state(self, max_age_days=14, include_completed=False, dry_run=False):
        """Remove old unapplied previews, downloads and (optionally) completed payloads.

        Uncertain, pending and conflict records are never removed. Replay
        protection for attempted sends and draft edits is persisted in
        replay.index before any file is unlinked.
        """
        if type(max_age_days) is not int or max_age_days < 0 or max_age_days > 36500:
            raise DraftError("INVALID_PRUNE_ARGUMENTS")
        if not isinstance(include_completed, bool) or not isinstance(dry_run, bool):
            raise DraftError("INVALID_PRUNE_ARGUMENTS")
        config = self._config()
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max_age_days)
        cutoff_ts = cutoff.timestamp()
        removed_records = removed_downloads = removed_files = freed_bytes = kept_records = 0
        with self._lock(config) as root:
            records = self._replay_index(root)
            to_remove = []
            for path in sorted(root.glob("*.json")):
                pid = path.stem
                if not PREVIEW_ID.fullmatch(pid):
                    continue
                try:
                    _, record = self._load_meta(root, pid)
                except Exception:
                    kept_records += 1
                    continue
                state = record.get("state")
                op = record["immutable"].get("operation", "draft")
                eligible = state == "prepared"
                if include_completed and not eligible:
                    if state in ("verified", "not_submitted", "submission_rejected"):
                        eligible = True
                    elif state == "submission_accepted" and op == "send":
                        sc = record.get("sent_copy") or {}
                        eligible = sc.get("status") == "verified"
                created = record.get("created_at")
                try:
                    record_ts = dt.datetime.fromisoformat(created).timestamp() if isinstance(created, str) else path.stat().st_mtime
                except ValueError:
                    record_ts = path.stat().st_mtime
                if not eligible or record_ts > cutoff_ts:
                    kept_records += 1
                    continue
                files = [p for p in (root / (pid + ".json"), root / (pid + ".eml"), root / (pid + ".original.eml"))
                         if p.exists() and not p.is_symlink()]
                to_remove.append((pid, state, files))
            if to_remove:
                for pid, state, _ in to_remove:
                    entry = records.get(pid)
                    if state == "prepared":
                        records.pop(pid, None)
                    elif isinstance(entry, dict):
                        entry["pruned"] = True
                if not dry_run:
                    self._write_replay_index(root / "replay.index", {"version": 1, "records": records})
                for _, _, files in to_remove:
                    removed_records += 1
                    for file_path in files:
                        size = file_path.stat().st_size
                        if not dry_run:
                            file_path.unlink()
                        removed_files += 1
                        freed_bytes += size
            downloads = root / "downloads"
            if downloads.is_dir() and not downloads.is_symlink():
                for child in sorted(downloads.iterdir()):
                    if not PREVIEW_ID.fullmatch(child.name) or child.is_symlink() or not child.is_dir():
                        continue
                    if child.stat().st_mtime > cutoff_ts:
                        continue
                    subfiles = [p for p in child.iterdir() if p.is_file() and not p.is_symlink()]
                    if len(subfiles) != len(list(child.iterdir())):
                        continue
                    removed_downloads += 1
                    for file_path in subfiles:
                        size = file_path.stat().st_size
                        if not dry_run:
                            file_path.unlink()
                        removed_files += 1
                        freed_bytes += size
                    if not dry_run:
                        child.rmdir()
        return {"status": "dry_run" if dry_run else "pruned", "max_age_days": max_age_days,
                "include_completed": include_completed, "removed_records": removed_records,
                "removed_downloads": removed_downloads, "removed_files": removed_files,
                "freed_bytes": freed_bytes, "kept_records": kept_records,
                "mailbox_writes": 0, "smtp_submissions": 0}
