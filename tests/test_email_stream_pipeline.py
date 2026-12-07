"""按邮件流水线的行为：下载、识别、网页发票并发推进，落盘集中在收尾；归档结果、停止、失败、额度耗尽各自的终态。"""
from __future__ import annotations

from pathlib import Path
import random
import threading
import time

import pytest

from app_api import ProcessingLoopFailure, _EmailStreamPlanner, _ProcessingPipelineSession
from archive_service import ArchiveService
from deferred_url_recovery import DeferredUrlRecoveryScheduler
from extraction_pipeline import ExtractionPipeline
from glm_runtime import GlmRequestError


def _number(index: int) -> str:
    return f"2611000000000000{index:04d}"


def _attachment(email_id: str, number: str, **extra) -> dict:
    return {
        "filepath": f"C:/staging/{email_id}-{number}.pdf",
        "email_id": email_id,
        "number": number,
        **extra,
    }


def _provider_link(email_id: str, number: str, **extra) -> dict:
    url = f"https://provider.example/{email_id}/{number}"
    return {
        "filepath": url,
        "source_url": url,
        "email_id": email_id,
        "is_url": True,
        "provider_family": "baiwang",
        "provider_group_key": f"{email_id}:{number}",
        "provider_expected_fields": {"invoice_number": number},
        "number": number,
        **extra,
    }


def _invoice(candidate) -> dict:
    return {
        "info_json": {
            "InvoiceNumber": candidate.metadata["number"],
            "is_invoice": True,
            "Type": "餐饮",
        }
    }


class _Api:
    def __init__(self):
        self._stop_requested = False
        self.commits = 0
        self.output_states = []

    def _safe_emit_stage_event(self, *_args, **_kwargs):
        return None

    def _commit_output_state(self, *_args):
        self.commits += 1

    def _mark_output_run_state(self, _state_dir, status, **_extra):
        self.output_states.append(status)


class _TraceStore:
    def __init__(self):
        self.records = {}

    def set_fields(self, document_id, **fields):
        self.records.setdefault(document_id, {}).update(fields)

    def get_record(self, document_id):
        return self.records.get(document_id)


class _Harness:
    """真实的识别流、恢复调度器和归档服务，只把解析、抓取和落盘换成可控的替身。"""

    def __init__(self, tmp_path: Path, *, remote=None, fetch=None, local_delay=None):
        self.root = tmp_path / "output"
        self.root.mkdir(parents=True, exist_ok=True)
        self.api = _Api()
        self.trace = _TraceStore()
        self.fetched = []
        self.archived = []
        self.writer_threads = set()
        self.remote_calls = []
        self.not_invoices_at_archive = set()
        self._remote = remote or _invoice
        self._fetch = fetch or _invoice
        self._local_delay = local_delay or (lambda _candidate: 0.0)
        abort = threading.Event()

        def stop_requested():
            return self.api._stop_requested or abort.is_set()

        def local(candidate):
            time.sleep(self._local_delay(candidate))
            if candidate.identity.source_kind == "url":
                self.fetched.append(candidate.metadata["number"])
                return self._fetch(candidate)
            if candidate.metadata.get("needs_model"):
                return None
            return _invoice(candidate)

        def remote_extractor(candidate):
            self.remote_calls.append(candidate.metadata["number"])
            return self._remote(candidate)

        def normalize(outcome):
            info = dict(outcome.to_legacy_payload()["info_json"])
            if (
                outcome.candidate.identity.source_kind != "url"
                and info["InvoiceNumber"] in self.not_invoices_at_archive
            ):
                info = {"InvoiceNumber": f"receipt-{info['InvoiceNumber']}", "is_invoice": False}
            self.trace.set_fields(
                outcome.candidate.identity.document_id, normalized_fields=info
            )
            return info

        def write(outcome, info, _category, root):
            self.writer_threads.add(threading.current_thread().name)
            if info is None:
                return ""
            kind = outcome.candidate.identity.source_kind
            path = Path(root) / f"{info['InvoiceNumber']}.pdf"
            path.write_text(kind, encoding="utf-8")
            self.archived.append((outcome.candidate.sequence, kind, info["InvoiceNumber"]))
            return str(path)

        self.session = _ProcessingPipelineSession(
            api=self.api,
            candidates=[],
            pipeline=ExtractionPipeline(
                local_parser=local,
                remote_extractor=remote_extractor,
                max_workers=4,
                stop_requested=stop_requested,
            ),
            archive_service=ArchiveService(
                normalizer=normalize,
                archive_operation=write,
                dedupe_key=lambda _outcome, info: info["InvoiceNumber"],
            ),
            save_path=str(self.root),
            output_state_dir=str(tmp_path / "state"),
            working_history=set(),
            business_records={},
            sidecar={},
            trace_store=self.trace,
            url_recovery_scheduler=DeferredUrlRecoveryScheduler(
                max_workers=4, stop_requested=stop_requested
            ),
            abort_event=abort,
        )

    def files(self) -> dict[str, str]:
        return {
            path.name: path.read_text(encoding="utf-8")
            for path in sorted(self.root.iterdir())
        }


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_link_is_decided_when_its_email_is_recognized_while_download_continues(tmp_path):
    harness = _Harness(tmp_path)
    seen_before_download_finished = {}

    def feed(emit):
        emit("m1", [_attachment("m1", _number(1)), _provider_link("m1", _number(1)), _provider_link("m1", _number(2))])
        seen_before_download_finished["fetched"] = _wait(lambda: harness.fetched == [_number(2)])
        seen_before_download_finished["files"] = harness.files()
        emit("m2", [_attachment("m2", _number(3))])

    report = harness.session.run(feed, emails_total=2)

    assert seen_before_download_finished == {"fetched": True, "files": {}}
    assert harness.fetched == [_number(2)]
    assert harness.files() == {
        f"{_number(1)}.pdf": "attachment",
        f"{_number(2)}.pdf": "url",
        f"{_number(3)}.pdf": "attachment",
    }
    redundant = [
        item.outcome.reason_code for item in report.outcomes if item.outcome.status == "retained"
    ]
    assert redundant == ["PROVIDER_URL_REDUNDANT_WITH_ARCHIVED_INVOICE"]
    assert report.can_complete is True
    assert harness.api.commits == 1


def test_attachment_in_a_later_email_wins_over_a_link_that_was_already_fetched(tmp_path):
    harness = _Harness(tmp_path)

    def feed(emit):
        emit("m1", [_provider_link("m1", _number(1))])
        assert _wait(lambda: harness.fetched == [_number(1)])
        emit("m2", [_attachment("m2", _number(1))])

    report = harness.session.run(feed, emails_total=2)

    assert harness.files() == {f"{_number(1)}.pdf": "attachment"}
    assert harness.session.url_fetches_discarded == 1
    assert [
        (item.outcome.candidate.identity.source_kind, item.outcome.status, item.outcome.reason_code)
        for item in report.outcomes
    ] == [
        ("url", "retained", "PROVIDER_URL_REDUNDANT_WITH_ARCHIVED_INVOICE"),
        ("attachment", "resolved", ""),
    ]
    assert report.can_complete is True


def test_link_skipped_for_an_attachment_that_does_not_archive_as_an_invoice_is_fetched_late(tmp_path):
    harness = _Harness(tmp_path)
    harness.not_invoices_at_archive.add(_number(1))

    def feed(emit):
        emit("m1", [_attachment("m1", _number(1)), _provider_link("m1", _number(1))])
        emit("m2", [_attachment("m2", _number(2))])

    report = harness.session.run(feed, emails_total=2)

    assert harness.fetched == [_number(1)]
    assert harness.session.url_fetches_late == 1
    assert harness.files() == {
        f"receipt-{_number(1)}.pdf": "attachment",
        f"{_number(1)}.pdf": "url",
        f"{_number(2)}.pdf": "attachment",
    }
    assert report.can_complete is True


def test_failed_link_is_reconciled_against_an_attachment_from_a_later_email(tmp_path):
    def fetch(candidate):
        from extraction_pipeline import ExtractionOutcome

        return ExtractionOutcome.unresolved(candidate, "URL_AUTH_WALL_DETECTED")

    harness = _Harness(tmp_path, fetch=fetch)

    def feed(emit):
        emit("m1", [_provider_link("m1", _number(1))])
        assert _wait(lambda: harness.fetched == [_number(1)])
        emit("m2", [_attachment("m2", _number(1))])

    report = harness.session.run(feed, emails_total=2)

    assert report.can_complete is True
    assert report.unresolved_count == 0
    assert harness.files() == {f"{_number(1)}.pdf": "attachment"}


def _mailbox(rng: random.Random, emails: int = 14):
    """每个发票号可能同时出现在附件和链接里，也可能跨邮件重复。"""
    batches = []
    for index in range(emails):
        email_id = f"m{index:02d}"
        sources = []
        for _ in range(rng.randint(0, 2)):
            sources.append(
                _attachment(email_id, _number(rng.randint(1, 12)), needs_model=rng.random() < 0.4)
            )
        for _ in range(rng.randint(0, 3)):
            sources.append(_provider_link(email_id, _number(rng.randint(1, 12))))
        batches.append((email_id, sources))
    return batches


def test_archived_set_does_not_depend_on_timing(tmp_path):
    def run(seed: int | None, root: Path):
        delays = random.Random(seed)
        lock = threading.Lock()

        def jitter(_candidate=None):
            if seed is None:
                return 0.0
            with lock:
                return delays.random() * 0.004

        def slow(candidate):
            time.sleep(jitter())
            return _invoice(candidate)

        root.mkdir(exist_ok=True)
        harness = _Harness(root, remote=slow, fetch=slow, local_delay=jitter)
        batches = _mailbox(random.Random(2026))

        def feed(emit):
            for email_id, sources in batches:
                time.sleep(jitter())
                emit(email_id, sources)

        report = harness.session.run(feed, emails_total=len(batches))
        primaries = [item for item in harness.archived if item[1] == "attachment"]
        assert primaries == sorted(primaries)
        assert report.can_complete is True
        return harness.files(), {
            item.outcome.candidate.sequence: (item.outcome.status, item.outcome.reason_code, item.duplicate)
            for item in report.outcomes
        }

    baseline = run(None, tmp_path / "baseline")
    assert baseline[0]
    for seed in range(8):
        assert run(seed, tmp_path / f"seed-{seed}") == baseline


def test_archive_never_runs_on_two_threads_at_once(tmp_path):
    active = 0
    overlapped = []
    lock = threading.Lock()
    harness = _Harness(tmp_path)
    operation = harness.session._archive_service._archive_operation

    def guarded(*args):
        nonlocal active
        with lock:
            active += 1
            overlapped.append(active > 1)
        try:
            time.sleep(0.002)
            return operation(*args)
        finally:
            with lock:
                active -= 1

    harness.session._archive_service._archive_operation = guarded
    batches = _mailbox(random.Random(5))

    harness.session.run(
        lambda emit: [emit(email_id, sources) for email_id, sources in batches],
        emails_total=len(batches),
    )

    assert overlapped and not any(overlapped)
    assert harness.writer_threads == {threading.current_thread().name}


def test_stop_during_download_leaves_nothing_on_disk_and_does_not_commit(tmp_path):
    harness = _Harness(tmp_path)
    release = threading.Event()

    def remote(candidate):
        assert release.wait(5)
        return _invoice(candidate)

    harness._remote = remote

    def feed(emit):
        emit("m1", [_attachment("m1", _number(1)), _provider_link("m1", _number(2))])
        assert _wait(lambda: harness.fetched == [_number(2)])
        emit("m2", [_attachment("m2", _number(3), needs_model=True), _provider_link("m2", _number(4))])
        assert _wait(lambda: harness.remote_calls == [_number(3)])
        harness.api._stop_requested = True
        release.set()
        emit("m3", [_attachment("m3", _number(5)), _provider_link("m3", _number(6))])

    assert harness.session.run(feed, emails_total=3) is None

    assert harness.files() == {}
    assert harness.fetched == [_number(2)]
    assert harness.api.commits == 0
    assert "cancelled" in harness.session.primary_statuses


def test_stop_while_links_are_being_fetched_leaves_nothing_on_disk(tmp_path):
    harness = _Harness(tmp_path)
    entered = threading.Event()

    def fetch(candidate):
        entered.set()
        harness.api._stop_requested = True
        return _invoice(candidate)

    harness._fetch = fetch

    def feed(emit):
        emit("m1", [_attachment("m1", _number(1))])
        emit(
            "m2",
            [
                _provider_link("m2", _number(2), provider_group_key="shared"),
                _provider_link("m2", _number(3), provider_group_key="shared"),
            ],
        )
        assert entered.wait(5)

    assert harness.session.run(feed, emails_total=2) is None

    assert harness.fetched == [_number(2)]
    assert harness.files() == {}
    assert harness.api.commits == 0
    assert harness.api.output_states == []


def test_rerun_after_a_stop_produces_the_same_files_as_a_clean_run(tmp_path):
    batches = _mailbox(random.Random(11))

    def feed_all(emit):
        for email_id, sources in batches:
            emit(email_id, sources)

    clean = _Harness(tmp_path / "clean")
    clean.session.run(feed_all, emails_total=len(batches))

    stopped = _Harness(tmp_path / "stopped")

    def feed_then_stop(emit):
        for index, (email_id, sources) in enumerate(batches):
            if index == len(batches) // 2:
                stopped.api._stop_requested = True
            emit(email_id, sources)

    assert stopped.session.run(feed_then_stop, emails_total=len(batches)) is None
    assert stopped.files() == {}

    rerun = _Harness(tmp_path / "stopped")
    report = rerun.session.run(feed_all, emails_total=len(batches))

    assert report.can_complete is True
    assert rerun.files() == clean.files() != {}


def test_download_failure_midway_propagates_and_stops_work_in_flight(tmp_path):
    harness = _Harness(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def remote(candidate):
        started.set()
        assert release.wait(5)
        return _invoice(candidate)

    harness._remote = remote

    class MailboxBroken(RuntimeError):
        pass

    def feed(emit):
        emit("m1", [_attachment("m1", _number(1)), _provider_link("m1", _number(9))])
        emit("m2", [_attachment("m2", _number(2), needs_model=True)])
        emit("m3", [_attachment("m3", _number(3), needs_model=True), _provider_link("m3", _number(8))])
        assert started.wait(5)
        threading.Timer(0.05, release.set).start()
        raise MailboxBroken("fetch failed")

    with pytest.raises(MailboxBroken):
        harness.session.run(feed, emails_total=5)

    assert harness.files() == {}
    assert _number(8) not in harness.fetched
    assert harness.api.commits == 0


def test_quota_exhaustion_midway_still_archives_local_results_then_fails_closed(tmp_path):
    def remote(candidate):
        if candidate.metadata["number"] == _number(2):
            raise GlmRequestError("text", http_status=402, reason="http_error")
        return _invoice(candidate)

    harness = _Harness(tmp_path, remote=remote)
    progress = []
    harness.api._report_pipeline_progress = progress.append

    def feed(emit):
        emit("m1", [_attachment("m1", _number(1))])
        emit("m2", [_attachment("m2", _number(2), needs_model=True)])
        # 发票 2 的 402 识别结果落定后熔断才生效，之后再送发票 3。
        assert _wait(lambda: progress and progress[-1].documents_done == 2)
        emit("m3", [_attachment("m3", _number(3), needs_model=True)])
        emit("m4", [_attachment("m4", _number(4))])

    with pytest.raises(ProcessingLoopFailure, match="PROCESSING_PIPELINE_INCOMPLETE"):
        harness.session.run(feed, emails_total=4)

    assert harness.remote_calls == [_number(2)]
    assert harness.files() == {
        f"{_number(1)}.pdf": "attachment",
        f"{_number(4)}.pdf": "attachment",
    }
    assert "quota_exhausted" in harness.session.primary_statuses
    assert harness.api.commits == 0
    assert harness.api.output_states == ["failed"]


def test_download_waits_when_recognition_falls_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(_EmailStreamPlanner, "BACKLOG_EMAILS", 2)
    release = threading.Event()
    harness = _Harness(
        tmp_path, local_delay=lambda _candidate: 0.0 if release.wait(5) else 0.0
    )
    emitted = []

    def feed(emit):
        for index in range(6):
            emit(f"m{index}", [_attachment(f"m{index}", _number(index))])
            emitted.append(index)

    worker = threading.Thread(target=lambda: harness.session.run(feed, emails_total=6))
    worker.start()
    assert _wait(lambda: len(emitted) >= 2)
    time.sleep(0.2)
    held_back = len(emitted)
    release.set()
    worker.join(5)

    assert not worker.is_alive()
    assert held_back <= 3
    assert len(emitted) == 6
    assert len(harness.files()) == 6


def test_planner_failure_surfaces_instead_of_hanging_the_download(tmp_path):
    harness = _Harness(tmp_path)

    def broken_sink(_candidate):
        raise OSError("trace store gone")

    harness.session._candidate_sink = broken_sink

    def feed(emit):
        for index in range(200):
            emit(f"m{index}", [_attachment(f"m{index}", _number(index))])

    with pytest.raises((OSError, RuntimeError)):
        harness.session.run(feed, emails_total=200)

    assert harness.files() == {}
    assert harness.api.commits == 0


def test_same_link_twice_in_one_email_keeps_one_outcome_per_occurrence(tmp_path):
    harness = _Harness(tmp_path)
    link = _provider_link("m1", _number(1))

    report = harness.session.run(
        lambda emit: emit("m1", [dict(link), dict(link)]), emails_total=1
    )

    occurrences = [item.outcome.candidate for item in report.outcomes]
    assert len({candidate.identity.document_id for candidate in occurrences}) == 1
    assert [candidate.sequence for candidate in occurrences] == [0, 1]
