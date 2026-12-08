from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import threading
from typing import Callable, Iterable

from candidate_pipeline import DocumentCandidate
from extraction_pipeline import ExtractionOutcome, normalize_url_terminal_outcome


DEFAULT_URL_RECOVERY_MAX_WORKERS = 10
DEFAULT_STRONG_PROVIDER_MAX_WORKERS = 4


@dataclass
class _RecoveryGroup:
    key: tuple[str, str]
    candidates: list[DocumentCandidate]
    strong_provider: bool

    @property
    def order(self) -> tuple[int, int, tuple[str, str]]:
        return (0 if self.strong_provider else 1, self.candidates[0].sequence, self.key)


def _is_strong_provider(candidate: DocumentCandidate) -> bool:
    return bool(str(candidate.metadata.get("provider_family") or "").strip())


def _group_key(candidate: DocumentCandidate) -> tuple[str, str]:
    provider_group = str(candidate.identity.provider_group_key or "").strip()
    if provider_group:
        return ("provider", provider_group)
    return ("document", candidate.identity.document_id)


def _callback_failure(candidate: DocumentCandidate, reason_code: str) -> ExtractionOutcome:
    return normalize_url_terminal_outcome(
        candidate,
        ExtractionOutcome(
            candidate=candidate,
            status="unresolved",
            reason_code=reason_code,
            message=reason_code,
            artifact_path=candidate.source_path,
        ),
    )


def _cancelled(candidate: DocumentCandidate) -> ExtractionOutcome:
    return ExtractionOutcome(
        candidate=candidate,
        status="cancelled",
        reason_code="STOP_REQUESTED",
        message="STOP_REQUESTED",
        artifact_path=candidate.source_path,
    )


class UrlRecoveryRun:
    """一轮可持续追加的网页发票恢复。

    候选随到随交；每个候选恰好产生一次 on_outcome 回调（在工作线程上，取消的在触发取消的线程上）。
    同一供应商分组内串行，强供应商分组同时最多占用 max_strong_workers 个槽位并优先出队。
    """

    def __init__(
        self,
        *,
        max_workers: int,
        max_strong_workers: int,
        stop_requested: Callable[[], bool],
        recover_one: Callable[[DocumentCandidate], ExtractionOutcome],
        on_outcome: Callable[[ExtractionOutcome], None],
    ) -> None:
        self._max_workers = max_workers
        self._max_strong_workers = max_strong_workers
        self._stop_requested = stop_requested
        self._recover_one = recover_one
        self._on_outcome = on_outcome
        self._lock = threading.Lock()
        self._settled = threading.Condition(self._lock)
        self._queued: dict[tuple[str, str], _RecoveryGroup] = {}
        self._active: dict[tuple[str, str], _RecoveryGroup] = {}
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="url-recovery"
        )

    def submit(self, candidates: Iterable[DocumentCandidate]) -> None:
        with self._lock:
            for candidate in sorted(tuple(candidates), key=lambda item: item.sequence):
                key = _group_key(candidate)
                group = self._queued.get(key)
                if group is None:
                    group = self._queued[key] = _RecoveryGroup(key, [], False)
                group.candidates.append(candidate)
                group.strong_provider = group.strong_provider or _is_strong_provider(candidate)
        self._pump()

    def _next_group(self) -> _RecoveryGroup | None:
        if len(self._active) >= self._max_workers:
            return None
        strong_slots = self._max_strong_workers - sum(
            int(group.strong_provider) for group in self._active.values()
        )
        eligible = [
            group
            for group in self._queued.values()
            if group.key not in self._active
            and (strong_slots > 0 or not group.strong_provider)
        ]
        return min(eligible, key=lambda group: group.order, default=None)

    def _pump(self) -> None:
        while True:
            with self._settled:
                if self._queued and self._stop_requested():
                    stopped = [
                        candidate
                        for group in sorted(self._queued.values(), key=lambda item: item.order)
                        for candidate in group.candidates
                    ]
                    self._queued.clear()
                    group = None
                else:
                    stopped = []
                    group = self._next_group()
                    if group is not None:
                        del self._queued[group.key]
                        self._active[group.key] = group
                self._settled.notify_all()
            for candidate in stopped:
                self._on_outcome(_cancelled(candidate))
            if group is None:
                return
            try:
                self._executor.submit(self._work, group)
            except Exception:
                self._finish(group, "URL_RECOVERY_GROUP_FAILED", group.candidates)

    def _finish(self, group, reason_code="", unfinished=()) -> None:
        for candidate in unfinished:
            self._on_outcome(_callback_failure(candidate, reason_code))
        with self._settled:
            self._active.pop(group.key, None)
            self._settled.notify_all()

    def _work(self, group: _RecoveryGroup) -> None:
        remaining = list(group.candidates)
        try:
            while remaining:
                candidate = remaining[0]
                if self._stop_requested():
                    outcome = _cancelled(candidate)
                else:
                    try:
                        outcome = self._recover_one(candidate)
                    except Exception:
                        outcome = _callback_failure(candidate, "URL_RECOVERY_CALLBACK_FAILED")
                    if not isinstance(outcome, ExtractionOutcome):
                        outcome = _callback_failure(
                            candidate, "URL_RECOVERY_CALLBACK_INVALID_OUTCOME"
                        )
                    elif outcome.candidate.identity != candidate.identity:
                        outcome = _callback_failure(candidate, "OUTCOME_IDENTITY_MISMATCH")
                remaining.pop(0)
                self._on_outcome(outcome)
        finally:
            self._finish(group, "URL_RECOVERY_GROUP_FAILED", remaining)
            self._pump()

    def close(self, on_wait: Callable[[], None] | None = None) -> None:
        """等所有已提交的候选收尾后释放线程池；还有候选没收尾时每轮等待前调用一次 on_wait。"""
        while True:
            self._pump()
            with self._settled:
                if not self._queued and not self._active:
                    break
                self._settled.wait(timeout=0.1)
            if on_wait is not None:
                on_wait()
        self._executor.shutdown(wait=True)


class DeferredUrlRecoveryScheduler:
    """Recover URL groups concurrently while keeping each provider group serial."""

    def __init__(
        self,
        max_workers: int = DEFAULT_URL_RECOVERY_MAX_WORKERS,
        max_strong_workers: int = DEFAULT_STRONG_PROVIDER_MAX_WORKERS,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        self._max_workers = max(1, int(max_workers))
        self._max_strong_workers = min(
            self._max_workers, max(1, int(max_strong_workers))
        )
        self._stop_requested = stop_requested or (lambda: False)

    def open(
        self,
        recover_one: Callable[[DocumentCandidate], ExtractionOutcome],
        on_outcome: Callable[[ExtractionOutcome], None],
    ) -> UrlRecoveryRun:
        return UrlRecoveryRun(
            max_workers=self._max_workers,
            max_strong_workers=self._max_strong_workers,
            stop_requested=self._stop_requested,
            recover_one=recover_one,
            on_outcome=on_outcome,
        )

    def recover(
        self,
        candidates: Iterable[DocumentCandidate],
        recover_one: Callable[[DocumentCandidate], ExtractionOutcome],
    ) -> list[ExtractionOutcome]:
        """恢复一批已知的候选并等全部收尾，按序号返回结果。"""
        outcomes: list[ExtractionOutcome] = []
        run = self.open(recover_one, outcomes.append)
        try:
            run.submit(candidates)
        finally:
            run.close()
        return sorted(outcomes, key=lambda outcome: outcome.candidate.sequence)
