from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import os
import threading
from types import MappingProxyType
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit, urlunsplit

from invoice_domain import DocumentIdentity
from url_classifier import normalize_url_key
from url_trace_sanitizer import build_url_history_key, stable_hash


class _FrozenList(tuple):
    pass


class _FrozenSet(frozenset):
    pass


class _FrozenBytearray(bytes):
    pass


def freeze_legacy_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: freeze_legacy_value(item) for key, item in value.items()})
    if isinstance(value, list):
        return _FrozenList(freeze_legacy_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(freeze_legacy_value(item) for item in value)
    if isinstance(value, set):
        return _FrozenSet(freeze_legacy_value(item) for item in value)
    if isinstance(value, bytearray):
        return _FrozenBytearray(value)
    return value


def thaw_legacy_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: thaw_legacy_value(item) for key, item in value.items()}
    if isinstance(value, _FrozenList):
        return [thaw_legacy_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(thaw_legacy_value(item) for item in value)
    if isinstance(value, _FrozenSet):
        return {thaw_legacy_value(item) for item in value}
    if isinstance(value, _FrozenBytearray):
        return bytearray(value)
    return value


def _freeze_mapping(value: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return freeze_legacy_value(dict(value or {}))


def _stream_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalized_url_digest(value: str) -> str:
    parsed = urlsplit(str(value or "").strip())
    hostname = (parsed.hostname or "").lower()
    if parsed.port:
        hostname = f"{hostname}:{parsed.port}"
    normalized = urlunsplit(
        ((parsed.scheme or "https").lower(), hostname, parsed.path or "/", parsed.query, "")
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def build_compatibility_history_key(
    info: Mapping[str, Any] | None, file_name: str, source_path: str
) -> str:
    """Produce the exact pre-canonical processing-history key."""
    metadata = dict(info or {})
    legacy_key = hashlib.md5(
        f"{metadata.get('subject', '')}_{file_name}_{metadata.get('tier', 0)}".encode(
            "utf-8"
        )
    ).hexdigest()
    if metadata.get("is_url", False):
        expected = metadata.get("provider_expected_fields") or {}
        invoice_number = str(
            expected.get("invoice_number") or expected.get("InvoiceNumber") or ""
        ).strip()
        return build_url_history_key(
            provider_family=str(metadata.get("provider_family") or "").strip(),
            email_id=str(metadata.get("email_id") or "").strip(),
            invoice_number=invoice_number,
            source_url=str(
                metadata.get("source_url") or source_path or file_name or legacy_key
            ).strip()
            or legacy_key,
        )
    try:
        return f"att:{_stream_sha256(source_path)}"
    except Exception:
        return f"att-legacy:{legacy_key}"


@dataclass(frozen=True)
class DocumentCandidate:
    identity: DocumentIdentity
    sequence: int
    source_path: str = ""
    source_url: str = ""
    channel: str = ""
    source_filename: str = ""
    compatibility_history_key: str = ""
    trace_context: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.sequence < 0:
            raise ValueError("DocumentCandidate.sequence must be non-negative")
        if not self.compatibility_history_key:
            object.__setattr__(
                self,
                "compatibility_history_key",
                build_compatibility_history_key(
                    self.metadata,
                    self.source_filename,
                    self.source_url or self.source_path,
                ),
            )
        object.__setattr__(self, "trace_context", _freeze_mapping(self.trace_context))
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))

    @property
    def parallel_safe(self) -> bool:
        explicit = self.metadata.get("parallel_safe")
        if explicit is not None:
            return bool(explicit)
        return not bool(
            self.source_url
            or self.metadata.get("is_url")
            or self.metadata.get("provider_family")
            or self.metadata.get("browser_recovery")
            or self.metadata.get("provider_recovery")
        )

    def to_legacy(self) -> dict[str, Any]:
        return thaw_legacy_value(self.metadata)


class CandidatePipeline:
    """Turn mailbox artifacts into immutable, ordered processing candidates."""

    def __init__(self, *, channel: str = "") -> None:
        self._channel = str(channel or "")

    def collect(
        self,
        message_refs: Iterable[Mapping[str, Any] | DocumentCandidate],
        *,
        sequence_offset: int = 0,
    ) -> list[DocumentCandidate]:
        candidates: list[DocumentCandidate] = []
        for offset, source in enumerate(message_refs):
            sequence = sequence_offset + offset
            if isinstance(source, DocumentCandidate):
                if source.sequence == sequence:
                    candidates.append(source)
                else:
                    candidates.append(
                        DocumentCandidate(
                            identity=source.identity,
                            sequence=sequence,
                            source_path=source.source_path,
                            source_url=source.source_url,
                            channel=source.channel,
                            source_filename=source.source_filename,
                            compatibility_history_key=source.compatibility_history_key,
                            trace_context=source.trace_context,
                            metadata=source.metadata,
                        )
                    )
                continue
            if not isinstance(source, Mapping):
                source = {
                    "filepath": "",
                    "candidate_action": "manual_review",
                    "prefilter_reason_code": "MALFORMED_DOCUMENT_CANDIDATE",
                    "raw_type": type(source).__name__,
                }

            metadata = dict(source)
            source_url = str(metadata.get("source_url") or "")
            source_path = str(metadata.get("filepath") or source_url or "")
            metadata["filepath"] = source_path
            if not source_path:
                metadata.setdefault("candidate_action", "manual_review")
                metadata.setdefault(
                    "prefilter_reason_code", "MALFORMED_DOCUMENT_CANDIDATE"
                )
            source_scheme = urlsplit(source_path).scheme.lower()
            is_url = bool(
                metadata.get("is_url")
                or source_url
                or source_scheme in {"http", "https"}
            )
            declared_filename = os.path.basename(
                str(metadata.get("original_filename") or metadata.get("filename") or "")
            )
            filename = declared_filename or (
                os.path.basename(urlsplit(source_url or source_path).path)
                if is_url
                else os.path.basename(source_path)
            )
            message_uid = str(
                metadata.get("message_uid")
                or metadata.get("source_message_uid")
                or metadata.get("source_email_id")
                or metadata.get("email_id")
                or metadata.get("uid")
                or ""
            )
            provider_group_key = str(metadata.get("provider_group_key") or "")
            legacy_document_seed = "|".join(
                (
                    source_path,
                    str(metadata.get("subject") or ""),
                    filename,
                    str(metadata.get("tier", 0)),
                    str(sequence),
                )
            )
            if is_url:
                source_digest = _normalized_url_digest(source_url or source_path)
                source_locator = f"url_sha256:{source_digest}"
            else:
                attachment_part_id = str(
                    metadata.get("attachment_part_id")
                    or metadata.get("part_id")
                    or metadata.get("content_id")
                    or ""
                )
                if source_path and os.path.isfile(source_path):
                    source_digest = _stream_sha256(source_path)
                elif attachment_part_id:
                    source_digest = hashlib.sha256(
                        attachment_part_id.encode("utf-8")
                    ).hexdigest()
                else:
                    source_digest = hashlib.sha256(
                        os.path.abspath(source_path).encode("utf-8", errors="replace")
                    ).hexdigest()
                source_locator = source_path
            stable_document_seed = "\0".join(
                (
                    message_uid,
                    source_digest,
                    filename,
                    provider_group_key,
                    str(metadata.get("subject") or ""),
                    str(metadata.get("tier", 0)),
                )
            )
            document_id = hashlib.sha256(
                stable_document_seed.encode("utf-8")
            ).hexdigest()
            legacy_document_id = str(
                metadata.get("legacy_document_id")
                or metadata.get("document_id")
                or hashlib.md5(legacy_document_seed.encode("utf-8")).hexdigest()
            )
            source_kind = "url" if is_url else "attachment"
            identity = DocumentIdentity(
                document_id=document_id,
                source_message_uid=message_uid,
                source_filename=filename,
                source_locator=source_locator,
                source_kind=source_kind,
                provider_group_key=provider_group_key,
            )
            trace_context = {
                "candidate_index": sequence + 1,
                "legacy_document_id": legacy_document_id,
                "tier": metadata.get("tier", 0),
                "provider_family": metadata.get("provider_family", ""),
                "compatibility_history_key": build_compatibility_history_key(
                    metadata, filename, source_path
                ),
            }
            candidates.append(
                DocumentCandidate(
                    identity=identity,
                    sequence=sequence,
                    source_path=source_path,
                    source_url=source_url,
                    channel=str(metadata.get("channel") or self._channel),
                    source_filename=filename,
                    compatibility_history_key=trace_context[
                        "compatibility_history_key"
                    ],
                    trace_context=trace_context,
                    metadata=metadata,
                )
            )
        return candidates


class _UrlFlight:
    """同一次运行里同一个链接只抓一次；后到的候选等首个候选的结果。"""

    def __init__(self, leader_document_id: str) -> None:
        self.leader_document_id = leader_document_id
        self.done = threading.Event()
        self.fetched: dict[str, Any] = {"reason_code": "URL_DOWNLOAD_FAILED"}

    @property
    def succeeded(self) -> bool:
        return bool(self.fetched.get("pdf_path"))


class CandidatePreflight:
    """Serial qualification, recovery, dedupe, and pure-local extraction."""

    def __init__(
        self,
        *,
        api: Any,
        extractor: Any,
        working_history: set[str],
        sidecar: dict[str, dict[str, Any]],
        sidecar_lock: Any,
        converter_factory: Any,
        url_trace_sink: Any = None,
    ) -> None:
        self.api = api
        self.extractor = extractor
        self.working_history = working_history
        self.sidecar = sidecar
        self.sidecar_lock = sidecar_lock
        self.converter_factory = converter_factory
        self.seen_identities: set[str] = set()
        self.seen_history_keys: set[str] = set()
        self.seen_provider_groups: set[str] = set()
        self.url_trace_sink = url_trace_sink
        self._url_flights: dict[str, _UrlFlight] = {}
        self._recovered_content: dict[tuple[str, str], str] = {}
        self._state_lock = threading.RLock()

    @staticmethod
    def terminal(candidate, reason_code, *, status="retained"):
        from extraction_pipeline import ExtractionOutcome

        return ExtractionOutcome(
            candidate=candidate,
            status=status,
            reason_code=str(reason_code or status),
            message=str(reason_code or status),
            artifact_path=candidate.source_path,
        )

    @staticmethod
    def _provider_scope(legacy):
        provider_family = str(legacy.get("provider_family") or "").strip()
        if not provider_family:
            return ""
        expected = legacy.get("provider_expected_fields") or {}
        return f"{provider_family}|{stable_hash(expected)}"

    @classmethod
    def _url_flight_key(cls, candidate, legacy):
        key = normalize_url_key(candidate.source_url or candidate.source_path)
        scope = cls._provider_scope(legacy)
        return f"{key}|{scope}" if scope else key

    def _trace_url(self, candidate, payload):
        if self.url_trace_sink is None:
            return
        try:
            self.url_trace_sink(candidate.identity.document_id, dict(payload))
        except Exception:
            return

    def _recover_url(self, candidate, legacy):
        provider_group = str(legacy.get("provider_group_key") or "")
        with self._state_lock:
            if provider_group and provider_group in self.seen_provider_groups:
                return self.terminal(
                    candidate, "PROVIDER_GROUP_ALREADY_PROCESSED", status="duplicate"
                )
        key = self._url_flight_key(candidate, legacy)
        with self._state_lock:
            flight = self._url_flights.get(key)
            is_leader = flight is None
            if is_leader:
                flight = self._url_flights[key] = _UrlFlight(
                    candidate.identity.document_id
                )
        if not is_leader:
            flight.done.wait()
            self._trace_url(
                candidate,
                {
                    "dedupe": "follower",
                    "url_key": key,
                    "verdict": "reused_success" if flight.succeeded else "reused_failure",
                    "reason_code": flight.fetched.get("reason_code", ""),
                },
            )
            if flight.succeeded:
                return self.terminal(
                    candidate, "URL_ALREADY_RECOVERED_IN_RUN", status="duplicate"
                )
            return self._url_failure(
                self._failure_candidate(candidate, legacy, flight.fetched),
                legacy,
                flight.fetched.get("reason_code") or "URL_DOWNLOAD_FAILED",
            )
        content_hash = ""
        try:
            fetched = self._fetch_url(candidate, legacy)
            if fetched.get("pdf_path"):
                try:
                    content_hash = _stream_sha256(fetched["pdf_path"])
                except OSError:
                    fetched = {
                        "reason_code": "URL_DOWNLOAD_FAILED",
                        "provider_family": str(fetched["result"].get("provider_family") or ""),
                        "url_triage": fetched.get("url_triage") or {},
                    }
            flight.fetched = fetched
        finally:
            flight.done.set()
        self._trace_url(
            candidate,
            {
                **dict(fetched.get("url_triage") or {}),
                "dedupe": "leader",
                "url_key": key,
                "reason_code": fetched.get("reason_code", ""),
            },
        )
        if not flight.succeeded:
            return self._url_failure(
                self._failure_candidate(candidate, legacy, fetched),
                legacy,
                fetched.get("reason_code") or "URL_DOWNLOAD_FAILED",
            )
        pdf_path = fetched["pdf_path"]
        # 平台链接要按各自的预期发票验收，同样的字节换一个预期就不能互相顶替。
        content_key = (content_hash, self._provider_scope(legacy))
        with self._state_lock:
            first_key = self._recovered_content.setdefault(content_key, key)
        if first_key != key:
            return self.terminal(
                candidate, "URL_CONTENT_DUPLICATE_IN_RUN", status="duplicate"
            )
        result = fetched["result"]
        legacy.update(
            {
                "filepath": pdf_path,
                "resolved_url": result.get("resolved_url", ""),
                "download_mode": result.get("download_mode", ""),
                "provider_family": result.get(
                    "provider_family", legacy.get("provider_family", "")
                ),
                "provider_recovered_fields": result.get("selected_fields", {}),
            }
        )
        return pdf_path

    @staticmethod
    def _failure_candidate(candidate, legacy, fetched):
        """包装链接解出平台地址后失败，按平台口径（unresolved，可重试）收尾。"""
        family = str(fetched.get("provider_family") or "").strip()
        if not family or legacy.get("provider_family"):
            return candidate
        return replace(candidate, metadata={**legacy, "provider_family": family})

    def _fetch_url(self, candidate, legacy):
        converter = self.converter_factory()
        self.api._append_log(
            "抓取:",
            f"正在获取网页发票: {self.api._url_candidate_label(legacy)}",
            "text-blue-400",
        )
        try:
            results = converter.process_invoice_links(
                candidate.source_path,
                legacy.get("subject", "Link_Invoice"),
                f"url_{candidate.sequence}",
                return_metadata=True,
                candidate_info=legacy,
            )
        except Exception:
            return {"reason_code": "URL_DOWNLOAD_FAILED"}
        if not results:
            return {"reason_code": "URL_DOWNLOAD_FAILED"}
        result = dict(results[0] or {})
        failure = {
            "reason_code": "URL_DOWNLOAD_FAILED",
            "provider_family": str(result.get("provider_family") or ""),
            "url_triage": dict(result.get("url_triage") or {}),
        }
        if str(result.get("status") or "").lower() in {"failed", "skipped"}:
            return {**failure, "reason_code": str(result.get("reason_code") or "URL_DOWNLOAD_FAILED")}
        pdf_path = str(result.get("pdf_path") or "")
        if not pdf_path:
            return failure
        return {"pdf_path": pdf_path, "result": result, "url_triage": failure["url_triage"]}

    def _url_failure(self, candidate, legacy, reason_code):
        from extraction_pipeline import normalize_url_terminal_outcome

        del legacy
        return normalize_url_terminal_outcome(
            candidate,
            self.terminal(candidate, reason_code, status="unresolved"),
        )

    def register_provider_group_success(self, candidate) -> None:
        if candidate.identity.source_kind != "url":
            return
        provider_group = str(candidate.identity.provider_group_key or "").strip()
        if not provider_group:
            return
        with self._state_lock:
            self.seen_provider_groups.add(provider_group)

    def release_current_run_candidate(self, candidate) -> bool:
        """Release dedupe state created by this preflight for an explicit retry."""
        canonical_id = candidate.identity.document_id
        compatibility_key = candidate.compatibility_history_key
        with self._state_lock:
            if (
                canonical_id not in self.seen_identities
                or compatibility_key not in self.seen_history_keys
            ):
                return False
            self.seen_identities.discard(canonical_id)
            self.seen_history_keys.discard(compatibility_key)
            self.working_history.discard(canonical_id)
            self.working_history.discard(compatibility_key)
            if candidate.identity.source_kind == "url":
                flight_key = self._url_flight_key(candidate, candidate.to_legacy())
                flight = self._url_flights.get(flight_key)
                if flight is not None and flight.done.is_set() and (
                    not flight.succeeded or flight.leader_document_id == canonical_id
                ):
                    self._url_flights.pop(flight_key, None)
        with self.sidecar_lock:
            self.sidecar.pop(canonical_id, None)
        return True

    def __call__(self, candidate):
        from extraction_pipeline import ExtractionOutcome, RemoteExtractionRequest

        legacy = candidate.to_legacy()
        canonical_id = candidate.identity.document_id
        compatibility_key = candidate.compatibility_history_key
        with self._state_lock:
            if (
                canonical_id in self.seen_identities
                or compatibility_key in self.seen_history_keys
            ):
                return self.terminal(
                    candidate, "CURRENT_RUN_DUPLICATE_SKIP", status="duplicate"
                )
            if (
                canonical_id in self.working_history
                or compatibility_key in self.working_history
            ):
                return self.terminal(
                    candidate, "HISTORY_DUPLICATE_SKIP", status="duplicate"
                )
            self.seen_identities.add(canonical_id)
            self.seen_history_keys.add(compatibility_key)
            self.working_history.add(canonical_id)
            self.working_history.add(compatibility_key)

        action = str(legacy.get("candidate_action") or "")
        if action == "retain_only":
            reason_code = legacy.get("prefilter_reason_code") or "P0_B_RETENTION"
            if candidate.identity.source_kind == "url":
                self._trace_url(
                    candidate,
                    {
                        "host_class": legacy.get("url_host_class", ""),
                        "rule": legacy.get("url_triage_rule", ""),
                        "route": "prefilter_retained",
                        "verdict": "retained",
                        "reason_code": reason_code,
                        "elapsed_ms": 0.0,
                    },
                )
            return self.terminal(candidate, reason_code)
        if action == "manual_review":
            return self.terminal(
                candidate,
                legacy.get("prefilter_reason_code") or "P0_C_MANUAL_REVIEW",
                status="manual_review",
            )
        if action == "skip":
            return self.terminal(candidate, "PREFILTER_SKIP", status="duplicate")

        pdf_path = candidate.source_path
        effective_candidate = candidate
        if candidate.identity.source_kind == "url":
            recovery = self._recover_url(candidate, legacy)
            if isinstance(recovery, ExtractionOutcome):
                return recovery
            pdf_path = recovery
            effective_candidate = replace(candidate, metadata=legacy)

        try:
            probe = self.extractor.probe_local_only(
                pdf_path, document_context=legacy
            )
        except Exception:
            if candidate.identity.source_kind == "url":
                return self._url_failure(
                    effective_candidate, legacy, "URL_PREFLIGHT_FAILED"
                )
            raise
        if probe.status == "resolved":
            return ExtractionOutcome.resolved(
                effective_candidate,
                {
                    "pdf_path": pdf_path,
                    "metadata": legacy,
                    "info_json": probe.result,
                    "extraction_trace": {
                        "engine": probe.engine,
                        "reason_code": probe.reason_code,
                    },
                    "extraction_timing": {},
                },
            )
        if probe.status != "needs_remote":
            return self.terminal(
                effective_candidate, probe.reason_code or "LOCAL_PREFLIGHT_FAILED"
            )
        try:
            base64_img = self.extractor.pdf_to_base64_image(pdf_path)
        except Exception:
            if candidate.identity.source_kind == "url":
                return self._url_failure(
                    effective_candidate, legacy, "URL_PREFLIGHT_FAILED"
                )
            raise
        if not base64_img:
            return self.terminal(effective_candidate, "PDF_TO_IMAGE_FAILED")
        with self.sidecar_lock:
            self.sidecar[canonical_id] = {
                "pdf_path": pdf_path,
                "metadata": legacy,
                "base64_img": base64_img,
            }
        if effective_candidate is not candidate:
            return RemoteExtractionRequest(effective_candidate)
        return None


def _normalized_invoice_number(value):
    return "".join(character for character in str(value or "") if character.isdigit())


_SUPPORTING_TYPE_TOKENS = (
    "行程单",
    "水单",
    "收据",
    "确认单",
    "itinerary",
    "folio",
    "receipt",
    "confirmation",
)


def _main_invoice_identity(candidate, info):
    """主发票的（邮件，发票号）身份；行程单、水单等附属单据返回 None。"""
    if not isinstance(info, Mapping):
        return None
    document_type = str(info.get("Type") or info.get("type") or "").lower()
    if (
        info.get("is_invoice") is not True
        or info.get("_is_itinerary") is True
        or info.get("_is_folio") is True
        or any(token in document_type for token in _SUPPORTING_TYPE_TOKENS)
    ):
        return None
    number = _normalized_invoice_number(
        info.get("InvoiceNumber") or info.get("invoice_number")
    )
    source_uid = str(candidate.identity.source_message_uid or "").strip()
    return (source_uid, number) if source_uid and number else None


def recognized_invoice_identity(outcome):
    """识别结果指向的主发票身份，落盘之前就能得到。

    只用来提前决定同一张发票的链接要不要抓；判断错了不影响结果，归约时会用归档证据重判。
    """
    if outcome.status != "resolved":
        return None
    return _main_invoice_identity(
        outcome.candidate, outcome.to_legacy_payload().get("info_json")
    )


def archived_invoice_identities(archived_outcomes, canonical_info_by_document_id):
    """已归档主发票的（邮件，发票号）身份集合。"""
    identities = set()
    for archived in archived_outcomes:
        outcome = getattr(archived, "outcome", None)
        archive_path = str(getattr(archived, "archive_path", "") or "")
        if (
            outcome is None
            or bool(getattr(archived, "duplicate", False))
            or outcome.status != "resolved"
            or not archive_path
            or not os.path.isfile(archive_path)
        ):
            continue
        identity = _main_invoice_identity(
            outcome.candidate,
            canonical_info_by_document_id.get(outcome.candidate.identity.document_id),
        )
        if identity is not None:
            identities.add(identity)
    return identities


def partition_by_invoice_identities(candidates, recovered_identities):
    """发票身份已在给定集合里的平台链接判为冗余留档，其余原样返回待抓。"""
    from extraction_pipeline import ExtractionOutcome

    recovered_full_invoice_numbers = {
        invoice_number
        for _source_uid, invoice_number in recovered_identities
        if len(invoice_number) == 20
    }
    skipped = []
    pending = []
    for candidate in candidates:
        legacy = candidate.to_legacy()
        expected_fields = legacy.get("provider_expected_fields") or {}
        expected_number = _normalized_invoice_number(
            expected_fields.get("invoice_number")
            or expected_fields.get("InvoiceNumber")
        )
        source_uid = str(candidate.identity.source_message_uid or "").strip()
        identity_recovered = bool(
            (source_uid and (source_uid, expected_number) in recovered_identities)
            or (
                len(expected_number) == 20
                and expected_number in recovered_full_invoice_numbers
            )
        )
        redundant = bool(
            candidate.identity.source_kind == "url"
            and legacy.get("provider_family")
            and expected_number
            and identity_recovered
        )
        if not redundant:
            pending.append(candidate)
            continue
        skipped.append(
            ExtractionOutcome(
                candidate=candidate,
                status="retained",
                reason_code="PROVIDER_URL_REDUNDANT_WITH_ARCHIVED_INVOICE",
                message="PROVIDER_URL_REDUNDANT_WITH_ARCHIVED_INVOICE",
                artifact_path=candidate.source_path,
                trace_context=candidate.trace_context,
            )
        )
    return skipped, pending


def partition_redundant_provider_candidates(
    candidates,
    primary_outcomes,
    *,
    canonical_info_by_document_id,
):
    return partition_by_invoice_identities(
        candidates,
        archived_invoice_identities(primary_outcomes, canonical_info_by_document_id),
    )
