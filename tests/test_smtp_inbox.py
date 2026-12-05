"""Reading replies from an SMTP + IMAP inbox.

People read their own mailbox too: on a phone, in webmail, in Apple Mail.
Sellbird used to read only unread mail, so a reply opened there first was
never seen, its follow-ups kept sending and nobody drafted an answer. Now
every poll reads the last week of the inbox, read or unread, never marks
anything read, and downloads each message once.
"""

import os
import tempfile
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from sellbird.integrations import smtp_mail
from sellbird.integrations.mail_provider import MailIdentity
from sellbird.integrations.smtp_mail import (
    ImapReadError,
    SmtpImapProvider,
    SmtpSettings,
    _fetched,
    _imap_since,
)
from sellbird.state import StateManager

OWN = "sales@example.org"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _raw(sender, subject="Re: quick question", body="Sounds good, tell me more.", n=0):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = OWN
    msg["Subject"] = subject
    msg["Message-ID"] = f"<reply-{n}-{sender}>"
    msg.set_content(body)
    return msg.as_bytes()


class FakeImapServer:
    """One INBOX held in memory, with UIDs and read (\\Seen) flags. A fetch
    without PEEK on a read-write mailbox marks the message read, as a real
    server does, so a test can tell if Sellbird changed anything."""

    def __init__(self):
        self.validity = b"7"
        self.messages: dict[int, dict] = {}
        self.next_uid = 1
        self.selects: list[bool] = []      # readonly flag of every SELECT
        self.fetched: list[int] = []       # every UID downloaded
        self.fetch_items: list[str] = []
        self.uid_last = False              # put UID in the closing line
        self.no_uid = False                # leave UID out altogether

    def add(self, sender, *, seen=False, days_ago=0, **kw):
        uid = self.next_uid
        self.next_uid += 1
        self.messages[uid] = {
            "raw": _raw(sender, n=uid, **kw), "seen": seen,
            "date": datetime.now(timezone.utc) - timedelta(days=days_ago),
        }
        return uid

    def renumber(self, validity: bytes):
        """What a server does when it rebuilds the mailbox: new UIDVALIDITY,
        new UIDs for the same mail."""
        self.validity = validity
        old = sorted(self.messages.items())
        self.messages = {}
        for _, data in old:
            self.messages[self.next_uid] = data
            self.next_uid += 1

    def connect(self, host, port):
        return _FakeConn(self)


class _FakeConn:
    def __init__(self, server):
        self.server = server
        self.readonly = None
        self._untagged = {}

    def login(self, user, password):
        return "OK", [b"Logged in"]

    def select(self, mailbox="INBOX", readonly=False):
        assert mailbox == "INBOX"
        self.readonly = readonly
        self.server.selects.append(readonly)
        self._untagged = {"UIDVALIDITY": [self.server.validity]}
        return "OK", [str(len(self.server.messages)).encode()]

    def response(self, code):
        return code, self._untagged.pop(code, [None])

    def uid(self, command, *args):
        if command == "SEARCH":
            _, key, value = args
            assert key == "SINCE"
            day, month, year = value.split("-")
            since = datetime(int(year), _MONTHS.index(month) + 1, int(day), tzinfo=timezone.utc)
            uids = [u for u, m in sorted(self.server.messages.items()) if m["date"] >= since]
            return "OK", [" ".join(map(str, uids)).encode()]
        if command == "FETCH":
            uid_set, items = args
            self.server.fetch_items.append(items)
            out = []
            for seq, uid in enumerate(int(u) for u in uid_set.split(",")):
                msg = self.server.messages.get(uid)
                if msg is None:
                    continue
                self.server.fetched.append(uid)
                if "PEEK" not in items and not self.readonly:
                    msg["seen"] = True
                raw = msg["raw"]
                if self.server.no_uid:
                    out += [(f"{seq + 1} (BODY[] {{{len(raw)}}}".encode(), raw), b")"]
                elif self.server.uid_last:
                    out += [(f"{seq + 1} (BODY[] {{{len(raw)}}}".encode(), raw),
                            f" UID {uid})".encode()]
                else:
                    out += [(f"{seq + 1} (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
            return "OK", out
        raise AssertionError(f"unexpected IMAP command {command}")

    def logout(self):
        return "BYE", [b""]


@pytest.fixture
def server(monkeypatch):
    srv = FakeImapServer()
    monkeypatch.setattr(smtp_mail.imaplib, "IMAP4_SSL", srv.connect)
    return srv


def _provider():
    settings = SmtpSettings(host="smtp.example.org", username=OWN, password="pw",
                            imap_host="imap.example.org")
    return SmtpImapProvider(SimpleNamespace(), SimpleNamespace(),
                            identity=MailIdentity(OWN, "Sam"), smtp=settings)


@pytest.mark.asyncio
async def test_a_reply_you_already_read_is_still_returned(server):
    server.add("jane@example.com", seen=True)
    [reply] = await _provider().get_replies()
    assert reply.from_email == "jane@example.com"
    assert "tell me more" in reply.body


@pytest.mark.asyncio
async def test_reading_never_marks_mail_read(server):
    server.add("jane@example.com")
    server.add("omar@example.net")
    await _provider().get_replies()
    assert not any(m["seen"] for m in server.messages.values())
    assert server.selects == [True]
    assert all("BODY.PEEK[]" in items for items in server.fetch_items)


@pytest.mark.asyncio
async def test_each_message_is_downloaded_once(server):
    provider = _provider()
    for n in range(5):
        server.add(f"person{n}@example.com")
    first = await provider.get_replies(limit=2)
    assert len(first) == 5
    assert len(server.fetch_items) == 3          # downloaded two at a time
    server.add("late@example.com")
    second = await provider.get_replies(limit=2)
    # The whole week again, so nothing depends on the last poll having worked...
    assert [m.from_email for m in second][-1] == "late@example.com"
    assert len(second) == 6
    # ...but only the new message was downloaded.
    assert server.fetched == [1, 2, 3, 4, 5, 6]


@pytest.mark.asyncio
async def test_a_new_uidvalidity_reads_the_inbox_again(server):
    provider = _provider()
    server.add("jane@example.com")
    await provider.get_replies()
    server.renumber(b"8")
    [reply] = await provider.get_replies()
    assert reply.from_email == "jane@example.com"
    assert server.fetched == [1, 2]              # same mail, under its new UID


@pytest.mark.asyncio
async def test_mail_older_than_the_window_is_left_out(server):
    server.add("old@example.com", days_ago=10)
    server.add("new@example.com", days_ago=1)
    replies = await _provider().get_replies()
    assert [m.from_email for m in replies] == ["new@example.com"]


@pytest.mark.asyncio
async def test_your_own_mail_is_skipped(server):
    server.add(f"Sam <{OWN}>", subject="Note to self")
    server.add("jane@example.com")
    replies = await _provider().get_replies()
    assert [m.from_email for m in replies] == ["jane@example.com"]


@pytest.mark.asyncio
async def test_a_uid_after_the_message_body_is_understood(server):
    server.uid_last = True
    server.add("jane@example.com")
    provider = _provider()
    assert len(await provider.get_replies()) == 1
    assert len(await provider.get_replies()) == 1
    assert server.fetched == [1]                 # remembered by that UID


@pytest.mark.asyncio
async def test_a_message_without_its_uid_is_refused(server):
    server.no_uid = True
    server.add("jane@example.com")
    with pytest.raises(ImapReadError, match="without its UID"):
        await _provider().get_replies()


@pytest.mark.asyncio
async def test_a_week_too_big_to_read_is_refused_not_cut_short(server, monkeypatch):
    monkeypatch.setattr(smtp_mail, "MAX_WINDOW_MESSAGES", 2)
    for n in range(3):
        server.add(f"person{n}@example.com")
    with pytest.raises(ImapReadError, match="archive it"):
        await _provider().get_replies()


def test_the_search_date_uses_english_month_names():
    assert _imap_since(datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)) == "28-Nov-2026"
    assert _imap_since(datetime(2026, 3, 3, tzinfo=timezone.utc)) == "24-Feb-2026"


def test_fetch_responses_are_paired_with_their_uids():
    parts = [(b"1 (UID 41 BODY[] {3}", b"one"), b")",
             (b"2 (BODY[] {3}", b"two"), b" UID 42)"]
    assert _fetched(parts) == [(41, b"one"), (42, b"two")]


# ── end to end: the Handler sees a reply the user opened first ──


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


@pytest.mark.asyncio
async def test_a_reply_read_on_the_phone_still_stops_follow_ups(state, server):
    from tests.test_outbox_native import _now_iso, make_handler, seed_prospect

    pid = await seed_prospect(state, email="jane@acme.com", status="contacted")
    await state.add_outbox_item(
        prospect_id=pid, to_email="jane@acme.com", subject="s2",
        body="b", send_at=_now_iso(), status="approved", campaign_id="c1", step=2,
    )
    server.add("jane@acme.com", seen=True)       # opened on her phone already
    provider = _provider()
    handler = make_handler(state, provider)

    assert await handler._read_inbox(provider, None) is True
    assert (await state.get_prospect(pid)).status == "replied"
    assert len(await state.get_outbox(status="cancelled")) == 1

    # The next poll reads the same week and handles nothing twice.
    handler._process_reply = AsyncMock()
    assert await handler._read_inbox(provider, None) is True
    handler._process_reply.assert_not_awaited()
