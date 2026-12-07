from __future__ import annotations

from pathlib import Path

import pytest

from archive_service import ArchivedOutcome, ArchiveReport
from candidate_pipeline import CandidatePipeline
from deferred_url_recovery import DeferredUrlRecoveryScheduler
from extraction_pipeline import ExtractionPipeline
from report_service import ReportService
from run_coordinator import RunCoordinator, RunDependencies, RunRequest
from run_lifecycle import RunLifecycle
from run_progress import Phase, phase_progress
from run_state_store import RunStateStore


def test_phase_ranges_cover_the_run_in_order_without_gaps():
    phases = list(Phase)
    assert phases[0].start == 0
    assert phases[-1].end == 99
    for previous, current in zip(phases, phases[1:]):
        assert previous.end == current.start
        assert previous.start < previous.end


def test_counted_phase_progress_interpolates_inside_its_range_and_shows_the_count():
    assert phase_progress(Phase.DOWNLOAD, 0, 45) == (12, "正在下载邮件（0/45）")
    percent, text = phase_progress(Phase.DOWNLOAD, 12, 45)
    assert text == "正在下载邮件（12/45）"
    assert 12 < percent < 35
    assert phase_progress(Phase.DOWNLOAD, 45, 45) == (35, "正在下载邮件（45/45）")


def test_phase_start_and_empty_phase_use_range_endpoints():
    assert phase_progress(Phase.RECOVER_URLS) == (65, "正在获取网页发票")
    assert phase_progress(Phase.RECOVER_URLS, 0, 0) == (92, "正在获取网页发票")


def test_counted_progress_never_leaves_the_phase_range():
    assert phase_progress(Phase.EXTRACT, 7, 5)[0] == Phase.EXTRACT.end
    assert phase_progress(Phase.EXTRACT, -3, 5)[0] == Phase.EXTRACT.start


def test_store_exposes_phase_counts_and_elapsed_time(monkeypatch):
    clock = iter([100.0, 107.5, 112.0, 113.0])
    monkeypatch.setattr("run_state_store.time.monotonic", lambda: next(clock))
    store = RunStateStore()
    store.reset("run", run_state="running")

    store.report_phase(Phase.DOWNLOAD, 3, 10)
    running = store.frontend_snapshot()
    store.terminalize("completed", status_text="处理完成")
    finished = store.frontend_snapshot()

    assert running["phase"] == "DOWNLOAD"
    assert (running["phase_done"], running["phase_total"]) == (3, 10)
    assert running["status_text"] == "正在下载邮件（3/10）"
    assert running["elapsed_seconds"] == 7.5
    assert finished["elapsed_seconds"] == 12.0
    assert finished["progress"] == 100


def test_coordinator_reports_monotonic_counted_progress_through_every_phase(tmp_path: Path):
    snapshots = []
    store = RunStateStore(event_sink=snapshots.append)

    def connect(_request):
        return object()

    def scan(_session, _request):
        for done in (1, 2, 4):
            store.report_phase(Phase.SCAN, done, 4)
        return ["mail-1", "mail-2", "mail-3"]

    def candidate(emails, _request):
        for done in range(1, len(emails) + 1):
            store.report_phase(Phase.DOWNLOAD, done, len(emails))
        return ["doc-1", "doc-2", "url-1", "url-2"]

    def extract(candidates, _request):
        primary = [item for item in candidates if item.startswith("doc")]
        for done in range(1, len(primary) + 1):
            store.report_phase(Phase.EXTRACT, done, len(primary))
        return primary

    def archive(_outcomes, _request):
        for done in (1, 2):
            store.report_phase(Phase.RECOVER_URLS, done, 2)
        store.report_phase(Phase.ARCHIVE)
        return type("Report", (), {"can_complete": True, "archived_count": 2})()

    coordinator = RunCoordinator(
        RunLifecycle(),
        store,
        RunDependencies(
            connect=connect,
            scan=scan,
            candidate=candidate,
            extract=extract,
            archive=archive,
            report_service=ReportService(),
        ),
    )
    request = RunRequest("run", "2026-06-01", "2026-06-13", str(tmp_path), "", "account", "qq")
    handle = coordinator._lifecycle.begin(request.run_id, tmp_path / "staging")
    store.reset(request.run_id)
    coordinator.run(request, handle=handle)

    progress = [snapshot["progress"] for snapshot in snapshots]
    texts = [snapshot["status_text"] for snapshot in snapshots]
    assert progress == sorted(progress)
    assert progress[-1] == 100
    for phase, done, total in [
        (Phase.SCAN, 2, 4),
        (Phase.DOWNLOAD, 2, 3),
        (Phase.EXTRACT, 1, 2),
        (Phase.RECOVER_URLS, 1, 2),
    ]:
        expected = phase_progress(phase, done, total)
        assert phase.start < expected[0] < phase.end
        assert expected[1] in texts
        assert expected[0] in progress
    reported_phases = []
    for snapshot in snapshots:
        if snapshot["phase"] and snapshot["phase"] not in reported_phases:
            reported_phases.append(snapshot["phase"])
    assert reported_phases == [phase.name for phase in Phase]


def _session_candidates(url_count: int):
    return CandidatePipeline().collect(
        [
            {"filepath": "C:/staging/a.pdf", "email_id": "mail-1"},
            {"filepath": "C:/staging/b.pdf", "email_id": "mail-2"},
            *(
                {"filepath": f"https://example.test/invoice/{index}", "email_id": f"mail-{index + 3}"}
                for index in range(url_count)
            ),
        ]
    )


class _RetainingArchiveService:
    def archive(self, outcomes, _root, *, finalize=True):
        outcomes = list(outcomes)
        return ArchiveReport(
            outcomes=tuple(ArchivedOutcome(outcome=item) for item in outcomes),
            archived_count=0,
            retained_count=len(outcomes),
            manual_count=0,
            unresolved_count=0,
            duplicate_count=0,
        )

    def finalize(self, report, _root):
        return report


class _TraceStore:
    def set_fields(self, *_args, **_kwargs):
        return None

    def get_record(self, _document_id):
        return {}


class _StoreBackedApi:
    _stop_requested = False

    def __init__(self):
        self.store = RunStateStore()
        self.store.reset("run", run_state="running")
        self.reports = []

    def _report_phase_progress(self, phase, done=0, total=None):
        self.reports.append((phase, done, total))
        self.store.report_phase(phase, done, total)

    def _safe_emit_stage_event(self, *_args, **_kwargs):
        return None

    def _commit_output_state(self, *_args):
        return None


def _run_session(tmp_path: Path, url_count: int) -> _StoreBackedApi:
    from app_api import _ProcessingPipelineSession

    api = _StoreBackedApi()
    pipeline = ExtractionPipeline(
        local_parser=lambda candidate: {"sequence": candidate.sequence},
        remote_extractor=lambda _candidate: pytest.fail("remote must not run"),
        progress_callback=lambda done, total, _percent: api._report_phase_progress(
            Phase.EXTRACT, done, total
        ),
    )
    scheduler = DeferredUrlRecoveryScheduler(
        progress_callback=lambda done, total, _percent: api._report_phase_progress(
            Phase.RECOVER_URLS, done, total
        ),
    )
    session = _ProcessingPipelineSession(
        api=api,
        candidates=_session_candidates(url_count),
        pipeline=pipeline,
        archive_service=_RetainingArchiveService(),
        save_path=str(tmp_path),
        output_state_dir=str(tmp_path / "state"),
        working_history={},
        business_records={},
        sidecar={},
        trace_store=_TraceStore(),
        owned_extractor=None,
        url_recovery_scheduler=scheduler,
    )
    session.archive(session.extract())
    return api


def test_session_counts_extraction_and_url_recovery_against_their_own_totals(tmp_path):
    api = _run_session(tmp_path, url_count=3)

    extract_totals = {total for phase, _done, total in api.reports if phase is Phase.EXTRACT}
    url_reports = [(done, total) for phase, done, total in api.reports if phase is Phase.RECOVER_URLS]
    assert extract_totals == {2}
    assert url_reports[-1] == (3, 3)
    assert {total for _done, total in url_reports} == {3}
    assert api.reports[-1][0] is Phase.ARCHIVE
    assert api.store.snapshot()["progress"] == Phase.ARCHIVE.start


def test_session_without_url_candidates_finishes_url_phase_at_its_end(tmp_path):
    api = _run_session(tmp_path, url_count=0)

    assert (Phase.RECOVER_URLS, 0, 0) in api.reports
    assert api.store.snapshot()["progress"] == Phase.ARCHIVE.start


def test_phase_report_keeps_logs_written_directly_to_legacy_fields():
    from app_api import InvoiceAppAPI

    api = InvoiceAppAPI()
    api._run_state_store.reset("run", run_state="running")
    api._append_log("信息", "共匹配到 21 封邮件。")

    api._report_phase_progress(Phase.DOWNLOAD, 3, 21)
    frontend = api.get_progress()

    assert frontend["logs"][-1]["msg"] == "共匹配到 21 封邮件。"
    assert frontend["status_text"] == "正在下载邮件（3/21）"
    assert frontend["progress"] == phase_progress(Phase.DOWNLOAD, 3, 21)[0]
    assert (frontend["phase"], frontend["phase_done"], frontend["phase_total"]) == ("DOWNLOAD", 3, 21)


def test_failing_progress_reporter_never_aborts_the_run(tmp_path: Path):
    store = RunStateStore()

    def broken_reporter(*_args):
        raise RuntimeError("sync failed")

    coordinator = RunCoordinator(
        RunLifecycle(),
        store,
        RunDependencies(
            connect=lambda _request: object(),
            scan=lambda _session, _request: ["mail-1"],
            report_service=ReportService(),
            phase_progress=broken_reporter,
        ),
    )
    request = RunRequest("run", "2026-06-01", "2026-06-13", str(tmp_path), "", "account", "qq")
    handle = coordinator._lifecycle.begin(request.run_id, tmp_path / "staging")
    store.reset(request.run_id)
    coordinator.run(request, handle=handle)

    snapshot = store.snapshot()
    assert snapshot["run_state"] == "completed"
    assert snapshot["progress"] == 100


def test_scan_phase_advances_percent_without_exposing_internal_counts():
    assert phase_progress(Phase.SCAN, 5, 10) == (7, "正在筛选日期范围内的邮件")


def test_running_snapshot_text_follows_latest_phase_even_if_legacy_sync_writes_stale_text():
    store = RunStateStore()
    store.reset("run", run_state="running")
    store.report_phase(Phase.RECOVER_URLS, 0, 5)
    store.update(status_text="正在识别发票（9/9）")

    assert store.frontend_snapshot()["status_text"] == "正在获取网页发票（0/5）"

    store.update(stop_requested=True, status_text="正在安全停止...")
    assert store.frontend_snapshot()["status_text"] == "正在安全停止..."
