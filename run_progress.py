from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import threading
from typing import Any, Callable, Mapping


class Phase(Enum):
    """顺序阶段：同一时刻只有一个在跑，各占一段不重叠的百分比。"""

    CONNECT = (0, 3, "正在连接邮箱", True)
    # 扫描阶段的计数是扫描器内部单位（整箱到达时间 + 候选日期头），对用户没有意义，只推进百分比。
    SCAN = (3, 12, "正在筛选日期范围内的邮件", False)
    # 冷却期按已等待的时间推进，计数对用户没有意义，只推进百分比。
    ARCHIVE = (90, 93, "正在归档发票", True)
    RETRY_WAIT = (93, 95, "正在等待发票平台恢复后重试", False)
    RETRY_URLS = (95, 96, "正在重试网页发票", True)
    FINALIZE = (96, 97, "正在整理归档文件", False)
    REPORT = (97, 99, "正在生成运行报告", True)

    def __init__(self, start: int, end: int, label: str, shows_counts: bool):
        self.start = start
        self.end = end
        self.label = label
        self.shows_counts = shows_counts


class Stage(Enum):
    """并发段：下载、识别、网页发票同时运行，共用 PIPELINE_START 到 PIPELINE_END 这段百分比。"""

    DOWNLOAD = ("download", "正在下载邮件", "已下载", 0.40)
    EXTRACT = ("extract", "正在识别发票", "已识别", 0.25)
    RECOVER_URLS = ("urls", "正在获取网页发票", "网页发票", 0.35)

    def __init__(self, key: str, label: str, short_label: str, weight: float):
        self.key = key
        self.label = label
        self.short_label = short_label
        self.weight = weight


PIPELINE_START = Phase.SCAN.end
PIPELINE_END = Phase.ARCHIVE.start
# 并发段末尾留给"只剩在途链接"的等待：这几个百分点按已等待时间推进，单个慢链接不会让进度条停住。
TAIL_RESERVE = 4
WORK_END = PIPELINE_END - TAIL_RESERVE
# 约等于单个平台链接的抓取时限，等满这么久尾段走完。
TAIL_WAIT_SECONDS = 20.0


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


@dataclass(frozen=True)
class PipelineSnapshot:
    """并发段某一时刻的计数。fraction 是按邮件折算的整体完成度，只增不减。"""

    emails_done: int
    emails_total: int
    documents_done: int
    documents_total: int
    urls_done: int
    urls_total: int
    fraction: float
    tail_fraction: float = 0.0

    @property
    def percent(self) -> int:
        work = PIPELINE_START + int(
            (WORK_END - PIPELINE_START) * max(0.0, min(1.0, self.fraction))
        )
        if self.tail_fraction <= 0:
            return work
        return WORK_END + int(TAIL_RESERVE * min(1.0, self.tail_fraction))

    def stages(self) -> dict[str, dict[str, int]]:
        return {
            Stage.DOWNLOAD.key: {"done": self.emails_done, "total": self.emails_total},
            Stage.EXTRACT.key: {"done": self.documents_done, "total": self.documents_total},
            Stage.RECOVER_URLS.key: {"done": self.urls_done, "total": self.urls_total},
        }


def pipeline_status(stages: Mapping[str, Mapping[str, Any]]) -> tuple[Stage, int, int, str]:
    """返回领头段及其计数和文案。领头段是最靠前的未完成段，文案后面跟仍在并发推进的其他段。"""
    ordered = list(Stage)
    counts = {
        stage: (
            int((stages.get(stage.key) or {}).get("done", 0) or 0),
            int((stages.get(stage.key) or {}).get("total", 0) or 0),
        )
        for stage in ordered
    }
    unfinished = [stage for stage in ordered if counts[stage][0] < counts[stage][1]]
    started = [stage for stage in ordered if counts[stage][1] > 0]
    lead = unfinished[0] if unfinished else (started[-1] if started else Stage.DOWNLOAD)
    done, total = counts[lead]
    text = f"{lead.label}（{done}/{total}）"
    following = [
        f"{stage.short_label} {counts[stage][0]}/{counts[stage][1]}"
        for stage in ordered[ordered.index(lead) + 1 :]
        if counts[stage][1]
    ]
    if following:
        # 全角右括号自带右侧留白，第一个间隔号前不再加空格。
        text += "· " + " · ".join(following)
    return lead, done, total, text


def describe_progress(
    phase_name: str,
    done: int,
    total: int,
    stages: Mapping[str, Mapping[str, Any]] | None,
) -> str | None:
    """由状态里的阶段字段推导文案；阶段名未知时返回 None。"""
    if phase_name in Stage.__members__:
        return pipeline_status(stages or {})[3]
    if phase_name in Phase.__members__:
        return phase_progress(Phase[phase_name], done, total)[1]
    return None


class PipelineProgress:
    """并发段计数的唯一所有者。

    每封邮件贡献三份权重：下载到手、主文档识别归档的比例、网页发票处理的比例。
    一封邮件的份额只会增加，所以整体完成度单调不减，与各段的先后和总数增长无关。
    """

    def __init__(
        self,
        emails_total: int,
        publish: Callable[[PipelineSnapshot], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._publish = publish
        self._emails_total = max(0, int(emails_total))
        # 每封已下载的邮件：None 表示还不知道它有多少工作；
        # 否则是 [主文档总数, 主文档完成数, 链接总数, 链接完成数]。
        self._emails: dict[str, list[int] | None] = {}
        self._tail = 0.0

    @staticmethod
    def _share(done: int, total: int) -> float:
        return 1.0 if total == 0 else done / total

    def _snapshot(self) -> PipelineSnapshot:
        total = max(self._emails_total, len(self._emails))
        planned = [entry for entry in self._emails.values() if entry is not None]
        units = Stage.DOWNLOAD.weight * len(self._emails) + sum(
            Stage.EXTRACT.weight * self._share(entry[1], entry[0])
            + Stage.RECOVER_URLS.weight * self._share(entry[3], entry[2])
            for entry in planned
        )
        return PipelineSnapshot(
            emails_done=len(self._emails),
            emails_total=total,
            documents_done=sum(entry[1] for entry in planned),
            documents_total=sum(entry[0] for entry in planned),
            urls_done=sum(entry[3] for entry in planned),
            urls_total=sum(entry[2] for entry in planned),
            fraction=1.0 if total == 0 else units / total,
            tail_fraction=self._tail,
        )

    def _emit(self) -> None:
        if self._publish is None:
            return
        try:
            self._publish(self._snapshot())
        except Exception:
            return

    def snapshot(self) -> PipelineSnapshot:
        with self._lock:
            return self._snapshot()

    def start(self) -> None:
        with self._lock:
            self._emit()

    def email_downloaded(self, email_id: str) -> None:
        with self._lock:
            if email_id not in self._emails:
                self._emails[email_id] = None
                self._emit()

    def email_planned(self, email_id: str, documents: int, urls: int) -> None:
        """登记一封邮件有多少主文档和链接要处理；没有的那一段立即算完成。"""
        with self._lock:
            entry = self._emails.get(email_id) or [0, 0, 0, 0]
            entry[0] += max(0, int(documents))
            entry[2] += max(0, int(urls))
            self._emails[email_id] = entry
            self._emit()

    def _advance(self, email_id: str, total_index: int) -> None:
        with self._lock:
            entry = self._emails.get(email_id)
            if entry is None or entry[total_index + 1] >= entry[total_index]:
                return
            entry[total_index + 1] += 1
            self._emit()

    def waiting_on_links(self, waited_seconds: float) -> None:
        """邮件都下载并识别完、只剩在途链接时调用，按已等待的时间推进预留的尾段。"""
        with self._lock:
            tail = max(self._tail, min(1.0, waited_seconds / TAIL_WAIT_SECONDS))
            moved = int(TAIL_RESERVE * tail) != int(TAIL_RESERVE * self._tail)
            self._tail = tail
            if moved:
                self._emit()

    def document_done(self, email_id: str) -> None:
        self._advance(email_id, 0)

    def url_done(self, email_id: str) -> None:
        self._advance(email_id, 2)
