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


def _run(monkeypatch, tmp_path, snapshots, *extra_args, after_stop=()):
    """snapshots: (progress, status_text, run_state, is_running)；最后一个会一直重复。
    after_stop 非空时，停止后改按它出快照。"""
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
            source = after_stop if seen.get("stopped") and after_stop else snapshots
            progress, status, state, running = source[min(self._index, len(source) - 1)]
            self._index += 1
            seen.setdefault("settings_present", []).append(Path(self._settings_store.settings_path).exists())
            return {"progress": progress, "status_text": status, "run_state": state, "is_running": running}

        def stop_processing(self):
            seen["stopped"] = True
            self._index = 0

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
def saved_settings(monkeypatch):
    monkeypatch.setattr(user_settings, "_is_macos", lambda: False)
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


@pytest.mark.parametrize("option", ["--poll-seconds", "--max-seconds"])
@pytest.mark.parametrize("value", ["0", "nan", "inf"])
def test_unusable_durations_are_rejected_before_the_run(monkeypatch, tmp_path, saved_settings, option, value):
    with pytest.raises(SystemExit):
        _run(monkeypatch, tmp_path, [(100, "完成", "completed", False)], option, value)


def test_run_that_never_ends_is_stopped_at_the_time_limit(monkeypatch, tmp_path, saved_settings):
    code, report, seen = _run(
        monkeypatch, tmp_path, [(40, "识别中", "running", True)], "--max-seconds", "30",
        after_stop=[(40, "正在停止", "running", True), (40, "已安全停止", "completed", False)],
    )

    assert seen.get("stopped") is True
    assert report["elapsed_seconds"] >= 30
    assert code != 0


def test_stopped_run_is_reported_after_the_worker_ends(monkeypatch, tmp_path, saved_settings):
    code, report, seen = _run(
        monkeypatch, tmp_path, [(40, "识别中", "running", True)], "--max-seconds", "30",
        after_stop=[(40, "正在停止", "running", True)] * 3 + [(40, "已安全停止", "completed", False)],
    )

    last = json.loads((tmp_path / "out" / "timeline.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert (report["final_state"], last["status_text"]) == ("completed", "已安全停止")
    assert all(seen["settings_present"])
    assert code != 0


@pytest.fixture()
def simulated_macos(monkeypatch, tmp_path):
    writes = []
    keyring = types.SimpleNamespace(
        set_password=lambda *args: writes.append(args),
        get_password=lambda *_args: None,
        delete_password=lambda *args: writes.append(args),
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    return writes


def test_timeline_tests_on_macos_stay_out_of_the_home_settings_and_keychain(
    simulated_macos, monkeypatch, tmp_path, saved_settings
):
    _run(monkeypatch, tmp_path, [(100, "完成", "completed", False)])

    assert simulated_macos == []
    assert not (tmp_path / "home").exists()


def test_longest_dwell_counts_one_percentage_across_status_changes(monkeypatch, tmp_path, saved_settings):
    _code, report, _seen = _run(monkeypatch, tmp_path, [
        (10, "扫描", "running", True),
        (40, "识别 1/3", "running", True),
        (40, "识别 2/3", "running", True),
        (40, "识别 3/3", "running", True),
        (100, "完成", "completed", False),
    ])

    assert report["longest_dwell_share"] == 0.75
