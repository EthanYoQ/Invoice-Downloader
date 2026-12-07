import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest

from app_archive_adapter import AppArchiveAdapter
from candidate_pipeline import CandidatePipeline, CandidatePreflight
from extraction_pipeline import ExtractionOutcome, ExtractionPipeline, RemoteExtractionRequest
from invoice_extractor import InvoiceExtractor
from url_trace_sanitizer import sanitize_persistence_payload
from user_settings import DEFAULT_GLM_PROFILE_LIMITS, UserSettingsStore

FONT = "china-s"


def _write_pdf(path: Path, pages, *, attachments=(), images=False, drawings=0):
    doc = fitz.open()
    for items in pages:
        page = doc.new_page(width=595, height=842)
        for x, y, text in items:
            page.insert_text((x, y), text, fontsize=10, fontname=FONT)
        for index in range(drawings):
            page.draw_line((40, 400 + index * 3), (500, 400 + index * 3))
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


RAIL_NUMBER = "26000000000000000001"


def _rail_xbrl(
    *,
    business="售",
    fare="123.50",
    excluding="113.30",
    tax="10.20",
    refunded="",
    number=RAIL_NUMBER,
):
    refunded_element = (
        f'<rai:AmountRefunded contextRef="c" unitRef="CNY">{refunded}</rai:AmountRefunded>'
        if refunded
        else '<rai:AmountRefunded contextRef="c" xsi:nil="true"/>'
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xbrl xmlns="http://www.xbrl.org/2003/instance"
      xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
      xmlns:rai="http://xbrl.mof.gov.cn/taxonomy/2099-01-01/rai">
  <rai:TypeOfVoucher contextRef="c">电子发票（铁路电子客票）</rai:TypeOfVoucher>
  <rai:ElectronicInvoiceRailwayETicketNumber contextRef="c">{number}</rai:ElectronicInvoiceRailwayETicketNumber>
  <rai:DateOfIssue contextRef="c">2026-06-14</rai:DateOfIssue>
  <rai:TypeOfBusiness contextRef="c">{business}</rai:TypeOfBusiness>
  <rai:DepartureStation contextRef="c">测试东</rai:DepartureStation>
  <rai:DestinationStation contextRef="c">样例西</rai:DestinationStation>
  <rai:TravelDate contextRef="c">2026-06-05</rai:TravelDate>
  <rai:Fare contextRef="c" unitRef="CNY">{fare}</rai:Fare>
  {refunded_element}
  <rai:FareOfOriginalRailwayTicket contextRef="c" xsi:nil="true"/>
  <rai:TotalAmountExcludingTax contextRef="c" unitRef="CNY">{excluding}</rai:TotalAmountExcludingTax>
  <rai:TaxAmount contextRef="c" unitRef="CNY">{tax}</rai:TaxAmount>
  <rai:NameOfPurchaser contextRef="c">甲方测试有限公司</rai:NameOfPurchaser>
</xbrl>""".encode("utf-8")


def _rail_pdf(path: Path, *, xbrl=None, fare_text="￥123.50"):
    # 到达站先写入文本层，出发站在票面左侧，验证方向取自结构化数据或坐标而不是文本顺序。
    page = [
        (430, 50, "开票日期:2026年06月14日"),
        (40, 60, f"发票号码:{RAIL_NUMBER}"),
        (402, 95, "样例西站"),
        (96, 95, "测试东站"),
        (26, 140, "2026年06月05日"),
        (26, 160, "票价:"),
        (26, 200, "购买方名称:甲方测试有限公司"),
        (26, 214, "统一社会信用代码:91110000000000000A"),
        (300, 260, "电子发票（铁路电子客票）"),
        (300, 280, fare_text),
    ]
    attachments = [("rai_issuer_test.xml", xbrl)] if xbrl is not None else []
    return _write_pdf(path, [page], attachments=attachments)


def test_rail_ticket_resolves_locally_from_embedded_xbrl(tmp_path, extractor):
    pdf = _rail_pdf(tmp_path / "ticket.pdf", xbrl=_rail_xbrl())

    probe = extractor.probe_local_only(str(pdf))

    assert probe.status == "resolved"
    assert probe.engine == "local_rail_ticket_pdf"
    assert {key: probe.result[key] for key in (
        "InvoiceNumber", "Amount", "Date", "Departure_Date", "Departure_City",
        "Destination_City", "Purchaser", "Seller", "Type",
    )} == {
        "InvoiceNumber": RAIL_NUMBER,
        "Amount": "123.50",
        "Date": "20260605",
        "Departure_Date": "20260605",
        "Departure_City": "测试东站",
        "Destination_City": "样例西站",
        "Purchaser": "甲方测试有限公司",
        "Seller": "中国铁路",
        "Type": "火车票",
    }


def test_rail_ticket_without_xbrl_uses_layout_anchors(tmp_path, extractor):
    pdf = _rail_pdf(tmp_path / "ticket.pdf")

    probe = extractor.probe_local_only(str(pdf))

    assert probe.status == "resolved"
    assert probe.engine == "local_rail_ticket_pdf"
    assert (probe.result["Departure_City"], probe.result["Destination_City"]) == ("测试东站", "样例西站")
    assert probe.result["Amount"] == "123.50"


@pytest.mark.parametrize(
    "xbrl",
    [
        _rail_xbrl(business="改"),
        _rail_xbrl(refunded="20.00"),
        _rail_xbrl(fare="123.50", excluding="113.30", tax="9.99"),
        _rail_xbrl(number="26000000000000000999"),
    ],
    ids=["unknown-business", "partial-refund", "fare-not-sum", "number-not-on-ticket"],
)
def test_rail_ticket_with_unsupported_or_inconsistent_xbrl_goes_to_model(tmp_path, extractor, xbrl):
    pdf = _rail_pdf(tmp_path / "ticket.pdf", xbrl=xbrl)

    probe = extractor.probe_local_only(str(pdf))

    assert probe.status == "needs_remote"


def test_rail_ticket_whose_printed_fare_disagrees_with_xbrl_goes_to_model(tmp_path, extractor):
    pdf = _rail_pdf(tmp_path / "ticket.pdf", xbrl=_rail_xbrl(), fare_text="￥321.00")

    assert extractor.probe_local_only(str(pdf)).status == "needs_remote"


def _einvoice_pages(page_count, *, small_total, subtotal="100.00", tax="6.00", subtotal_row=True):
    pages = []
    for number in range(1, page_count + 1):
        items = [
            (40, 40, "电子发票（普通发票）"),
            (40, 60, "发票号码：26117000000000000001"),
            (40, 80, "开票日期：2026年06月14日"),
            (40, 95, f"共{page_count}页 第{number}页"),
            (40, 110, "甲方测试有限公司"),
            (40, 125, "91110000000000000A"),
            (40, 140, "乙方测试有限公司"),
            (40, 155, "91110000000000000B"),
            (40, 175, "*餐饮服务*餐饮服务"),
            (400, 175, subtotal),
        ]
        if subtotal_row:
            items += [(58, 200, "合计"), (400, 200, subtotal), (555, 200, tax)]
        if number == page_count and small_total is not None:
            items += [(40, 300, "价税合计（大写）"), (400, 300, "（小写）"), (445, 300, small_total)]
        pages.append(items)
    return pages


def test_total_on_last_page_of_long_invoice_is_used(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "invoice.pdf", _einvoice_pages(3, small_total="106.00"))

    probe = extractor.probe_local_only(str(pdf))

    assert probe.status == "resolved"
    assert probe.result["Amount"] == "106.00"


def test_total_that_disagrees_with_subtotal_plus_tax_goes_to_model(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "invoice.pdf", _einvoice_pages(1, small_total="999.00"))

    assert extractor.probe_local_only(str(pdf)).status == "needs_remote"


def test_multi_page_invoice_without_small_total_goes_to_model(tmp_path, extractor):
    pages = _einvoice_pages(3, small_total=None, subtotal_row=False)
    pdf = _write_pdf(tmp_path / "invoice.pdf", pages)

    assert extractor.probe_local_only(str(pdf)).status == "needs_remote"


def test_didi_parser_reads_total_from_last_page(tmp_path, extractor):
    pages = _einvoice_pages(3, small_total="106.00")
    for items in pages:
        items[0] = (40, 40, "电子发票（普通发票） 旅客运输服务 滴滴")
        items[4] = (40, 110, "名称：甲方测试有限公司")
        items[6] = (40, 140, "名称：北京滴滴测试有限公司")
    pdf = _write_pdf(tmp_path / "滴滴电子发票.pdf", pages)

    result = extractor._try_extract_didi_invoice_from_pdf_text(str(pdf))

    assert result["Amount"] == "106.00"


def test_blank_page_is_retained_as_non_invoice(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "page.pdf", [[]], drawings=13)

    probe = extractor.probe_local_only(str(pdf))

    assert (probe.status, probe.reason_code) == ("invalid", "NONINVOICE_BLANK_PDF")


def test_scanned_page_without_text_still_goes_to_model(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "scan.pdf", [[]], images=True)

    assert extractor.probe_local_only(str(pdf)).status == "needs_remote"


TRAVEL_NOTICE = [
    (40, 40, "CITSGBT 国内行程"),
    (40, 60, "感谢您选择国旅运通"),
    (40, 80, "北京测试大酒店 入住日期 离店日期"),
    (40, 100, "预定状态:房间申请"),
]


def test_booking_cancellation_notice_is_retained_as_non_invoice(tmp_path, extractor):
    pages = [TRAVEL_NOTICE + [(40, 120, "800.0 CNY")]]
    pdf = _write_pdf(tmp_path / "staged.pdf", pages)

    probe = extractor.probe_local_only(
        str(pdf),
        document_context={"original_filename": "酒店预定取消知会-测试-2026-03-16入住-北京.pdf"},
    )

    assert (probe.status, probe.reason_code) == ("invalid", "NONINVOICE_BOOKING_CANCELLATION")


def test_cancellation_title_with_invoice_number_is_not_dropped(tmp_path, extractor):
    pages = [TRAVEL_NOTICE + [(40, 120, "发票号码：26117000000000000001 取消费 800.00")]]
    pdf = _write_pdf(tmp_path / "staged.pdf", pages)

    probe = extractor.probe_local_only(
        str(pdf), document_context={"original_filename": "酒店预定取消知会-测试.pdf"}
    )

    assert probe.status == "needs_remote"


def test_travel_agency_file_without_number_or_amount_is_retained(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "notice.pdf", [TRAVEL_NOTICE])

    probe = extractor.probe_local_only(str(pdf))

    assert (probe.status, probe.reason_code) == (
        "invalid",
        "NONINVOICE_TRAVEL_AGENCY_NO_NUMBER_NO_AMOUNT",
    )


def test_travel_agency_file_with_an_amount_still_goes_to_model(tmp_path, extractor):
    pdf = _write_pdf(tmp_path / "notice.pdf", [TRAVEL_NOTICE + [(40, 120, "总价: 800.00 CNY")]])

    assert extractor.probe_local_only(str(pdf)).status == "needs_remote"


class _RetentionAPI:
    def __init__(self):
        self.error_invoices = []
        self.stats = {"invoices": 0, "errors": 0}
        self.audit_counts = {"retention": 0}

    @staticmethod
    def _retain_artifact(_root, path, _bucket, _reason, _metadata):
        return path


def _retained(path: Path, reason_code):
    candidate = CandidatePipeline().collect([{"filepath": str(path), "email_id": "mail-1"}])[0]
    return ExtractionOutcome(
        candidate=candidate,
        status="retained",
        reason_code=reason_code,
        message=reason_code,
        artifact_path=str(path),
    )


def _adapter(tmp_path, api):
    return AppArchiveAdapter(
        api=api,
        extractor=SimpleNamespace(),
        save_path=str(tmp_path),
        business_records={},
        trace_store=SimpleNamespace(set_fields=lambda *_args, **_kwargs: None),
        acceptance_service=SimpleNamespace(),
        pairing_finalizer=lambda *_args: None,
    )


def test_non_invoice_verdict_is_shown_as_retention_not_an_error(tmp_path):
    source = tmp_path / "blank.pdf"
    source.write_bytes(b"%PDF-1.4")
    api = _RetentionAPI()

    decision = _adapter(tmp_path, api).archive_operation(
        _retained(source, "NONINVOICE_BLANK_PDF"), None, "", tmp_path
    )

    assert decision.status == "unresolved"
    assert api.stats["errors"] == 0
    assert [(item["status"], item["reason"]) for item in api.error_invoices] == [
        ("非发票留档", "NONINVOICE_BLANK_PDF")
    ]


def test_cancellation_notice_still_feeds_cancellation_matching(tmp_path):
    source = tmp_path / "酒店预定取消知会-测试-2026-03-16入住-北京.pdf"
    source.write_bytes(b"%PDF-1.4")
    api = _RetentionAPI()

    _adapter(tmp_path, api).archive_operation(
        _retained(source, "NONINVOICE_BOOKING_CANCELLATION"), None, "", tmp_path
    )

    assert api._cwt_cancellation_registry == [
        {"file_name": source.name, "manual_check_path": str(source)}
    ]


def test_settings_saved_with_old_default_limits_get_new_concurrency(tmp_path):
    store = UserSettingsStore(str(tmp_path / "settings.json"))
    store.save({"glm_profile_limits": {"ocr": 2, "text": 2, "vision_quality": 2}})

    assert store.load()["glm_profile_limits"] == DEFAULT_GLM_PROFILE_LIMITS
    assert DEFAULT_GLM_PROFILE_LIMITS["text"] == 4


def test_settings_with_a_user_chosen_limit_are_kept(tmp_path):
    store = UserSettingsStore(str(tmp_path / "settings.json"))
    store.save({"glm_profile_limits": {"ocr": 2, "text": 1, "vision_quality": 2}})

    assert store.load()["glm_profile_limits"]["text"] == 1


def _candidate(sequence):
    return CandidatePipeline().collect(
        [{"filepath": f"C:/staging/doc-{sequence}.pdf", "message_uid": f"uid-{sequence}"}],
        sequence_offset=sequence,
    )[0]


def test_remote_extraction_runs_four_documents_at_once():
    lock = threading.Lock()
    active = maximum = 0
    barrier = threading.Barrier(4)

    def remote(candidate):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        try:
            barrier.wait(timeout=2)
            return {"sequence": candidate.sequence}
        finally:
            with lock:
                active -= 1

    pipeline = ExtractionPipeline(
        local_parser=lambda _candidate: None,
        remote_extractor=remote,
        max_workers=4,
        verified_ceiling=lambda: 4,
    )

    outcomes = pipeline.extract([_candidate(index) for index in range(8)])

    assert maximum == 4
    assert [outcome.status for outcome in outcomes] == ["resolved"] * 8


def test_trace_records_route_engine_and_timing_per_document():
    events = []

    def local_parser(candidate):
        if candidate.sequence == 0:
            return ExtractionOutcome.resolved(
                candidate, {"extraction_trace": {"engine": "local_rail_ticket_pdf"}}
            )
        return RemoteExtractionRequest(candidate)

    def remote(candidate):
        time.sleep(0.01)
        return {"extraction_trace": {"engine": "track_a"}}

    ExtractionPipeline(
        local_parser=local_parser,
        remote_extractor=remote,
        trace_sink=events.append,
    ).extract([_candidate(0), _candidate(1)])

    by_sequence = {event["sequence"]: event for event in events}
    assert (by_sequence[0]["route"], by_sequence[0]["engine"], by_sequence[0]["remote_ms"]) == (
        "local", "local_rail_ticket_pdf", None,
    )
    assert (by_sequence[1]["route"], by_sequence[1]["engine"]) == ("remote", "track_a")
    assert by_sequence[1]["remote_ms"] >= 10
    assert all(isinstance(event["local_ms"], float) for event in events)
    persisted = sanitize_persistence_payload(dict(by_sequence[1]))
    assert (persisted["route"], persisted["engine"]) == ("remote", "track_a")
    assert persisted["remote_ms"] == by_sequence[1]["remote_ms"]
    json.dumps(events)


def test_trace_persists_non_invoice_reason_code():
    events = []
    ExtractionPipeline(
        local_parser=lambda candidate: CandidatePreflight.terminal(
            candidate, "NONINVOICE_BLANK_PDF"
        ),
        remote_extractor=lambda candidate: pytest.fail("non-invoice must not reach the model"),
        trace_sink=events.append,
    ).extract([_candidate(0)])

    persisted = sanitize_persistence_payload(dict(events[0]))
    assert (persisted["route"], persisted["reason_code"]) == ("local", "NONINVOICE_BLANK_PDF")
