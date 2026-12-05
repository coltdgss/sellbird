"""Generic SMTP + IMAP mailbox provider.

Works with any real mailbox: AgentMail (their IMAP/SMTP relay), Fastmail,
a Google Workspace account with an app password, or self-hosted mail.

.env:
    SMTP_HOST=            IMAP_HOST=
    SMTP_PORT=587         IMAP_PORT=993
    SMTP_USERNAME=        IMAP_USERNAME=   (defaults to SMTP_USERNAME)
    SMTP_PASSWORD=        IMAP_PASSWORD=   (defaults to SMTP_PASSWORD)

Sends as the configured persona (name + email). An SMTP server only delivers
mail, so after each send Sellbird puts a copy in the mailbox's Sent folder
over IMAP, as a mail app does (channels.email.save_to_sent). Servers that file
their own copy (Gmail, Microsoft 365, Outlook) are left to it.

Reading replies works like the Microsoft provider: every poll reads the last
7 days of the inbox, read or unread, and the Handler skips what it has
already handled. Sellbird never marks your mail read, so a reply you open on
your phone first still stops its follow-ups. Each message is downloaded once
(remembered by IMAP UID while Sellbird runs); later polls fetch only what's new.
"""

import asyncio
import email
import email.policy
import imaplib
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr

import aiosmtplib

from sellbird.integrations.mail_provider import (
    InboundMessage,
    MailIdentity,
    MailProvider,
    SendResult,
    identity_from_config,
    looks_like_bounce,
)
from sellbird.integrations.signature import SignatureError, load_signature, set_body

_AUTO_REPLY_HEADERS = ("Auto-Submitted", "X-Autoreply", "X-Autorespond", "X-Autoresponse",
                       "Precedence")
logger = logging.getLogger("sellbird.smtp")

# How far back each poll reads, as the Microsoft provider does.
REPLY_WINDOW_DAYS = 7
# More than this in a week and the read is refused rather than cut short:
# a reply left out can't stop its follow-ups.
MAX_WINDOW_MESSAGES = 2000
# IMAP dates use English month names, whatever the machine's locale.
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_UID = re.compile(rb"\bUID (\d+)")

# These servers file SMTP mail in Sent themselves; a copy from Sellbird would
# be a duplicate.
_FILES_ITS_OWN_SENT = frozenset({
    "smtp.gmail.com", "smtp.googlemail.com",
    "smtp.office365.com", "smtp-mail.outlook.com",
})
# Folder names a mailbox without RFC 6154 special-use flags uses for Sent.
_SENT_NAMES = ("sent", "sent items", "sent messages", "sent mail")
# One LIST line: (flags) "delimiter" name. The name is an atom, a quoted
# string, or a {n} literal that imaplib hands over as a separate item.
_LIST_LINE = re.compile(
    rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$', re.I)


def _imap_date(day: datetime) -> str:
    """An IMAP SEARCH date, e.g. 28-Nov-2026."""
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


def _imap_since(now: datetime | None = None) -> str:
    """The SEARCH SINCE date for the reply window, e.g. 28-Nov-2026."""
    return _imap_date((now or datetime.now(timezone.utc)) - timedelta(days=REPLY_WINDOW_DAYS))


def _unquote(name: str) -> str:
    if len(name) >= 2 and name[0] == name[-1] == '"':
        return re.sub(r"\\(.)", r"\1", name[1:-1])
    return name


def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sent_folder(listing) -> str:
    """The Sent folder's name, as the server writes it, from a LIST
    response: the one flagged \\Sent, else a top-level folder (or one under
    INBOX) with a usual Sent name. '' when the mailbox has none."""
    named = ""
    for item in listing or []:
        head, literal = (item[0], item[1]) if isinstance(item, tuple) else (item, None)
        if not isinstance(head, bytes):
            continue
        m = _LIST_LINE.match(head.strip())
        if not m:
            continue
        flags = m.group("flags").lower().split()
        if b"\\noselect" in flags or b"\\nonexistent" in flags:
            continue
        if isinstance(literal, bytes):
            plain = literal.decode("utf-8", "replace")
            wire = _quote(plain)
        else:
            wire = m.group("name").decode("utf-8", "replace").strip()
            plain = _unquote(wire)
        if b"\\sent" in flags:
            return wire
        delim = m.group("delim").decode("utf-8", "replace")
        delim = "" if delim.upper() == "NIL" else _unquote(delim)
        parent, _, leaf = plain.rpartition(delim) if delim else ("", "", plain)
        if not named and parent.upper() in ("", "INBOX") and leaf.lower() in _SENT_NAMES:
            named = wire
    return named


def _fetched(parts) -> list[tuple[int | None, bytes]]:
    """(UID, raw message) pairs from a UID FETCH response. A server may put
    UID before the body or after it, in the closing line."""
    out: list[tuple[int | None, bytes]] = []
    for i, part in enumerate(parts or []):
        if not isinstance(part, tuple) or len(part) < 2:
            continue
        found = _UID.search(part[0] or b"")
        if not found and i + 1 < len(parts) and isinstance(parts[i + 1], bytes):
            found = _UID.search(parts[i + 1])
        out.append((int(found.group(1)) if found else None, part[1]))
    return out


# Refused or never connected: the server definitely has no copy. Anything else
# (a drop or timeout mid-conversation, an unknown error) might have come after
# DATA was accepted, so the outcome is uncertain.
_DEFINITE_SMTP_ERRORS = (
    aiosmtplib.SMTPConnectError, aiosmtplib.SMTPConnectTimeoutError,
    aiosmtplib.SMTPAuthenticationError, aiosmtplib.SMTPHeloError,
    aiosmtplib.SMTPNotSupported, aiosmtplib.SMTPRecipientsRefused,
    aiosmtplib.SMTPSenderRefused, aiosmtplib.SMTPDataError,
)


class ImapReadError(Exception):
    """The inbox couldn't be read. Raised (not swallowed into "no replies")
    so the Handler holds sending and Today says why: an unread reply can't
    stop its follow-ups."""


def imap_problem(user: str, error: Exception) -> str:
    """A plain reason for a failed IMAP read, with the fix when it's known."""
    text = error.args[0] if getattr(error, "args", None) else error
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    text = str(text).strip()
    low = text.lower()
    who = f"IMAP login for {user}" if user else "IMAP login"
    if "application-specific password" in low:
        return (f"{who} needs an app password: the mail provider refused the account "
                "password. Create an app password and reconnect this inbox with it.")
    if "authenticationfailed" in low or "invalid credentials" in low:
        return f"{who} was refused (invalid credentials). Reconnect this inbox with a working password."
    return f"Couldn't read the inbox over IMAP: {text[:200]}"


@dataclass
class SmtpSettings:
    """Another inbox's server settings, for a caller that keeps them itself.
    Store the password somewhere safe; only public() is fit for a database."""

    host: str
    username: str
    password: str = field(repr=False)
    port: int = 587
    imap_host: str = ""
    imap_port: int = 993

    def public(self) -> dict:
        data = asdict(self)
        data.pop("password")
        return data


class SmtpImapProvider(MailProvider):
    name = "smtp"
    carries_headers = True

    def __init__(self, config, env, *, identity: MailIdentity | None = None,
                 smtp: SmtpSettings | None = None):
        self.config = config
        # Settable: a mailbox transport points it at the inbox it sends from.
        self.identity = identity or identity_from_config(config)
        # Messages already downloaded, by (UIDVALIDITY, UID); None for one
        # that isn't a usable reply. A message's content never changes, so
        # each poll downloads only what's new. Memory only.
        self._read_cache: dict[tuple[str, int], InboundMessage | None] = {}
        # Where copies of sent mail go: None until looked up, '' when the
        # mailbox has no Sent folder (then Sellbird stops trying).
        self._sent_folder: str | None = None
        if smtp is not None:  # another inbox: its own settings, not the .env's
            self.smtp_host, self.smtp_port = smtp.host, int(smtp.port or 587)
            self.smtp_user, self.smtp_pass = smtp.username, smtp.password
            self.imap_host = smtp.imap_host or smtp.host
            self.imap_port = int(smtp.imap_port or 993)
            self.imap_user, self.imap_pass = smtp.username, smtp.password
            return
        self.smtp_host = getattr(env, "smtp_host", "")
        self.smtp_port = int(getattr(env, "smtp_port", 587) or 587)
        self.smtp_user = getattr(env, "smtp_username", "")
        self.smtp_pass = getattr(env, "smtp_password", "")
        self.imap_host = getattr(env, "imap_host", "") or self.smtp_host
        self.imap_port = int(getattr(env, "imap_port", 993) or 993)
        self.imap_user = getattr(env, "imap_username", "") or self.smtp_user
        self.imap_pass = getattr(env, "imap_password", "") or self.smtp_pass

    def is_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_user and self.smtp_pass)

    async def send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        thread_ref: str = "",
        in_reply_to: str = "",
        headers=(),
    ) -> SendResult:
        try:
            sig = load_signature(self.config)
        except SignatureError as e:
            return SendResult(ok=False, error=f"signature: {e}"[:300])
        address = self.identity.address or self.smtp_user
        msg = EmailMessage()
        msg["To"] = to_email
        msg["From"] = formataddr((self.identity.display_name, address))
        msg["Subject"] = subject
        for name, value in headers:
            msg[name] = value
        message_id = make_msgid(domain=address.split("@")[-1])
        msg["Message-ID"] = message_id
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = in_reply_to
        set_body(msg, body, sig)

        try:
            await aiosmtplib.send(
                msg,
                hostname=self.smtp_host,
                port=self.smtp_port,
                username=self.smtp_user,
                password=self.smtp_pass,
                start_tls=(self.smtp_port == 587),
                use_tls=(self.smtp_port == 465),
                timeout=30,
            )
        except Exception as e:
            logger.error(f"SMTP send failed to {to_email}: {e}")
            return SendResult(ok=False, error=str(e)[:300],
                              uncertain=not isinstance(e, _DEFINITE_SMTP_ERRORS))
        await self._save_to_sent(msg, message_id)
        return SendResult(ok=True, message_id=message_id, thread_ref=message_id)

    def _saves_sent_copies(self) -> bool:
        email_cfg = getattr(getattr(self.config, "channels", None), "email", None)
        return (bool(getattr(email_cfg, "save_to_sent", True))
                and (self.smtp_host or "").strip().lower() not in _FILES_ITS_OWN_SENT
                and bool(self.imap_host and self.imap_user and self.imap_pass)
                and self._sent_folder != "")

    async def _save_to_sent(self, msg: EmailMessage, message_id: str) -> None:
        """Put a copy of a sent email in the mailbox's Sent folder, marked
        read, as a mail app does. The email has already gone, so a problem
        here is logged and never fails the send."""
        if not self._saves_sent_copies():
            return
        raw = msg.as_bytes(policy=email.policy.SMTP)
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, self._append_to_sent, raw, message_id)
        except Exception as e:
            self._sent_folder = None  # renamed or gone? Look it up again next time.
            text = e.args[0] if getattr(e, "args", None) else e
            if isinstance(text, bytes):
                text = text.decode("utf-8", "replace")
            logger.warning(f"Sent {message_id}, but couldn't save a copy in the Sent "
                           f"folder: {str(text)[:200]}")

    def _append_to_sent(self, raw: bytes, message_id: str) -> None:
        conn = imaplib.IMAP4_SSL(self.imap_host, self.imap_port, timeout=30)
        try:
            conn.login(self.imap_user, self.imap_pass)
            if self._sent_folder is None:
                status, listing = conn.list()
                if status != "OK":
                    raise RuntimeError(f"IMAP couldn't list the mailbox's folders ({status}).")
                self._sent_folder = _sent_folder(listing)
                if not self._sent_folder:
                    logger.warning(f"{self.imap_user or 'This mailbox'} has no Sent folder, so "
                                   "copies of what Sellbird sends aren't saved anywhere.")
                    return
            folder = self._sent_folder
            if self._already_filed(conn, folder, message_id):
                return
            status, data = conn.append(folder, "(\\Seen)", None, raw)
            if status != "OK":
                detail = data[0] if data else b""
                if isinstance(detail, bytes):
                    detail = detail.decode("utf-8", "replace")
                raise RuntimeError(f"IMAP refused the copy ({status}): {detail}")
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    @staticmethod
    def _already_filed(conn, folder: str, message_id: str) -> bool:
        """True when the server filed its own copy, as some do: a second
        would be a duplicate."""
        status, _ = conn.select(folder, readonly=True)
        if status != "OK":
            return False  # the append says why
        since = _imap_date(datetime.now(timezone.utc) - timedelta(days=1))
        status, data = conn.uid("SEARCH", None, "SINCE", since,
                                "HEADER", "Message-ID", _quote(message_id))
        return status == "OK" and bool(data and (data[0] or b"").split())

    async def get_replies(self, limit: int = 50) -> list[InboundMessage]:
        """The last week of the inbox, oldest first, read or unread, minus
        your own mail. ``limit`` is only how many messages are downloaded per
        request. Raises on any failure, so the heartbeat holds sends: an
        unread reply can't have stopped its follow-ups."""
        loop = asyncio.get_event_loop()
        try:
            return await loop.run_in_executor(None, self._read_window, limit)
        except ImapReadError:
            raise
        except Exception as e:
            problem = imap_problem(self.imap_user, e)
            logger.error(f"IMAP fetch failed: {problem}")
            raise ImapReadError(problem) from e

    def _read_window(self, batch: int) -> list[InboundMessage]:
        conn = imaplib.IMAP4_SSL(self.imap_host, self.imap_port)
        try:
            conn.login(self.imap_user, self.imap_pass)
            # Read-only (EXAMINE): the server can't mark anything read.
            status, _ = conn.select("INBOX", readonly=True)
            if status != "OK":
                raise ImapReadError(f"IMAP couldn't open the inbox ({status}).")
            validity = self._uid_validity(conn)
            status, data = conn.uid("SEARCH", None, "SINCE", _imap_since())
            if status != "OK":
                raise ImapReadError(f"IMAP search for recent mail failed ({status}).")
            uids = sorted({int(u) for u in (data[0] or b"").split() if u.isdigit()})
            if len(uids) > MAX_WINDOW_MESSAGES:
                raise ImapReadError(
                    f"The inbox has {len(uids)} messages from the last {REPLY_WINDOW_DAYS} "
                    f"days, more than the {MAX_WINDOW_MESSAGES} Sellbird reads. Move "
                    "older mail out of the inbox (archive it) so every reply can be read."
                )
            # A new UIDVALIDITY renumbers the mailbox: what was cached is
            # under other numbers now, so it all goes. So does what left the
            # window or the inbox.
            current = set(uids)
            self._read_cache = {k: v for k, v in self._read_cache.items()
                                if k[0] == validity and k[1] in current}
            unread = [u for u in uids if (validity, u) not in self._read_cache]
            size = max(1, int(batch or 50))
            for start in range(0, len(unread), size):
                chunk = unread[start:start + size]
                status, parts = conn.uid("FETCH", ",".join(map(str, chunk)),
                                         "(UID BODY.PEEK[])")
                if status != "OK":
                    raise ImapReadError(f"IMAP couldn't download new mail ({status}).")
                got = 0
                for uid, raw in _fetched(parts):
                    if uid is None:
                        # Can't tell which message this is, so it can't be
                        # remembered or matched: refuse rather than skip it.
                        raise ImapReadError("IMAP returned a message without its UID.")
                    if uid not in chunk:
                        continue
                    self._read_cache[(validity, uid)] = self._parse_rfc822(raw)
                    got += 1
                if got < len(chunk):
                    # Deleted between the search and the fetch, usually. Not
                    # cached, so it is asked for again next time.
                    logger.debug(f"IMAP: {len(chunk) - got} message(s) weren't returned.")
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        own = {a.lower() for a in (self.identity.address, self.smtp_user, self.imap_user) if a}
        out = []
        for uid in uids:
            msg = self._read_cache.get((validity, uid))
            if msg is not None and msg.from_email not in own:
                out.append(msg)
        return out

    @staticmethod
    def _uid_validity(conn) -> str:
        """The mailbox's UIDVALIDITY from the SELECT response ('' if the
        server didn't send one: then UIDs are trusted as they come)."""
        try:
            _, values = conn.response("UIDVALIDITY")
        except Exception:
            return ""
        value = values[0] if values else None
        if isinstance(value, bytes):
            value = value.decode("ascii", "replace")
        return str(value or "")

    @staticmethod
    def _parse_rfc822(raw: bytes) -> InboundMessage | None:
        try:
            msg = email.message_from_bytes(raw, policy=email.policy.default)
        except Exception:
            return None
        from_email = parseaddr(str(msg.get("From", "")))[1].lower()
        if not from_email:
            return None
        subject = str(msg.get("Subject", ""))

        body = ""
        try:
            part = msg.get_body(preferencelist=("plain", "html"))
            if part is not None:
                body = part.get_content()
                if part.get_content_type() == "text/html":
                    import re
                    body = re.sub(r"<[^>]+>", " ", body)
        except Exception:
            pass

        message_id = str(msg.get("Message-ID", "")).strip()
        return InboundMessage(
            provider_id=message_id or f"{from_email}:{subject}",
            from_email=from_email,
            subject=subject,
            body=(body or "")[:5000],
            message_id=message_id,
            in_reply_to=str(msg.get("In-Reply-To", "")).strip(),
            thread_ref=str(msg.get("In-Reply-To", "")).strip(),
            date=str(msg.get("Date", "")),
            is_bounce=looks_like_bounce(from_email, subject),
            # Hosted H7: what tells an automatic reply from a person's.
            headers={name.lower(): str(msg.get(name, "")) for name in _AUTO_REPLY_HEADERS
                     if msg.get(name)},
        )

    async def test_connection(self) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "SMTP_HOST / SMTP_USERNAME / SMTP_PASSWORD missing from .env"
        # SMTP handshake
        try:
            smtp = aiosmtplib.SMTP(
                hostname=self.smtp_host, port=self.smtp_port,
                start_tls=(self.smtp_port == 587),
                use_tls=(self.smtp_port == 465), timeout=15,
            )
            await smtp.connect()
            await smtp.login(self.smtp_user, self.smtp_pass)
            await smtp.quit()
        except Exception as e:
            return False, f"SMTP login failed: {str(e)[:200]}"
        # IMAP handshake
        loop = asyncio.get_event_loop()

        def _imap_check():
            conn = imaplib.IMAP4_SSL(self.imap_host, self.imap_port)
            try:
                conn.login(self.imap_user, self.imap_pass)
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass

        try:
            await loop.run_in_executor(None, _imap_check)
        except Exception as e:
            return False, f"SMTP OK but IMAP login failed: {str(e)[:200]}"
        return True, f"SMTP + IMAP connected as {self.smtp_user}"
