from __future__ import annotations

from enum import Enum


class Phase(Enum):
    CONNECT = (0, 3, "正在连接邮箱", True)
    # 扫描阶段的计数是扫描器内部单位（整箱到达时间 + 候选日期头），对用户没有意义，只推进百分比。
    SCAN = (3, 12, "正在筛选日期范围内的邮件", False)
    DOWNLOAD = (12, 35, "正在下载邮件", True)
    EXTRACT = (35, 65, "正在识别发票", True)
    RECOVER_URLS = (65, 92, "正在获取网页发票", True)
    ARCHIVE = (92, 96, "正在归档发票", True)
    REPORT = (96, 99, "正在生成运行报告", True)

    def __init__(self, start: int, end: int, label: str, shows_counts: bool):
        self.start = start
        self.end = end
        self.label = label
        self.shows_counts = shows_counts


def phase_progress(phase: Phase, done: int = 0, total: int | None = None) -> tuple[int, str]:
    """total 为 None 表示阶段刚开始、总数未知；为 0 表示阶段无事可做，直接到区间终点。"""
    if total is None:
        return phase.start, phase.label
    if total <= 0:
        return phase.end, phase.label
    done = max(0, min(int(done), int(total)))
    percent = phase.start + (phase.end - phase.start) * done // total
    if not phase.shows_counts:
        return percent, phase.label
    return percent, f"{phase.label}（{done}/{total}）"
