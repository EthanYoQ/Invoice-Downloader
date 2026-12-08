"""PR #190 审查意见里 IMAP 扫描、重连与按部件下载的回归用例。"""
import datetime as dt
import hashlib
import imaplib
import sys
import time
from email.message import EmailMessage
from pathlib import Path

import pytest

import email_fetcher as email_fetcher_module
from email_fetcher import EmailFetcher
from mailbox_scanner import MailboxScanError, MailboxScanner, UnresolvedMailboxInputError
from tests.test_email_fetcher_imap_filter import FakeUidMail, build_attachment_message
from tests.test_partial_download import RAW, SECTIONS, PartsServer, _fetcher, _staged

DSH_ADAPTER = Path(__file__).resolve().parents[1] / "plugins" / "dsh-invoice-downloader" / "engine-adapter"

UIDS = [str(uid).encode() for uid in range(1, 31)]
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
        self.closed = False
        self.timeout = None

    def settimeout(self, value):
        self.timeout = value

    def shutdown(self, _how):
        self.closed = True

    def close(self):
        self.closed = True


class Server:
    """假 IMAP 服务器。uid_fault(conn, uid_set, query) 返回 "eof"/"timeout"/"no"/"missing" 时注入对应故障。"""

    def __init__(self, uid_fault=lambda conn, uid_set, query: None, uidvalidity=None):
        self.uid_fault = uid_fault
        self.uidvalidity = uidvalidity
        self.connections = []
        self.body_fetches = []

    def connect(self, *_args, **_kwargs):
        mail = FakeMail(self, len(self.connections))
        self.connections.append(mail)
        return mail


class FakeMail:
    def __init__(self, server, index):
        self.server = server
        self.index = index
        self.sock = FakeSock()
        self.selected = None
        self.single_fetches = {}
        self._untagged = {}

    def login(self, *_args):
        return "OK", [b""]

    def select(self, mailbox, readonly=True):
        self.selected = (mailbox, readonly)
        self._untagged = {}
        if self.server.uidvalidity is not None:
            self._untagged["UIDVALIDITY"] = [self.server.uidvalidity(self.index)]
        return "OK", [b""]

    def response(self, code):
        return code, self._untagged.pop(code, [None])

    def shutdown(self):
        self.sock.close()

    def uid(self, command, uid_set, query):
        if self.sock.closed:
            raise imaplib.IMAP4.abort("socket error: EOF")
        requested = uid_set.split(b",")
        if query == MailboxScanner.SIZE_QUERY:
            return "OK", [
                f"{seq} (UID {uid.decode()} RFC822.SIZE {len(MESSAGES[uid])})".encode()
                for seq, uid in enumerate(requested, 1)
            ]
        fault = self.server.uid_fault(self, uid_set, query)
        if fault == "eof":
            raise imaplib.IMAP4.abort("socket error: EOF")
        if fault == "timeout":
            raise TimeoutError("The read operation timed out")
        if fault == "no":
            return "NO", [b"busy"]
        self.server.body_fetches.append(requested)
        return "OK", [
            (f"{seq} (UID {uid.decode()} RFC822".encode(), MESSAGES[uid])
            for seq, uid in enumerate(requested, 900)
            if not (fault == "missing" and uid == b"3")
        ]


@pytest.fixture
def no_backoff(monkeypatch):
    monkeypatch.setattr(email_fetcher_module, "IMAP_RECONNECT_BACKOFF_SECONDS", 0)


def _connected_fetcher(tmp_path, monkeypatch, server):
    monkeypatch.setattr(email_fetcher_module.imaplib, "IMAP4_SSL", server.connect)
    fetcher = EmailFetcher("invoice-user@example.com", "auth-code", staging_dir=str(tmp_path))
    assert fetcher.connect()
    return fetcher


def test_per_message_retry_reconnects_to_the_selected_mailbox_and_later_batches_reuse_it(
    tmp_path, monkeypatch, no_backoff
):
    def fault(mail, uid_set, _query):
        if uid_set != b"3":
            return "missing" if mail.index == 0 and b"3" in uid_set.split(b",") else None
        if mail.index > 0:
            return None
        mail.single_fetches[uid_set] = mail.single_fetches.get(uid_set, 0) + 1
        return "eof" if mail.single_fetches[uid_set] == 2 else "missing"

    server = Server(fault)
    fetcher = _connected_fetcher(tmp_path, monkeypatch, server)

    results = fetcher.extract_attachments(UIDS, mailbox="Receipts")

    assert sorted(int(item["email_id"]) for item in results) == list(range(1, 31))
    assert len(server.connections) == 2
    assert server.connections[1].selected == ("Receipts", True)


def test_reconnect_to_a_mailbox_with_a_new_uidvalidity_fails_instead_of_mixing_messages(
    tmp_path, monkeypatch, no_backoff
):
    server = Server(
        lambda mail, _uid_set, _query: "eof" if mail.index == 0 else None,
        uidvalidity=lambda index: b"100" if index == 0 else b"101",
    )
    fetcher = _connected_fetcher(tmp_path, monkeypatch, server)
    handed = []

    with pytest.raises(MailboxScanError):
        fetcher.extract_attachments(UIDS, on_email=lambda email_id, _c: handed.append(email_id))

    assert len(server.connections) == 2
    assert handed == []
    assert server.body_fetches == []


def test_reconnect_whose_select_omits_a_known_uidvalidity_fails(tmp_path, monkeypatch, no_backoff):
    server = Server(
        lambda mail, _uid_set, _query: "eof" if mail.index == 0 else None,
        uidvalidity=lambda index: b"100" if index == 0 else None,
    )
    fetcher = _connected_fetcher(tmp_path, monkeypatch, server)
    handed = []

    with pytest.raises(MailboxScanError):
        fetcher.extract_attachments(UIDS, on_email=lambda email_id, _c: handed.append(email_id))

    assert handed == []
    assert server.body_fetches == []


def test_reconnect_with_the_same_uidvalidity_resumes(tmp_path, monkeypatch, no_backoff):
    server = Server(
        lambda mail, _uid_set, _query: "eof" if mail.index == 0 else None,
        uidvalidity=lambda _index: b"100",
    )
    fetcher = _connected_fetcher(tmp_path, monkeypatch, server)

    results = fetcher.extract_attachments(UIDS)

    assert sorted(int(item["email_id"]) for item in results) == list(range(1, 31))
    assert len(server.connections) == 2


def test_uidvalidity_change_between_scan_and_download_fails(tmp_path):
    generations = iter([b"100", b"101"])

    class Mail(FakeUidMail):
        def select(self, mailbox, readonly=True):
            self.uidvalidity = next(generations)
            return super().select(mailbox, readonly)

        def response(self, code):
            return code, [self.uidvalidity]

        def uid(self, command, *args):
            if command.upper() == "SEARCH" and args[1:] == ("BEFORE", "01-Jan-1990"):
                return "ok", [b""]
            if command.upper() == "SEARCH" and args[1] != "ALL":
                return "ok", [b"6"]
            return super().uid(command, *args)

    fetcher = EmailFetcher("invoice-user@example.com", "auth-code", staging_dir=str(tmp_path))
    fetcher.mail = Mail({b"6": MESSAGES[b"6"]})
    fetcher.imap_server = "imap.qq.com"

    assert fetcher.fetch_emails_by_date("2026-06-01", "2026-06-14") == [b"6"]
    with pytest.raises(MailboxScanError):
        fetcher.extract_attachments([b"6"])


def test_a_rejected_fetch_after_reconnects_does_not_reset_the_reconnect_budget():
    connections = []

    class Mail:
        def __init__(self, reply):
            self.reply = reply
            connections.append(self)

        def uid(self, _command, _uid_set, _query):
            if self.reply == "no":
                self.reply = "eof"
                return "NO", [b"busy"]
            raise imaplib.IMAP4.abort("socket error: EOF")

    def reconnect(_mailbox):
        return Mail("no" if len(connections) == MailboxScanner.MAX_RECONNECTS else "eof")

    scanner = MailboxScanner(Mail("eof"), reconnect=reconnect)

    with pytest.raises(MailboxScanError):
        scanner.fetch_messages([b"1"])

    assert len(connections) == MailboxScanner.MAX_RECONNECTS + 1


def _dated(uid, date_header):
    message = EmailMessage()
    message["From"] = "billing@example.com"
    message["To"] = "invoice-user@example.com"
    message["Subject"] = f"Invoice {uid}"
    message["Date"] = date_header
    message.set_content("Attached")
    message.add_attachment(b"%PDF-1.4\n", maintype="application", subtype="pdf", filename=f"invoice-{uid}.pdf")
    return message.as_bytes()


def test_deferred_date_window_only_applies_to_the_mailbox_it_was_scanned_from(tmp_path):
    messages = {
        b"3": _dated(3, "Thu, 01 Jan 2015 10:00:00 +0800"),
        b"6": _dated(6, "Wed, 10 Jun 2026 10:00:00 +0800"),
    }

    class Mail(FakeUidMail):
        def uid(self, command, *args):
            if command.upper() == "SEARCH":
                self.uid_calls.append((command, args))
                if tuple(args[1:]) == ("BEFORE", "01-Jan-1990"):
                    return "ok", [b""]
                return "ok", [b"3 6"]
            if args[1] != MailboxScanner.MESSAGE_QUERY and "HEADER.FIELDS" not in args[1]:
                return "ok", []
            return super().uid(command, *args)

    fetcher = EmailFetcher("invoice-user@example.com", "auth-code", staging_dir=str(tmp_path))
    fetcher.mail = Mail(messages)

    assert fetcher.fetch_emails_by_date("2026-06-01", "2026-06-14", defer_interior_dates=True) == [b"3", b"6"]
    results = fetcher.extract_attachments([b"3"], mailbox="Receipts")

    assert [item["email_id"] for item in results] == ["3"]
    assert fetcher.date_rejected_after_download == 0


@pytest.mark.parametrize(
    ("since", "before"),
    [(dt.date.min, dt.date(2026, 6, 14)), (dt.date(9999, 12, 1), dt.date.max)],
)
def test_scan_accepts_windows_at_the_edges_of_the_calendar(since, before):
    class Mail:
        def select(self, _mailbox, readonly=True):
            return "OK", [b""]

        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1"]
            return "OK", [(b'1 (UID 1 INTERNALDATE "10-Jun-2026 10:00:00 +0800" BODY[HEADER.FIELDS (DATE)]',
                           b"Date: Wed, 10 Jun 2026 10:00:00 +0800\r\n\r\n")]

    refs = MailboxScanner(Mail()).scan(since, before)

    assert [ref.uid for ref in refs] == ([b"1"] if since == dt.date.min else [])


def test_undecodable_filename_in_bodystructure_keeps_partial_download_for_other_messages(monkeypatch):
    monkeypatch.setattr(MailboxScanner, "LARGE_MESSAGE_BYTES", 1000)
    sections = dict(SECTIONS)
    sections["2.MIME"] = SECTIONS["2.MIME"].replace(b'filename="inv.pdf"', b'filename="=?UTF-8?B?A?="')
    raw = RAW.replace(SECTIONS["2.MIME"], sections["2.MIME"])

    def structure(uid, sequence):
        from tests.test_partial_download import _structure_response

        head, tail = _structure_response(uid, sequence)
        return [(head[0].replace(b"{7}", b"{13}"), b"=?UTF-8?B?A?="), tail]

    mail = PartsServer({b"9": raw}, structure=structure, sections=sections)

    batch = next(MailboxScanner(mail).iter_message_batches([b"9"], by_parts=True))

    assert [uid for uid, _raw in batch.messages] == [b"9"]


ATTACHMENT_HTML_MIME = (
    b"Content-Type: text/html; charset=utf-8\r\nContent-Disposition: ATTACHMENT\r\n"
    b"Content-Transfer-Encoding: 7bit\r\n\r\n"
)


def test_unnamed_html_marked_upper_case_attachment_yields_the_same_links_partially_and_whole(
    tmp_path, monkeypatch
):
    from tests.test_partial_download import _structure_response

    def structure(uid, sequence):
        head, tail = _structure_response(uid, sequence)
        return [(head[0].replace(b"1 NIL NIL NIL)", b'1 NIL ("ATTACHMENT" NIL) NIL)', 1), head[1]), tail]

    sections = dict(SECTIONS, **{"1.MIME": ATTACHMENT_HTML_MIME})
    raw = RAW.replace(SECTIONS["1.MIME"], ATTACHMENT_HTML_MIME)
    monkeypatch.setattr(MailboxScanner, "LARGE_MESSAGE_BYTES", 1000)
    partial_mail = PartsServer({b"9": raw}, structure=structure, sections=sections)
    partial_results = _fetcher(tmp_path, partial_mail, "partial").extract_attachments([b"9"])
    monkeypatch.setattr(MailboxScanner, "LARGE_MESSAGE_BYTES", 10**12)
    whole_results = _fetcher(tmp_path, PartsServer({b"9": raw}), "whole").extract_attachments([b"9"])

    assert MailboxScanner.MESSAGE_QUERY not in partial_mail.calls
    assert any(item["is_url"] for item in whole_results)
    assert _staged(partial_results) == _staged(whole_results)


def _dsh_scan(monkeypatch):
    monkeypatch.syspath_prepend(str(DSH_ADAPTER))
    sys.modules.pop("dsh_scan", None)
    import dsh_scan

    return dsh_scan


def test_dsh_read_bound_applies_to_the_connection_opened_by_a_reconnect(tmp_path, monkeypatch, no_backoff):
    dsh_scan = _dsh_scan(monkeypatch)
    server = Server(lambda mail, _uid_set, _query: "eof" if mail.index == 0 else None)
    fetcher = _connected_fetcher(tmp_path, monkeypatch, server)
    dsh_scan._bound_fetcher_reads(fetcher, 15, "2026-06-01", "2026-06-13")

    results = fetcher.extract_attachments(UIDS)

    assert len(results) == len(UIDS)
    assert [mail.sock.timeout for mail in server.connections] == [15, 15]


@pytest.mark.parametrize("fault", ["timeout", "stall"])
def test_dsh_read_deadline_ends_the_run_without_reconnecting(tmp_path, monkeypatch, no_backoff, fault):
    dsh_scan = _dsh_scan(monkeypatch)

    def inject(mail, _uid_set, _query):
        if mail.index > 0:
            return None
        if fault == "stall":
            deadline = time.monotonic() + 5
            while not mail.sock.closed and time.monotonic() < deadline:
                time.sleep(0.01)
            return "eof"
        return "timeout"

    server = Server(inject)
    fetcher = _connected_fetcher(tmp_path, monkeypatch, server)
    state = dsh_scan._bound_fetcher_reads(fetcher, 0.05, "2026-06-01", "2026-06-13")

    expected = {"timeout": UnresolvedMailboxInputError, "stall": MailboxScanError}[fault]
    with pytest.raises(expected):
        fetcher.extract_attachments(UIDS)

    assert state["timed_out"] is True
    assert len(server.connections) == 1


@pytest.mark.parametrize("stage", ["scan", "process"])
def test_dsh_read_deadline_ends_the_run_as_an_imap_timeout(tmp_path, monkeypatch, no_backoff, stage):
    from report_service import ReportService
    from run_coordinator import RunCoordinator, RunDependencies, RunRequest
    from run_lifecycle import RunLifecycle
    from run_state_store import RunStateStore

    dsh_scan = _dsh_scan(monkeypatch)
    server = Server(lambda mail, _uid_set, _query: "timeout" if mail.index == 0 else None)
    fetcher = _connected_fetcher(tmp_path, monkeypatch, server)

    def read(session, *_args):
        return session.extract_attachments(UIDS)

    dependencies = RunDependencies(
        connect=lambda _request: fetcher,
        scan=read if stage == "scan" else (lambda *_args: ["mail"]),
        process=read,
        cancel_requested=lambda: False,
        report_service=ReportService(),
    )
    dsh_scan._bound_run_dependencies(dependencies, 0.05, "2026-06-01", "2026-06-13")
    lifecycle = RunLifecycle()
    coordinator = RunCoordinator(lifecycle, RunStateStore(), dependencies)
    request = RunRequest("deadline", "2026-06-01", "2026-06-13", str(tmp_path), "", "dsh", "dsh-ipc")

    result = coordinator.run(request, handle=lifecycle.begin(request.run_id, tmp_path / "staging"))

    assert result.reason_code == "IMAP_FETCH_TIMEOUT"


def test_dsh_read_deadline_does_not_wait_out_the_reconnect_backoff(tmp_path, monkeypatch):
    dsh_scan = _dsh_scan(monkeypatch)

    def stall(mail, _uid_set, _query):
        if mail.index > 0:
            return None
        deadline = time.monotonic() + 5
        while not mail.sock.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        return "eof"

    fetcher = _connected_fetcher(tmp_path, monkeypatch, Server(stall))
    dsh_scan._bound_fetcher_reads(fetcher, 0.05, "2026-06-01", "2026-06-13")
    started = time.monotonic()

    with pytest.raises(MailboxScanError):
        fetcher.extract_attachments(UIDS)

    assert time.monotonic() - started < email_fetcher_module.IMAP_RECONNECT_BACKOFF_SECONDS
