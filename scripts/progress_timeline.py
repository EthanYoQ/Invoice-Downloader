"""在隔离的设置目录里驱动一次真实拉取，逐秒记录进度，输出各进度值的停留时长。

用法：python scripts/progress_timeline.py --out <目录> --date-from 2026-06-01 --date-to 2026-06-13

凭据从本机已保存的设置读取，复制到 <目录>/appdata 后再运行，原设置文件不会被改写。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def isolate_settings(out_dir: Path) -> None:
    source = Path(os.environ["APPDATA"]) / "InvoiceFlowAI" / "user_settings.json"
    roaming = out_dir / "appdata" / "Roaming"
    local = out_dir / "appdata" / "Local"
    (roaming / "InvoiceFlowAI").mkdir(parents=True, exist_ok=True)
    local.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, roaming / "InvoiceFlowAI" / "user_settings.json")
    os.environ["APPDATA"] = str(roaming)
    os.environ["LOCALAPPDATA"] = str(local)


def dwell_table(samples: list[dict]) -> list[dict]:
    rows: list[dict] = []
    for previous, current in zip(samples, samples[1:]):
        key = (previous["progress"], previous["status_text"])
        if rows and (rows[-1]["progress"], rows[-1]["status_text"]) == key:
            rows[-1]["seconds"] += current["t"] - previous["t"]
        else:
            rows.append({"progress": key[0], "status_text": key[1], "seconds": current["t"] - previous["t"]})
    for row in rows:
        row["seconds"] = round(row["seconds"], 1)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--date-from", required=True)
    parser.add_argument("--date-to", required=True)
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    args = parser.parse_args()

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    isolate_settings(out_dir)
    sys.path.insert(0, str(REPO_ROOT))
    os.chdir(REPO_ROOT)

    import user_settings
    from app_api import InvoiceAppAPI

    saved = user_settings.UserSettingsStore().load()
    api = InvoiceAppAPI()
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
            if not snapshot.get("is_running") and snapshot.get("run_state") in {"completed", "failed", "cancelled", "idle"} and sample["t"] > 2:
                break
            time.sleep(args.poll_seconds)

    results = api.get_results()
    report = {
        "elapsed_seconds": samples[-1]["t"],
        "final_state": samples[-1]["run_state"],
        "summary": results.get("summary"),
        "dwell": dwell_table(samples),
        "longest_dwell_share": round(
            max(row["seconds"] for row in dwell_table(samples)) / max(samples[-1]["t"], 0.01), 3
        ) if len(samples) > 1 else 1.0,
    }
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
