"""按 host_class 分流执行 URL 恢复。

- platform 与已识别的 provider：交给浏览器子进程客户端（现有平台恢复路径）。
- direct_file：进程内 HTTP 下载，不启动浏览器。
- wrapper / unknown：一次带体积上限的 GET，手动跟随重定向，只看最终域名和
  Content-Type。落到发票平台就转平台路径，返回 PDF/XML/ZIP 就直接用这次的
  响应体，OFD 不支持直连，其余留档。不加载子资源。
- noise：不发请求，直接留档。

每一跳都经过 PublicUrlPolicy（公网地址、端口白名单）和 PinnedHttpTransport
（DNS 固定），与浏览器路径的安全约束一致。
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from pathlib import Path

from url_classifier import DIRECT_FILE, NOISE, PLATFORM, classify_url, url_hostname


PROBE_TIMEOUT_SECONDS = 6.0
PROBE_TOTAL_SECONDS = 15.0
PROBE_MAX_REDIRECTS = 6
PROBE_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
PROBE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    )
}

# Content-Type 与文件名后缀到文件类型的映射。HTML、xhtml+xml 一律不算文件。
CONTENT_TYPE_KINDS = (
    ("application/pdf", "pdf"),
    ("application/x-pdf", "pdf"),
    ("application/ofd", "ofd"),
    ("application/zip", "zip"),
    ("application/x-zip-compressed", "zip"),
    ("application/xml", "xml"),
    ("text/xml", "xml"),
)
FILENAME_KINDS = ((".pdf", "pdf"), (".ofd", "ofd"), (".xml", "xml"), (".zip", "zip"))
_FILENAME_PATTERN = re.compile(r"filename\*?=(?:utf-8'')?\"?([^\";]+)", re.IGNORECASE)


def response_file_kind(content_type: str, content_disposition: str, payload: bytes) -> str:
    media = str(content_type or "").split(";", 1)[0].strip().lower()
    for prefix, kind in CONTENT_TYPE_KINDS:
        if media == prefix:
            return kind
    match = _FILENAME_PATTERN.search(str(content_disposition or ""))
    if match:
        name = match.group(1).strip().lower()
        for suffix, kind in FILENAME_KINDS:
            if name.endswith(suffix):
                return kind
    if media in {"application/octet-stream", "binary/octet-stream", ""}:
        if payload.startswith(b"%PDF"):
            return "pdf"
        if payload.startswith(b"PK\x03\x04"):
            return "zip"
    return ""


def _sha_prefix(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


class TriagedUrlRecovery:
    """与 BoundedUrlRecoveryClient 同一个 process_invoice_links 契约。"""

    def __init__(self, browser_client, *, staging_dir, converter_factory=None, now=time.perf_counter):
        self._browser_client = browser_client
        self._staging_dir = Path(staging_dir).resolve()
        self._converter_factory = converter_factory or self._shared_converter
        self._now = now
        self._converter_lock = threading.Lock()
        self._converter = None

    def _shared_converter(self):
        # 整个运行共用一份：公共 DNS 校验缓存和连接池跨探测复用（冷解析实测约 1.4 秒）。
        with self._converter_lock:
            if self._converter is None:
                from pdf_converter import PDFConverter

                self._converter = PDFConverter(staging_dir=str(self._staging_dir))
            return self._converter

    def process_invoice_links(
        self,
        text_content,
        subject,
        email_id,
        return_metadata=False,
        candidate_info=None,
    ):
        info = dict(candidate_info or {})
        source_url = str(info.get("source_url") or text_content or "").strip()
        started = self._now()
        verdict = classify_url(source_url, info.get("anchor_text", ""), info.get("sender", ""))
        triage = {
            "host_class": verdict.host_class,
            "rule": verdict.rule,
            "wrapped_by": verdict.wrapped_by,
            "target_host": url_hostname(verdict.target_url),
        }
        provider_family = str(info.get("provider_family") or "").strip()
        if provider_family:
            triage["route"] = "provider"
            result = self._run_browser(source_url, source_url, subject, email_id, info)
        elif verdict.host_class == PLATFORM:
            triage["route"] = "platform"
            result = self._run_browser(verdict.target_url, source_url, subject, email_id, info)
        elif verdict.host_class == NOISE:
            triage["route"] = "noise"
            result = self._skipped(source_url, "URL_NOISE_HOST_SKIPPED")
        else:
            triage["route"] = "direct_file" if verdict.host_class == DIRECT_FILE else "http_probe"
            result = self._probe_and_route(verdict.target_url, source_url, subject, email_id, info, triage)
        triage["elapsed_ms"] = round((self._now() - started) * 1000.0, 1)
        triage["verdict"] = str(result.get("status") or "")
        timing = {
            key: value
            for key, value in dict(result.get("timing_ms") or {}).items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }
        if timing:
            triage["timing"] = timing
        result["url_triage"] = triage
        if return_metadata:
            return [result]
        return [result["pdf_path"]] if result.get("pdf_path") else []

    def _run_browser(self, url, source_url, subject, email_id, info):
        browser_info = dict(info)
        if url != source_url:
            browser_info.update(
                {
                    "source_url": url,
                    "provider_family": _provider_family_for(url),
                    "provider_candidate_urls": [],
                    "provider_expected_fields": {},
                }
            )
        browser_info["url_host_class"] = PLATFORM
        results = self._browser_client.process_invoice_links(
            url,
            subject,
            email_id,
            return_metadata=True,
            candidate_info=browser_info,
        )
        if not results:
            return self._failed(url, "URL_DOWNLOAD_FAILED")
        result = dict(results[0] or {})
        if browser_info.get("provider_family") and not result.get("provider_family"):
            result["provider_family"] = browser_info["provider_family"]
        return result

    def _probe_and_route(self, url, source_url, subject, email_id, info, triage):
        converter = self._converter_factory()
        try:
            hop = self._follow(converter, url)
        except Exception as exc:
            from url_security import PublicUrlPolicyError

            reason = (
                "URL_POLICY_REJECTED"
                if isinstance(exc, PublicUrlPolicyError)
                else "URL_TRIAGE_PROBE_FAILED"
            )
            return self._failed(source_url, reason)
        triage["final_host"] = url_hostname(hop["url"])
        triage["final_host_class"] = hop["host_class"]
        triage["status_code"] = hop.get("status_code", 0)
        if hop["host_class"] == PLATFORM:
            triage["route"] = "http_probe_to_platform"
            return self._run_browser(hop["url"], source_url, subject, email_id, info)
        if hop["host_class"] == NOISE:
            triage["route"] = "http_probe_to_noise"
            return self._skipped(source_url, "URL_NOISE_HOST_SKIPPED")
        if hop["kind"] == "ofd":
            return self._failed(source_url, "URL_DIRECT_FILE_OFD_UNSUPPORTED")
        if hop["kind"]:
            triage["route"] = "http_probe_file"
            return self._store_file(converter, hop, source_url, email_id)
        if not 200 <= int(hop.get("status_code") or 0) < 300:
            return self._skipped(source_url, "URL_TRIAGE_HTTP_ERROR")
        return self._skipped(source_url, "URL_TRIAGE_NOT_INVOICE_TARGET")

    def _follow(self, converter, url):
        import requests

        policy = converter.url_policy
        transport = converter.pinned_transport
        deadline = self._now() + PROBE_TOTAL_SECONDS
        target = policy.validate(url)
        with requests.Session() as session:
            for redirect_count in range(PROBE_MAX_REDIRECTS + 1):
                remaining = deadline - self._now()
                if remaining <= 0:
                    raise TimeoutError("probe deadline exceeded")
                verdict = classify_url(target.url)
                if redirect_count and verdict.host_class in (PLATFORM, NOISE):
                    return {"url": verdict.target_url, "host_class": verdict.host_class, "kind": ""}
                if redirect_count and verdict.unwrapped:
                    target = policy.validate(verdict.target_url)
                    continue
                response = transport.request(
                    session,
                    "GET",
                    target,
                    headers=PROBE_HEADERS,
                    timeout=min(PROBE_TIMEOUT_SECONDS, remaining),
                    max_response_bytes=PROBE_MAX_RESPONSE_BYTES,
                    expired=lambda: self._now() > deadline,
                )
                status = int(getattr(response, "status_code", 0) or 0)
                headers = getattr(response, "headers", {}) or {}
                location = str(headers.get("Location", "") or "").strip()
                if status in REDIRECT_STATUSES and location:
                    target = policy.resolve_redirect(target, location)
                    continue
                payload = bytes(getattr(response, "content", b"") or b"")
                kind = ""
                if 200 <= status < 300:
                    kind = response_file_kind(
                        headers.get("Content-Type", ""),
                        headers.get("Content-Disposition", ""),
                        payload,
                    )
                return {
                    "url": target.url,
                    "host_class": classify_url(target.url).host_class,
                    "kind": kind,
                    "payload": payload if kind else b"",
                    "status_code": status,
                }
        raise RuntimeError("too many redirects")

    def _store_file(self, converter, hop, source_url, email_id):
        job_dir = self._staging_dir / "u" / f"t_{_sha_prefix(source_url)}"
        os.makedirs(job_dir, exist_ok=True)
        kind = "archive" if hop["kind"] == "zip" else hop["kind"]
        artifacts = converter._direct_invoice_artifacts_from_payload(
            hop["payload"],
            kind,
            str(job_dir / f"{_sha_prefix(str(email_id))}_direct"),
            source_url,
            hop["url"],
            "http_direct_file",
        )
        selected, reason = converter._select_direct_invoice_recovery_result(artifacts, {})
        if not selected or selected.get("kind") not in {"pdf", "xml"}:
            return self._failed(source_url, f"URL_DIRECT_FILE_{str(reason or 'unsupported').upper()}")
        return {
            "source_url": source_url,
            "resolved_url": converter.url_policy.sanitize(hop["url"]),
            "pdf_path": selected.get("path", ""),
            "provider_family": "",
            "download_mode": "http_direct_file",
            "status": "downloaded",
            "reason_code": "",
            "selected_fields": selected.get("fields", {}),
        }

    @staticmethod
    def _failed(url, reason_code):
        return {"source_url": url, "status": "failed", "reason_code": reason_code}

    @staticmethod
    def _skipped(url, reason_code):
        return {"source_url": url, "status": "skipped", "reason_code": reason_code}


def _provider_family_for(url):
    from provider_baiwang import is_baiwang_family_url
    from provider_direct_invoice import infer_direct_invoice_family

    family = infer_direct_invoice_family(url)
    if family:
        return family
    return "baiwang" if is_baiwang_family_url(url) else ""

