from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable, Mapping

from run_progress import Phase, PipelineSnapshot, describe_progress, phase_progress, pipeline_status


_TERMINAL_STATES = {"completed", "failed"}


class RunStateStore:
    """Thread-safe owner of the frontend-visible state for one active run."""

    def __init__(
        self,
        event_sink: Callable[[dict[str, Any]], None] | None = None,
        state_sink: Callable[[dict[str, Any]], None] | None = None,
    ):
        self._lock = threading.RLock()
        self._event_sink = event_sink
        self._state_sink = state_sink
        self._terminal = False
        self._terminal_reason = ""
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._state = self._initial_state("")

    @staticmethod
    def _initial_state(run_id: str) -> dict[str, Any]:
        return {
            "run_id": str(run_id or ""),
            "progress": 0,
            "status_text": "等待任务开始...",
            "logs": [],
            "new_categories": [],
            "stats": {"emails": 0, "invoices": 0, "errors": 0},
            "processed_invoices": [],
            "error_invoices": [],
            "is_running": False,
            "run_state": "idle",
            "last_error": "",
            "stop_requested": False,
            "can_stop": False,
            "quota_exhausted": False,
            "quota_message": "",
            "phase": "",
            "phase_done": 0,
            "phase_total": 0,
            "stages": {},
        }

    def _emit(self, snapshot: dict[str, Any]) -> None:
        callback = self._event_sink
        if callback is None:
            return
        try:
            callback(copy.deepcopy(snapshot))
        except Exception:
            return

    def _sync_state_sink(self, snapshot: dict[str, Any]) -> None:
        callback = self._state_sink
        if callback is None:
            return
        try:
            callback(copy.deepcopy(snapshot))
        except Exception:
            return

    def _start_clock_if_running(self) -> None:
        if self._started_at is None and self._state["is_running"]:
            self._started_at = time.monotonic()

    @property
    def terminal_reason(self) -> str:
        with self._lock:
            return self._terminal_reason

    def reset(
        self,
        run_id: str,
        *,
        status_text: str = "等待任务开始...",
        run_state: str = "idle",
        progress: int = 0,
    ) -> None:
        with self._lock:
            self._state = self._initial_state(run_id)
            self._state["status_text"] = str(status_text)
            self._state["run_state"] = str(run_state)
            self._state["progress"] = max(0, min(100, int(progress)))
            self._state["is_running"] = self._state["run_state"] in {"running", "finalizing"}
            self._state["can_stop"] = self._state["run_state"] == "running"
            self._terminal = False
            self._terminal_reason = ""
            self._started_at = None
            self._finished_at = None
            self._start_clock_if_running()
            snapshot = copy.deepcopy(self._state)
            self._sync_state_sink(snapshot)
        self._emit(snapshot)

    def update(
        self,
        *,
        progress: int | None = None,
        status_text: str | None = None,
        run_state: str | None = None,
        last_error: str | None = None,
        stop_requested: bool | None = None,
        quota_exhausted: bool | None = None,
        quota_message: str | None = None,
        statistics: Mapping[str, Any] | None = None,
        processed_invoices: list[Mapping[str, Any]] | None = None,
        error_invoices: list[Mapping[str, Any]] | None = None,
        categories: list[str] | set[str] | tuple[str, ...] | None = None,
        logs: list[Mapping[str, Any]] | None = None,
        phase: Phase | None = None,
        phase_done: int = 0,
        phase_total: int = 0,
    ) -> None:
        with self._lock:
            if self._terminal:
                return
            if phase is not None:
                self._state["phase"] = phase.name
                self._state["phase_done"] = int(phase_done)
                self._state["phase_total"] = int(phase_total)
                self._state["stages"] = {}
            if progress is not None:
                bounded = max(0, min(100, int(progress)))
                self._state["progress"] = max(int(self._state["progress"]), bounded)
            if status_text is not None:
                self._state["status_text"] = str(status_text)
            if run_state is not None:
                normalized = str(run_state)
                self._state["run_state"] = normalized
                self._state["is_running"] = normalized in {"running", "finalizing"}
                self._start_clock_if_running()
            if last_error is not None:
                self._state["last_error"] = str(last_error)
            if stop_requested is not None:
                self._state["stop_requested"] = bool(stop_requested)
            if quota_exhausted is not None:
                self._state["quota_exhausted"] = bool(quota_exhausted)
            if quota_message is not None:
                self._state["quota_message"] = str(quota_message)
            if statistics is not None:
                self._state["stats"] = copy.deepcopy(dict(statistics))
            if processed_invoices is not None:
                self._state["processed_invoices"] = copy.deepcopy(list(processed_invoices))
            if error_invoices is not None:
                self._state["error_invoices"] = copy.deepcopy(list(error_invoices))
            if categories is not None:
                self._state["new_categories"] = sorted({str(item) for item in categories})
            if logs is not None:
                self._state["logs"] = copy.deepcopy(list(logs))
            self._state["can_stop"] = bool(
                self._state["run_state"] == "running"
                and self._state["is_running"]
                and not self._state["stop_requested"]
            )
            snapshot = copy.deepcopy(self._state)
            self._sync_state_sink(snapshot)
        self._emit(snapshot)

    def _publish_progress(
        self,
        phase_name: str,
        done: int,
        total: int,
        stages: dict[str, dict[str, int]],
        progress: int,
        status_text: str,
    ) -> tuple[int, str]:
        # 进度会被识别线程和网页恢复线程高频并发上报；这里只改进度字段、不回写旧字段，
        # 否则整份快照写回会覆盖其他线程刚追加的日志和归档记录。
        with self._lock:
            if self._terminal:
                return int(self._state["progress"]), str(self._state["status_text"])
            self._state["phase"] = phase_name
            self._state["phase_done"] = int(done)
            self._state["phase_total"] = int(total)
            self._state["stages"] = stages
            self._state["progress"] = max(int(self._state["progress"]), progress)
            self._state["status_text"] = status_text
            result = int(self._state["progress"]), status_text
            snapshot = copy.deepcopy(self._state) if self._event_sink is not None else None
        if snapshot is not None:
            self._emit(snapshot)
        return result

    def report_phase(self, phase: Phase, done: int = 0, total: int | None = None) -> tuple[int, str]:
        progress, status_text = phase_progress(phase, done, total)
        return self._publish_progress(phase.name, done, total or 0, {}, progress, status_text)

    def report_pipeline(self, pipeline: PipelineSnapshot) -> tuple[int, str]:
        """并发段上报：phase 字段取领头段，stages 带上三段各自的计数。"""
        stages = pipeline.stages()
        lead, done, total, status_text = pipeline_status(stages)
        return self._publish_progress(lead.name, done, total, stages, pipeline.percent, status_text)

    def elapsed_seconds(self) -> float:
        with self._lock:
            if self._started_at is None:
                return 0.0
            end = self._finished_at if self._finished_at is not None else time.monotonic()
            return round(end - self._started_at, 1)

    def append_log(self, level: str, message: str, color: str = "text-slate-700") -> None:
        with self._lock:
            if self._terminal:
                return
            self._state["logs"].append(
                {
                    "time": time.strftime("[%H:%M:%S]"),
                    "type": str(level),
                    "color": str(color),
                    "msg": str(message),
                }
            )
            snapshot = copy.deepcopy(self._state)
            self._sync_state_sink(snapshot)
        self._emit(snapshot)

    def add_processed(self, item: Mapping[str, Any]) -> None:
        with self._lock:
            if self._terminal:
                return
            self._state["processed_invoices"].append(copy.deepcopy(dict(item)))
            snapshot = copy.deepcopy(self._state)
            self._sync_state_sink(snapshot)
        self._emit(snapshot)

    def add_error(self, item: Mapping[str, Any]) -> None:
        with self._lock:
            if self._terminal:
                return
            self._state["error_invoices"].append(copy.deepcopy(dict(item)))
            snapshot = copy.deepcopy(self._state)
            self._sync_state_sink(snapshot)
        self._emit(snapshot)

    def terminal(self, state: str, *, status_text: str, last_error: str = "") -> None:
        self.terminalize(
            state,
            status_text=status_text,
            last_error=last_error,
            reason_code="",
        )

    def terminalize(
        self,
        state: str,
        *,
        status_text: str,
        last_error: str = "",
        reason_code: str = "",
        logs: list[Mapping[str, Any]] | None = None,
        statistics: Mapping[str, Any] | None = None,
    ) -> None:
        normalized = str(state)
        if normalized not in _TERMINAL_STATES:
            raise ValueError("terminal state must be completed or failed")
        with self._lock:
            if self._terminal:
                return
            self._state["run_state"] = normalized
            self._state["is_running"] = False
            self._state["can_stop"] = False
            self._state["status_text"] = str(status_text)
            self._state["last_error"] = str(last_error)
            if logs:
                self._state["logs"].extend(copy.deepcopy(list(logs)))
            if statistics is not None:
                self._state["stats"] = copy.deepcopy(dict(statistics))
            self._terminal_reason = str(reason_code or "")
            if normalized == "completed":
                self._state["progress"] = 100
            elif self._state["progress"] >= 100:
                self._state["progress"] = 99
            self._terminal = True
            self._finished_at = time.monotonic()
            snapshot = copy.deepcopy(self._state)
            self._sync_state_sink(snapshot)
        self._emit(snapshot)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    def frontend_snapshot(
        self,
        *,
        build_identity: Mapping[str, Any] | None = None,
        raw_date_range: str = "",
        imap_query_range: str = "",
    ) -> dict[str, Any]:
        snapshot = self.snapshot()
        snapshot["logs"] = snapshot["logs"][-20:]
        snapshot.pop("processed_invoices", None)
        snapshot.pop("error_invoices", None)
        snapshot.pop("run_id", None)
        snapshot["build_identity"] = copy.deepcopy(dict(build_identity or {}))
        snapshot["raw_date_range"] = str(raw_date_range or "")
        snapshot["imap_query_range"] = str(imap_query_range or "")
        snapshot["elapsed_seconds"] = self.elapsed_seconds()
        if (
            snapshot.get("run_state") == "running"
            and not snapshot.get("stop_requested")
            and not snapshot.get("quota_exhausted")
        ):
            # 阶段字段只在锁内由进度上报写入，轮询同步旧字段时可能把文案改回上一阶段；
            # 运行中以阶段字段推导文案，保证显示的永远是最新进展。
            derived = describe_progress(
                str(snapshot.get("phase") or ""),
                snapshot.get("phase_done", 0),
                snapshot.get("phase_total", 0),
                snapshot.get("stages"),
            )
            if derived is not None:
                snapshot["status_text"] = derived
        return snapshot
