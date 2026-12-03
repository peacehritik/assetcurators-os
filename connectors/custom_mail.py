# -*- coding: utf-8 -*-
"""
Optional standard SMTP/IMAP client (Zoho, Gmail, OVH, Hetzner, Fastmail...).

Even when MAIL_PROVIDER=custom is active, routing stays hybrid with
PurelyMail: SAME transport interface and SAME return formats as
PurelymailClient (fetch_inbox_messages / get_message_detail / delete_message /
send_domain_email) so that the webmail routes (blueprints/infra.py) and the
Assistant tools (services/assistant.py) consume both transports with no
contract divergence.

Security (fail-closed, QA mail guard parity):
  * Anti-SSRF on SMTP/IMAP hosts via services/ssrf.py:
    - default: the host must resolve EXCLUSIVELY to strictly
      public IPs (is_public_hostname - blocks loopback, RFC1918, link-local
      169.254.0.0/16 = cloud metadata, 0.0.0.0/8, multicast, unspecified);
    - opt-in CUSTOM_MAIL_ALLOW_LOCAL=1: loopback/RFC1918 allowed, but
      assert_ai_ip_allowed ALWAYS blocks 169.254.0.0/16, link-local,
      0.0.0.0/8, multicast and unspecified.
  * Unresolvable DNS = rejected (fail-closed, no fallback to another host).
  * CRLF anti-injection: every CR/LF is purged from the header values
    (from, to, subject, in_reply_to, references, display name).
  * Zero tracking pixel: _sanitize_email_html / _strip_html_tags from
    connectors/purelymail.py are reused (remote images removed).
  * CRM_TEST_MODE=1: IMAP network access is blocked during tests
    (fail-closed, same pattern as PurelymailClient._connect_imap).
"""

import os
import re
import ssl
import ipaddress
import socket
import imaplib
import smtplib
import email
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime, formatdate, make_msgid
from typing import Any, Dict, Optional, Set

from connectors.purelymail import (
    PurelymailClient,
    _sanitize_email_html,
    _strip_html_tags,
    _decode_mime_str,
)
try:
    from services import ssrf
except ImportError:  # pragma: no cover - context where services/ is directly on the path
    import ssrf  # type: ignore


def _mail_ssl_context() -> ssl.SSLContext:
    """SSL context for custom SMTP/IMAP connections: standard system store
    + certifi bundle (Mozilla CA roots) when available.

    Reason (2026-11-24, live QA): on some Windows machines, the system
    store does not contain the recent Let's Encrypt roots (2026) but
    still old expired intermediates (R3) - Python then fails to verify a
    PERFECTLY valid chain ('certificate has expired') while the
    certifi bundle / Node.js verifies it without issue. Adding the
    certifi bundle TO the system store (union via load_verify_locations)
    makes the connection robust; certificate verification stays TOTAL
    (never disabled - otherwise SMTP/IMAP credentials would be exposed to a MITM).
    """
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        # certifi absent: system store only (previous behavior)
        pass
    return ctx


# ---------------------------------------------------------------------------
# Header & host guards (reusable, testable)
# ---------------------------------------------------------------------------
def _clean_header_value(val: Optional[str]) -> str:
    """Purges every CR/LF and control character from an SMTP header value
    (header anti-injection: an injected CRLF line, e.g. a fake Bcc line, becomes clean)."""
    s = str(val if val is not None else '')
    s = re.sub(r'[\r\n]+', '', s)
    s = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', s)
    return s.strip()


def _validate_mail_host(host: str, port: int) -> str:
    """Fail-closed anti-SSRF for an SMTP/IMAP host.

    - Empty host / spaces / control characters -> ValueError (CRLF).
    - Port outside 1..65535 -> ValueError.
    - Unresolvable DNS -> ValueError (fail-closed).
    - Default (secured): is_public_hostname - the host must resolve
      EXCLUSIVELY to strictly global (public) addresses.
    - Opt-in CUSTOM_MAIL_ALLOW_LOCAL=1: loopback / RFC1918 allowed, but
      assert_ai_ip_allowed ALWAYS blocks 169.254.0.0/16, link-local,
      0.0.0.0/8, multicast and unspecified."""
    h = str(host or '').strip()
    if not h:
        raise ValueError('Mail host is empty')
    if re.search(r"[\s\x00-\x1f]", h):
        raise ValueError('Mail host contains spaces or control characters (CRLF injection blocked)')
    try:
        p = int(port)
    except (TypeError, ValueError):
        raise ValueError('Mail port is invalid')
    if not (1 <= p <= 65535):
        raise ValueError('Mail port out of range (1-65535)')
    try:
        infos = socket.getaddrinfo(h, p, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, OSError) as e:
        raise ValueError('DNS resolution failed for %s (fail-closed): %s' % (h, e))
    if not infos:
        raise ValueError('DNS resolution returned no address for %s (fail-closed)' % h)
    if os.environ.get('CUSTOM_MAIL_ALLOW_LOCAL', '0').strip().lower() in ('1', 'true', 'yes', 'on'):
        for info in infos:
            try:
                ip = ipaddress.ip_address(info[4][0].strip('[]'))
            except ValueError:
                continue
            ssrf.assert_ai_ip_allowed(ip)
    else:
        if not ssrf.is_public_hostname(h):
            raise ValueError(
                'Mail host must resolve to a public address (SSRF protection). '
                'Set CUSTOM_MAIL_ALLOW_LOCAL=1 to allow LAN/local mail servers.')
    return h


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------
class CustomMailClient:
    """Standard SMTP/IMAP server, configured via .env / Settings (the
    custom_mail group of config_store). Hot reading of os.environ on every
    access (Settings panel hot-reload, zero restart)."""

    SENT_FOLDER_NAMES = PurelymailClient.SENT_FOLDER_NAMES

    # ---------------- Dynamic (hot) reading of the environment ----------------

    @staticmethod
    def _env(key: str, default: str = '') -> str:
        return str(os.environ.get(key, default) if os.environ.get(key) is not None else default or '').strip()

    @property
    def smtp_host(self) -> str:
        return self._env('CUSTOM_SMTP_HOST')

    @property
    def smtp_port(self) -> int:
        try:
            return int(self._env('CUSTOM_SMTP_PORT', '465') or 465)
        except ValueError:
            return 465

    @property
    def smtp_security(self) -> str:
        v = self._env('CUSTOM_SMTP_SECURITY', 'ssl').lower()
        return v if v in ('ssl', 'starttls', 'none') else 'ssl'

    @property
    def smtp_user(self) -> str:
        return self._env('CUSTOM_SMTP_USER')

    @property
    def smtp_password(self) -> str:
        return self._env('CUSTOM_SMTP_PASSWORD')

    @property
    def smtp_from_email(self) -> str:
        return self._env('CUSTOM_SMTP_FROM_EMAIL')

    @property
    def imap_host(self) -> str:
        return self._env('CUSTOM_IMAP_HOST')

    @property
    def imap_port(self) -> int:
        try:
            return int(self._env('CUSTOM_IMAP_PORT', '993') or 993)
        except ValueError:
            return 993

    @property
    def imap_security(self) -> str:
        v = self._env('CUSTOM_IMAP_SECURITY', 'ssl').lower()
        return v if v in ('ssl', 'starttls') else 'ssl'

    @property
    def imap_user(self) -> str:
        return self._env('CUSTOM_IMAP_USER') or self.smtp_user

    @property
    def imap_password(self) -> str:
        return self._env('CUSTOM_IMAP_PASSWORD') or self.smtp_password

    @property
    def imap_sent_folder(self) -> str:
        return self._env('CUSTOM_IMAP_SENT_FOLDER')

    @property
    def allow_local(self) -> bool:
        return self._env('CUSTOM_MAIL_ALLOW_LOCAL', '0').lower() in ('1', 'true', 'yes', 'on')

    # ---------------- Configuration state ----------------

    def is_smtp_configured(self) -> bool:
        """SMTP host present + at least one sender identity (user or from_email)."""
        return bool(self.smtp_host and (self.smtp_user or self.smtp_from_email))

    def is_imap_configured(self) -> bool:
        return bool(self.imap_host and self.imap_user and self.imap_password)

    def is_configured(self) -> bool:
        return self.is_smtp_configured() or self.is_imap_configured()

    def is_active_provider(self) -> bool:
        """True only if MAIL_PROVIDER=custom AND the transport is configured."""
        return self._env('MAIL_PROVIDER', 'purelymail').lower() == 'custom' and self.is_configured()

    def resolve_inbox_user(self, explicit_user: Optional[str] = None) -> str:
        return (explicit_user or '').strip() or self.imap_user or self.smtp_user or self.smtp_from_email or ''

    # ---------------- IMAP ----------------

    def _open_imap(self, timeout: int = 15) -> imaplib.IMAP4_SSL:
        # Fail-closed IMAP in test mode (PurelyMail parity):
        # no webmail network access during automated tests.
        if os.environ.get('CRM_TEST_MODE') == '1':
            raise RuntimeError(
                'IMAP blocked in test mode (CRM_TEST_MODE=1): no webmail access '
                'allowed during automated tests.')
        _validate_mail_host(self.imap_host, self.imap_port)
        ctx = _mail_ssl_context()
        if self.imap_security == 'starttls':
            imap = imaplib.IMAP4(self.imap_host, self.imap_port, timeout=timeout)
            imap.starttls(context=ctx)
        else:
            imap = imaplib.IMAP4_SSL(self.imap_host, self.imap_port, ssl_context=ctx, timeout=timeout)
        imap.login(self.imap_user, self.imap_password)
        return imap

    def _resolve_sent_folder(self, imap) -> Optional[str]:
        """Detects the sent folder (CUSTOM_IMAP_SENT_FOLDER, the backslash-Sent flag,
        or Sent / Sent Items / Sent Messages). Same logic as PurelyMail."""
        explicit = self.imap_sent_folder.strip()
        if explicit:
            return explicit
        try:
            st, data = imap.list()
        except Exception:
            return None
        if st != "OK" or not data:
            return None
        for raw in data:
            if not isinstance(raw, (bytes, bytearray)) or not raw:
                continue
            text = raw.decode("utf-8", errors="ignore").strip()
            quoted = re.findall(r'"((?:[^"\\]|\\.)*)"', text)
            name = quoted[-1].strip() if quoted else ""
            if not name:
                continue
            if re.search(r"\([^)]*\\Sent[^)]*\)", text, re.IGNORECASE):
                return name
            if name.lower() in self.SENT_FOLDER_NAMES:
                return name
        return None

    def fetch_inbox_messages(self, username: Optional[str] = None, password: Optional[str] = None,
                             limit: int = 40, known_domains: Optional[Set[str]] = None,
                             folder: str = 'INBOX') -> Dict[str, Any]:
        """Reads the headers of the latest e-mails via IMAP (100% signature and
        return parity with PurelymailClient.fetch_inbox_messages). username/password
        are accepted for signature compatibility but the custom client credentials
        come from the environment (Settings hot-reload)."""
        inbox_user = self.resolve_inbox_user(username)
        imap = self._open_imap()
        try:
            folder_key = (folder or "INBOX").strip().upper()
            is_sent = folder_key != "INBOX"
            if is_sent:
                folder_name = self._resolve_sent_folder(imap) or "SENT"
                st_sel, _ = imap.select(folder_name, readonly=True)
                if st_sel != "OK":
                    return {
                        "success": True,
                        "inbox_user": inbox_user,
                        "folder": "sent",
                        "sent_folder": folder_name,
                        "total_messages": 0,
                        "unread_count": 0,
                        "messages": [],
                    }
            else:
                folder_name = "INBOX"
                status, _ = imap.select("INBOX", readonly=True)
                if status != "OK":
                    raise RuntimeError("Unable to open the INBOX folder on the IMAP server")

            _, unseen_data = imap.uid("search", None, "UNSEEN")
            unseen_uids = set((unseen_data[0] or b"").decode("ascii", errors="ignore").split())
            _, all_data = imap.uid("search", None, "ALL")
            all_uids = (all_data[0] or b"").decode("ascii", errors="ignore").split()
            recent_uids = list(reversed(all_uids))[:max(1, min(int(limit or 40), 100))]

            messages = []

            def _parse_headers(raw_bytes: bytes, uid: str) -> Optional[Dict[str, Any]]:
                if not raw_bytes:
                    return None
                msg = email.message_from_bytes(raw_bytes)
                subj = _decode_mime_str(msg.get("Subject")) or "(No subject)"
                from_raw = _decode_mime_str(msg.get("From"))
                from_name, from_addr = parseaddr(from_raw)
                try:
                    to_addr = parseaddr(_decode_mime_str(msg.get("To")) or "")[1]
                except Exception:
                    to_addr = ""
                date_raw = msg.get("Date") or ""
                try:
                    dt_iso = parsedate_to_datetime(date_raw).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    dt_iso = str(date_raw)[:16]

                if is_sent:
                    from_dom = (from_addr or "").lower().split("@", 1)[1] if "@" in (from_addr or "") else ""
                    matched = from_dom if (known_domains and from_dom in known_domains) else ""
                    return {
                        "uid": uid,
                        "subject": subj,
                        "from_name": _decode_mime_str(from_name) or from_addr,
                        "from_email": (from_addr or "").lower(),
                        "to_email": (to_addr or "").lower(),
                        "recipient_email": (to_addr or "").lower(),
                        "matched_domain": matched,
                        "date": dt_iso,
                        "message_id": (msg.get("Message-ID") or "").strip(),
                        "unread": False,
                    }

                match_info = PurelymailClient._extract_recipient_and_domain(msg, known_domains)
                return {
                    "uid": uid,
                    "subject": subj,
                    "from_name": _decode_mime_str(from_name) or from_addr,
                    "from_email": (from_addr or "").lower(),
                    "to_email": (to_addr or "").lower(),
                    "recipient_email": match_info["recipient_email"],
                    "matched_domain": match_info["matched_domain"],
                    "date": dt_iso,
                    "message_id": (msg.get("Message-ID") or "").strip(),
                    "unread": uid in unseen_uids,
                }

            uid_headers: Dict[str, bytes] = {}
            hdrs_ok = False
            if recent_uids:
                try:
                    st, uid_data = imap.uid(
                        "fetch",
                        ",".join(str(u) for u in recent_uids),
                        "(UID FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID DELIVERED-TO X-ORIGINAL-TO ENVELOPE-TO)])"
                    )
                    if st == "OK":
                        for part in (uid_data or []):
                            line = part[0] if isinstance(part, tuple) else part
                            body = part[1] if (isinstance(part, tuple) and len(part) > 1) else b""
                            if not isinstance(body, (bytes, bytearray)) or not body:
                                continue
                            m_uid = re.search(rb"UID\s+(\d+)", line if isinstance(line, bytes) else str(line).encode("ascii", "ignore"))
                            if m_uid:
                                uid_headers[m_uid.group(1).decode("ascii")] = bytes(body)
                        hdrs_ok = all(str(u) in uid_headers for u in recent_uids)
                except Exception:
                    hdrs_ok = False

            if hdrs_ok:
                for uid in recent_uids:
                    item = _parse_headers(uid_headers[str(uid)], str(uid))
                    if item:
                        messages.append(item)
            else:
                for uid in recent_uids:
                    try:
                        st, msg_data = imap.uid("fetch", uid, "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID DELIVERED-TO X-ORIGINAL-TO ENVELOPE-TO)])")
                    except Exception:
                        continue
                    if st != "OK" or not msg_data:
                        continue
                    raw_bytes = b""
                    for part in msg_data:
                        if isinstance(part, tuple) and len(part) > 1:
                            raw_bytes += part[1]
                    item = _parse_headers(raw_bytes, str(uid))
                    if item:
                        messages.append(item)

            return {
                "success": True,
                "inbox_user": inbox_user,
                "folder": "sent" if is_sent else "inbox",
                "total_messages": len(all_uids),
                "unread_count": len(unseen_uids) if not is_sent else 0,
                "messages": messages,
            }
        finally:
            try:
                imap.logout()
            except Exception:
                pass

    def get_message_detail(self, uid: str, username: Optional[str] = None, password: Optional[str] = None,
                           known_domains: Optional[Set[str]] = None, mark_seen: bool = True,
                           folder: str = 'INBOX') -> Dict[str, Any]:
        """Full content (text + sanitized HTML) of an e-mail by IMAP UID
        (100% return parity with PurelymailClient.get_message_detail)."""
        imap = self._open_imap()
        try:
            folder_key = (folder or "INBOX").strip().upper()
            is_sent = folder_key != "INBOX"
            if is_sent:
                folder_name = self._resolve_sent_folder(imap) or "SENT"
            else:
                folder_name = "INBOX"
            sel_st, _ = imap.select(folder_name, readonly=not (mark_seen and not is_sent))
            if sel_st != "OK":
                raise RuntimeError(f"Folder {folder_name} not found on the IMAP server")
            st, msg_data = imap.uid("fetch", str(uid), "(RFC822)")
            if st != "OK" or not msg_data:
                raise RuntimeError(f"Message UID {uid} not found")
            raw_bytes = b""
            for part in msg_data:
                if isinstance(part, tuple) and len(part) > 1:
                    raw_bytes += part[1]
            if not raw_bytes:
                raise RuntimeError(f"Body of message UID {uid} is empty")

            if mark_seen and not is_sent:
                try:
                    imap.uid("store", str(uid), "+FLAGS", "(\\Seen)")
                except Exception:
                    pass

            msg = email.message_from_bytes(raw_bytes)
            subj = _decode_mime_str(msg.get("Subject")) or "(No subject)"
            from_raw = _decode_mime_str(msg.get("From"))
            from_name, from_addr = parseaddr(from_raw)
            to_raw = _decode_mime_str(msg.get("To"))
            date_raw = msg.get("Date") or ""
            try:
                dt_iso = parsedate_to_datetime(date_raw).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                dt_iso = str(date_raw)[:25]

            text_parts = []
            html_parts = []
            attachments = []
            if msg.is_multipart():
                for part in msg.walk():
                    c_type = (part.get_content_type() or "").lower()
                    c_disp = str(part.get("Content-Disposition") or "").lower()
                    if "attachment" in c_disp:
                        fname = _decode_mime_str(part.get_filename())
                        if fname:
                            attachments.append(fname)
                        continue
                    if c_type == "text/plain":
                        payload = part.get_payload(decode=True) or b""
                        charset = part.get_content_charset() or "utf-8"
                        text_parts.append(payload.decode(charset, errors="replace"))
                    elif c_type == "text/html":
                        payload = part.get_payload(decode=True) or b""
                        charset = part.get_content_charset() or "utf-8"
                        html_parts.append(payload.decode(charset, errors="replace"))
            else:
                c_type = (msg.get_content_type() or "").lower()
                payload = msg.get_payload(decode=True) or b""
                charset = msg.get_content_charset() or "utf-8"
                decoded = payload.decode(charset, errors="replace")
                if c_type == "text/html":
                    html_parts.append(decoded)
                else:
                    text_parts.append(decoded)

            body_text = "\n".join(text_parts).strip()
            body_html = "\n".join(html_parts).strip()
            if not body_text and body_html:
                body_text = _strip_html_tags(body_html)

            try:
                to_addr = parseaddr(to_raw or "")[1]
            except Exception:
                to_addr = ""
            if is_sent:
                from_dom = (from_addr or "").lower().split("@", 1)[1] if "@" in (from_addr or "") else ""
                matched = from_dom if (known_domains and from_dom in known_domains) else ""
                recip = (to_addr or "").lower()
            else:
                match_info = PurelymailClient._extract_recipient_and_domain(msg, known_domains)
                recip = match_info["recipient_email"]
                matched = match_info["matched_domain"]
            return {
                "success": True,
                "uid": str(uid),
                "subject": subj,
                "from_name": _decode_mime_str(from_name) or from_addr,
                "from_email": (from_addr or "").lower(),
                "to_header": to_raw,
                "to_email": (to_addr or "").lower(),
                "recipient_email": recip,
                "matched_domain": matched,
                "date": dt_iso,
                "message_id": (msg.get("Message-ID") or "").strip(),
                "in_reply_to": (msg.get("In-Reply-To") or "").strip(),
                "references": (msg.get("References") or "").strip(),
                "body_text": body_text,
                "body_html": _sanitize_email_html(body_html),
                "attachments": attachments,
            }
        finally:
            try:
                imap.logout()
            except Exception:
                pass

    def delete_message(self, uid: str, username: Optional[str] = None, password: Optional[str] = None,
                       folder: str = 'INBOX') -> Dict[str, Any]:
        """Deletes a message (INBOX or sent folder - API parity with
        PurelymailClient.delete_message, identical return)."""
        imap = self._open_imap()
        try:
            folder_key = (folder or "INBOX").strip().upper()
            folder_name = self._resolve_sent_folder(imap) or "SENT" if folder_key != "INBOX" else "INBOX"
            imap.select(folder_name, readonly=False)
            imap.uid("store", str(uid), "+FLAGS", "(\\Deleted)")
            imap.expunge()
            return {"success": True, "deleted_uid": str(uid)}
        finally:
            try:
                imap.logout()
            except Exception:
                pass

    # ---------------- SMTP ----------------

    def send_domain_email(self, from_email: str, to_email: str, subject: str,
                          body_text: Optional[str] = None, body: Optional[str] = None,
                          sender_display_name: str = 'Domain Sales',
                          in_reply_to: Optional[str] = None, references: Optional[str] = None,
                          timeout: int = 20) -> Dict[str, Any]:
        """Sends via the custom SMTP server (ssl 465 / starttls 587 / none),
        then best-effort IMAP APPEND into the sent folder. Return compatible
        with PurelymailClient.send_domain_email (+ provider/imap_appended)."""
        if not self.is_smtp_configured():
            raise ValueError("Custom SMTP not configured (CUSTOM_SMTP_HOST required)")
        # Fail-closed SMTP in test mode (PurelyMail parity):
        # no external send during automated tests.
        if os.environ.get('CRM_TEST_MODE') == '1':
            raise RuntimeError(
                'SMTP blocked in test mode (CRM_TEST_MODE=1): no external send '
                'allowed during automated tests.')
        # Addresses: explicit rejection (fail loud) on control characters/CRLF -
        # a corrupted address is NEVER "cleaned up by concatenation" (uncertain
        # SMTP rejection); subject/display name go through the _clean_header_value purge.
        raw_from = str(from_email or self.smtp_from_email or self.smtp_user or '')
        if re.search(r'[\r\n\x00-\x1f]', raw_from):
            raise ValueError("Invalid sender address (control characters / CRLF forbidden)")
        raw_to = str(to_email or '')
        if re.search(r'[\r\n\x00-\x1f]', raw_to):
            raise ValueError("Invalid recipient address (control characters / CRLF forbidden)")
        clean_from = _clean_header_value(raw_from).lower()
        clean_to = _clean_header_value(raw_to)
        if not clean_from or "@" not in clean_from:
            raise ValueError("Invalid sender address (from_email)")
        if not clean_to or "@" not in clean_to:
            raise ValueError("Invalid recipient address (to_email)")

        _validate_mail_host(self.smtp_host, self.smtp_port)

        msg = EmailMessage()
        disp = _clean_header_value(sender_display_name or "Domain Sales") or "Domain Sales"
        msg["From"] = f"{disp} <{clean_from}>"
        msg["Reply-To"] = clean_from
        msg["To"] = clean_to
        msg["Subject"] = _clean_header_value(subject) or "Domain Inquiry"
        msg["Date"] = formatdate(localtime=True)
        domain_part = clean_from.split("@", 1)[1]
        msg["Message-ID"] = make_msgid(domain=domain_part)
        if in_reply_to:
            msg["In-Reply-To"] = _clean_header_value(in_reply_to)
        if references:
            msg["References"] = _clean_header_value(references)
        elif in_reply_to:
            msg["References"] = _clean_header_value(in_reply_to)

        msg.set_content(body_text if body_text is not None else (body or ""))

        raw_email = msg.as_bytes()
        ctx = _mail_ssl_context()
        if self.smtp_security == 'starttls':
            with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=timeout) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ctx)
                smtp.ehlo()
                if self.smtp_user:
                    smtp.login(self.smtp_user, self.smtp_password)
                smtp.send_message(msg)
        elif self.smtp_security == 'none':
            with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=timeout) as smtp:
                smtp.ehlo()
                if self.smtp_user:
                    smtp.login(self.smtp_user, self.smtp_password)
                smtp.send_message(msg)
        else:  # ssl (465)
            with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, context=ctx, timeout=timeout) as smtp:
                if self.smtp_user:
                    smtp.login(self.smtp_user, self.smtp_password)
                smtp.send_message(msg)

        # Best-effort copy into the IMAP sent folder (never an SMTP failure
        # tied to the APPEND - the local sent_emails history is authoritative on the CRM side).
        imap_appended = False
        try:
            if self.is_imap_configured():
                imap = self._open_imap(timeout=timeout)
                try:
                    sfolder = self._resolve_sent_folder(imap)
                    if sfolder:
                        imap.append(sfolder, None, None, raw_email)
                        imap_appended = True
                finally:
                    try:
                        imap.logout()
                    except Exception:
                        pass
        except Exception:
            pass

        return {
            "success": True,
            "from_email": clean_from,
            "to_email": clean_to,
            "subject": msg["Subject"],
            "message_id": msg["Message-ID"],
            "provider": "custom",
            "imap_appended": imap_appended,
        }

    # ---------------- Connection probe (Settings -> Test Connection) ----------------

    def test_connection(self, timeout: int = 12) -> Dict[str, Any]:
        """Tests SMTP (connect + ehlo + starttls + login) and IMAP
        (connect + login + select INBOX + sent folder detection) independently.
        Clear diagnostics, zero password exposed in the report."""
        report: Dict[str, Any] = {'success': False, 'provider': 'custom',
                                  'smtp': None, 'imap': None, 'message': ''}
        if self.is_smtp_configured():
            try:
                _validate_mail_host(self.smtp_host, self.smtp_port)
                ctx = _mail_ssl_context()
                if self.smtp_security == 'starttls':
                    with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=timeout) as s:
                        s.ehlo()
                        s.starttls(context=ctx)
                        s.ehlo()
                        if self.smtp_user:
                            s.login(self.smtp_user, self.smtp_password)
                elif self.smtp_security == 'none':
                    with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=timeout) as s:
                        s.ehlo()
                        if self.smtp_user:
                            s.login(self.smtp_user, self.smtp_password)
                else:
                    with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, context=ctx, timeout=timeout) as s:
                        if self.smtp_user:
                            s.login(self.smtp_user, self.smtp_password)
                report['smtp'] = {'status': 'ok', 'host': self.smtp_host, 'port': self.smtp_port,
                                  'security': self.smtp_security}
            except Exception as e:
                report['smtp'] = {'status': 'error', 'error': str(e)[:200]}
        else:
            report['smtp'] = {'status': 'not_configured'}

        if self.is_imap_configured():
            try:
                imap = self._open_imap(timeout=timeout)
                try:
                    st, _ = imap.select('INBOX', readonly=True)
                    sfolder = self._resolve_sent_folder(imap)
                    report['imap'] = {'status': 'ok' if st == 'OK' else 'error',
                                      'host': self.imap_host, 'port': self.imap_port,
                                      'security': self.imap_security, 'sent_folder': sfolder}
                finally:
                    try:
                        imap.logout()
                    except Exception:
                        pass
            except Exception as e:
                report['imap'] = {'status': 'error', 'error': str(e)[:200]}
        else:
            report['imap'] = {'status': 'not_configured'}

        parts = [v.get('status') for v in (report['smtp'], report['imap'])
                 if v.get('status') != 'not_configured']
        if not parts:
            report['success'] = False
            report['message'] = 'Neither SMTP nor IMAP is configured.'
        else:
            report['success'] = all(p == 'ok' for p in parts)
            report['message'] = 'SMTP/IMAP connection verified' if report['success'] else 'SMTP/IMAP connection failed'
        return report
