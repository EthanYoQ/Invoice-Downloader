"""在隔离的设置目录里驱动一次真实拉取，逐秒记录进度，输出各进度值的停留时长。

用法：python scripts/progress_timeline.py --out <目录> --date-from 2026-06-01 --date-to 2026-06-13

凭据从本机已保存的设置读取，复制到系统临时目录里的私有设置文件后再运行，结束时删除，
原设置文件不会被改写，<目录> 里只留时间线和报告。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


TERMINAL_STATES = {"completed", "failed", "cancelled", "idle"}


def positive_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("必须是大于 0 的有限数")
    return seconds


def dwell_table(samples: list[dict], fields=("progress", "status_text")) -> list[dict]:
    rows: list[dict] = []
    for previous, current in zip(samples, samples[1:]):
        key = {field: previous[field] for field in fields}
        if rows and all(rows[-1][field] == key[field] for field in fields):
            rows[-1]["seconds"] += current["t"] - previous["t"]
        else:
            rows.append({**key, "seconds": current["t"] - previous["t"]})
    for row in rows:
        row["seconds"] = round(row["seconds"], 1)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--date-from", required=True)
    parser.add_argument("--date-to", required=True)
    parser.add_argument("--poll-seconds", type=positive_seconds, default=1.0)
    parser.add_argument("--max-seconds", type=positive_seconds, default=3600.0)
    args = parser.parse_args()

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(REPO_ROOT))
    os.chdir(REPO_ROOT)

    import user_settings
    from app_api import InvoiceAppAPI

    saved = user_settings.UserSettingsStore().load()
    with tempfile.TemporaryDirectory(prefix="invoiceflow-timeline-") as private_dir:
        # 运行中会读写设置，换成私有副本，原设置文件和 --out 目录都不留凭据。
        store = user_settings.UserSettingsStore(os.path.join(private_dir, "user_settings.json"))
        store.save(saved)
        try:
            api = InvoiceAppAPI()
            api._settings_store = store
            return run_timeline(api, saved, args, out_dir)
        finally:
            store.clear()


def run_timeline(api, saved: dict, args, out_dir: Path) -> int:
    output_dir = out_dir / "output"
    started = time.monotonic()
    result = api.start_processing(
        "", str(output_dir), args.date_from, args.date_to,
        saved["email"], saved["auth_code"], saved["api_key"],
    )
    if not result.get("success"):
        print(json.dumps({"started": False, "message": result.get("message")}, ensure_ascii=False))
        return 2

    samples: list[dict] = []
    stop_requested = False
    with open(out_dir / "timeline.jsonl", "w", encoding="utf-8") as timeline:
        while True:
            snapshot = api.get_progress()
            sample = {
                "t": round(time.monotonic() - started, 2),
                "progress": snapshot.get("progress"),
                "status_text": snapshot.get("status_text"),
                "run_state": snapshot.get("run_state"),
                "phase": snapshot.get("phase"),
                "phase_done": snapshot.get("phase_done"),
                "phase_total": snapshot.get("phase_total"),
                "run_elapsed_seconds": snapshot.get("elapsed_seconds"),
                "stats": snapshot.get("stats"),
                "last_log": (snapshot.get("logs") or [{}])[-1].get("msg", ""),
            }
            samples.append(sample)
            timeline.write(json.dumps(sample, ensure_ascii=False) + "\n")
            timeline.flush()
            if not snapshot.get("is_running") and snapshot.get("run_state") in TERMINAL_STATES and sample["t"] > 2:
                break
            if sample["t"] >= args.max_seconds and not stop_requested:
                api.stop_processing()
                stop_requested = True
            time.sleep(args.poll_seconds)

    results = api.get_results()
    progress_dwell = dwell_table(samples, fields=("progress",))
    report = {
        "elapsed_seconds": samples[-1]["t"],
        "final_state": samples[-1]["run_state"],
        "summary": results.get("summary"),
        "dwell": dwell_table(samples),
        "longest_dwell_share": round(
            max(row["seconds"] for row in progress_dwell) / max(samples[-1]["t"], 0.01), 3
        ) if progress_dwell else 1.0,
    }
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["final_state"] == "completed" and not stop_requested else 1


if __name__ == "__main__":
    raise SystemExit(main())
