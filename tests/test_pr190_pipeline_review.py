import threading

from candidate_pipeline import CandidatePipeline, CandidatePreflight


class _Api:
    def _append_log(self, *_args):
        return None

    def _url_candidate_label(self, _legacy):
        return "URL"


def _url_candidates(urls):
    return CandidatePipeline().collect(
        [
            {"filepath": url, "source_url": url, "email_id": f"mail-{index}", "is_url": True}
            for index, url in enumerate(urls)
        ]
    )


def _preflight(converter, extractor=None):
    return CandidatePreflight(
        api=_Api(),
        extractor=extractor,
        working_history=set(),
        sidecar={},
        sidecar_lock=threading.Lock(),
        converter_factory=lambda: converter,
    )


def test_unreadable_recovered_file_is_reused_as_a_failure_by_the_same_link(tmp_path):
    class Converter:
        def process_invoice_links(self, *_args, **_kwargs):
            return [{"status": "downloaded", "pdf_path": str(tmp_path / "gone.pdf")}]

    first, second = _url_candidates(["https://cdn.example/a.pdf"] * 2)
    preflight = _preflight(Converter())

    outcomes = [preflight(first), preflight(second)]

    assert [(item.status, item.reason_code) for item in outcomes] == [
        ("retained", "URL_DOWNLOAD_FAILED"),
        ("retained", "URL_DOWNLOAD_FAILED"),
    ]


def test_unreadable_file_from_a_discovered_platform_stays_retryable(tmp_path):
    class Converter:
        def process_invoice_links(self, *_args, **_kwargs):
            return [
                {
                    "status": "downloaded",
                    "pdf_path": str(tmp_path / "gone.pdf"),
                    "provider_family": "nuonuo_scan_invoice",
                }
            ]

    (link,) = _url_candidates(["https://wrap.example/r/abc"])

    outcome = _preflight(Converter())(link)

    assert (outcome.status, outcome.reason_code) == ("unresolved", "URL_DOWNLOAD_FAILED")


def _probe_recovery(tmp_path, transport, clock):
    from types import SimpleNamespace

    from url_triage import TriagedUrlRecovery

    policy = SimpleNamespace(
        validate=lambda url: SimpleNamespace(url=url),
        resolve_redirect=lambda target, location: SimpleNamespace(url=location),
    )
    converter = SimpleNamespace(url_policy=policy, pinned_transport=transport)
    return TriagedUrlRecovery(
        None, staging_dir=tmp_path, converter_factory=lambda: converter, now=clock
    )


def test_probe_hop_timeout_is_capped_by_the_remaining_total_budget(tmp_path):
    from types import SimpleNamespace

    import url_triage

    clock = [0.0]
    timeouts = []

    class Transport:
        def request(self, _session, _method, target, **kwargs):
            timeouts.append(kwargs["timeout"])
            clock[0] = url_triage.PROBE_TOTAL_SECONDS - 1.0
            return SimpleNamespace(
                status_code=302, headers={"Location": f"{target.url}/next"}, content=b""
            )

    recovery = _probe_recovery(tmp_path, Transport(), lambda: clock[0])

    try:
        recovery._follow(recovery._converter_factory(), "https://wrap.example/a")
    except Exception:
        pass

    assert timeouts[0] == url_triage.PROBE_TIMEOUT_SECONDS
    assert all(timeout <= 1.0 for timeout in timeouts[1:]) and len(timeouts) >= 2


def test_probe_body_read_stops_at_the_total_deadline():
    import pytest

    from pinned_http import PinnedHttpError, PinnedHttpTransport

    clock = [0.0]

    class DrippingBody:
        headers = {}
        reads = 0

        def _chunk(self, *_args, **_kwargs):
            self.reads += 1
            clock[0] += 1.0
            return b"x"

        read = read1 = _chunk

    body = DrippingBody()
    with pytest.raises(PinnedHttpError):
        PinnedHttpTransport._buffer_response(
            body, 1024 * 1024, True, expired=lambda: clock[0] > 15.0
        )
    assert body.reads <= 16


class _QuotaError(RuntimeError):
    http_status = 402


class _HeldExecutor:
    """提交的任务先挂起，由测试决定执行顺序。"""

    def __init__(self):
        self.jobs = []

    def submit(self, fn, *args):
        from concurrent.futures import Future

        future = Future()
        self.jobs.append((future, fn, args))
        return future

    def run_next(self):
        future, fn, args = self.jobs.pop(0)
        future.set_result(fn(*args))

    def shutdown(self, wait=True):
        while self.jobs:
            self.run_next()


def test_candidate_dispatched_before_the_breaker_trips_does_not_call_the_model():
    from extraction_pipeline import ExtractionPipeline

    first, second = CandidatePipeline().collect(
        [
            {"filepath": f"C:/mail/{name}.pdf", "email_id": "m1", "filename": f"{name}.pdf"}
            for name in ("a", "b")
        ]
    )
    called = []

    def remote(candidate):
        called.append(candidate.sequence)
        raise _QuotaError("quota")

    outcomes = {}
    pipeline = ExtractionPipeline(
        local_parser=lambda _candidate: None, remote_extractor=remote, max_workers=2
    )
    stream = pipeline.stream(lambda outcome, tag: outcomes.__setitem__(tag, outcome))
    stream._executor = executor = _HeldExecutor()
    stream.feed(first, 0)
    stream.feed(second, 1)

    assert len(executor.jobs) == 2
    executor.run_next()
    executor.run_next()
    stream.close()

    assert called == [first.sequence]
    assert outcomes[1].status == "quota_exhausted"


def test_candidate_stopped_by_the_breaker_is_traced_as_not_run():
    from extraction_pipeline import ExtractionPipeline

    first, second = CandidatePipeline().collect(
        [
            {"filepath": f"C:/mail/{name}.pdf", "email_id": "m1", "filename": f"{name}.pdf"}
            for name in ("a", "b")
        ]
    )
    traces = {}

    def remote(_candidate):
        raise _QuotaError("quota")

    pipeline = ExtractionPipeline(
        local_parser=lambda _candidate: None,
        remote_extractor=remote,
        max_workers=2,
        trace_sink=lambda row: traces.__setitem__(row["sequence"], row),
    )
    stream = pipeline.stream(lambda _outcome, _tag: None)
    stream._executor = executor = _HeldExecutor()
    stream.feed(first, 0)
    stream.feed(second, 1)
    executor.run_next()
    executor.run_next()
    stream.close()

    assert traces[first.sequence]["route"] == "remote"
    assert (traces[second.sequence]["route"], traces[second.sequence]["remote_ms"]) == ("not_run", None)


def test_provider_links_expecting_different_invoices_are_not_merged_by_identical_bytes(tmp_path):
    from types import SimpleNamespace

    payload = b"%PDF-1.4\ninvoice Y"

    class Converter:
        def process_invoice_links(self, text_content, *_args, **_kwargs):
            path = tmp_path / f"{abs(hash(text_content))}.pdf"
            path.write_bytes(payload)
            return [{"status": "downloaded", "pdf_path": str(path)}]

    class LocalOk:
        def probe_local_only(self, *_args, **_kwargs):
            return SimpleNamespace(
                status="resolved", result={"is_invoice": True}, engine="local", reason_code="LOCAL"
            )

    link_a, link_b = CandidatePipeline().collect(
        [
            {
                "filepath": url,
                "source_url": url,
                "email_id": f"mail-{index}",
                "is_url": True,
                "provider_family": "nuonuo",
                "provider_expected_fields": {"invoice_number": number},
            }
            for index, (url, number) in enumerate(
                [
                    ("https://nnfp.jss.com.cn/x", "11111111111111111111"),
                    ("https://nnfp.jss.com.cn/y", "22222222222222222222"),
                ]
            )
        ]
    )
    preflight = _preflight(Converter(), extractor=LocalOk())

    outcomes = [preflight(link_a), preflight(link_b)]

    assert [item.status for item in outcomes] == ["resolved", "resolved"]


def test_same_number_links_returning_different_invoices_are_both_kept(tmp_path):
    from types import SimpleNamespace

    class Converter:
        def process_invoice_links(self, text_content, *_args, **_kwargs):
            path = tmp_path / f"{abs(hash(text_content))}.pdf"
            path.write_bytes(b"%PDF-1.4\ninvoice code " + text_content.encode())
            return [{"status": "downloaded", "pdf_path": str(path)}]

    class LocalOk:
        def probe_local_only(self, *_args, **_kwargs):
            return SimpleNamespace(
                status="resolved", result={"is_invoice": True}, engine="local", reason_code="LOCAL"
            )

    link_a, link_b = CandidatePipeline().collect(
        [
            {
                "filepath": url,
                "source_url": url,
                "email_id": f"mail-{index}",
                "is_url": True,
                "provider_family": "nuonuo",
                "provider_expected_fields": {"invoice_number": "12345678"},
            }
            for index, url in enumerate(["https://nnfp.jss.com.cn/x", "https://nnfp.jss.com.cn/y"])
        ]
    )
    preflight = _preflight(Converter(), extractor=LocalOk())

    outcomes = [preflight(link_a), preflight(link_b)]

    assert [item.status for item in outcomes] == ["resolved", "resolved"]


def test_proofpoint_v1_target_is_percent_decoded_once():
    from url_classifier import decode_wrapper_target

    wrapped = (
        "https://urldefense.proofpoint.com/v1/url?"
        "u=https://cdn.example/a.pdf%3FSignature%3Dab%252Fcd%2526ef&k=x"
    )

    assert decode_wrapper_target(wrapped, "proofpoint") == (
        "https://cdn.example/a.pdf?Signature=ab%2Fcd%26ef"
    )


def test_proofpoint_v3_single_slash_scheme_is_restored():
    from url_classifier import decode_wrapper_target

    wrapped = "https://urldefense.com/v3/__https:/nnfp.jss.com.cn/abc__;!!ABC$"

    assert decode_wrapper_target(wrapped, "proofpoint") == "https://nnfp.jss.com.cn/abc"


def test_dedupe_key_keeps_credentials_apart_from_the_plain_link():
    from url_classifier import normalize_url_key

    assert normalize_url_key("https://user:pw@cdn.example/a.pdf") != normalize_url_key(
        "https://cdn.example/a.pdf"
    )
    assert normalize_url_key("HTTPS://CDN.example:443/a.pdf") == normalize_url_key(
        "https://cdn.example/a.pdf"
    )


def test_refused_imap_socket_is_reported_as_a_connection_error(monkeypatch):
    import imaplib

    from app_api import InvoiceAppAPI

    def refuse(*_args, **_kwargs):
        raise ConnectionRefusedError()

    monkeypatch.setattr(imaplib, "IMAP4_SSL", refuse)
    api = InvoiceAppAPI()

    assert api.test_email_auth("a@qq.com", "fake-secret")["code"] == "error"
    assert api.test_connection("a@qq.com", "fake-secret", "valid-local-key")["code"] == "error"


def test_open_ended_scan_logs_today_as_the_end_date(tmp_path):
    from datetime import datetime
    from types import SimpleNamespace

    from app_api import InvoiceAppAPI
    from run_coordinator import RunRequest

    api = InvoiceAppAPI()
    request = RunRequest(
        "open-ended", "2026-06-01", "", str(tmp_path), "", "account", "qq", run_root=str(tmp_path)
    )
    deps = api._build_run_dependencies(
        request, email_address="a@qq.com", auth_code="x", api_key="y"
    )

    deps.scan(SimpleNamespace(fetch_emails_by_date=lambda **_kwargs: []), request)

    today = datetime.now().strftime("%Y-%m-%d")
    assert any(f"2026-06-01 至 {today}" in entry["msg"] for entry in api.logs)
    assert api._raw_date_range_display == f"2026-06-01 -> {today}"


def _recover_on_a_page_whose_requests_land_while_settling(tmp_path, monkeypatch, first_response, follow_ups):
    """goto 发出一个请求，响应在页面等待时到达；follow_ups[url] 是读该地址的响应时新发请求的响应。"""
    from contextlib import contextmanager
    from types import SimpleNamespace

    import pdf_converter
    from pdf_converter import PDFConverter

    converter = PDFConverter(staging_dir=str(tmp_path))

    class Page:
        def __init__(self):
            self.handlers = {}
            self.landing = []

        def start_request(self, response):
            converter._browser_inflight[id(self)] = converter._browser_inflight.get(id(self), 0) + 1
            self.landing.append(response)

        def on(self, event, callback):
            self.handlers[event] = callback

        def title(self):
            return ""

        def wait_for_timeout(self, _ms):
            landing, self.landing = self.landing, []
            converter._browser_inflight[id(self)] = 0
            for response in landing:
                self.handlers["response"](response)

        def close(self):
            return None

        def is_closed(self):
            return False

    page = Page()

    def goto(target_page, _url):
        target_page.start_request(first_response)
        return True

    def capture(response, *_args):
        captured.append(response)
        if response.url in follow_ups:
            page.start_request(follow_ups[response.url])
        return None

    @contextmanager
    def playwright():
        yield object()

    captured = []
    monkeypatch.setattr(pdf_converter, "sync_playwright", playwright)
    monkeypatch.setattr(converter, "_require_playwright", lambda: None)
    monkeypatch.setattr(converter, "_launch_chromium_browser", lambda *_args: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(
        converter,
        "_new_browser_context",
        lambda _browser: SimpleNamespace(new_page=lambda: page, close=lambda: None),
    )
    monkeypatch.setattr(converter, "_probe_direct_invoice_artifact", lambda *_args: ([], []))
    monkeypatch.setattr(
        converter, "_probe_direct_invoice_artifact_with_retry", lambda *_args: ([], [])
    )
    monkeypatch.setattr(converter, "_goto_provider_page", goto)
    monkeypatch.setattr(converter, "_browser_page_url", lambda _page: "https://fp.bwjf.cn/u/abc")
    monkeypatch.setattr(converter, "_read_body_text", lambda _page: "")
    monkeypatch.setattr(converter, "_validated_dom_urls", lambda *_args: [])
    monkeypatch.setattr(converter, "_validate_browser_response", lambda _response: None)
    monkeypatch.setattr(converter, "_browser_effective_response_url", lambda response: response.url)
    monkeypatch.setattr(converter, "_ensure_browser_page_secure", lambda _page: None)
    monkeypatch.setattr(converter, "_capture_direct_invoice_response_artifact", capture)

    converter._recover_direct_invoice_group(
        ["https://fp.bwjf.cn/u/abc"],
        "subject",
        "1",
        str(tmp_path / "1"),
        {"provider_family": "bwjf_signed_invoice"},
    )
    return captured


def test_response_arriving_while_the_page_settles_reaches_artifact_selection(tmp_path, monkeypatch):
    from types import SimpleNamespace

    late_response = SimpleNamespace(url="https://fp.bwjf.cn/late.pdf", status=200, headers={})

    captured = _recover_on_a_page_whose_requests_land_while_settling(
        tmp_path, monkeypatch, late_response, {}
    )

    assert captured == [late_response]


def test_response_to_a_request_started_while_reading_a_body_reaches_artifact_selection(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    first = SimpleNamespace(url="https://fp.bwjf.cn/view", status=200, headers={})
    second = SimpleNamespace(url="https://fp.bwjf.cn/invoice.pdf", status=200, headers={})

    captured = _recover_on_a_page_whose_requests_land_while_settling(
        tmp_path, monkeypatch, first, {first.url: second}
    )

    assert captured == [first, second]


def test_direct_invoice_file_is_kept_even_with_a_view_in_browser_anchor():
    from url_classifier import DIRECT_FILE, classify_url

    verdict = classify_url("https://files.example.com/inv/123.pdf", "在浏览器中查看发票")

    assert verdict.host_class == DIRECT_FILE


def test_link_tail_starts_from_the_current_work_instead_of_jumping_ahead():
    from run_progress import WORK_END, PipelineProgress

    snapshots = []
    progress = PipelineProgress(1, publish=snapshots.append)
    progress.email_downloaded("m1")
    progress.email_planned("m1", documents=0, urls=10)
    before = snapshots[-1].percent

    progress.waiting_on_links(5.0)

    assert before < snapshots[-1].percent < WORK_END


def test_tax_platform_direct_download_requires_https_on_the_platform_port():
    from provider_direct_invoice import infer_direct_invoice_family

    path = "/kpfw/fpjfzz/v1/exportDzfpwjEwm?Wjgs=PDF&Fphm=1"

    assert infer_direct_invoice_family(f"https://dppt.beijing.chinatax.gov.cn:8443{path}") == (
        "chinatax_direct_invoice"
    )
    assert infer_direct_invoice_family(f"http://dppt.beijing.chinatax.gov.cn:8443{path}") == ""
    assert infer_direct_invoice_family(f"https://dppt.beijing.chinatax.gov.cn{path}") == ""


def test_link_with_a_malformed_port_has_no_platform_family():
    from provider_direct_invoice import infer_direct_invoice_family

    path = "/kpfw/fpjfzz/v1/exportDzfpwjEwm?Wjgs=PDF&Fphm=1"

    assert infer_direct_invoice_family(f"https://dppt.beijing.chinatax.gov.cn:84x3{path}") == ""
    assert infer_direct_invoice_family("https://sdapi.fpyun.com.cn:99999/invoice/qd/download/getInvoiceFile") == ""


def test_deadline_aware_body_read_returns_a_small_gzip_body_intact():
    import gzip
    from io import BytesIO

    from urllib3.response import HTTPResponse

    from pinned_http import PinnedHttpTransport

    body = b"%PDF-1.4\n" + b"invoice " * 20000
    raw = HTTPResponse(
        body=BytesIO(gzip.compress(body)),
        headers={"Content-Encoding": "gzip"},
        status=200,
        preload_content=False,
        decode_content=True,
    )

    assert PinnedHttpTransport._buffer_response(raw, 1024 * 1024, True, expired=lambda: False) == body


def test_cancellation_notice_from_an_earlier_run_does_not_move_next_runs_hotel_invoice(tmp_path, monkeypatch):
    from app_api import InvoiceAppAPI
    from invoice_extractor import InvoiceExtractor

    api = InvoiceAppAPI()
    output = tmp_path / "output"
    hotel = output / "住宿发票" / "张三_酒店住宿发票.pdf"
    hotel.parent.mkdir(parents=True)
    hotel.write_bytes(b"%PDF-1.4\nhotel")
    monkeypatch.setattr(api, "_output_state_dir", lambda _path: str(tmp_path / "state"))
    api._cwt_cancellation_registry = [
        {"file_name": "酒店预定取消知会-张三-20260601入住-上海.pdf", "manual_check_path": ""}
    ]

    extractor = InvoiceExtractor(api_key="", output_dir=str(output))
    session = api._create_processing_pipeline_session([], "", str(output), _extractor=extractor)
    try:
        moved = api._cwt_cancellation_matching(str(output))
    finally:
        session.close()

    assert moved == {}
    assert hotel.exists()
