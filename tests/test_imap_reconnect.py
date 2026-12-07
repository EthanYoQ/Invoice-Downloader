"""IMAP 下载中途卡住或断开时，重连后从断点续传，每封邮件只交出一次；重试用尽才判失败。"""
import imaplib
import threading

import pytest

import email_fetcher as email_fetcher_module
import mailbox_scanner as mailbox_scanner_module
from email_fetcher import EmailFetcher
from mailbox_scanner import MailboxScanError, MailboxScanner
from tests.test_email_fetcher_imap_filter import build_attachment_message


UIDS = [str(uid).encode() for uid in range(1, 61)]
MESSAGES = {
    uid: build_attachment_message(
        sender="billing@example.com",
        subject=f"Invoice {uid.decode()}",
        body="Attached invoice",
        filename=f"invoice-{uid.decode()}.pdf",
    )
    for uid in UIDS
}


class FakeSock:
    def __init__(self):
        self.closed = threading.Event()

    def shutdown(self, _how):
        self.closed.set()

    def close(self):
        self.closed.set()


class Server:
    """一台假 IMAP 服务器：faults[n] 决定第 n 个连接上的第几次整封 FETCH 出什么故障。"""

    def __init__(self, faults):
        self.faults = faults
        self.connections = []
        self.body_fetches = []

    def connect(self, *_args, **_kwargs):
        mail = FakeMail(self, self.faults.get(len(self.connections)))
        self.connections.append(mail)
        return mail


class FakeMail:
    def __init__(self, server, fault):
        self.server = server
        self.fault = fault
        self.sock = FakeSock()
        self.body_calls = 0
        self.selected = None

    def login(self, *_args):
        return "OK", [b""]

    def select(self, mailbox, readonly=True):
        self.selected = (mailbox, readonly)
        return "OK", [b""]

    def shutdown(self):
        self.sock.close()

    def uid(self, command, uid_set, query):
        if self.sock.closed.is_set():
            raise imaplib.IMAP4.abort("socket error: EOF")
        requested = uid_set.split(b",")
        if query == MailboxScanner.SIZE_QUERY:
            return "OK", [
                f"{seq} (UID {uid.decode()} RFC822.SIZE {len(MESSAGES[uid])})".encode()
                for seq, uid in enumerate(requested, 1)
            ]
        self.body_calls += 1
        if self.fault is not None and self.body_calls == self.fault[0]:
            kind = self.fault[1]
            if kind == "timeout":
                raise TimeoutError("The read operation timed out")
            if kind == "eof":
                raise imaplib.IMAP4.abort("socket error: EOF")
            if kind == "stall":
                assert self.sock.closed.wait(5), "watchdog never shut the stalled socket"
                raise imaplib.IMAP4.abort("socket error: EOF")
        self.server.body_fetches.append(requested)
        parts = []
        for seq, uid in enumerate(requested, 900):
            parts.append((f"{seq} (UID {uid.decode()} RFC822".encode(), MESSAGES[uid]))
        return "OK", parts


@pytest.fixture
def run_fetch(tmp_path, monkeypatch):
    monkeypatch.setattr(mailbox_scanner_module, "IMAP_RECONNECT_BACKOFF_SECONDS", 0, raising=False)
    monkeypatch.setattr(email_fetcher_module, "IMAP_RECONNECT_BACKOFF_SECONDS", 0, raising=False)
    monkeypatch.setattr(MailboxScanner, "COMMAND_BASE_SECONDS", 0.2, raising=False)

    def run(faults, *, on_email=None):
        server = Server(faults)
        monkeypatch.setattr(email_fetcher_module.imaplib, "IMAP4_SSL", server.connect)
        fetcher = EmailFetcher("invoice-user@example.com", "auth-code", staging_dir=str(tmp_path))
        assert fetcher.connect()
        handed = []

        def record(email_id, candidates):
            handed.append(email_id)
            if on_email is not None:
                on_email(fetcher, email_id)

        try:
            fetcher.extract_attachments(UIDS, on_email=record)
            return server, handed, None
        except Exception as exc:
            return server, handed, exc

    return run


@pytest.mark.parametrize("kind", ["timeout", "eof", "stall"])
def test_mid_download_failure_reconnects_and_resumes_without_loss_or_duplicates(run_fetch, kind):
    server, handed, error = run_fetch({0: (2, kind)})

    assert error is None
    assert handed == [uid.decode() for uid in UIDS]
    assert len(server.connections) == 2
    assert server.connections[1].selected == ("INBOX", True)
    fetched = [uid for call in server.body_fetches for uid in call]
    assert sorted(fetched, key=int) == UIDS


def test_failures_on_every_connection_give_up_after_a_bounded_number_of_reconnects(run_fetch):
    always = {n: (1, "eof") for n in range(50)}
    server, handed, error = run_fetch(always)

    assert isinstance(error, MailboxScanError)
    assert handed == []
    assert 2 <= len(server.connections) <= 6


def test_stop_during_a_failed_read_does_not_reconnect(run_fetch):
    def stop_after_first_batch(fetcher, email_id):
        if email_id == "25":
            fetcher.abort()

    server, handed, error = run_fetch({0: (2, "eof")}, on_email=stop_after_first_batch)

    assert isinstance(error, MailboxScanError)
    assert len(server.connections) == 1
    assert handed == [uid.decode() for uid in UIDS[:25]]
