"""IMAP BODYSTRUCTURE 解析、按部件取件计划与整封邮件重组。

大邮件先取 BODYSTRUCTURE，再只取正文与疑似发票附件。未取的部件保留 MIME 头、正文置空，
下游按整封邮件解析时看到的部件树不变。任何一步拿不准都回退为整封 RFC822。
"""
from __future__ import annotations

import email
import email.errors
import email.header
import email.message
import os
import re
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import unquote

_LITERAL = re.compile(rb"\{(\d+)\+?\}\r\n")


class ImapSyntaxError(ValueError):
    pass


def join_fetch_response(response) -> bytes:
    """把 imaplib 拆开的 FETCH 响应还原成线上字节流：字面量按 {n}CRLF 原样接回。"""
    chunks = []
    for item in response if isinstance(response, (list, tuple)) else []:
        if isinstance(item, tuple) and len(item) >= 2:
            head, literal = item[0], item[1]
            if isinstance(head, (bytes, bytearray)) and isinstance(literal, (bytes, bytearray)):
                chunks += [bytes(head), b"\r\n", bytes(literal)]
        elif isinstance(item, (bytes, bytearray)):
            chunks += [bytes(item), b"\r\n"]
    return b"".join(chunks)


def parse_tokens(data: bytes) -> list:
    """解析 IMAP 响应为嵌套列表：原子与字符串为 bytes，NIL 为 None，括号为 list。"""
    position, length = 0, len(data)
    root: list = []
    stack = [root]
    while position < length:
        char = data[position]
        if char in b" \r\n":
            position += 1
        elif char == 0x28:
            child: list = []
            stack[-1].append(child)
            stack.append(child)
            position += 1
        elif char == 0x29:
            if len(stack) == 1:
                raise ImapSyntaxError("unbalanced )")
            stack.pop()
            position += 1
        elif char == 0x22:
            position += 1
            out = bytearray()
            while True:
                if position >= length:
                    raise ImapSyntaxError("unterminated string")
                current = data[position]
                if current == 0x5C and position + 1 < length:
                    out.append(data[position + 1])
                    position += 2
                elif current == 0x22:
                    position += 1
                    break
                else:
                    out.append(current)
                    position += 1
            stack[-1].append(bytes(out))
        elif char == 0x7B:
            match = _LITERAL.match(data, position)
            if not match:
                raise ImapSyntaxError("bad literal")
            start, size = match.end(), int(match.group(1))
            if start + size > length:
                raise ImapSyntaxError("truncated literal")
            stack[-1].append(bytes(data[start:start + size]))
            position = start + size
        else:
            start, depth = position, 0
            while position < length:
                current = data[position]
                if current == 0x5B:
                    depth += 1
                elif current == 0x5D:
                    depth -= 1
                elif depth <= 0 and current in b" ()\r\n":
                    break
                position += 1
            atom = bytes(data[start:position])
            stack[-1].append(None if atom.upper() == b"NIL" else atom)
    if len(stack) != 1:
        raise ImapSyntaxError("unbalanced (")
    return root


def parse_fetch_items(response) -> dict[bytes, dict[bytes, object]]:
    """把一次 UID FETCH 的响应解析为 {uid: {条目名大写: 值}}；同一 UID 的多段响应合并，先到的值优先。"""
    try:
        tokens = parse_tokens(join_fetch_response(response))
    except ImapSyntaxError:
        return {}
    parsed: dict[bytes, dict[bytes, object]] = {}
    for token in tokens:
        if not isinstance(token, list) or len(token) % 2:
            continue
        items = {}
        for index in range(0, len(token), 2):
            if isinstance(token[index], bytes):
                items[token[index].upper()] = token[index + 1]
        uid = items.get(b"UID")
        if isinstance(uid, bytes) and uid.isdigit():
            merged = parsed.setdefault(uid, {})
            for key, value in items.items():
                merged.setdefault(key, value)
    return parsed


def body_sections(items: dict[bytes, object]) -> dict[str, bytes]:
    """从 FETCH 条目里取出 BODY[section] 的内容，键为方括号内的部件说明。NIL 视为缺失。"""
    sections = {}
    for key, value in items.items():
        match = re.fullmatch(rb"BODY\[([^\]]*)\](?:<\d+>)?", key)
        if match and isinstance(value, bytes):
            sections[match.group(1).decode("ascii", errors="replace").upper()] = value
    return sections


@dataclass(frozen=True)
class MimeNode:
    section: str
    content_type: str
    params: dict = field(default_factory=dict)
    disposition: str = ""
    disposition_params: dict = field(default_factory=dict)
    size: int = 0
    children: tuple["MimeNode", ...] = ()

    @property
    def is_multipart(self) -> bool:
        return self.content_type.startswith("multipart/")

    def walk(self) -> Iterable["MimeNode"]:
        yield self
        for child in self.children:
            yield from child.walk()

    def leaves(self) -> list["MimeNode"]:
        return [node for node in self.walk() if not node.is_multipart]


def _text(value) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else ""


def _params(value) -> dict:
    if not isinstance(value, list):
        return {}
    return {
        _text(value[index]).lower(): _text(value[index + 1])
        for index in range(0, len(value) - 1, 2)
        if _text(value[index])
    }


def _disposition(value) -> tuple[str, dict]:
    if isinstance(value, list) and value:
        return _text(value[0]).lower(), _params(value[1] if len(value) > 1 else None)
    return "", {}


def parse_bodystructure(value, section: str = "") -> MimeNode:
    """按 RFC 3501 的 body 语法解析。部件编号与 BODY[section] 一致；单部件邮件的正文编号为 1。"""
    if not isinstance(value, list) or not value:
        raise ImapSyntaxError("bodystructure must be a list")
    if isinstance(value[0], list):
        children, index = [], 0
        while index < len(value) and isinstance(value[index], list):
            child_section = f"{section}.{index + 1}" if section else str(index + 1)
            children.append(parse_bodystructure(value[index], child_section))
            index += 1
        if index >= len(value) or not isinstance(value[index], bytes):
            raise ImapSyntaxError("multipart without subtype")
        extension = value[index + 1:]
        disposition, disposition_params = _disposition(extension[1] if len(extension) > 1 else None)
        return MimeNode(
            section=section,
            content_type=f"multipart/{_text(value[index]).lower()}",
            params=_params(extension[0]) if extension else {},
            disposition=disposition,
            disposition_params=disposition_params,
            children=tuple(children),
        )
    if len(value) < 7:
        raise ImapSyntaxError("single part too short")
    maintype, subtype = _text(value[0]).lower(), _text(value[1]).lower()
    size_token = value[6]
    if not maintype or not subtype or not isinstance(size_token, bytes) or not size_token.isdigit():
        raise ImapSyntaxError("malformed single part")
    if maintype == "message" and subtype in {"rfc822", "global"}:
        extension_start = 10
    elif maintype == "text":
        extension_start = 8
    else:
        extension_start = 7
    extension = value[extension_start:]
    disposition, disposition_params = _disposition(extension[1] if len(extension) > 1 else None)
    return MimeNode(
        section=section or "1",
        content_type=f"{maintype}/{subtype}",
        params=_params(value[2]),
        disposition=disposition,
        disposition_params=disposition_params,
        size=int(size_token),
    )


def decode_header_text(value) -> str:
    """与 email_fetcher.decode_str 同口径的 RFC 2047 解码。"""
    if not value:
        return ""
    result = ""
    for content, charset in email.header.decode_header(str(value)):
        if isinstance(content, bytes):
            try:
                result += content.decode(charset or "utf-8", errors="replace")
            except LookupError:
                result += content.decode("utf-8", errors="replace")
        else:
            result += content
    return result


def _structure_filename(node: MimeNode) -> str | None:
    """与 Message.get_filename 同序：先 Content-Disposition 的 filename，再 Content-Type 的 name。

    None 表示没有文件名参数；空串表示有参数但解码不可靠。
    """
    for params, base in ((node.disposition_params, "filename"), (node.params, "name")):
        keys = [key for key in params if key == base or key.startswith(base + "*")]
        if not keys:
            continue
        try:
            if base in params:
                return decode_header_text(params[base])
            ordered = sorted(keys, key=lambda key: int(re.sub(r"\D", "", key) or 0))
            joined = "".join(params[key] for key in ordered)
            if any(key.endswith("*") for key in keys):
                charset, _, rest = joined.partition("'")
                _language, _, encoded = rest.partition("'")
                return unquote(encoded, encoding=charset or "utf-8", errors="replace")
            return joined
        except Exception:
            return ""
    return None


@dataclass(frozen=True)
class PartView:
    """取舍规则看到的部件：类型与解码后的文件名。"""
    content_type: str
    filename: str | None

    @classmethod
    def from_structure(cls, node: MimeNode) -> "PartView":
        return cls(node.content_type, _structure_filename(node))

    @classmethod
    def from_message_part(cls, part: email.message.Message) -> "PartView":
        raw_name = part.get_filename()
        try:
            filename = decode_header_text(raw_name) if raw_name is not None else None
        except email.errors.HeaderParseError:
            filename = ""
        return cls(part.get_content_type(), filename)

    @property
    def extension(self) -> str:
        return os.path.splitext(self.filename or "")[1].lower()


# 部件取舍规则表，按顺序第一条命中即定，拿不准的一律取。
# 下游 extract_attachments 只读两类部件：text/plain、text/html 正文，以及带文件名的部件。
# 它区分大小写地在 Content-Disposition 原文里找 attachment，而 BODYSTRUCTURE 的大小写由服务器改写，所以正文类型一律取；
# 带文件名的部件里只有 VALID_EXTENSIONS 与 .zip 会落盘，.pdf/.ofd/.xml/.zip 的有无影响配对标记。
INVOICE_EXTENSIONS = frozenset({
    ".pdf", ".ofd", ".xml", ".zip", ".rar", ".7z",
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".heic",
})
MEDIA_EXTENSIONS = frozenset({
    ".mp4", ".m4v", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".3gp", ".mpg", ".mpeg", ".rm", ".rmvb",
    ".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg", ".oga", ".wma", ".amr", ".opus", ".mid", ".midi",
})
MEDIA_MAINTYPES = frozenset({"audio", "video"})

PART_RULES: tuple[tuple[str, bool, object], ...] = (
    ("body_text", True, lambda view: view.content_type in {"text/plain", "text/html"}),
    ("undecodable_filename", True, lambda view: view.filename == ""),
    ("unnamed_non_body", False, lambda view: view.filename is None),
    ("invoice_extension", True, lambda view: view.extension in INVOICE_EXTENSIONS),
    ("no_extension", True, lambda view: view.extension == ""),
    ("media_extension", False, lambda view: view.extension in MEDIA_EXTENSIONS),
    ("media_type", False, lambda view: view.content_type.split("/", 1)[0] in MEDIA_MAINTYPES),
    ("default_keep", True, lambda view: True),
)


def classify_part(view: PartView) -> tuple[str, bool]:
    for name, fetch, predicate in PART_RULES:
        if predicate(view):
            return name, fetch
    raise AssertionError("default_keep always matches")


@dataclass(frozen=True)
class PartialPlan:
    root: MimeNode
    fetch_sections: frozenset[str]
    skipped_sections: tuple[str, ...]
    skipped_bytes: int

    @property
    def fetch_query(self) -> str:
        items = ["BODY.PEEK[HEADER]"]
        for node in self.root.walk():
            if node is self.root:
                continue
            items.append(f"BODY.PEEK[{node.section}.MIME]")
            if node.section in self.fetch_sections:
                items.append(f"BODY.PEEK[{node.section}]")
        return "(UID " + " ".join(items) + ")"


def plan_partial_fetch(root: MimeNode, *, min_skipped_bytes: int) -> PartialPlan | None:
    """可跳过的编码字节不少于门槛时返回按部件取件计划；否则或无法安全重组时返回 None，调用方取整封。"""
    if not root.is_multipart:
        return None
    fetch, skipped, skipped_bytes = set(), [], 0
    for node in root.walk():
        if node.is_multipart:
            if not node.params.get("boundary"):
                return None
            continue
        if node.content_type in {"message/rfc822", "message/global"}:
            return None
        if classify_part(PartView.from_structure(node))[1]:
            fetch.add(node.section)
        else:
            skipped.append(node.section)
            skipped_bytes += node.size
    if not skipped or skipped_bytes < min_skipped_bytes:
        return None
    return PartialPlan(root, frozenset(fetch), tuple(skipped), skipped_bytes)


def rebuild_message(plan: PartialPlan, sections: dict[str, bytes]) -> bytes | None:
    """用 HEADER、各部件 MIME 头和已取正文重组整封邮件；缺任何一块返回 None。"""

    def render(node: MimeNode) -> bytes | None:
        header = sections.get("HEADER" if node is plan.root else f"{node.section}.MIME")
        if not header or not header.endswith(b"\n\n") and not header.endswith(b"\r\n\r\n"):
            return None
        if node.is_multipart:
            boundary = node.params["boundary"].encode("utf-8", errors="surrogateescape")
            out = [header]
            for child in node.children:
                rendered = render(child)
                if rendered is None:
                    return None
                out.append(b"--" + boundary + b"\r\n" + rendered + b"\r\n")
            out.append(b"--" + boundary + b"--\r\n")
            return b"".join(out)
        if node.section not in plan.fetch_sections:
            return header
        body = sections.get(node.section)
        if body is None or (node.size and not body):
            return None
        return header + body

    return render(plan.root)


def verify_rebuilt(raw: bytes, plan: PartialPlan) -> bool:
    """重组结果必须与 BODYSTRUCTURE 逐叶对齐，且每个未取的叶子按真实 MIME 头重判仍然是可跳过的。"""
    try:
        parts = [part for part in email.message_from_bytes(raw).walk() if not part.is_multipart()]
    except Exception:
        return False
    leaves = plan.root.leaves()
    if len(parts) != len(leaves):
        return False
    for part, leaf in zip(parts, leaves):
        view = PartView.from_message_part(part)
        if view.content_type != leaf.content_type:
            return False
        if leaf.section not in plan.fetch_sections and classify_part(view)[1]:
            return False
    return True
