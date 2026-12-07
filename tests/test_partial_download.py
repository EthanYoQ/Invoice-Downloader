import base64
import hashlib
import os
import re

import pytest

from email_fetcher import EmailFetcher
from mailbox_scanner import MailboxScanner
from mime_structure import (
    PartView,
    classify_part,
    parse_bodystructure,
    parse_fetch_items,
    plan_partial_fetch,
)

PDF_BYTES = b"%PDF-1.4\n" + b"invoice-body " * 200 + b"\n%%EOF\n"
VIDEO_BYTES = os.urandom(400 * 1024)


def _b64(data):
    return base64.encodebytes(data).replace(b"\n", b"\r\n")


SECTIONS = {
    "HEADER": (
        b"From: billing@example.com\r\nTo: invoice-user@example.com\r\nSubject: Invoice\r\n"
        b"Date: Wed, 10 Jun 2026 10:00:00 +0800\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="BOUND"\r\n\r\n'
    ),
    "1.MIME": b"Content-Type: text/html; charset=utf-8\r\nContent-Transfer-Encoding: 7bit\r\n\r\n",
    "1": b'<p>Your invoice <a href="https://fp.example.com/download/1.pdf">download</a></p>',
    "2.MIME": (
        b'Content-Type: application/pdf; name="inv.pdf"\r\n'
        b'Content-Disposition: attachment; filename="inv.pdf"\r\nContent-Transfer-Encoding: base64\r\n\r\n'
    ),
    "2": _b64(PDF_BYTES),
    "3.MIME": (
        b"Content-Type: image/png\r\nContent-ID: <logo>\r\nContent-Transfer-Encoding: base64\r\n\r\n"
    ),
    "3": _b64(b"\x89PNG" + b"\0" * 300 * 1024),
    "4.MIME": (
        b'Content-Type: video/mp4; name="clip.mp4"\r\n'
        b'Content-Disposition: attachment; filename="clip.mp4"\r\nContent-Transfer-Encoding: base64\r\n\r\n'
    ),
    "4": _b64(VIDEO_BYTES),
}
RAW = (
    SECTIONS["HEADER"]
    + b"".join(
        b"--BOUND\r\n" + SECTIONS[f"{n}.MIME"] + SECTIONS[str(n)] + b"\r\n" for n in range(1, 5)
    )
    + b"--BOUND--\r\n"
)


def _structure_response(uid, sequence=1):
    """imaplib 形态：带字面量的文件名会被拆成 (头, 字面量) 元组。"""
    head = (
        f'{sequence} (UID {uid} BODYSTRUCTURE (("TEXT" "HTML" ("CHARSET" "utf-8") NIL NIL "7BIT" {len(SECTIONS["1"])} 1 NIL NIL NIL)'
        f'("APPLICATION" "PDF" ("NAME" "inv.pdf") NIL NIL "BASE64" {len(SECTIONS["2"])} NIL ("ATTACHMENT" ("FILENAME" {{7}}'
    ).encode()
    tail = (
        f')) NIL)("IMAGE" "PNG" NIL "<logo>" NIL "BASE64" {len(SECTIONS["3"])} NIL NIL NIL)'
        f'("VIDEO" "MP4" ("NAME" "clip.mp4") NIL NIL "BASE64" {len(SECTIONS["4"])} NIL ("ATTACHMENT" ("FILENAME" "clip.mp4")) NIL)'
        ' "MIXED" ("BOUNDARY" "BOUND") NIL NIL))'
    ).encode()
    return [(head, b"inv.pdf"), tail]


class PartsServer:
    """按 UID 提供整封、RFC822.SIZE、BODYSTRUCTURE 与 BODY[section] 的假 IMAP。"""

    def __init__(self, messages, *, structure=None, sections=None, drop_sections=()):
        self.messages = messages
        self.structure = structure or _structure_response
        self.sections = sections or SECTIONS
        self.drop_sections = set(drop_sections)
        self.calls = []

    def select(self, mailbox, readonly=True):
        assert readonly is True
        return "OK", [b"1"]

    def uid(self, command, *args):
        assert command.upper() == "FETCH"
        uid_set, query = args
        self.calls.append(query)
        response = []
        for sequence, uid in enumerate(uid_set.split(b","), 1):
            raw = self.messages[uid]
            if query == MailboxScanner.SIZE_QUERY:
                response.append(f"{sequence} (UID {uid.decode()} RFC822.SIZE {len(raw)})".encode())
            elif query == MailboxScanner.STRUCTURE_QUERY:
                response.extend(self.structure(uid.decode(), sequence))
            elif query == MailboxScanner.MESSAGE_QUERY:
                response.append((f"{sequence} (UID {uid.decode()} RFC822 {{{len(raw)}}}".encode(), raw))
                response.append(b")")
            else:
                head = f"{sequence} (UID {uid.decode()}"
                for section in re.findall(r"BODY\.PEEK\[([^\]]+)\]", query):
                    if section in self.drop_sections:
                        continue
                    data = self.sections[section]
                    response.append((f"{head} BODY[{section}] {{{len(data)}}}".encode(), data))
                    head = ""
                response.append(b")")
        return "OK", response


def _fetcher(tmp_path, mail, name):
    fetcher = EmailFetcher("invoice-user@example.com", "auth-code", staging_dir=str(tmp_path / name))
    fetcher.mail = mail
    return fetcher


def _staged(results):
    return sorted(
        (item["original_filename"], hashlib.sha256(open(item["filepath"], "rb").read()).hexdigest())
        if not item["is_url"] else ("url", item["filepath"])
        for item in results
    )


def test_bodystructure_with_literal_filename_parses_into_sections_and_sizes():
    items = parse_fetch_items(_structure_response("9"))

    root = parse_bodystructure(items[b"9"][b"BODYSTRUCTURE"])

    assert root.content_type == "multipart/mixed" and root.params["boundary"] == "BOUND"
    assert [(leaf.section, leaf.content_type) for leaf in root.leaves()] == [
        ("1", "text/html"), ("2", "application/pdf"), ("3", "image/png"), ("4", "video/mp4"),
    ]
    assert PartView.from_structure(root.leaves()[1]).filename == "inv.pdf"
    assert root.leaves()[3].size == len(SECTIONS["4"])


def test_plan_fetches_body_and_invoice_parts_and_skips_media_and_unnamed_parts():
    root = parse_bodystructure(parse_fetch_items(_structure_response("9"))[b"9"][b"BODYSTRUCTURE"])

    plan = plan_partial_fetch(root, min_skipped_bytes=1)

    assert plan.fetch_sections == {"1", "2"}
    assert plan.skipped_sections == ("3", "4")
    assert plan.skipped_bytes == len(SECTIONS["3"]) + len(SECTIONS["4"])
    assert plan_partial_fetch(root, min_skipped_bytes=plan.skipped_bytes + 1) is None


@pytest.mark.parametrize(
    "view, fetch",
    [
        (PartView("application/vnd.openxmlformats-officedocument", "attachment", "清单.docx"), True),
        (PartView("application/octet-stream", "attachment", "26117000000451954314"), True),
        (PartView("application/octet-stream", "attachment", ""), True),
        (PartView("video/mp4", "attachment", "发票.pdf"), True),
        (PartView("application/ofd", "attachment", "dzfp.OFD"), True),
        (PartView("application/octet-stream", "attachment", "录音.m4a"), False),
        (PartView("audio/mpeg", "attachment", "voice"), True),
        (PartView("audio/mpeg", "attachment", "voice.bin"), False),
        (PartView("image/png", "inline", None), False),
        (PartView("text/plain", "none", None), True),
        (PartView("text/html", "attachment", None), False),
    ],
)
def test_part_rules_skip_only_what_cannot_be_an_invoice(view, fetch):
    assert classify_part(view)[1] is fetch


def test_structures_that_cannot_be_rebuilt_safely_fall_back_to_whole_message():
    single = parse_bodystructure([b"TEXT", b"PLAIN", None, None, None, b"7BIT", b"10", b"1"])
    no_boundary = parse_bodystructure([[b"VIDEO", b"MP4", None, None, None, b"BASE64", b"999999"], b"MIXED"])
    nested_message = parse_bodystructure([
        [b"VIDEO", b"MP4", None, None, None, b"BASE64", b"999999"],
        [b"MESSAGE", b"RFC822", None, None, None, b"7BIT", b"100", None, [], b"1"],
        b"MIXED", [b"BOUNDARY", b"x"],
    ])

    assert all(
        plan_partial_fetch(root, min_skipped_bytes=1) is None for root in (single, no_boundary, nested_message)
    )


def test_large_message_downloads_by_parts_and_downstream_sees_same_staged_files(tmp_path, monkeypatch):
    partial_mail = PartsServer({b"9": RAW})
    whole_mail = PartsServer({b"9": RAW})
    monkeypatch.setattr(MailboxScanner, "LARGE_MESSAGE_BYTES", 1000)

    partial_results = _fetcher(tmp_path, partial_mail, "partial").extract_attachments([b"9"])
    monkeypatch.setattr(MailboxScanner, "LARGE_MESSAGE_BYTES", 10**12)
    whole_results = _fetcher(tmp_path, whole_mail, "whole").extract_attachments([b"9"])

    assert MailboxScanner.MESSAGE_QUERY not in partial_mail.calls
    assert any("BODY.PEEK[2]" in call and "BODY.PEEK[4]" not in call for call in partial_mail.calls)
    assert _staged(partial_results) == _staged(whole_results)
    assert ("inv.pdf", hashlib.sha256(PDF_BYTES).hexdigest()) in _staged(partial_results)


def test_unparseable_bodystructure_falls_back_to_whole_message(monkeypatch):
    monkeypatch.setattr(MailboxScanner, "LARGE_MESSAGE_BYTES", 1000)
    mail = PartsServer({b"9": RAW}, structure=lambda uid, seq: [f"{seq} (UID {uid} BODYSTRUCTURE (garbage".encode()])
    events = []

    batch = next(MailboxScanner(mail, diagnostic_callback=events.append).iter_message_batches([b"9"], by_parts=True))

    assert dict(batch.messages) == {b"9": RAW}
    assert not batch.partial_uids
    assert any(event["event"] == "bodystructure_unparsed" for event in events)


def test_partial_response_missing_a_section_falls_back_to_whole_message(monkeypatch):
    monkeypatch.setattr(MailboxScanner, "LARGE_MESSAGE_BYTES", 1000)
    mail = PartsServer({b"9": RAW}, drop_sections={"2"})
    events = []

    batch = next(MailboxScanner(mail, diagnostic_callback=events.append).iter_message_batches([b"9"], by_parts=True))

    assert dict(batch.messages) == {b"9": RAW}
    assert mail.calls[-1] == MailboxScanner.MESSAGE_QUERY
    assert any(event["event"] == "partial_fetch_fallback_whole" for event in events)


def test_skipped_part_whose_real_header_names_a_pdf_is_fetched_whole(monkeypatch):
    monkeypatch.setattr(MailboxScanner, "LARGE_MESSAGE_BYTES", 1000)
    lying_sections = dict(SECTIONS)
    lying_sections["3.MIME"] = (
        b'Content-Type: image/png\r\nContent-Disposition: attachment; filename="scan.png"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n"
    )
    raw = RAW.replace(SECTIONS["3.MIME"], lying_sections["3.MIME"])
    mail = PartsServer({b"9": raw}, sections=lying_sections)

    batch = next(MailboxScanner(mail).iter_message_batches([b"9"], by_parts=True))

    assert dict(batch.messages) == {b"9": raw}
    assert not batch.partial_uids


def test_size_fetch_failure_downloads_whole_messages():
    class NoSizeServer(PartsServer):
        def uid(self, command, *args):
            if args[1] == MailboxScanner.SIZE_QUERY:
                self.calls.append(args[1])
                return "NO", [b"busy"]
            return super().uid(command, *args)

    mail = NoSizeServer({b"9": RAW})

    batch = next(MailboxScanner(mail, max_attempts=1).iter_message_batches([b"9"], by_parts=True))

    assert dict(batch.messages) == {b"9": RAW}
    assert MailboxScanner.STRUCTURE_QUERY not in mail.calls
