import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

import user_settings

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "progress_timeline.py"
SAVED = {"email": "test@example.invalid", "auth_code": "test-auth", "api_key": "test-key"}


def _load_script():
    spec = importlib.util.spec_from_file_location("progress_timeline_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0, "poll interval must advance the clock"
        self.now += seconds
        assert self.now < 10_000, "polling loop never ended"


def _run(monkeypatch, tmp_path, snapshots, *extra_args):
    """snapshots: (progress, status_text, run_state, is_running)；最后一个会一直重复。"""
    script = _load_script()
    clock = _Clock()
    monkeypatch.setattr(script, "time", clock)
    seen = {}

    class FakeAPI:
        def __init__(self):
            self._settings_store = user_settings.UserSettingsStore()
            self._index = 0
            seen["api"] = self

        def start_processing(self, *args):
            seen["settings_path"] = Path(self._settings_store.settings_path)
            seen["settings_at_start"] = self._settings_store.load()
            self._settings_store.save({**SAVED, "company": "changed-during-run"})
            return {"success": True}

        def get_progress(self):
            progress, status, state, running = snapshots[min(self._index, len(snapshots) - 1)]
            self._index += 1
            return {"progress": progress, "status_text": status, "run_state": state, "is_running": running}

        def stop_processing(self):
            seen["stopped"] = True

        def get_results(self):
            return {"summary": {}}

    monkeypatch.setitem(sys.modules, "app_api", types.SimpleNamespace(InvoiceAppAPI=FakeAPI))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--out", str(tmp_path / "out"),
        "--date-from", "2026-06-01", "--date-to", "2026-06-13", *extra_args,
    ])
    monkeypatch.chdir(tmp_path)
    code = script.main()
    report = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    return code, report, seen


@pytest.fixture()
def saved_settings():
    store = user_settings.UserSettingsStore()
    store.save(SAVED)
    return Path(store.settings_path)


def test_failed_run_exits_nonzero(monkeypatch, tmp_path, saved_settings):
    code, report, _seen = _run(monkeypatch, tmp_path, [
        (10, "连接邮箱", "running", True),
        (10, "邮箱认证失败", "failed", False),
    ])

    assert report["final_state"] == "failed"
    assert code != 0


def test_completed_run_exits_zero(monkeypatch, tmp_path, saved_settings):
    code, _report, _seen = _run(monkeypatch, tmp_path, [
        (50, "识别中", "running", True),
        (100, "完成", "completed", False),
    ])

    assert code == 0


def test_run_uses_a_private_settings_copy_outside_out_dir(monkeypatch, tmp_path, saved_settings):
    original = saved_settings.read_bytes()

    _code, _report, seen = _run(monkeypatch, tmp_path, [(100, "完成", "completed", False)])

    assert seen["settings_at_start"]["auth_code"] == SAVED["auth_code"]
    assert seen["settings_path"] != saved_settings
    assert not seen["settings_path"].is_relative_to(tmp_path / "out")
    assert not seen["settings_path"].exists()
    assert saved_settings.read_bytes() == original
    assert not list((tmp_path / "out").rglob("user_settings.json"))


def test_non_positive_poll_interval_is_rejected_before_the_run(monkeypatch, tmp_path, saved_settings):
    with pytest.raises(SystemExit):
        _run(monkeypatch, tmp_path, [(100, "完成", "completed", False)], "--poll-seconds", "0")


def test_run_that_never_ends_is_stopped_at_the_time_limit(monkeypatch, tmp_path, saved_settings):
    code, report, seen = _run(
        monkeypatch, tmp_path, [(40, "识别中", "running", True)], "--max-seconds", "30"
    )

    assert seen.get("stopped") is True
    assert report["elapsed_seconds"] >= 30
    assert code != 0


def test_longest_dwell_counts_one_percentage_across_status_changes(monkeypatch, tmp_path, saved_settings):
    _code, report, _seen = _run(monkeypatch, tmp_path, [
        (10, "扫描", "running", True),
        (40, "识别 1/3", "running", True),
        (40, "识别 2/3", "running", True),
        (40, "识别 3/3", "running", True),
        (100, "完成", "completed", False),
    ])

    assert report["longest_dwell_share"] == 0.75
