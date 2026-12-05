"""A copy of each email sent over SMTP goes in the mailbox's Sent folder.

An SMTP server only delivers mail; a mail app saves the copy you see in Sent
itself, over IMAP. Sellbird did not, so nothing it sent showed in the
mailbox. Now it does, except where the server files its own copy.
"""

import email
import email.policy
import logging
from types import SimpleNamespace

import pytest

from sellbird.config import EmailChannelConfig
from sellbird.integrations import smtp_mail
from sellbird.integrations.mail_provider import MailIdentity
from sellbird.integrations.smtp_mail import SmtpImapProvider, SmtpSettings, _sent_folder

OWN = "sales@example.org"
HOSTING_LIST = [
    b'(\\HasChildren) "." INBOX',
    b'(\\HasNoChildren \\Trash) "." INBOX.Trash',
    b'(\\HasNoChildren \\Sent) "." INBOX.Sent',
    b'(\\HasNoChildren \\Drafts) "." INBOX.Drafts',
]


class FakeMailbox:
    """Folders and their messages held in memory, reached over 'IMAP'."""

    def __init__(self, listing=None):
        self.listing = list(HOSTING_LIST if listing is None else listing)
        self.folders: dict[str, list[dict]] = {}
        self.connections = 0
        self.lists = 0
        self.login_error: Exception | None = None
        self.append_status = "OK"

    def connect(self, host, port, timeout=None):
        self.connections += 1
        return _Conn(self)

    def saved(self, folder="INBOX.Sent"):
        return self.folders.get(folder, [])


class _Conn:
    def __init__(self, box):
        self.box = box
        self.selected = None

    def login(self, user, password):
        if self.box.login_error:
            raise self.box.login_error
        return "OK", [b"Logged in"]

    def list(self, directory='""', pattern="*"):
        self.box.lists += 1
        return "OK", self.box.listing

    def select(self, mailbox="INBOX", readonly=False):
        self.selected = mailbox
        return "OK", [str(len(self.box.saved(mailbox))).encode()]

    def uid(self, command, *args):
        assert command == "SEARCH"
        _, since_key, _since, header_key, field, value = args
        assert (since_key, header_key, field) == ("SINCE", "HEADER", "Message-ID")
        wanted = value.strip('"')
        hits = [str(n + 1) for n, m in enumerate(self.box.saved(self.selected))
                if m["message"]["Message-ID"] == wanted]
        return "OK", [" ".join(hits).encode()]

    def append(self, mailbox, flags, date_time, message):
        if self.box.append_status != "OK":
            return self.box.append_status, [b"[TRYCREATE] Mailbox doesn't exist"]
        parsed = email.message_from_bytes(message, policy=email.policy.default)
        self.box.folders.setdefault(mailbox, []).append({"flags": flags, "message": parsed})
        return "OK", [b"[APPENDUID 1 1] Append completed."]

    def logout(self):
        return "BYE", [b""]


@pytest.fixture
def box(monkeypatch):
    mailbox = FakeMailbox()
    monkeypatch.setattr(smtp_mail.imaplib, "IMAP4_SSL", mailbox.connect)
    return mailbox


@pytest.fixture
def smtp_sent(monkeypatch):
    sent = []

    async def fake_send(msg, **kw):
        sent.append(msg)

    monkeypatch.setattr(smtp_mail.aiosmtplib, "send", fake_send)
    return sent


def _provider(host="smtp.example.org", save_to_sent=None):
    email_cfg = SimpleNamespace() if save_to_sent is None else SimpleNamespace(save_to_sent=save_to_sent)
    config = SimpleNamespace(channels=SimpleNamespace(email=email_cfg))
    settings = SmtpSettings(host=host, username=OWN, password="pw", port=465,
                            imap_host="imap.example.org")
    return SmtpImapProvider(config, SimpleNamespace(), identity=MailIdentity(OWN, "Sam"),
                            smtp=settings)


@pytest.mark.asyncio
async def test_a_sent_email_is_saved_in_the_sent_folder_marked_read(box, smtp_sent):
    result = await _provider().send_email("jane@example.com", "Quick question", "Hi Jane.")
    assert result.ok
    [copy] = box.saved("INBOX.Sent")
    assert copy["flags"] == "(\\Seen)"
    assert copy["message"]["Message-ID"] == result.message_id == smtp_sent[0]["Message-ID"]
    assert copy["message"]["To"] == "jane@example.com"
    assert "Hi Jane." in copy["message"].get_body().get_content()


@pytest.mark.asyncio
async def test_the_folder_is_looked_up_once(box, smtp_sent):
    provider = _provider()
    for n in range(3):
        await provider.send_email(f"person{n}@example.com", "Hello", "Hi.")
    assert len(box.saved("INBOX.Sent")) == 3
    assert box.lists == 1


@pytest.mark.asyncio
async def test_a_copy_the_server_already_filed_is_not_saved_twice(box, smtp_sent, monkeypatch):
    real_send = smtp_mail.aiosmtplib.send

    async def send_and_file(msg, **kw):   # a server that keeps its own copy
        await real_send(msg, **kw)
        box.folders.setdefault("INBOX.Sent", []).append({"flags": "", "message": msg})

    monkeypatch.setattr(smtp_mail.aiosmtplib, "send", send_and_file)
    assert (await _provider().send_email("jane@example.com", "Hello", "Hi.")).ok
    assert len(box.saved("INBOX.Sent")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["smtp.gmail.com", "SMTP.Office365.com", "smtp-mail.outlook.com"])
async def test_servers_that_file_their_own_copy_are_left_to_it(box, smtp_sent, host):
    assert (await _provider(host=host).send_email("jane@example.com", "Hello", "Hi.")).ok
    assert box.connections == 0


@pytest.mark.asyncio
async def test_save_to_sent_false_turns_it_off(box, smtp_sent):
    assert (await _provider(save_to_sent=False).send_email("jane@example.com", "Hello", "Hi.")).ok
    assert box.connections == 0


def test_saving_to_sent_is_on_by_default():
    assert EmailChannelConfig().save_to_sent is True


@pytest.mark.asyncio
async def test_a_failed_copy_never_fails_the_send(box, smtp_sent, caplog):
    box.login_error = OSError("connection reset")
    with caplog.at_level(logging.WARNING, logger="sellbird.smtp"):
        result = await _provider().send_email("jane@example.com", "Hello", "Hi.")
    assert result.ok and len(smtp_sent) == 1
    assert "couldn't save a copy in the Sent folder: connection reset" in caplog.text


@pytest.mark.asyncio
async def test_a_refused_copy_looks_the_folder_up_again_next_time(box, smtp_sent):
    provider = _provider()
    box.append_status = "NO"                       # the folder was renamed, say
    assert (await provider.send_email("jane@example.com", "Hello", "Hi.")).ok
    box.append_status = "OK"
    box.listing = [b'(\\HasNoChildren \\Sent) "." "INBOX.Sent Mail"']
    assert (await provider.send_email("omar@example.net", "Hello", "Hi.")).ok
    assert box.lists == 2
    assert len(box.saved('"INBOX.Sent Mail"')) == 1


@pytest.mark.asyncio
async def test_a_mailbox_without_a_sent_folder_warns_once(box, smtp_sent, caplog):
    box.listing = [b'(\\HasNoChildren) "." INBOX', b'(\\HasNoChildren) "." INBOX.Archive']
    provider = _provider()
    with caplog.at_level(logging.WARNING, logger="sellbird.smtp"):
        for n in range(3):
            assert (await provider.send_email(f"person{n}@example.com", "Hello", "Hi.")).ok
    assert box.folders == {}
    assert box.connections == 1
    assert caplog.text.count("has no Sent folder") == 1


@pytest.mark.asyncio
async def test_a_failed_send_saves_nothing(box, monkeypatch):
    async def refuse(msg, **kw):
        raise smtp_mail.aiosmtplib.SMTPRecipientsRefused([])

    monkeypatch.setattr(smtp_mail.aiosmtplib, "send", refuse)
    assert not (await _provider().send_email("jane@example.com", "Hello", "Hi.")).ok
    assert box.connections == 0


@pytest.mark.parametrize("listing, expected", [
    (HOSTING_LIST, "INBOX.Sent"),
    # The \Sent flag wins over a folder that only has the name.
    ([b'(\\HasNoChildren) "/" Sent', b'(\\HasNoChildren \\Sent) "/" "[Mail]/Sent Mail"'],
     '"[Mail]/Sent Mail"'),
    # No flags: a usual name at the top level or under INBOX.
    ([b'(\\HasNoChildren) "/" INBOX', b'(\\HasNoChildren) "/" "Sent Items"'], '"Sent Items"'),
    ([b'(\\HasNoChildren) "." INBOX.Sent'], "INBOX.Sent"),
    # A folder of the user's own that happens to be called Sent is not it.
    ([b'(\\HasNoChildren) "/" Clients/Sent'], ""),
    # A name sent as a literal comes as its own item, and is quoted to use.
    ([(b'(\\HasNoChildren \\Sent) "/" {10}', b'Sent Items')], '"Sent Items"'),
    # A folder that can't hold mail is skipped.
    ([b'(\\Noselect \\Sent) "/" Sent', b'(\\HasNoChildren) NIL Sent'], "Sent"),
    ([b'(\\HasNoChildren) "." INBOX', b'garbage'], ""),
    ([], ""),
])
def test_the_sent_folder_is_found_in_a_list_response(listing, expected):
    assert _sent_folder(listing) == expected
