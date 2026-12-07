from __future__ import annotations

from pathlib import Path
import random

import pytest

from archive_service import ArchivedOutcome, ArchiveReport
from candidate_pipeline import CandidatePipeline
from deferred_url_recovery import DeferredUrlRecoveryScheduler
from extraction_pipeline import ExtractionPipeline
from report_service import ReportService
from run_coordinator import RunCoordinator, RunDependencies, RunRequest
from run_lifecycle import RunLifecycle
from run_progress import (
    PIPELINE_END,
    PIPELINE_START,
    Phase,
    PipelineProgress,
    Stage,
    TAIL_WAIT_SECONDS,
    WORK_END,
    phase_progress,
)
from run_state_store import RunStateStore


def test_sequential_phases_and_the_concurrent_span_cover_the_run_without_gaps():
    before = [Phase.CONNECT, Phase.SCAN]
    after = [phase for phase in Phase if phase not in before]
    assert before[0].start == 0
    assert after[-1].end == 99
    assert before[-1].end == PIPELINE_START < PIPELINE_END == after[0].start
    for group in (before, after):
        for previous, current in zip(group, group[1:]):
            assert previous.end == current.start
    assert all(phase.start < phase.end for phase in Phase)
    assert sum(stage.weight for stage in Stage) == pytest.approx(1.0)


def test_counted_phase_progress_interpolates_inside_its_range_and_shows_the_count():
    assert phase_progress(Phase.RETRY_URLS, 0, 8) == (95, "正在重试网页发票（0/8）")
    assert phase_progress(Phase.ARCHIVE, 2, 6) == (91, "正在归档发票（2/6）")
    assert phase_progress(Phase.RETRY_URLS, 8, 8) == (96, "正在重试网页发票（8/8）")


def test_phase_start_and_empty_phase_use_range_endpoints():
    assert phase_progress(Phase.ARCHIVE) == (90, "正在归档发票")
    assert phase_progress(Phase.ARCHIVE, 0, 0) == (93, "正在归档发票")


def test_counted_progress_never_leaves_the_phase_range():
    assert phase_progress(Phase.RETRY_URLS, 7, 5)[0] == Phase.RETRY_URLS.end
    assert phase_progress(Phase.RETRY_URLS, -3, 5)[0] == Phase.RETRY_URLS.start


def test_uncounted_phases_advance_percent_without_exposing_internal_counts():
    assert phase_progress(Phase.SCAN, 5, 10) == (7, "正在筛选日期范围内的邮件")
    assert phase_progress(Phase.RETRY_WAIT, 40, 80) == (94, "正在等待发票平台恢复后重试")


def _published(emails_total: int):
    snapshots = []
    return PipelineProgress(emails_total, publish=snapshots.append), snapshots


def test_pipeline_text_names_every_stage_that_is_still_moving():
    progress, snapshots = _published(4)
    store = RunStateStore()
    store.reset("run", run_state="running")

    def text():
        return store.report_pipeline(snapshots[-1])[1]

    progress.email_downloaded("m1")
    assert text() == "正在下载邮件（1/4）"
    progress.email_planned("m1", documents=2, urls=3)
    progress.document_done("m1")
    assert text() == "正在下载邮件（1/4）· 已识别 1/2 · 网页发票 0/3"
    for email_id in ("m2", "m3", "m4"):
        progress.email_downloaded(email_id)
        progress.email_planned(email_id, documents=0, urls=0)
    assert text() == "正在识别发票（1/2）· 网页发票 0/3"
    progress.document_done("m1")
    progress.url_done("m1")
    assert text() == "正在获取网页发票（1/3）"
    assert store.snapshot()["phase"] == "RECOVER_URLS"
    assert (store.snapshot()["phase_done"], store.snapshot()["phase_total"]) == (1, 3)


def test_pipeline_fraction_is_monotonic_for_any_interleaving_and_ends_complete():
    rng = random.Random(7)
    for _round in range(30):
        progress, snapshots = _published(12)
        events = []
        for index in range(12):
            email_id = f"m{index}"
            documents, urls = rng.randint(0, 3), rng.randint(0, 5)
            chain = [("download", email_id, 0, 0), ("plan", email_id, documents, urls)]
            chain += [("doc", email_id, 0, 0)] * documents
            chain += [("url", email_id, 0, 0)] * urls
            events.append(chain)
        while events:
            chain = rng.choice(events)
            kind, email_id, documents, urls = chain.pop(0)
            if not chain:
                events.remove(chain)
            if kind == "download":
                progress.email_downloaded(email_id)
            elif kind == "plan":
                progress.email_planned(email_id, documents, urls)
            elif kind == "doc":
                progress.document_done(email_id)
            else:
                progress.url_done(email_id)
        fractions = [snapshot.fraction for snapshot in snapshots]
        assert fractions == sorted(fractions)
        assert fractions[-1] == pytest.approx(1.0)
        assert snapshots[-1].percent in {WORK_END - 1, WORK_END}


def test_waiting_on_one_slow_link_keeps_the_percent_moving_and_the_counts_visible():
    store = RunStateStore()
    store.reset("run", run_state="running")
    snapshots = []

    def publish(snapshot):
        snapshots.append(snapshot)
        store.report_pipeline(snapshot)

    progress = PipelineProgress(1, publish=publish)
    progress.email_downloaded("m1")
    progress.email_planned("m1", documents=0, urls=2)
    progress.url_done("m1")
    before_wait = snapshots[-1].percent
    wait_start = len(snapshots)

    for waited in (0.0, 4.0, 5.0, 9.9, 10.0, 15.0, 19.0, 20.0, 45.0):
        progress.waiting_on_links(waited * TAIL_WAIT_SECONDS / 20.0)
    waiting = store.snapshot()
    progress.url_done("m1")

    percents = [snapshot.percent for snapshot in snapshots]
    assert before_wait < WORK_END
    assert percents == sorted(percents)
    wait_percents = percents[wait_start:-1]
    assert len(wait_percents) > 4
    assert before_wait < wait_percents[0]
    assert wait_percents[-1] == percents[-1] == PIPELINE_END
    assert waiting["status_text"] == "正在获取网页发票（1/2）"
    assert store.snapshot()["status_text"] == "正在获取网页发票（2/2）"


def test_email_without_work_counts_its_whole_share_once_it_is_planned():
    progress, snapshots = _published(2)
    progress.email_downloaded("m1")
    downloaded = snapshots[-1].fraction
    progress.email_planned("m1", documents=0, urls=0)
    progress.email_downloaded("m1")

    assert downloaded == pytest.approx(Stage.DOWNLOAD.weight / 2)
    assert snapshots[-1].fraction == pytest.approx(0.5)
    assert snapshots[-1].emails_done == 1


def test_store_exposes_stage_counts_and_elapsed_time(monkeypatch):
    clock = iter([100.0, 107.5, 112.0, 113.0])
    monkeypatch.setattr("run_state_store.time.monotonic", lambda: next(clock))
    store = RunStateStore()
    store.reset("run", run_state="running")
    progress = PipelineProgress(10, publish=store.report_pipeline)
    for index in range(3):
        progress.email_downloaded(f"m{index}")
    progress.email_planned("m0", documents=2, urls=4)

    running = store.frontend_snapshot()
    store.terminalize("completed", status_text="处理完成")
    finished = store.frontend_snapshot()

    assert running["phase"] == "DOWNLOAD"
    assert (running["phase_done"], running["phase_total"]) == (3, 10)
    assert running["stages"] == {
        "download": {"done": 3, "total": 10},
        "extract": {"done": 0, "total": 2},
        "urls": {"done": 0, "total": 4},
    }
    assert running["status_text"] == "正在下载邮件（3/10）· 已识别 0/2 · 网页发票 0/4"
    assert running["elapsed_seconds"] == 7.5
    assert finished["elapsed_seconds"] == 12.0
    assert finished["progress"] == 100


def test_coordinator_reports_monotonic_progress_through_every_phase(tmp_path: Path):
    snapshots = []
    store = RunStateStore(event_sink=snapshots.append)

    def connect(_request):
        return object()

    def scan(_session, _request):
        for done in (1, 2, 4):
            store.report_phase(Phase.SCAN, done, 4)
        return ["mail-1", "mail-2", "mail-3"]

    def process(_session, emails, _request):
        progress = PipelineProgress(len(emails), publish=store.report_pipeline)
        for email_id in emails:
            progress.email_downloaded(email_id)
            progress.email_planned(email_id, documents=1, urls=1)
        for email_id in emails:
            progress.document_done(email_id)
        for email_id in emails:
            progress.url_done(email_id)
        store.report_phase(Phase.ARCHIVE, 2, 4)
        store.report_phase(Phase.RETRY_WAIT, 1, 2)
        store.report_phase(Phase.RETRY_URLS, 1, 1)
        store.report_phase(Phase.FINALIZE)
        return type("Report", (), {"can_complete": True, "archived_count": 2})()

    coordinator = RunCoordinator(
        RunLifecycle(),
        store,
        RunDependencies(
            connect=connect,
            scan=scan,
            process=process,
            report_service=ReportService(),
        ),
    )
    request = RunRequest("run", "2026-06-01", "2026-06-13", str(tmp_path), "", "account", "qq")
    handle = coordinator._lifecycle.begin(request.run_id, tmp_path / "staging")
    store.reset(request.run_id)
    coordinator.run(request, handle=handle)

    progress = [snapshot["progress"] for snapshot in snapshots]
    assert progress == sorted(progress)
    assert progress[-1] == 100
    reported_phases = []
    for snapshot in snapshots:
        if snapshot["phase"] and snapshot["phase"] != (reported_phases or [None])[-1]:
            reported_phases.append(snapshot["phase"])
    assert reported_phases == [
        "CONNECT",
        "SCAN",
        "DOWNLOAD",
        "EXTRACT",
        "RECOVER_URLS",
        "ARCHIVE",
        "RETRY_WAIT",
        "RETRY_URLS",
        "FINALIZE",
        "REPORT",
    ]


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
        self.events = []
        self.store = RunStateStore(event_sink=self.events.append)
        self.store.reset("run", run_state="running")

    def _report_phase_progress(self, phase, done=0, total=None):
        self.store.report_phase(phase, done, total)

    def _report_pipeline_progress(self, pipeline):
        self.store.report_pipeline(pipeline)

    def _safe_emit_stage_event(self, *_args, **_kwargs):
        return None

    def _commit_output_state(self, *_args):
        return None


def _run_session(tmp_path: Path, url_count: int) -> _StoreBackedApi:
    from app_api import _ProcessingPipelineSession

    api = _StoreBackedApi()
    session = _ProcessingPipelineSession(
        api=api,
        candidates=_session_candidates(url_count),
        pipeline=ExtractionPipeline(
            local_parser=lambda candidate: {"sequence": candidate.sequence},
            remote_extractor=lambda _candidate: pytest.fail("remote must not run"),
        ),
        archive_service=_RetainingArchiveService(),
        save_path=str(tmp_path),
        output_state_dir=str(tmp_path / "state"),
        working_history={},
        business_records={},
        sidecar={},
        trace_store=_TraceStore(),
        owned_extractor=None,
        url_recovery_scheduler=DeferredUrlRecoveryScheduler(),
    )
    session.run()
    return api


def test_session_counts_each_stage_against_its_own_total_and_never_moves_back(tmp_path):
    api = _run_session(tmp_path, url_count=3)

    progress = [event["progress"] for event in api.events]
    staged = [event["stages"] for event in api.events if event["stages"]]
    assert progress == sorted(progress)
    assert staged[-1] == {
        "download": {"done": 5, "total": 5},
        "extract": {"done": 2, "total": 2},
        "urls": {"done": 3, "total": 3},
    }
    assert [event["status_text"] for event in api.events if event["phase"] == "ARCHIVE"] == [
        "正在归档发票（0/5）",
        "正在归档发票（2/5）",
        "正在归档发票（5/5）",
    ]
    assert api.store.snapshot()["phase"] == "FINALIZE"
    assert api.store.snapshot()["progress"] == Phase.FINALIZE.start


def test_session_without_url_candidates_completes_the_concurrent_span(tmp_path):
    api = _run_session(tmp_path, url_count=0)

    staged = [event for event in api.events if event["stages"]]
    assert staged[-1]["stages"]["urls"] == {"done": 0, "total": 0}
    assert staged[-1]["progress"] in {WORK_END - 1, WORK_END}
    assert staged[-1]["status_text"] == "正在识别发票（2/2）"
    assert api.store.snapshot()["progress"] == Phase.FINALIZE.start


def test_progress_report_keeps_logs_written_directly_to_legacy_fields():
    from app_api import InvoiceAppAPI

    api = InvoiceAppAPI()
    api._run_state_store.reset("run", run_state="running")
    api._append_log("信息", "共匹配到 21 封邮件。")
    progress = PipelineProgress(21, publish=api._report_pipeline_progress)
    for index in range(3):
        progress.email_downloaded(f"m{index}")

    frontend = api.get_progress()

    assert frontend["logs"][-1]["msg"] == "共匹配到 21 封邮件。"
    assert frontend["status_text"] == "正在下载邮件（3/21）"
    assert frontend["progress"] == progress.snapshot().percent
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

    progress = PipelineProgress(1, publish=broken_reporter)
    progress.email_downloaded("m1")
    assert progress.snapshot().emails_done == 1


def test_running_snapshot_text_follows_latest_progress_even_if_legacy_sync_writes_stale_text():
    store = RunStateStore()
    store.reset("run", run_state="running")
    progress = PipelineProgress(1, publish=store.report_pipeline)
    progress.email_downloaded("m1")
    progress.email_planned("m1", documents=0, urls=5)
    store.update(status_text="正在识别发票（9/9）")

    assert store.frontend_snapshot()["status_text"] == "正在获取网页发票（0/5）"

    store.report_phase(Phase.RETRY_URLS, 1, 2)
    store.update(status_text="正在识别发票（9/9）")
    assert store.frontend_snapshot()["status_text"] == "正在重试网页发票（1/2）"
    assert store.frontend_snapshot()["stages"] == {}

    store.update(stop_requested=True, status_text="正在安全停止...")
    assert store.frontend_snapshot()["status_text"] == "正在安全停止..."
