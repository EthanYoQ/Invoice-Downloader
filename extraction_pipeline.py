from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping
import copy
import threading
import time

from candidate_pipeline import DocumentCandidate, freeze_legacy_value, thaw_legacy_value


# 远程识别线程上限。实际并发还受各 GLM 档位自己的限流器约束，遇到 429 会自动降到 1。
REMOTE_EXTRACTION_MAX_WORKERS = 4

_TERMINAL_STATUSES = frozenset(
    {
        "resolved",
        "retained",
        "manual_review",
        "unresolved",
        "cancelled",
        "quota_exhausted",
        "auth_failed",
        "timeout",
        "duplicate",
    }
)


@dataclass(frozen=True)
class ExtractionOutcome:
    candidate: DocumentCandidate
    status: str
    payload: Any = None
    reason_code: str = ""
    message: str = ""
    artifact_path: str = ""
    trace_context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in _TERMINAL_STATUSES:
            raise ValueError(f"Unsupported extraction terminal status: {self.status}")
        trace_context = self.trace_context or self.candidate.trace_context
        object.__setattr__(self, "trace_context", freeze_legacy_value(trace_context))
        object.__setattr__(self, "payload", freeze_legacy_value(self.payload))

    @property
    def is_terminal(self) -> bool:
        return self.status in _TERMINAL_STATUSES

    def to_legacy_payload(self) -> Any:
        return thaw_legacy_value(self.payload)

    def to_legacy_trace_context(self) -> dict[str, Any]:
        return thaw_legacy_value(self.trace_context)

    @classmethod
    def resolved(cls, candidate: DocumentCandidate, payload: Any) -> "ExtractionOutcome":
        return cls(candidate=candidate, status="resolved", payload=payload)

    @classmethod
    def unresolved(
        cls, candidate: DocumentCandidate, reason_code: str, message: str = ""
    ) -> "ExtractionOutcome":
        return cls(
            candidate=candidate,
            status="unresolved",
            reason_code=reason_code,
            message=message,
        )


@dataclass(frozen=True)
class RemoteExtractionRequest:
    candidate: DocumentCandidate


def normalize_url_terminal_outcome(
    candidate: DocumentCandidate, outcome: ExtractionOutcome
) -> ExtractionOutcome:
    """Apply the provider-aware fail-closed policy at one URL terminal boundary."""
    if candidate.identity.source_kind != "url":
        return outcome
    if outcome.status in {"resolved", "duplicate", "cancelled"}:
        return outcome

    provider_family = str(candidate.metadata.get("provider_family") or "").strip()
    target_status = "unresolved" if provider_family else "retained"
    reason_code = str(outcome.reason_code or "URL_DOWNSTREAM_FAILED")
    artifact_path = str(outcome.artifact_path or candidate.source_path)
    if outcome.status == target_status and outcome.artifact_path:
        return outcome
    return ExtractionOutcome(
        candidate=candidate,
        status=target_status,
        payload=outcome.payload,
        reason_code=reason_code,
        message=str(outcome.message or reason_code),
        artifact_path=artifact_path,
        trace_context=outcome.trace_context,
    )


def _url_preflight_failure(
    candidate: DocumentCandidate, exc: BaseException
) -> ExtractionOutcome:
    if candidate.identity.source_kind != "url":
        return _safe_failure(candidate, exc)
    return normalize_url_terminal_outcome(
        candidate,
        ExtractionOutcome.unresolved(
            candidate,
            "URL_PREFLIGHT_FAILED",
            f"URL_PREFLIGHT_FAILED:{type(exc).__name__}",
        ),
    )


def _safe_failure(candidate: DocumentCandidate, exc: BaseException) -> ExtractionOutcome:
    http_status = getattr(exc, "http_status", None)
    if http_status == 402:
        status, reason = "quota_exhausted", "REMOTE_QUOTA_EXHAUSTED"
    elif http_status in {401, 403}:
        status, reason = "auth_failed", "REMOTE_AUTH_FAILED"
    elif isinstance(exc, TimeoutError):
        status, reason = "timeout", "REMOTE_TIMEOUT"
    elif isinstance(exc, PermissionError):
        status, reason = "auth_failed", "REMOTE_AUTH_FAILED"
    elif "quota" in type(exc).__name__.lower() or "quota" in str(exc).lower():
        status, reason = "quota_exhausted", "REMOTE_QUOTA_EXHAUSTED"
    else:
        status, reason = "unresolved", "REMOTE_EXTRACTION_FAILED"
    return ExtractionOutcome(
        candidate=candidate,
        status=status,
        reason_code=reason,
        message=f"{reason}:{type(exc).__name__}",
    )


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 1)


def _route_trace(
    outcome: ExtractionOutcome,
    local_ms: float | None,
    remote_started: float | None,
    needed_remote: bool,
) -> dict[str, Any]:
    """每份文档走本地还是模型、用哪个引擎、各花多少毫秒，写进诊断。"""
    payload = outcome.payload if isinstance(outcome.payload, Mapping) else {}
    trace = payload.get("extraction_trace")
    engine = str(trace.get("engine") or "") if isinstance(trace, Mapping) else ""
    return {
        "route": (
            "remote"
            if remote_started is not None
            else ("not_run" if needed_remote else "local")
        ),
        "engine": engine,
        "local_ms": local_ms,
        "remote_ms": None if remote_started is None else _elapsed_ms(remote_started),
    }


@dataclass
class _StreamItem:
    candidate: DocumentCandidate
    tag: Any
    local_ms: float | None = None
    remote_started: float | None = None
    needed_remote: bool = False


class ExtractionStream:
    """逐个喂入候选：本地解析在喂入线程内联完成，需要模型的交给常驻远程池。

    每个喂入的候选恰好产生一次 on_outcome(outcome, tag) 回调；本地结果在喂入线程上回调，
    远程结果在工作线程上回调。额度耗尽或鉴权失败后熔断，此后需要模型的候选直接以同一终态收尾。
    """

    _BREAKER_STATUSES = frozenset({"quota_exhausted", "auth_failed"})

    def __init__(
        self,
        pipeline: "ExtractionPipeline",
        on_outcome: Callable[[ExtractionOutcome, Any], None],
    ) -> None:
        self._pipeline = pipeline
        self._on_outcome = on_outcome
        self._lock = threading.Lock()
        self._settled = threading.Condition(self._lock)
        self._queued: deque[_StreamItem] = deque()
        self._active = 0
        self._breaker: ExtractionOutcome | None = None
        self._executor = ThreadPoolExecutor(
            max_workers=REMOTE_EXTRACTION_MAX_WORKERS,
            thread_name_prefix="invoice-extract",
        )

    def _emit(self, item: _StreamItem, outcome: ExtractionOutcome) -> None:
        outcome = normalize_url_terminal_outcome(outcome.candidate, outcome)
        trace_sink = self._pipeline._trace_sink
        if trace_sink is not None:
            try:
                trace_sink(
                    {
                        "document_id": outcome.candidate.identity.document_id,
                        "sequence": outcome.candidate.sequence,
                        "status": outcome.status,
                        "reason_code": outcome.reason_code,
                        **_route_trace(
                            outcome,
                            item.local_ms,
                            item.remote_started,
                            item.needed_remote,
                        ),
                    }
                )
            except Exception:
                pass
        self._on_outcome(outcome, item.tag)

    @staticmethod
    def _stopped(candidate: DocumentCandidate) -> ExtractionOutcome:
        return ExtractionOutcome(
            candidate=candidate,
            status="cancelled",
            reason_code="STOP_REQUESTED",
            message="STOP_REQUESTED",
        )

    @staticmethod
    def _propagated(
        candidate: DocumentCandidate, terminal: ExtractionOutcome
    ) -> ExtractionOutcome:
        return ExtractionOutcome(
            candidate=candidate,
            status=terminal.status,
            reason_code=terminal.reason_code,
            message=terminal.reason_code,
        )

    def _remote_outcome(self, item: _StreamItem, runner) -> ExtractionOutcome:
        with self._lock:
            breaker = self._breaker
        if breaker is not None:
            item.remote_started = None
            return self._propagated(item.candidate, breaker)
        try:
            return self._pipeline._coerce_result(item.candidate, runner(item.candidate))
        except Exception as exc:
            return normalize_url_terminal_outcome(
                item.candidate, _safe_failure(item.candidate, exc)
            )

    def _finish_remote(self, outcome: ExtractionOutcome) -> None:
        with self._settled:
            self._active -= 1
            if outcome.status in self._BREAKER_STATUSES and self._breaker is None:
                self._breaker = outcome
            self._settled.notify_all()

    def _settle(self, item: _StreamItem, future: Any) -> None:
        try:
            outcome = future.result()
        except BaseException as exc:
            outcome = normalize_url_terminal_outcome(
                item.candidate, _safe_failure(item.candidate, exc)
            )
        self._finish_remote(outcome)
        self._emit(item, outcome)
        self._pump()

    def _pump(self) -> None:
        """把排队的候选派给空闲的远程槽位；熔断或停止后把排队的候选直接收尾。"""
        while True:
            with self._lock:
                if not self._queued:
                    return
                breaker = self._breaker
                if breaker is not None or self._pipeline._stop_requested():
                    item = self._queued.popleft()
                    submit = False
                elif self._active < self._pipeline._worker_count():
                    item = self._queued.popleft()
                    self._active += 1
                    submit = True
                else:
                    return
            if not submit:
                self._emit(
                    item,
                    self._propagated(item.candidate, breaker)
                    if breaker is not None
                    else self._stopped(item.candidate),
                )
                continue
            item.remote_started = time.perf_counter()
            try:
                future = self._executor.submit(
                    self._remote_outcome, item, self._pipeline._run_remote
                )
            except Exception as exc:
                outcome = _safe_failure(item.candidate, exc)
                self._finish_remote(outcome)
                self._emit(item, outcome)
                continue
            future.add_done_callback(lambda done, item=item: self._settle(item, done))

    def _wait_until_settled(self) -> None:
        while True:
            self._pump()
            with self._settled:
                if self._active == 0 and not self._queued:
                    return
                self._settled.wait(timeout=0.1)

    def _run_exclusive(self, item: _StreamItem) -> None:
        """不可并行的候选独占远程通道：等在途的跑完，再在喂入线程上内联执行。"""
        self._wait_until_settled()
        with self._lock:
            breaker = self._breaker
        if breaker is not None:
            self._emit(item, self._propagated(item.candidate, breaker))
            return
        if self._pipeline._stop_requested():
            self._emit(item, self._stopped(item.candidate))
            return
        item.remote_started = time.perf_counter()
        with self._lock:
            self._active += 1
        outcome = self._remote_outcome(item, self._pipeline._remote_extractor)
        self._finish_remote(outcome)
        self._emit(item, outcome)

    def feed(self, candidate: DocumentCandidate, tag: Any = None) -> None:
        item = _StreamItem(candidate=candidate, tag=tag)
        if self._pipeline._stop_requested():
            self._emit(item, self._stopped(candidate))
            return
        local_started = time.perf_counter()
        try:
            local_result = self._pipeline._local_parser(candidate)
        except Exception as exc:
            item.local_ms = _elapsed_ms(local_started)
            self._emit(item, _url_preflight_failure(candidate, exc))
            return
        item.local_ms = _elapsed_ms(local_started)
        if isinstance(local_result, RemoteExtractionRequest):
            item.candidate = local_result.candidate
        elif isinstance(local_result, ExtractionOutcome) or local_result is not None:
            self._emit(item, self._pipeline._coerce_result(candidate, local_result))
            return
        item.needed_remote = True
        if not item.candidate.parallel_safe:
            self._run_exclusive(item)
            return
        with self._lock:
            self._queued.append(item)
        self._pump()

    def close(self) -> None:
        """等所有已喂入的候选收尾后释放远程池。"""
        self._wait_until_settled()
        self._executor.shutdown(wait=True)


class ExtractionPipeline:
    """Resolve candidates without allowing worker threads to archive or pair files."""

    def __init__(
        self,
        *,
        local_parser: Callable[[DocumentCandidate], Any],
        remote_extractor: Callable[[DocumentCandidate], Any],
        max_workers: int = 2,
        verified_ceiling: Callable[[], int] | None = None,
        stop_requested: Callable[[], bool] | None = None,
        trace_sink: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> None:
        self._local_parser = local_parser
        self._remote_extractor = remote_extractor
        self._requested_workers = max(1, int(max_workers))
        self._verified_ceiling = verified_ceiling
        self._stop_requested = stop_requested or (lambda: False)
        self._trace_sink = trace_sink

    def _worker_count(self) -> int:
        ceiling = REMOTE_EXTRACTION_MAX_WORKERS
        if self._verified_ceiling is not None:
            try:
                ceiling = int(self._verified_ceiling())
            except (TypeError, ValueError, OverflowError):
                ceiling = 1
        return max(1, min(self._requested_workers, max(1, ceiling), REMOTE_EXTRACTION_MAX_WORKERS))

    @staticmethod
    def _coerce_result(candidate: DocumentCandidate, result: Any) -> ExtractionOutcome:
        if isinstance(result, ExtractionOutcome):
            if result.candidate.identity != candidate.identity:
                result = ExtractionOutcome.unresolved(
                    candidate,
                    "OUTCOME_IDENTITY_MISMATCH",
                    "OUTCOME_IDENTITY_MISMATCH",
                )
            return normalize_url_terminal_outcome(result.candidate, result)
        return normalize_url_terminal_outcome(
            candidate, ExtractionOutcome.resolved(candidate, result)
        )

    def _run_remote(self, candidate: DocumentCandidate) -> Any:
        if self._stop_requested():
            return ExtractionOutcome(
                candidate=candidate,
                status="cancelled",
                reason_code="STOP_REQUESTED",
                message="STOP_REQUESTED",
            )
        return self._remote_extractor(candidate)

    def resolve_one(self, candidate: DocumentCandidate) -> ExtractionOutcome:
        """Run local preflight and its remote fallback without progress or archive side effects."""
        if self._stop_requested():
            return ExtractionOutcome(
                candidate=candidate,
                status="cancelled",
                reason_code="STOP_REQUESTED",
                message="STOP_REQUESTED",
            )
        try:
            local_result = self._local_parser(candidate)
        except Exception as exc:
            return _url_preflight_failure(candidate, exc)

        if isinstance(local_result, RemoteExtractionRequest):
            effective_candidate = local_result.candidate
            try:
                outcome = self._coerce_result(
                    effective_candidate, self._run_remote(effective_candidate)
                )
            except Exception as exc:
                outcome = normalize_url_terminal_outcome(
                    effective_candidate, _safe_failure(effective_candidate, exc)
                )
        elif isinstance(local_result, ExtractionOutcome) or local_result is not None:
            outcome = self._coerce_result(candidate, local_result)
        else:
            try:
                outcome = self._coerce_result(candidate, self._run_remote(candidate))
            except Exception as exc:
                outcome = normalize_url_terminal_outcome(
                    candidate, _safe_failure(candidate, exc)
                )

        if outcome.status == "resolved":
            register_success = getattr(
                self._local_parser, "register_provider_group_success", None
            )
            if callable(register_success):
                register_success(outcome.candidate)
        return outcome

    def stream(
        self, on_outcome: Callable[[ExtractionOutcome, Any], None]
    ) -> ExtractionStream:
        return ExtractionStream(self, on_outcome)

    def extract(
        self, candidates: Iterable[DocumentCandidate]
    ) -> list[ExtractionOutcome]:
        """把一批候选按序号喂完并等全部收尾，按喂入顺序返回结果。"""
        ordered = [
            candidate
            for _original_index, candidate in sorted(
                enumerate(tuple(candidates)),
                key=lambda item: (item[1].sequence, item[0]),
            )
        ]
        outcomes: dict[int, ExtractionOutcome] = {}
        stream = self.stream(
            lambda outcome, ordinal: outcomes.__setitem__(ordinal, outcome)
        )
        try:
            for ordinal, candidate in enumerate(ordered):
                stream.feed(candidate, ordinal)
        finally:
            stream.close()
        return [outcomes[ordinal] for ordinal in range(len(ordered))]

    def retry_current_run_failures(
        self, candidates: Iterable[DocumentCandidate]
    ) -> list[ExtractionOutcome]:
        ordered = tuple(candidates)
        release = getattr(self._local_parser, "release_current_run_candidate", None)
        if not callable(release):
            raise RuntimeError("local parser does not support explicit current-run retries")
        outcomes = []
        for candidate in ordered:
            if not release(candidate):
                raise RuntimeError(
                    "candidate was not registered by this pipeline in the current run"
                )
            outcomes.append(self.resolve_one(candidate))
        return outcomes


class SharedRuntimeRemoteExtractor:
    """Worker-local extractor state over one run-owned GLM runtime."""

    def __init__(
        self,
        *,
        owner_extractor: Any,
        sidecar: dict[str, dict[str, Any]],
        sidecar_lock: Any,
        worker_factory: Callable[[Any], Any],
        custom_rules: str = "",
        since_date: str | None = None,
        before_date: str | None = None,
    ) -> None:
        self.owner_extractor = owner_extractor
        self.sidecar = sidecar
        self.sidecar_lock = sidecar_lock
        self.worker_factory = worker_factory
        self.custom_rules = custom_rules
        self.since_date = since_date
        self.before_date = before_date

    def verified_ceiling(self) -> int:
        profiles = getattr(
            getattr(self.owner_extractor, "glm_runtime", None), "profiles", {}
        ) or {}
        ceilings = [
            int(getattr(profile, "max_concurrency", 1) or 1)
            for profile in profiles.values()
        ]
        return max(1, min(REMOTE_EXTRACTION_MAX_WORKERS, max(ceilings, default=1)))

    def __call__(self, candidate: DocumentCandidate) -> ExtractionOutcome:
        with self.sidecar_lock:
            prepared = dict(self.sidecar[candidate.identity.document_id])
        worker = None
        try:
            worker = self.worker_factory(
                getattr(self.owner_extractor, "glm_runtime", None)
            )
            info_json = worker.extract_remote_only(
                prepared["base64_img"],
                custom_rules=self.custom_rules,
                pdf_path=prepared["pdf_path"],
                document_context={
                    **prepared["metadata"],
                    "search_since_date": self.since_date or "",
                    "search_before_date": self.before_date or "",
                },
            )
            if not info_json:
                return ExtractionOutcome(
                    candidate=candidate,
                    status="manual_review",
                    reason_code="EXTRACTOR_ALL_ENGINES_FAILED",
                    message="EXTRACTOR_ALL_ENGINES_FAILED",
                    artifact_path=prepared["pdf_path"],
                )
            return ExtractionOutcome.resolved(
                candidate,
                {
                    "pdf_path": prepared["pdf_path"],
                    "metadata": prepared["metadata"],
                    "info_json": info_json,
                    "extraction_trace": copy.deepcopy(
                        getattr(worker, "last_extraction_trace", {}) or {}
                    ),
                    "extraction_timing": copy.deepcopy(
                        getattr(worker, "last_timing_trace", {}) or {}
                    ),
                },
            )
        finally:
            close_worker = getattr(worker, "close", None)
            if callable(close_worker):
                try:
                    close_worker()
                except Exception:
                    pass
