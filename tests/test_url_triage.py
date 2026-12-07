import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from app_api import _FallbackDocumentTraceStore
from candidate_pipeline import CandidatePipeline, CandidatePreflight
from extraction_pipeline import ExtractionPipeline
from pdf_converter import PDFConverter
from url_security import PublicUrlPolicy
from url_triage import TriagedUrlRecovery


PUBLIC_ADDRESS = "93.184.216.34"
PRIVATE_HOSTS = {"intranet.example"}


def _policy():
    return PublicUrlPolicy(
        resolver=lambda host, port: ["10.0.0.5" if host in PRIVATE_HOSTS else PUBLIC_ADDRESS],
        public_resolver=lambda host, port: ["10.0.0.5" if host in PRIVATE_HOSTS else PUBLIC_ADDRESS],
        peer_getter=lambda response: (PUBLIC_ADDRESS, 443),
        proxy_endpoint=None,
    )


class ScriptedTransport:
    def __init__(self, responses):
        self.responses = dict(responses)
        self.requested = []

    def request(self, _session, method, target, **_kwargs):
        self.requested.append((method, target.url))
        status, headers, body = self.responses[target.url]
        return SimpleNamespace(status_code=status, headers=headers, content=body, url=target.url)


class RecordingBrowser:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or {"status": "failed", "reason_code": "URL_AUTH_WALL_DETECTED"}

    def process_invoice_links(self, text_content, subject, email_id, return_metadata, candidate_info):
        self.calls.append((text_content, dict(candidate_info)))
        return [dict(self.result)]


def _recovery(tmp_path, responses=None, browser=None):
    transport = ScriptedTransport(responses or {})
    converter = PDFConverter(
        staging_dir=str(tmp_path), url_policy=_policy(), pinned_transport=transport
    )
    browser = browser or RecordingBrowser()
    recovery = TriagedUrlRecovery(
        browser, staging_dir=tmp_path, converter_factory=lambda: converter
    )
    return recovery, transport, browser


def _run(recovery, url, **info):
    return recovery.process_invoice_links(
        url, "subject", "mail-1", return_metadata=True, candidate_info={"source_url": url, **info}
    )[0]


def test_noise_link_is_retained_without_any_request(tmp_path):
    recovery, transport, browser = _recovery(tmp_path)

    result = _run(recovery, "https://survey.medallia.com/?abc")

    assert (result["status"], result["reason_code"]) == ("skipped", "URL_NOISE_HOST_SKIPPED")
    assert transport.requested == [] and browser.calls == []
    assert result["url_triage"]["host_class"] == "noise"


def test_platform_link_goes_to_the_browser_worker(tmp_path):
    recovery, transport, browser = _recovery(tmp_path)

    result = _run(recovery, "https://fpkj.vpiaotong.com/tp/abc")

    assert [call[0] for call in browser.calls] == ["https://fpkj.vpiaotong.com/tp/abc"]
    assert browser.calls[0][1]["url_host_class"] == "platform"
    assert transport.requested == []
    assert result["url_triage"]["route"] == "platform"


def test_proofpoint_wrapped_platform_link_reaches_the_provider_recovery_decoded(tmp_path):
    recovery, transport, browser = _recovery(tmp_path)
    wrapped = "https://urldefense.proofpoint.com/v2/url?u=https-3A__nnfp.jss.com.cn_7-5FP2JJ-3DZHo-2DJmWV&d=Dw&c=x"

    result = _run(recovery, wrapped)

    decoded_url, info = browser.calls[0]
    assert decoded_url == "https://nnfp.jss.com.cn/7_P2JJ=ZHo-JmWV"
    assert info["provider_family"] == "nuonuo_scan_invoice"
    assert transport.requested == []
    assert result["provider_family"] == "nuonuo_scan_invoice"
    assert result["url_triage"]["wrapped_by"] == "proofpoint"


def test_tracking_redirect_is_followed_without_a_browser_until_it_lands_on_a_platform(tmp_path):
    recovery, transport, browser = _recovery(
        tmp_path,
        {
            "https://tr.jd.com/jump/abc": (302, {"Location": "https://hop.example/next"}, b""),
            "https://hop.example/next": (302, {"Location": "https://www.51fapiao.cn/s/xyz"}, b""),
        },
    )

    result = _run(recovery, "https://tr.jd.com/jump/abc")

    assert [url for _method, url in transport.requested] == [
        "https://tr.jd.com/jump/abc",
        "https://hop.example/next",
    ]
    assert [call[0] for call in browser.calls] == ["https://www.51fapiao.cn/s/xyz"]
    assert result["url_triage"]["final_host_class"] == "platform"


def test_unknown_link_returning_a_pdf_is_saved_from_the_same_response(tmp_path):
    pdf = b"%PDF-1.4\n" + b"0" * 2048
    recovery, transport, browser = _recovery(
        tmp_path,
        {"https://mailer.example/r/1": (200, {"Content-Type": "application/pdf"}, pdf)},
    )

    result = _run(recovery, "https://mailer.example/r/1", anchor_text="下载发票")

    assert result["status"] == "downloaded"
    assert Path(result["pdf_path"]).read_bytes() == pdf
    assert len(transport.requested) == 1 and browser.calls == []


def test_unknown_link_landing_on_html_is_retained_without_rendering(tmp_path):
    recovery, transport, browser = _recovery(
        tmp_path,
        {"https://brand.example/r/1": (200, {"Content-Type": "text/html; charset=utf-8"}, b"<html>hi</html>")},
    )

    result = _run(recovery, "https://brand.example/r/1")

    assert (result["status"], result["reason_code"]) == ("skipped", "URL_TRIAGE_NOT_INVOICE_TARGET")
    assert browser.calls == []


def test_redirect_landing_on_a_noise_host_is_labelled_noise_not_http_error(tmp_path):
    recovery, transport, browser = _recovery(
        tmp_path,
        {"https://tr.jd.com/jump/abc": (302, {"Location": "https://survey.medallia.com/x"}, b"")},
    )

    result = _run(recovery, "https://tr.jd.com/jump/abc")

    assert (result["status"], result["reason_code"]) == ("skipped", "URL_NOISE_HOST_SKIPPED")
    assert result["url_triage"]["route"] == "http_probe_to_noise"
    assert [url for _method, url in transport.requested] == ["https://tr.jd.com/jump/abc"]
    assert browser.calls == []


def test_redirect_into_a_private_address_is_rejected_by_the_url_policy(tmp_path):
    recovery, transport, browser = _recovery(
        tmp_path,
        {"https://tr.jd.com/jump/abc": (302, {"Location": "http://intranet.example/admin"}, b"")},
    )

    result = _run(recovery, "https://tr.jd.com/jump/abc")

    assert (result["status"], result["reason_code"]) == ("failed", "URL_POLICY_REJECTED")
    assert [url for _method, url in transport.requested] == ["https://tr.jd.com/jump/abc"]


class _Api:
    def _append_log(self, *_args):
        return None

    def _url_candidate_label(self, _legacy):
        return "URL"


class _LocalOk:
    def probe_local_only(self, *_args, **_kwargs):
        return SimpleNamespace(status="resolved", result={"is_invoice": True}, engine="local", reason_code="LOCAL")


def _url_candidates(urls):
    return CandidatePipeline().collect(
        [
            {"filepath": url, "source_url": url, "email_id": f"mail-{index}", "is_url": True}
            for index, url in enumerate(urls)
        ]
    )


def _preflight(converter, trace_sink=None):
    return CandidatePreflight(
        api=_Api(),
        extractor=_LocalOk(),
        working_history=set(),
        sidecar={},
        sidecar_lock=threading.Lock(),
        converter_factory=lambda: converter,
        url_trace_sink=trace_sink,
    )


def test_same_link_in_many_emails_is_fetched_once_and_the_failure_is_reused():
    gate = threading.Event()

    class SlowFailingConverter:
        calls = 0

        def process_invoice_links(self, *_args, **_kwargs):
            type(self).calls += 1
            gate.wait(timeout=2)
            return [{"status": "failed", "reason_code": "URL_AUTH_WALL_DETECTED"}]

    candidates = _url_candidates(["https://www.12306.cn/index/"] * 5)
    preflight = _preflight(SlowFailingConverter())

    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(preflight, candidate) for candidate in candidates]
        gate.set()
        outcomes = [future.result(timeout=5) for future in futures]

    assert SlowFailingConverter.calls == 1
    assert {(item.status, item.reason_code) for item in outcomes} == {
        ("retained", "URL_AUTH_WALL_DETECTED")
    }
    assert [item.candidate.identity for item in outcomes] == [c.identity for c in candidates]


def test_same_invoice_link_in_two_emails_archives_once(tmp_path):
    recovered = tmp_path / "invoice.pdf"
    recovered.write_bytes(b"%PDF-1.4\ninvoice")

    class Converter:
        calls = 0

        def process_invoice_links(self, *_args, **_kwargs):
            type(self).calls += 1
            return [{"status": "downloaded", "pdf_path": str(recovered)}]

    first, second = _url_candidates(["https://cdn.example/a.pdf", "https://cdn.example/a.pdf"])
    preflight = _preflight(Converter())

    outcomes = [preflight(first), preflight(second)]

    assert Converter.calls == 1
    assert outcomes[0].status == "resolved"
    assert (outcomes[1].status, outcomes[1].reason_code) == ("duplicate", "URL_ALREADY_RECOVERED_IN_RUN")


def test_different_links_returning_identical_bytes_keep_only_the_first(tmp_path):
    payload = b"%PDF-1.4\nsame gateway error page"

    class Converter:
        def process_invoice_links(self, text_content, *_args, **_kwargs):
            path = tmp_path / f"{abs(hash(text_content))}.pdf"
            path.write_bytes(payload)
            return [{"status": "downloaded", "pdf_path": str(path)}]

    first, second = _url_candidates(["https://a.example/1.pdf", "https://b.example/2.pdf"])
    preflight = _preflight(Converter())

    outcomes = [preflight(first), preflight(second)]

    assert outcomes[0].status == "resolved"
    assert (outcomes[1].status, outcomes[1].reason_code) == ("duplicate", "URL_CONTENT_DUPLICATE_IN_RUN")


def test_explicit_retry_refetches_a_link_whose_first_attempt_failed(tmp_path):
    recovered = tmp_path / "invoice.pdf"
    recovered.write_bytes(b"%PDF-1.4\ninvoice")

    class FlakyConverter:
        calls = 0

        def process_invoice_links(self, *_args, **_kwargs):
            type(self).calls += 1
            if type(self).calls == 1:
                return [{"status": "failed", "reason_code": "URL_RECOVERY_DEADLINE_EXCEEDED"}]
            return [{"status": "downloaded", "pdf_path": str(recovered)}]

    (candidate,) = _url_candidates(["https://nnfp.jss.com.cn/abc"])
    pipeline = ExtractionPipeline(
        local_parser=_preflight(FlakyConverter()),
        remote_extractor=lambda _candidate: pytest.fail("local parse resolves"),
    )

    first = pipeline.resolve_one(candidate)
    (retried,) = pipeline.retry_current_run_failures([candidate])

    assert first.reason_code == "URL_RECOVERY_DEADLINE_EXCEEDED"
    assert retried.status == "resolved"
    assert FlakyConverter.calls == 2


def test_url_triage_verdict_and_timing_survive_the_debug_trace_flush(tmp_path):
    trace_path = tmp_path / "debug_trace.jsonl"
    store = _FallbackDocumentTraceStore(output_path=str(trace_path))
    recovery, _transport, _browser = _recovery(tmp_path)
    (candidate,) = _url_candidates(["https://survey.medallia.com/?abc"])
    store.start_document(
        source_filename="",
        source_path=candidate.source_path,
        document_id=candidate.identity.document_id,
        persistence_is_url=True,
    )
    preflight = _preflight(
        recovery,
        trace_sink=lambda document_id, payload: store.set_fields(document_id, url_triage=payload),
    )

    preflight(candidate)
    store.flush()

    (row,) = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    triage = row["url_triage"]
    assert triage["host_class"] == "noise"
    assert triage["route"] == "noise"
    assert triage["verdict"] == "skipped"
    assert triage["reason_code"] == "URL_NOISE_HOST_SKIPPED"
    assert triage["dedupe"] == "leader"
    assert isinstance(triage["elapsed_ms"], float)
    assert triage["target_host"] == "survey.medallia.com"
    assert "url_key_hash" in triage and "?abc" not in json.dumps(row)


class _FakePage:
    def __init__(self, body_text):
        self.body_text = body_text
        self.rendered = []
        self.closed = False

    def locator(self, _selector):
        return SimpleNamespace(inner_text=lambda timeout: self.body_text)

    def title(self):
        return ""

    def pdf(self, path, **_kwargs):
        Path(path).write_bytes(b"%PDF-1.4\n" + b"0" * 2048)
        self.rendered.append(path)

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True


def _generic_page_run(monkeypatch, tmp_path, url, *, landed_url, body_text, visual=True, status=200):
    import pdf_converter

    page = _FakePage(body_text)
    converter = PDFConverter(staging_dir=str(tmp_path), url_policy=_policy())
    context = SimpleNamespace(new_page=lambda: page)
    browser = SimpleNamespace(close=lambda: None)

    class _Playwright:
        def __enter__(self):
            return object()

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(pdf_converter, "sync_playwright", _Playwright)
    monkeypatch.setattr(converter, "_require_playwright", lambda: None)
    monkeypatch.setattr(converter, "_launch_chromium_browser", lambda *_args: browser)
    monkeypatch.setattr(converter, "_new_browser_context", lambda _browser: context)
    monkeypatch.setattr(converter, "_attach_browser_response_guard", lambda _page: None)
    monkeypatch.setattr(converter, "_goto_public_page", lambda *_args: SimpleNamespace(status=status))
    monkeypatch.setattr(converter, "_browser_page_url", lambda _page: landed_url)
    monkeypatch.setattr(converter, "_ensure_browser_page_secure", lambda _page: None)
    monkeypatch.setattr(converter, "_page_has_visual_content", lambda _page: visual)
    (result,) = converter.process_invoice_links(url, "subject", "mail-1", return_metadata=True)
    return result, page


INVOICE_PAGE_TEXT = "电子发票 发票号码 26372000002439975871 价税合计 128.00 销售方 某某餐饮有限公司"


def test_platform_page_is_still_rendered_to_pdf(monkeypatch, tmp_path):
    result, page = _generic_page_run(
        monkeypatch,
        tmp_path,
        "https://www.51fapiao.cn/s/abc",
        landed_url="https://www.51fapiao.cn/invoice/view",
        body_text=INVOICE_PAGE_TEXT,
    )

    assert (result["status"], result["download_mode"]) == ("downloaded", "page_pdf")
    assert len(page.rendered) == 1


def test_non_platform_page_is_never_rendered_to_pdf(monkeypatch, tmp_path):
    result, page = _generic_page_run(
        monkeypatch,
        tmp_path,
        "https://brand.example/r/abc",
        landed_url="https://brand.example/landing",
        body_text=INVOICE_PAGE_TEXT,
    )

    assert (result["status"], result["reason_code"]) == ("skipped", "URL_PAGE_PDF_DISABLED_FOR_NON_PLATFORM")
    assert page.rendered == []


@pytest.mark.parametrize(
    ("body_text", "visual", "status", "reason"),
    [
        ("无法跳转到所请求的网页", True, 200, "URL_GATEWAY_ERROR_PAGE_SKIPPED"),
        ("upstream", True, 502, "URL_GATEWAY_ERROR_PAGE_SKIPPED"),
        ("  \n ", False, 200, "URL_BLANK_PAGE_SKIPPED"),
    ],
)
def test_gateway_error_and_blank_pages_do_not_become_review_documents(
    monkeypatch, tmp_path, body_text, visual, status, reason
):
    result, page = _generic_page_run(
        monkeypatch,
        tmp_path,
        "https://brand.example/r/abc",
        landed_url="https://brand.example/r/abc",
        body_text=body_text,
        visual=visual,
        status=status,
    )

    assert (result["status"], result["reason_code"]) == ("skipped", reason)
    assert page.rendered == []


@pytest.mark.parametrize(
    ("body_text", "visual", "status"),
    [("upstream", True, 502), ("  \n ", False, 200)],
)
def test_platform_error_or_blank_page_is_still_shown_for_review_not_silently_retained(
    monkeypatch, tmp_path, body_text, visual, status
):
    result, page = _generic_page_run(
        monkeypatch,
        tmp_path,
        "https://www.51fapiao.cn/s/abc",
        landed_url="https://www.51fapiao.cn/s/abc",
        body_text=body_text,
        visual=visual,
        status=status,
    )

    assert result["status"] == "downloaded"
    assert len(page.rendered) == 1


def test_short_platform_page_with_an_invoice_image_is_still_rendered(monkeypatch, tmp_path):
    result, page = _generic_page_run(
        monkeypatch,
        tmp_path,
        "https://www.51fapiao.cn/s/abc",
        landed_url="https://www.51fapiao.cn/s/abc",
        body_text="",
        visual=True,
    )

    assert result["status"] == "downloaded"
    assert len(page.rendered) == 1


def test_wrapped_platform_link_that_fails_stays_unresolved_like_a_provider_link(tmp_path):
    browser = RecordingBrowser({"status": "failed", "reason_code": "URL_RECOVERY_DEADLINE_EXCEEDED"})
    recovery, _transport, _browser = _recovery(tmp_path, browser=browser)
    wrapped = "https://urldefense.proofpoint.com/v2/url?u=https-3A__nnfp.jss.com.cn_abcdefgh12&d=Dw&c=x"
    (candidate,) = _url_candidates([wrapped])

    outcome = _preflight(recovery)(candidate)

    assert (outcome.status, outcome.reason_code) == ("unresolved", "URL_RECOVERY_DEADLINE_EXCEEDED")
    assert outcome.candidate.identity == candidate.identity
    assert outcome.candidate.to_legacy()["provider_family"] == "nuonuo_scan_invoice"


def test_links_retained_at_the_entry_gate_still_leave_a_triage_trace(tmp_path):
    from email_fetcher import _build_link_candidate_decision

    trace_path = tmp_path / "debug_trace.jsonl"
    store = _FallbackDocumentTraceStore(output_path=str(trace_path))
    url = "https://survey.medallia.com/?abc"
    decision = _build_link_candidate_decision(
        url, "Take our survey", tier=1, sender_addr="", subject="电子发票", body_text="下载发票"
    )
    (candidate,) = CandidatePipeline().collect(
        [{**decision, "filepath": url, "email_id": "mail-1", "is_url": True}]
    )
    store.start_document(
        source_filename="",
        source_path=candidate.source_path,
        document_id=candidate.identity.document_id,
        persistence_is_url=True,
    )
    recovery, transport, browser = _recovery(tmp_path)
    preflight = _preflight(
        recovery,
        trace_sink=lambda document_id, payload: store.set_fields(document_id, url_triage=payload),
    )

    outcome = preflight(candidate)
    store.flush()

    assert (outcome.status, outcome.reason_code) == ("retained", "B_URL_NOISE_HOST_RETAINED")
    assert transport.requested == [] and browser.calls == []
    (row,) = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    assert row["url_triage"] == {
        "host_class": "noise",
        "rule": "host:survey",
        "route": "prefilter_retained",
        "verdict": "retained",
        "reason_code": "B_URL_NOISE_HOST_RETAINED",
        "elapsed_ms": 0.0,
    }


def test_worker_timing_breakdown_survives_into_the_persisted_url_trace(tmp_path):
    from url_trace_sanitizer import sanitize_url_trace_record

    timing = {"request_count": 5, "request_ms": 1500.0, "backoff_ms": 0.0, "worker_wall_ms": 2600.0}
    browser = RecordingBrowser(
        {"status": "downloaded", "pdf_path": str(tmp_path / "a.pdf"), "timing_ms": timing}
    )
    recovery, _transport, _browser = _recovery(tmp_path, browser=browser)

    result = _run(recovery, "https://fpkj.vpiaotong.com/tp/abc")
    persisted = sanitize_url_trace_record(
        {"document_id": "d", "source_path": "https://fpkj.vpiaotong.com/tp/abc", "url_triage": result["url_triage"]}
    )

    assert persisted["url_triage"]["timing"] == timing


def test_provider_recovery_that_runs_out_of_budget_stays_eligible_for_the_batch_retry(tmp_path):
    import time

    from app_api import PROVIDER_URL_RETRY_REASON_CODES

    class HangingTransport:
        def request(self, _session, _method, _target, **kwargs):
            time.sleep(kwargs["timeout"])
            raise OSError("connect timed out")

    url = "https://eicore-invoice-25.s3.cn-north-1.jdcloud-oss.com/digital-invoice/a.pdf"
    converter = PDFConverter(
        staging_dir=str(tmp_path),
        url_policy=_policy(),
        pinned_transport=HangingTransport(),
        deadline=time.monotonic() + 1.0,
    )
    [candidate] = CandidatePipeline().collect(
        [
            {
                "filepath": url,
                "source_url": url,
                "email_id": "mail-1",
                "is_url": True,
                "provider_family": "jdcloud_direct_invoice",
            }
        ]
    )

    outcome = _preflight(converter)(candidate)

    assert outcome.status == "unresolved"
    assert outcome.reason_code == "URL_RECOVERY_DEADLINE_EXCEEDED"
    assert outcome.reason_code in PROVIDER_URL_RETRY_REASON_CODES
