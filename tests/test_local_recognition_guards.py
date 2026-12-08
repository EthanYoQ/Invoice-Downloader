from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest

from app_archive_adapter import AppArchiveAdapter
from candidate_pipeline import CandidatePipeline
from extraction_pipeline import ExtractionOutcome
from glm_runtime import DEFAULT_PROFILES
from invoice_extractor import InvoiceExtractor
from rail_ticket import fields_from_xbrl
from user_settings import DEFAULT_GLM_PROFILE_LIMITS

FONT = "china-s"
RAIL_NUMBER = "26000000000000000001"


def _write_pdf(path: Path, pages, *, images=False, attachments=()):
    doc = fitz.open()
    for items in pages:
        page = doc.new_page(width=595, height=842)
        for x, y, text in items:
            page.insert_text((x, y), text, fontsize=10, fontname=FONT)
        if images:
            pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 120, 120), False)
            pixmap.set_rect(pixmap.irect, (200, 30, 90))
            page.insert_image(fitz.Rect(100, 500, 300, 700), pixmap=pixmap)
    for name, data in attachments:
        doc.embfile_add(name, data, filename=name)
    doc.save(path)
    doc.close()
    return path


@pytest.fixture()
def extractor(tmp_path: Path):
    return InvoiceExtractor(api_key="", output_dir=str(tmp_path / "out"))


def _invoice_page(*amount_lines):
    return [
        (40, 40, "电子发票（普通发票） 旅客运输服务 滴滴"),
        (40, 60, "发票号码：26117000000000000001"),
        (40, 80, "开票日期：2026年06月14日"),
        (40, 110, "名称：甲方测试有限公司"),
        (40, 125, "91110000000000000A"),
        (40, 140, "名称：北京滴滴测试有限公司"),
        (40, 155, "91110000000000000B"),
        *amount_lines,
    ]


def test_amount_after_small_total_is_not_taken_from_remarks(tmp_path, extractor):
    page = _invoice_page(
        (40, 300, "价税合计（大写）壹佰零陆圆整（小写）¥106.00"),
        (40, 320, "备注：账户余额1000.00"),
    )
    pdf = _write_pdf(tmp_path / "滴滴电子发票.pdf", [page])

    assert extractor._try_extract_didi_invoice_from_pdf_text(str(pdf)) is None
    probe = extractor.probe_local_only(str(pdf))
    assert (probe.result or {}).get("Amount") != "1000.00"
    assert probe.status == "needs_remote"


def test_single_labeled_small_total_still_resolves_locally(tmp_path, extractor):
    page = _invoice_page((40, 300, "价税合计（大写）壹佰零陆圆整（小写）¥106.00"))
    pdf = _write_pdf(tmp_path / "滴滴电子发票.pdf", [page])

    assert extractor._try_extract_didi_invoice_from_pdf_text(str(pdf))["Amount"] == "106.00"


def test_small_total_with_thousands_separator_keeps_every_digit(tmp_path, extractor):
    page = _invoice_page((40, 300, "价税合计（大写）壹仟贰佰叁拾肆圆整（小写）¥1,234.00"))
    pdf = _write_pdf(tmp_path / "滴滴电子发票.pdf", [page])

    assert extractor._try_extract_didi_invoice_from_pdf_text(str(pdf))["Amount"] == "1234.00"


def test_didi_invoice_without_small_total_label_goes_to_model(tmp_path, extractor):
    page = _invoice_page((40, 300, "价税合计 ¥106.00"), (40, 320, "里程费 ¥1000.00"))
    pdf = _write_pdf(tmp_path / "滴滴电子发票.pdf", [page])

    assert extractor._try_extract_didi_invoice_from_pdf_text(str(pdf)) is None


def test_scanned_invoice_named_like_a_cancellation_notice_goes_to_model(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "scan.pdf", [[]], images=True)

    probe = extractor.probe_local_only(
        str(pdf), document_context={"original_filename": "酒店预定取消通知-测试.pdf"}
    )

    assert probe.status == "needs_remote"


def test_blank_prefix_of_a_long_pdf_is_not_judged_blank(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "long.pdf", [[] for _ in range(10)])
    doc = fitz.open(pdf)
    page = doc.new_page(width=595, height=842)
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 120, 120), False)
    pixmap.set_rect(pixmap.irect, (200, 30, 90))
    page.insert_image(fitz.Rect(100, 500, 300, 700), pixmap=pixmap)
    doc.saveIncr()
    doc.close()

    assert extractor.probe_local_only(str(pdf)).status == "needs_remote"


def test_page_drawn_with_an_inline_image_is_not_judged_blank(tmp_path, extractor):
    pdf = tmp_path / "inline.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((40, 40), " ", fontsize=10)
    xref = page.get_contents()[0]
    pixels = bytes(range(256)) * 16
    doc.update_stream(
        xref,
        b"q 300 0 0 300 100 300 cm BI /W 64 /H 64 /CS /G /BPC 8 ID " + pixels + b" EI Q",
        compress=False,
    )
    doc.save(pdf)
    doc.close()

    assert extractor.probe_local_only(str(pdf)).status == "needs_remote"


def _rail_xbrl(travel_date="2026-06-05"):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xbrl xmlns="http://www.xbrl.org/2003/instance"
      xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
      xmlns:rai="http://xbrl.mof.gov.cn/taxonomy/2099-01-01/rai">
  <rai:TypeOfVoucher contextRef="c">电子发票（铁路电子客票）</rai:TypeOfVoucher>
  <rai:ElectronicInvoiceRailwayETicketNumber contextRef="c">{RAIL_NUMBER}</rai:ElectronicInvoiceRailwayETicketNumber>
  <rai:TypeOfBusiness contextRef="c">售</rai:TypeOfBusiness>
  <rai:DepartureStation contextRef="c">测试东</rai:DepartureStation>
  <rai:DestinationStation contextRef="c">样例西</rai:DestinationStation>
  <rai:TravelDate contextRef="c">{travel_date}</rai:TravelDate>
  <rai:Fare contextRef="c" unitRef="CNY">123.50</rai:Fare>
  <rai:TotalAmountExcludingTax contextRef="c" unitRef="CNY">113.30</rai:TotalAmountExcludingTax>
  <rai:TaxAmount contextRef="c" unitRef="CNY">10.20</rai:TaxAmount>
  <rai:NameOfPurchaser contextRef="c">甲方测试有限公司</rai:NameOfPurchaser>
</xbrl>""".encode("utf-8")


def _rail_pdf(path: Path, xbrl):
    page = [
        (430, 50, "开票日期:2026年06月06日"),
        (40, 60, f"发票号码:{RAIL_NUMBER}"),
        (402, 95, "样例西站"),
        (96, 95, "测试东站"),
        (26, 140, "2026年06月05日"),
        (26, 160, "票价:"),
        (26, 200, "购买方名称:甲方测试有限公司"),
        (26, 214, "统一社会信用代码:91110000000000000A"),
        (300, 260, "电子发票（铁路电子客票）"),
        (300, 280, "￥123.50"),
    ]
    return _write_pdf(path, [page], attachments=[("rai_issuer_test.xml", xbrl)])


def test_rail_ticket_whose_xbrl_date_contradicts_printed_date_goes_to_model(tmp_path, extractor):
    pdf = _rail_pdf(tmp_path / "ticket.pdf", _rail_xbrl("2026-06-06"))

    probe = extractor.probe_local_only(str(pdf))

    assert probe.engine != "local_rail_ticket_pdf"
    assert (probe.result or {}).get("Departure_Date") != "20260606"


def test_rail_ticket_whose_xbrl_date_matches_printed_date_stays_local(tmp_path, extractor):
    pdf = _rail_pdf(tmp_path / "ticket.pdf", _rail_xbrl("2026-06-05"))

    probe = extractor.probe_local_only(str(pdf))

    assert (probe.engine, probe.result["Departure_Date"]) == ("local_rail_ticket_pdf", "20260605")


def test_rail_xbrl_with_short_travel_date_is_rejected():
    assert fields_from_xbrl(_rail_xbrl("2026-6-5")) is None


def test_cancellation_registry_keeps_the_original_attachment_name(tmp_path):
    original = "酒店预定取消知会-测试-2026-03-16入住-北京 (CONNECT 订单号：260316000000).pdf"
    staged = tmp_path / "酒店预定取消知会-_0123456789ab.pdf"
    staged.write_bytes(b"%PDF-1.4")
    candidate = CandidatePipeline().collect(
        [{"filepath": str(staged), "email_id": "mail-1", "original_filename": original}]
    )[0]
    outcome = ExtractionOutcome(
        candidate=candidate,
        status="retained",
        reason_code="NONINVOICE_BOOKING_CANCELLATION",
        message="NONINVOICE_BOOKING_CANCELLATION",
        artifact_path=str(staged),
    )
    api = SimpleNamespace(
        error_invoices=[],
        stats={"invoices": 0, "errors": 0},
        audit_counts={"retention": 0},
        _retain_artifact=lambda _root, path, *_args: path,
    )
    adapter = AppArchiveAdapter(
        api=api,
        extractor=SimpleNamespace(),
        save_path=str(tmp_path),
        business_records={},
        trace_store=SimpleNamespace(set_fields=lambda *_args, **_kwargs: None),
        acceptance_service=SimpleNamespace(),
        pairing_finalizer=lambda *_args: None,
    )

    adapter.archive_operation(outcome, None, "", tmp_path)

    assert [entry["file_name"] for entry in api._cwt_cancellation_registry] == [original]


def test_settings_concurrency_default_matches_runtime_ceiling():
    assert DEFAULT_GLM_PROFILE_LIMITS == {
        alias: profile.max_concurrency for alias, profile in DEFAULT_PROFILES.items()
    }


def test_scan_with_only_an_agency_header_goes_to_model(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "scan.pdf", [[(40, 40, "CITSGBT")]], images=True)

    assert extractor.probe_local_only(str(pdf)).status == "needs_remote"


def test_cancellation_notice_followed_by_a_scanned_page_goes_to_model(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "notice.pdf", [[(40, 40, "酒店预订取消通知：您的订单已取消，请知悉。订单号 A1")], []])
    doc = fitz.open(pdf)
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 120, 120), False)
    pixmap.set_rect(pixmap.irect, (200, 30, 90))
    doc[1].insert_image(fitz.Rect(100, 500, 300, 700), pixmap=pixmap)
    doc.saveIncr()
    doc.close()

    probe = extractor.probe_local_only(
        str(pdf), document_context={"original_filename": "酒店预定取消通知-测试.pdf"}
    )

    assert probe.status == "needs_remote"


def test_text_only_cancellation_notice_stays_local(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "notice.pdf", [[(40, 40, "酒店预订取消通知：您的订单已取消，请知悉。订单号 A1")], []])

    probe = extractor.probe_local_only(
        str(pdf), document_context={"original_filename": "酒店预定取消通知-测试.pdf"}
    )

    assert probe.reason_code == "NONINVOICE_BOOKING_CANCELLATION"


def test_remark_balances_that_sum_to_the_largest_number_are_not_taken_as_the_total(tmp_path, extractor):
    page = _invoice_page((40, 300, "价税合计（大写）壹佰零陆圆整（小写）¥106.00 备注：账户余额1000.00，之前余额894.00"))
    pdf = _write_pdf(tmp_path / "滴滴电子发票.pdf", [page])

    assert extractor._standard_einvoice_total(extractor._extract_embedded_pdf_text(str(pdf))) == ""


def test_small_total_label_split_across_lines_still_resolves_locally(tmp_path, extractor):
    page = _invoice_page((40, 300, "价税合计（大写）壹佰零陆圆整（小"), (40, 315, "写）¥106.00"))
    pdf = _write_pdf(tmp_path / "滴滴电子发票.pdf", [page])

    assert extractor._try_extract_didi_invoice_from_pdf_text(str(pdf))["Amount"] == "106.00"


def _notice_with_image(path, rect):
    pdf = _write_pdf(path, [[(40, 40, "酒店预订取消通知：您的订单已取消，请知悉。订单号 A1")]])
    doc = fitz.open(pdf)
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 120, 120), False)
    pixmap.set_rect(pixmap.irect, (200, 30, 90))
    doc[0].insert_image(rect, pixmap=pixmap)
    doc.saveIncr()
    doc.close()
    return pdf


def test_cancellation_notice_carrying_a_large_picture_goes_to_model(tmp_path, extractor):
    pdf = _notice_with_image(tmp_path / "notice.pdf", fitz.Rect(40, 200, 555, 600))

    probe = extractor.probe_local_only(
        str(pdf), document_context={"original_filename": "酒店预定取消通知-测试.pdf"}
    )

    assert probe.status == "needs_remote"


def test_cancellation_notice_with_a_header_logo_stays_local(tmp_path, extractor):
    pdf = _notice_with_image(tmp_path / "notice.pdf", fitz.Rect(500, 20, 560, 50))

    probe = extractor.probe_local_only(
        str(pdf), document_context={"original_filename": "酒店预定取消通知-测试.pdf"}
    )

    assert probe.reason_code == "NONINVOICE_BOOKING_CANCELLATION"


def test_total_detached_from_its_label_without_coordinates_goes_to_model(extractor):
    text = "合 计\n价税合计（大写）\n（小写）\n开票人：\n¥416.18\n¥24.97\n肆佰肆拾壹圆壹角伍分\n¥441.15"

    assert extractor._standard_einvoice_total(text) == ""
