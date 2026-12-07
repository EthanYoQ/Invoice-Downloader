from __future__ import annotations

import datetime as dt
import email
import email.utils
import hashlib
import imaplib
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

from mime_structure import (
    ImapSyntaxError,
    PartialPlan,
    body_sections,
    parse_bodystructure,
    parse_fetch_items,
    plan_partial_fetch,
    rebuild_message,
    verify_rebuilt,
)


SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_UID_PATTERN = re.compile(rb"\bUID\s+(\d+)\b", flags=re.IGNORECASE)
_INTERNALDATE_PATTERN = re.compile(
    rb'\bINTERNALDATE\s+"([^"]+)"', flags=re.IGNORECASE
)


class MailboxScanError(RuntimeError):
    """Raised when mailbox scope cannot be established without risking P0."""

    reason_code = "MAILBOX_SCAN_FAILED"
    user_message = "邮箱扫描响应异常，本次任务已失败；请重试并查看诊断报告。"


class UnresolvedMailboxInputError(RuntimeError):
    reason_code = "UNRESOLVED_MAILBOX_INPUT"
    user_message = "部分邮件在重试后仍无法读取，本次任务已失败；已读取产物保留供诊断。"

    def __init__(self, uids):
        normalized = MailboxScanner.normalize_uids(uids)
        self.unresolved_count = len(normalized)
        self.uid_hashes = tuple(
            hashlib.sha256(uid).hexdigest()[:12] for uid in normalized
        )
        hashes = ",".join(self.uid_hashes)
        super().__init__(
            f"{self.reason_code}; unresolved_count={self.unresolved_count}; uid_hashes={hashes}"
        )

    def diagnostic_payload(self):
        return {
            "event": "unresolved_mailbox_input",
            "reason_code": self.reason_code,
            "unresolved_count": self.unresolved_count,
            "uid_hashes": list(self.uid_hashes),
        }


@dataclass(frozen=True)
class MessageRef:
    uid: bytes
    message_date: dt.datetime | None
    internal_date: dt.datetime | None
    date_deferred: bool = False


@dataclass(frozen=True)
class MessageBatch:
    requested_uids: tuple[bytes, ...]
    messages: tuple[tuple[bytes, bytes], ...]
    unresolved_uids: tuple[bytes, ...]
    partial_uids: frozenset[bytes] = frozenset()


def local_day_in_window(value: dt.datetime | None, since: dt.date, before: dt.date | None) -> bool:
    """按北京时间日期判定是否落在 [since, before)；日期未知时保留。"""
    if value is None:
        return True
    day = MailboxScanner._to_shanghai(value).date()
    return day >= since and (before is None or day < before)


def _imap_date(value: dt.date) -> str:
    return f"{value.day:02d}-{_IMAP_MONTHS[value.month - 1]}-{value.year}"


_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_CONNECTION_ERRORS = (TimeoutError, ConnectionError, imaplib.IMAP4.abort, ssl.SSLEOFError, ssl.SSLZeroReturnError)


class MailboxScanner:
    INTERNALDATE_QUERY = "(UID INTERNALDATE)"
    HEADER_QUERY = "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (DATE)])"
    MESSAGE_QUERY = "(UID RFC822)"
    SIZE_QUERY = "(UID RFC822.SIZE)"
    STRUCTURE_QUERY = "(UID BODYSTRUCTURE)"
    # 只有整封不小于此值的邮件才先取 BODYSTRUCTURE：首次读取邮件内容的服务端开销约 0.1 秒每封，
    # 与它是 BODYSTRUCTURE 还是整封无关，小邮件拆两步只会更慢。
    LARGE_MESSAGE_BYTES = 1_000_000
    MIN_SKIPPED_BYTES = 256 * 1024
    # 服务端 SEARCH 按服务器时区的 INTERNALDATE 日期判定，多外扩一天保证结果是旧粗筛的超集。
    SEARCH_EXTRA_DAYS = 1
    # INTERNALDATE 离窗口边界超过此天数的邮件，Date 头在下载后从邮件本身补判。
    DEFERRED_DATE_MARGIN_DAYS = 2
    # 一条整封 FETCH 最多取这么多字节：断线时最多重下这一段，单条命令的时限也因此有界。
    MAX_FETCH_BYTES = 4_000_000
    # 命令时限 = 基础秒数 + 预计字节 / 最低速率。读超时只管单次 recv 完全无数据，
    # 时限管的是数据一点点漏进来、整条命令迟迟不结束的情况。实测慢时约 70 KB/s，这里取一半。
    COMMAND_BASE_SECONDS = 30.0
    MIN_BYTES_PER_SECOND = 32 * 1024
    # 连续重连（中间没有任何一条命令成功）的上限，超过才判失败。
    MAX_RECONNECTS = 3

    def __init__(
        self,
        mail,
        *,
        header_batch_size: int = 50,
        body_batch_size: int = 25,
        internaldate_batch_size: int = 1000,
        prefilter_margin_days: int = 31,
        max_attempts: int = 2,
        diagnostic_callback: Callable[[dict], None] | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
        reconnect: Callable[[str], object] | None = None,
    ):
        if (
            header_batch_size < 1
            or body_batch_size < 1
            or internaldate_batch_size < 1
            or max_attempts < 1
        ):
            raise ValueError("batch sizes and max_attempts must be positive")
        if prefilter_margin_days < 0:
            raise ValueError("prefilter_margin_days must not be negative")
        self.mail = mail
        self.header_batch_size = header_batch_size
        self.body_batch_size = body_batch_size
        self.internaldate_batch_size = internaldate_batch_size
        self.prefilter_margin = dt.timedelta(days=prefilter_margin_days)
        self.max_attempts = max_attempts
        self.diagnostic_callback = diagnostic_callback
        self.progress_callback = progress_callback
        # reconnect(mailbox) 返回已登录并选中邮箱的新连接；返回 None 表示已要求停止，不再重连。
        self.reconnect = reconnect
        self._mailbox = "INBOX"
        self._reconnect_streak = 0

    def scan(
        self,
        since: dt.date,
        before: dt.date | None,
        mailbox: str = "INBOX",
        *,
        server_date_search: bool = False,
        defer_interior_dates: bool = False,
    ) -> list[MessageRef]:
        """返回 Date 头（缺失时用 INTERNALDATE）按北京时间落在 [since, before) 的邮件。

        粗筛：INTERNALDATE 在窗口前后各外扩 prefilter_margin 内。server_date_search 时用服务端 SEARCH
        代替逐封取 INTERNALDATE，失败或不可信时回退。defer_interior_dates 时，INTERNALDATE 离边界
        足够远的邮件不提前取 Date 头，返回 date_deferred=True，由下载方用 message_in_window 补判。
        """
        since = self._require_date(since, "since")
        before = self._require_date(before, "before", allow_none=True)
        if before is not None and before <= since:
            raise ValueError("before must be after since")

        self.select_mailbox(mailbox)

        candidates = self._search_date_candidates(since, before) if server_date_search else None
        searched = None
        interior: set[bytes] = set()
        if candidates is None:
            uids = self._search_all_uids()
            searched = len(uids)
            candidates = self._prefilter_by_internal_date(uids, since, before)
        elif defer_interior_dates:
            interior = self._search_interior(since, before, candidates)
        boundary = [uid for uid in candidates if uid not in interior]
        progress_base = searched or 0
        headers: dict[bytes, MessageRef] = {}
        for chunk in self._chunks(boundary, self.header_batch_size):
            headers.update(self._fetch_header_subset(chunk))
            self._report_progress(progress_base + len(headers), progress_base + len(boundary))
        self._report_progress(1, 1)

        lower, upper = self._prefilter_bounds(since, before)
        retained = []
        for uid in candidates:
            if uid in interior:
                retained.append(MessageRef(uid, None, None, date_deferred=True))
                continue
            ref = headers.get(uid, MessageRef(uid, None, None))
            if ref.internal_date is not None and not (
                lower <= ref.internal_date.date() and (upper is None or ref.internal_date.date() < upper)
            ):
                continue
            if local_day_in_window(ref.message_date or ref.internal_date, since, before):
                retained.append(ref)
        self._emit(
            "imap_scan_complete",
            searched=searched,
            prefiltered=len(candidates),
            date_deferred=len(interior),
            retained=len(retained),
        )
        return retained

    @staticmethod
    def message_in_window(message_date: dt.datetime | None, since: dt.date, before: dt.date | None) -> bool:
        """下载后补判：与 scan 同一口径。延后判定的邮件 INTERNALDATE 在窗口内部，所以 Date 头缺失时保留。"""
        return local_day_in_window(message_date, since, before)

    def _prefilter_bounds(self, since: dt.date, before: dt.date | None):
        return since - self.prefilter_margin, (before + self.prefilter_margin if before is not None else None)

    def _search_date_candidates(self, since: dt.date, before: dt.date | None) -> list[bytes] | None:
        # 服务端 SEARCH 有两种静默失败：条件被忽略而返回全部邮件，或少返回。前者用必为空的哨兵查询识别；
        # 后者无法识别，所以只对实测过的通道开启，并在 Date 头阶段重新套用 INTERNALDATE 粗筛口径。
        extra = dt.timedelta(days=self.SEARCH_EXTRA_DAYS)
        lower, upper = self._prefilter_bounds(since, before)
        criteria = ["SINCE", _imap_date(lower - extra)]
        if upper is not None:
            criteria += ["BEFORE", _imap_date(upper + extra)]
        sentinel = self._uid_search("BEFORE", "01-Jan-1990")
        if sentinel is None or sentinel:
            self._emit("server_date_search_untrusted", reason="sentinel" if sentinel else "search_failed")
            return None
        found = self._uid_search(*criteria)
        if found is None:
            self._emit("server_date_search_untrusted", reason="search_failed")
            return None
        return found

    def _search_interior(self, since: dt.date, before: dt.date | None, candidates: list[bytes]) -> set[bytes]:
        margin = dt.timedelta(days=self.DEFERRED_DATE_MARGIN_DAYS + self.SEARCH_EXTRA_DAYS)
        inner_since = since + margin
        criteria = ["SINCE", _imap_date(inner_since)]
        if before is not None:
            inner_before = before - margin
            if inner_before <= inner_since:
                return set()
            criteria += ["BEFORE", _imap_date(inner_before)]
        found = self._uid_search(*criteria)
        if not found:
            return set()
        candidate_set = set(candidates)
        if any(uid not in candidate_set for uid in found):
            self._emit("server_date_search_untrusted", reason="interior_not_subset")
            return set()
        return set(found)

    def _uid_search(self, *criteria) -> list[bytes] | None:
        try:
            status, response = self.mail.uid("SEARCH", None, *criteria)
        except Exception as exc:
            if isinstance(exc, _CONNECTION_ERRORS):
                raise MailboxScanError("UID SEARCH connection failed") from exc
            return None
        if not self.is_ok_status(status):
            return None
        try:
            return self._parse_search_response(response)
        except MailboxScanError:
            return None

    def _prefilter_by_internal_date(
        self, uids: list[bytes], since: dt.date, before: dt.date | None
    ) -> list[bytes]:
        # INTERNALDATE 读自服务端索引，比冷存储里的 Date 头快一个数量级；
        # 外扩窗口用来容纳 Date 头与到达时间的偏差，读不到 INTERNALDATE 的邮件一律保留。
        lower = since - self.prefilter_margin
        upper = before + self.prefilter_margin if before is not None else None
        total = len(uids) * 2
        candidates = []
        done = 0
        for chunk in self._chunks(uids, self.internaldate_batch_size):
            response = self._uid_fetch_with_retry(
                chunk, self.INTERNALDATE_QUERY, "internaldate", compress=True
            )
            internal = self._parse_internal_dates(response, set(chunk)) if response is not None else {}
            for uid in chunk:
                received = internal.get(uid)
                if received is None:
                    candidates.append(uid)
                    continue
                day = received.date()
                if day >= lower and (upper is None or day < upper):
                    candidates.append(uid)
            done += len(chunk)
            self._report_progress(done, total)
        return candidates

    def select_mailbox(self, mailbox="INBOX"):
        self._mailbox = mailbox
        try:
            status, _ = self.mail.select(mailbox, readonly=True)
        except Exception as exc:
            raise MailboxScanError("IMAP SELECT failed") from exc
        if not self.is_ok_status(status):
            raise MailboxScanError("IMAP SELECT failed")

    def iter_message_batches(
        self, uids: Iterable[bytes], query: str | None = None, *, by_parts: bool = False
    ):
        """按批取整封邮件。by_parts 时大邮件只取正文与疑似发票附件，其余部件保留 MIME 头、正文置空。"""
        ordered_uids = self.normalize_uids(uids)
        query = self._ensure_uid_query(query or self.MESSAGE_QUERY)
        by_parts = by_parts and query == self.MESSAGE_QUERY
        for chunk in self._chunks(ordered_uids, self.body_batch_size):
            started = time.perf_counter()
            plans, sizes = self._plan_partial_fetches(chunk) if by_parts else ({}, {})
            partial = self._fetch_partial_messages(plans, sizes)
            whole = [uid for uid in chunk if uid not in partial]
            fetched, unresolved = {}, []
            for group in self._byte_groups(whole, sizes):
                group_fetched, group_unresolved = self._fetch_message_subset(group, query, sizes)
                fetched.update(group_fetched)
                unresolved.extend(group_unresolved)
            fetched.update(partial)
            ordered_messages = tuple(
                (uid, fetched[uid]) for uid in chunk if uid in fetched
            )
            self._emit(
                "imap_message_batch_ready",
                requested_count=len(chunk),
                buffered_count=len(ordered_messages),
                unresolved_count=len(unresolved),
                partial_count=len(partial),
                skipped_bytes=sum(plans[uid].skipped_bytes for uid in partial),
                buffered_bytes=sum(len(payload) for _uid, payload in ordered_messages),
                seconds=round(time.perf_counter() - started, 3),
            )
            yield MessageBatch(tuple(chunk), ordered_messages, tuple(unresolved), frozenset(partial))
            del fetched
            del ordered_messages
            del unresolved

    def _plan_partial_fetches(
        self, chunk: list[bytes]
    ) -> tuple[dict[bytes, PartialPlan], dict[bytes, int]]:
        # RFC822.SIZE 读自索引，不触发服务端加载邮件内容；只对大邮件再取 BODYSTRUCTURE。
        response = self._uid_fetch_with_retry(chunk, self.SIZE_QUERY, "size")
        raw_sizes = {
            uid: items.get(b"RFC822.SIZE")
            for uid, items in parse_fetch_items(response).items()
        } if response is not None else {}
        sizes = {
            uid: int(value) for uid, value in raw_sizes.items()
            if isinstance(value, bytes) and value.isdigit()
        }
        large = [uid for uid in chunk if sizes.get(uid, 0) >= self.LARGE_MESSAGE_BYTES]
        if not large:
            return {}, sizes
        response = self._uid_fetch_with_retry(large, self.STRUCTURE_QUERY, "bodystructure")
        structures = parse_fetch_items(response) if response is not None else {}
        plans = {}
        for uid in large:
            try:
                root = parse_bodystructure(structures.get(uid, {}).get(b"BODYSTRUCTURE"))
            except ImapSyntaxError:
                self._emit("bodystructure_unparsed", uid_hash=self._uid_hash(uid))
                continue
            plan = plan_partial_fetch(root, min_skipped_bytes=self.MIN_SKIPPED_BYTES)
            if plan is not None:
                plans[uid] = plan
        return plans, sizes

    def _byte_groups(self, uids: list[bytes], sizes: dict[bytes, int]):
        """按已知大小把一批邮件切成不超过 MAX_FETCH_BYTES 的若干段；大小未知时整批一段。"""
        if not uids:
            return
        if not sizes:
            yield uids
            return
        group, group_bytes = [], 0
        for uid in uids:
            size = sizes.get(uid, 0)
            if group and group_bytes + size > self.MAX_FETCH_BYTES:
                yield group
                group, group_bytes = [], 0
            group.append(uid)
            group_bytes += size
        yield group

    @staticmethod
    def _expected_bytes(uids: list[bytes], sizes: dict[bytes, int]) -> int | None:
        if not sizes or any(uid not in sizes for uid in uids):
            return None
        return sum(sizes[uid] for uid in uids)

    def _fetch_partial_messages(
        self, plans: dict[bytes, PartialPlan], sizes: dict[bytes, int]
    ) -> dict[bytes, bytes]:
        groups: dict[str, list[bytes]] = {}
        for uid, plan in plans.items():
            groups.setdefault(plan.fetch_query, []).append(uid)
        rebuilt = {}
        for fetch_query, uids in groups.items():
            response = self._uid_fetch_with_retry(
                uids, fetch_query, "partial", expected_bytes=self._expected_bytes(uids, sizes)
            )
            items = parse_fetch_items(response) if response is not None else {}
            for uid in uids:
                raw = rebuild_message(plans[uid], body_sections(items.get(uid, {})))
                if raw is not None and verify_rebuilt(raw, plans[uid]):
                    rebuilt[uid] = raw
                else:
                    self._emit("partial_fetch_fallback_whole", uid_hash=self._uid_hash(uid))
        return rebuilt

    @staticmethod
    def _uid_hash(uid: bytes) -> str:
        return hashlib.sha256(uid).hexdigest()[:12]

    def fetch_messages(
        self, uids: Iterable[bytes], query: str | None = None
    ) -> dict[bytes, bytes]:
        ordered_uids = self.normalize_uids(uids)
        if len(ordered_uids) > self.body_batch_size:
            raise ValueError("fetch_messages accepts at most one configured message batch")
        batches = self.iter_message_batches(ordered_uids, query=query)
        first = next(batches, None)
        return dict(first.messages) if first is not None else {}

    def _search_all_uids(self) -> list[bytes]:
        try:
            status, response = self.mail.uid("SEARCH", None, "ALL")
        except Exception as exc:
            raise MailboxScanError("UID SEARCH ALL failed") from exc
        if not self.is_ok_status(status):
            raise MailboxScanError("UID SEARCH ALL failed")
        return self._parse_search_response(response)

    @classmethod
    def _parse_search_response(cls, response) -> list[bytes]:
        tokens = []
        malformed = False
        for item in response if isinstance(response, (list, tuple)) else [response]:
            if item is None:
                continue
            if isinstance(item, bytearray):
                item = bytes(item)
            if not isinstance(item, bytes):
                malformed = True
                continue
            stripped = item.strip()
            if not stripped:
                continue
            parts = stripped.split()
            if any(not part.isdigit() for part in parts):
                malformed = True
                continue
            tokens.extend(parts)
        if malformed:
            raise MailboxScanError("malformed UID SEARCH ALL response")
        return cls.normalize_uids(tokens)

    def _fetch_header_subset(self, uids: list[bytes]) -> dict[bytes, MessageRef]:
        if not uids:
            return {}
        response = self._uid_fetch_with_retry(uids, self.HEADER_QUERY, "header")
        parsed = self._parse_headers(response, set(uids)) if response is not None else {}
        missing = [uid for uid in uids if uid not in parsed]
        if not missing:
            return parsed
        if len(uids) == 1:
            self._emit_failed("header", uids)
            parsed[uids[0]] = MessageRef(uids[0], None, None)
            return parsed
        for subset in self._split(missing):
            parsed.update(self._fetch_header_subset(subset))
        return parsed

    def _fetch_message_subset(self, uids: list[bytes], query: str, sizes=None):
        if not uids:
            return {}, []
        sizes = sizes or {}
        response = self._uid_fetch_with_retry(
            uids, query, "message", expected_bytes=self._expected_bytes(uids, sizes)
        )
        parsed = self._parse_payloads(response, set(uids)) if response is not None else {}
        missing = [uid for uid in uids if uid not in parsed]
        if not missing:
            return parsed, []
        if len(uids) == 1:
            self._emit_failed("message", uids)
            return parsed, list(missing)
        unresolved = []
        for subset in self._split(missing):
            child_parsed, child_unresolved = self._fetch_message_subset(subset, query, sizes)
            parsed.update(child_parsed)
            unresolved.extend(child_unresolved)
        return parsed, unresolved

    @staticmethod
    def _ensure_uid_query(query: str) -> str:
        normalized = str(query or "").strip()
        if not normalized.startswith("(") or not normalized.endswith(")"):
            raise ValueError("FETCH query must be parenthesized")
        inner = normalized[1:-1].strip()
        if re.search(r"(?:^|\s)UID(?:\s|$)", inner, flags=re.IGNORECASE):
            return normalized
        return f"(UID {inner})"

    @staticmethod
    def _uid_set(uids: list[bytes]) -> bytes:
        # 连续 UID 压成 a:b 区间，避免上千个 UID 拼出超长命令行被服务器拒绝。
        numbers = sorted({int(uid) for uid in uids})
        parts = []
        start = previous = numbers[0]
        for number in numbers[1:]:
            if number == previous + 1:
                previous = number
                continue
            parts.append(f"{start}:{previous}" if previous > start else str(start))
            start = previous = number
        parts.append(f"{start}:{previous}" if previous > start else str(start))
        return ",".join(parts).encode("ascii")

    def _uid_fetch_with_retry(
        self,
        uids: list[bytes],
        query: str,
        purpose: str,
        *,
        compress: bool = False,
        expected_bytes: int | None = 0,
    ):
        """expected_bytes 是预计响应字节数，用来定命令时限；None 表示未知，只靠读超时。"""
        uid_set = self._uid_set(uids) if compress else b",".join(uids)
        last_error_type = "malformed_response"
        for _attempt in range(1, self.max_attempts + 1):
            try:
                status, response = self._uid_fetch_reconnecting(
                    uid_set, query, purpose, expected_bytes
                )
                if self.is_ok_status(status) and isinstance(response, (list, tuple)):
                    return response
                last_error_type = "fetch_status"
            except MailboxScanError:
                raise
            except Exception as exc:
                last_error_type = type(exc).__name__
        self._emit(
            "imap_fetch_retry_exhausted",
            purpose=purpose,
            batch_size=len(uids),
            attempts=self.max_attempts,
            reason=last_error_type,
        )
        return None

    def _uid_fetch_reconnecting(self, uid_set: bytes, query: str, purpose: str, expected_bytes):
        """连接断开或命令超时时重连并重发同一条 UID FETCH。

        UID FETCH 只读且幂等，这条命令的结果还没交出去，重发不会漏也不会重。
        """
        while True:
            try:
                result = self._uid_fetch_within_deadline(uid_set, query, expected_bytes)
            except Exception as exc:
                if not isinstance(exc, _CONNECTION_ERRORS):
                    raise
                self._reconnect_after(exc, purpose)
                continue
            self._reconnect_streak = 0
            return result

    def _uid_fetch_within_deadline(self, uid_set: bytes, query: str, expected_bytes):
        mail = self.mail
        if expected_bytes is None:
            return mail.uid("FETCH", uid_set, query)
        expired = threading.Event()

        def expire():
            expired.set()
            sock = getattr(mail, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        deadline = self.COMMAND_BASE_SECONDS + expected_bytes / self.MIN_BYTES_PER_SECOND
        timer = threading.Timer(deadline, expire)
        timer.daemon = True
        timer.start()
        try:
            return mail.uid("FETCH", uid_set, query)
        except Exception as exc:
            if expired.is_set():
                raise TimeoutError("IMAP command exceeded its deadline") from exc
            raise
        finally:
            timer.cancel()

    def _reconnect_after(self, exc: BaseException, purpose: str):
        while True:
            if self.reconnect is None or self._reconnect_streak >= self.MAX_RECONNECTS:
                self._emit(
                    "imap_reconnect_exhausted",
                    purpose=purpose,
                    attempts=self._reconnect_streak,
                    reason=type(exc).__name__,
                )
                raise MailboxScanError("IMAP FETCH connection failed") from exc
            self._reconnect_streak += 1
            self._emit(
                "imap_reconnect",
                purpose=purpose,
                attempt=self._reconnect_streak,
                reason=type(exc).__name__,
            )
            try:
                mail = self.reconnect(self._mailbox)
            except Exception as reconnect_exc:
                exc = reconnect_exc
                continue
            if mail is None:
                raise MailboxScanError("IMAP FETCH connection failed") from exc
            self.mail = mail
            return

    @classmethod
    def _parse_headers(cls, response, requested: set[bytes]) -> dict[bytes, MessageRef]:
        parsed = {}
        for metadata, payload in cls._response_tuples(response):
            uid = cls.extract_uid(metadata)
            if uid not in requested or uid in parsed:
                continue
            internal_date = cls.extract_internal_date(metadata)
            try:
                message_date = cls.parse_date_header(email.message_from_bytes(payload).get("Date"))
            except Exception:
                message_date = None
            parsed[uid] = MessageRef(uid, message_date, internal_date)
        return parsed

    @classmethod
    def parse_date_header(cls, raw_date) -> dt.datetime | None:
        if not raw_date:
            return None
        try:
            return cls._to_shanghai(email.utils.parsedate_to_datetime(raw_date))
        except Exception:
            return None

    @classmethod
    def _parse_internal_dates(cls, response, requested: set[bytes]) -> dict[bytes, dt.datetime]:
        parsed = {}
        if not isinstance(response, (list, tuple)):
            return parsed
        for item in response:
            metadata = item[0] if isinstance(item, tuple) and item else item
            if isinstance(metadata, bytearray):
                metadata = bytes(metadata)
            if not isinstance(metadata, bytes):
                continue
            uid = cls.extract_uid(metadata)
            if uid not in requested or uid in parsed:
                continue
            received = cls.extract_internal_date(metadata)
            if received is not None:
                parsed[uid] = received
        return parsed

    @classmethod
    def _parse_payloads(cls, response, requested: set[bytes]) -> dict[bytes, bytes]:
        parsed = {}
        for metadata, payload in cls._response_tuples(response):
            uid = cls.extract_uid(metadata)
            if uid not in requested or uid in parsed or not payload:
                continue
            parsed[uid] = payload
        return parsed

    @staticmethod
    def _response_tuples(response):
        if not isinstance(response, (list, tuple)):
            return
        for item in response:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            metadata, payload = item[0], item[1]
            if isinstance(metadata, bytearray):
                metadata = bytes(metadata)
            if isinstance(payload, bytearray):
                payload = bytes(payload)
            if isinstance(metadata, bytes) and isinstance(payload, bytes):
                yield metadata, payload

    @staticmethod
    def extract_uid(metadata: bytes) -> bytes:
        match = _UID_PATTERN.search(metadata)
        return match.group(1) if match else b""

    @classmethod
    def extract_internal_date(cls, metadata: bytes) -> dt.datetime | None:
        match = _INTERNALDATE_PATTERN.search(metadata)
        if not match:
            return None
        try:
            parsed = email.utils.parsedate_to_datetime(match.group(1).decode("ascii"))
        except Exception:
            return None
        return cls._to_shanghai(parsed)

    @staticmethod
    def _to_shanghai(value: dt.datetime) -> dt.datetime:
        if value.tzinfo is None:
            value = value.replace(tzinfo=SHANGHAI_TZ)
        return value.astimezone(SHANGHAI_TZ)

    @staticmethod
    def _require_date(value, name, allow_none=False):
        if value is None and allow_none:
            return None
        if isinstance(value, dt.datetime) or not isinstance(value, dt.date):
            raise TypeError(f"{name} must be a date")
        return value

    @staticmethod
    def is_ok_status(status) -> bool:
        if isinstance(status, bytes):
            status = status.decode("ascii", errors="ignore")
        return str(status or "").casefold() == "ok"

    @staticmethod
    def normalize_uids(uids: Iterable[bytes]) -> list[bytes]:
        result = []
        seen = set()
        for uid in uids:
            if isinstance(uid, bytearray):
                uid = bytes(uid)
            elif isinstance(uid, str):
                uid = uid.encode("ascii", errors="ignore")
            if not isinstance(uid, bytes) or not uid.isdigit() or uid in seen:
                continue
            seen.add(uid)
            result.append(uid)
        return result

    @staticmethod
    def _chunks(values: list[bytes], size: int):
        for start in range(0, len(values), size):
            yield values[start : start + size]

    @staticmethod
    def _split(values: list[bytes]):
        midpoint = max(1, len(values) // 2)
        return [values[:midpoint], values[midpoint:]] if len(values) > 1 else [values]

    def _emit_failed(self, purpose: str, uids: list[bytes]):
        digest = hashlib.sha256(b",".join(uids)).hexdigest()[:12]
        self._emit(
            "imap_fetch_failed",
            purpose=purpose,
            batch_size=len(uids),
            uid_set_hash=digest,
        )

    def _report_progress(self, done: int, total: int):
        if self.progress_callback is None:
            return
        try:
            self.progress_callback(done, max(total, 1))
        except Exception:
            pass

    def _emit(self, event: str, **fields):
        if self.diagnostic_callback is None:
            return
        try:
            self.diagnostic_callback({"event": event, **fields})
        except Exception:
            pass
