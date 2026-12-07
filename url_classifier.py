"""邮件链接分流：纯函数，不发网络请求。

输入 URL、锚文本、发件人，输出 host_class：
platform（发票平台）、direct_file（直接文件）、wrapper（跳转或安全网关包装）、
noise（确定不含发票，直接留档）、unknown（其他）。

规则全部写在下面的数据表里。新增样本时只改表，不改分支。
"""

from __future__ import annotations

import base64
import binascii
import email.utils
import html
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit


PLATFORM = "platform"
DIRECT_FILE = "direct_file"
WRAPPER = "wrapper"
NOISE = "noise"
UNKNOWN = "unknown"
HOST_CLASSES = (PLATFORM, DIRECT_FILE, WRAPPER, NOISE, UNKNOWN)


@dataclass(frozen=True)
class HostRule:
    match: str
    pattern: str
    host_class: str
    label: str


# 发票平台。来源：现有 provider 恢复器、诊断 1.2/1.6 节、真值集 URL 发票域名。
# 有 provider 恢复器的平台和只能走通用浏览器路径的平台都算 platform。
PLATFORM_HOST_RULES = (
    HostRule("suffix", "jss.com.cn", PLATFORM, "nuonuo"),
    HostRule("suffix", "nuonuo.com", PLATFORM, "nuonuo"),
    HostRule("suffix", "baiwang.com", PLATFORM, "baiwang"),
    HostRule("suffix", "efapiao.com", PLATFORM, "baiwang"),
    HostRule("suffix", "bwjf.cn", PLATFORM, "bwjf"),
    HostRule("suffix", "fpyun.com.cn", PLATFORM, "fpyun"),
    HostRule("suffix", "kpbyd.com", PLATFORM, "kpbyd"),
    HostRule("suffix", "ekaikai.cn", PLATFORM, "ekaikai"),
    HostRule("suffix", "pdd-fapiao.com", PLATFORM, "pdd_fapiao"),
    HostRule("suffix", "chinatax.gov.cn", PLATFORM, "chinatax"),
    HostRule("suffix", "vpiaotong.com", PLATFORM, "piaotong"),
    HostRule("suffix", "piaotongyun.com", PLATFORM, "piaotong"),
    HostRule("suffix", "sf-epiaotong.com", PLATFORM, "piaotong"),
    HostRule("suffix", "51fapiao.cn", PLATFORM, "51fapiao"),
    HostRule("suffix", "51fapiao.cloud", PLATFORM, "51fapiao"),
    HostRule("suffix", "es.xiaojukeji.com", PLATFORM, "didi_enterprise"),
    HostRule("suffix", "icloud-efapiao.gzdata.com.cn", PLATFORM, "gzdata_efapiao"),
    HostRule("suffix", "es.amap.com", PLATFORM, "amap_enterprise"),
    HostRule(
        "regex",
        r"^eicore-invoice-[a-z0-9-]+\.s3\.[a-z0-9.-]+\.jdcloud-oss\.com$",
        PLATFORM,
        "jdcloud_invoice",
    ),
    HostRule("label_contains", "fapiao", PLATFORM, "fapiao_token"),
    HostRule("label_contains", "piaotong", PLATFORM, "piaotong_token"),
)

# 确定拿不到发票的域名：社交、问卷、账号与帮助页、必须登录才能取票的站点。
NOISE_HOST_RULES = (
    HostRule("suffix", "linkedin.com", NOISE, "social"),
    HostRule("suffix", "facebook.com", NOISE, "social"),
    HostRule("suffix", "instagram.com", NOISE, "social"),
    HostRule("suffix", "twitter.com", NOISE, "social"),
    HostRule("suffix", "x.com", NOISE, "social"),
    HostRule("suffix", "mastodon.social", NOISE, "social"),
    HostRule("suffix", "reddit.com", NOISE, "social"),
    HostRule("suffix", "youtube.com", NOISE, "social"),
    HostRule("suffix", "t.me", NOISE, "social"),
    HostRule("suffix", "weibo.com", NOISE, "social"),
    HostRule("suffix", "weibo.cn", NOISE, "social"),
    HostRule("suffix", "medallia.com", NOISE, "survey"),
    HostRule("suffix", "qualtrics.com", NOISE, "survey"),
    HostRule("suffix", "feedback.marriott.com", NOISE, "survey"),
    HostRule("suffix", "surveymonkey.com", NOISE, "survey"),
    HostRule("suffix", "wjx.cn", NOISE, "survey"),
    HostRule("suffix", "accounts.google.com", NOISE, "account_or_help"),
    HostRule("suffix", "myaccount.google.com", NOISE, "account_or_help"),
    HostRule("suffix", "support.google.com", NOISE, "account_or_help"),
    HostRule("suffix", "play.google.com", NOISE, "account_or_help"),
    HostRule("suffix", "support.apple.com", NOISE, "account_or_help"),
    HostRule("suffix", "help.apple.com", NOISE, "account_or_help"),
    HostRule("suffix", "reportaproblem.apple.com", NOISE, "account_or_help"),
    HostRule("suffix", "apps.apple.com", NOISE, "account_or_help"),
    HostRule("suffix", "itunes.apple.com", NOISE, "account_or_help"),
    HostRule("suffix", "proton.me", NOISE, "account_or_help"),
    HostRule("suffix", "protonvpn.com", NOISE, "account_or_help"),
    HostRule("suffix", "zendesk.com", NOISE, "account_or_help"),
    HostRule("suffix", "support.logi.com", NOISE, "account_or_help"),
    HostRule("suffix", "id.logi.com", NOISE, "account_or_help"),
    HostRule("suffix", "wx.mail.qq.com", NOISE, "account_or_help"),
    HostRule("suffix", "dmit.io", NOISE, "account_or_help"),
    HostRule("suffix", "bandwagonhost.com", NOISE, "account_or_help"),
    HostRule("suffix", "bwh81.net", NOISE, "account_or_help"),
    HostRule("suffix", "bwhstatus.com", NOISE, "account_or_help"),
    HostRule("suffix", "ping.pe", NOISE, "account_or_help"),
    HostRule("suffix", "securitytools.net", NOISE, "account_or_help"),
    HostRule("suffix", "12306.cn", NOISE, "login_required"),
)

# 跟踪跳转、短链和安全网关。能离线解码的由 WRAPPER_DECODERS 处理。
WRAPPER_HOST_RULES = (
    HostRule("suffix", "urldefense.com", WRAPPER, "proofpoint"),
    HostRule("suffix", "urldefense.proofpoint.com", WRAPPER, "proofpoint"),
    HostRule("suffix", "safelinks.protection.outlook.com", WRAPPER, "safelinks"),
    HostRule("suffix", "tr.jd.com", WRAPPER, "tracking"),
    HostRule("suffix", "i-mkt.jd.com", WRAPPER, "tracking"),
    HostRule("suffix", "awstrack.me", WRAPPER, "tracking"),
    HostRule("suffix", "mkt.dynamics.com", WRAPPER, "tracking"),
    HostRule("suffix", "cloudses.com", WRAPPER, "tracking"),
    HostRule("suffix", "mail0track.xiaomi.com", WRAPPER, "tracking"),
    HostRule("suffix", "em.meituan.com", WRAPPER, "tracking"),
    HostRule("suffix", "sendgrid.net", WRAPPER, "tracking"),
    HostRule("suffix", "list-manage.com", WRAPPER, "tracking"),
    HostRule("suffix", "mandrillapp.com", WRAPPER, "tracking"),
    HostRule("suffix", "wxaurl.cn", WRAPPER, "shortlink"),
    HostRule("suffix", "aka.ms", WRAPPER, "shortlink"),
    HostRule("suffix", "go.microsoft.com", WRAPPER, "shortlink"),
    HostRule("suffix", "3.cn", WRAPPER, "shortlink"),
    HostRule("suffix", "t.cn", WRAPPER, "shortlink"),
    HostRule("suffix", "url.cn", WRAPPER, "shortlink"),
    HostRule("suffix", "dwz.cn", WRAPPER, "shortlink"),
    HostRule("suffix", "bit.ly", WRAPPER, "shortlink"),
    HostRule("suffix", "t.co", WRAPPER, "shortlink"),
    HostRule("suffix", "tinyurl.com", WRAPPER, "shortlink"),
    HostRule("first_label", "click", WRAPPER, "tracking"),
    HostRule("first_label", "clicks", WRAPPER, "tracking"),
    HostRule("first_label", "track", WRAPPER, "tracking"),
    HostRule("first_label", "tracking", WRAPPER, "tracking"),
    HostRule("first_label", "trk", WRAPPER, "tracking"),
    HostRule("first_label", "links", WRAPPER, "tracking"),
)

# 按优先级排列：平台优先于一切，确定噪声优先于跳转。
HOST_RULE_TABLES = (PLATFORM_HOST_RULES, NOISE_HOST_RULES, WRAPPER_HOST_RULES)

DIRECT_FILE_EXTENSIONS = (".pdf", ".ofd", ".xml", ".zip")
ASSET_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".bmp",
    ".css", ".js", ".woff", ".woff2", ".ttf", ".mp4", ".mp3",
)
NON_HTTP_NOISE_RULE = "non_http_scheme"

# 退订、隐私、偏好设置这类链接，访问本身可能产生副作用，一律不发请求。
NOISE_ANCHOR_TOKENS = (
    "unsubscribe", "退订", "取消订阅", "opt out", "opt-out", "optout",
    "privacy", "隐私", "preferences", "偏好设置", "manage subscription",
)
# 通常指邮件的网页版；链接直接指向文件时，这类锚文本说的就是发票本身。
WEB_VIEW_ANCHOR_TOKENS = ("view in browser", "在浏览器中查看", "浏览器中打开")
NOISE_PATH_TOKENS = ("unsubscribe", "optout", "opt-out", "/privacy")

# 链接级提示：只看锚文本和 URL 的路径与参数，不看域名，不看邮件正文。
LINK_HINT_ANCHOR_TOKENS = (
    "发票", "下载", "行程单", "账单", "收据", "水单", "开票", "电子票",
    "点击查看", "点击下载", "获取", "打开链接",
    "invoice", "receipt", "fapiao", "download", "pdf", "ofd", "xml", "bill",
)
LINK_HINT_URL_TOKENS = (
    "invoice", "fapiao", "receipt", "download", "pdf", "ofd", "xml",
    "fphm", "wjgs", "bill",
)

REDIRECT_QUERY_KEYS = (
    "url", "u", "target", "redirect", "redirect_url", "redirecturl", "redirect_uri",
    "dest", "destination", "to", "link", "goto", "jump", "jumpurl", "r",
)
MAX_UNWRAP_DEPTH = 3

_V3_RUN_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_V3_RUN_LENGTHS = {char: index + 2 for index, char in enumerate(_V3_RUN_ALPHABET)}
_V3_PATTERN = re.compile(r"/v3/__(?P<url>.+?)__;(?P<bytes>[^!]*)!")
_V3_TOKEN = re.compile(r"\*(\*.)?")
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class UrlVerdict:
    host_class: str
    rule: str
    target_url: str
    wrapped_by: str = ""
    link_hint: bool = False

    @property
    def unwrapped(self) -> bool:
        return bool(self.wrapped_by)


def url_hostname(url: str) -> str:
    try:
        return (urlsplit(str(url or "").strip()).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def normalize_url_key(url: str) -> str:
    """运行内精确去重键：只规整大小写不敏感的部分，路径、参数、片段原样保留。"""
    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").rstrip(".").lower()
        port = parts.port
    except ValueError:
        return text
    if not scheme or not host:
        return text
    authority = host
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        authority = f"{host}:{port}"
    userinfo = parts.netloc.rpartition("@")[0]
    if userinfo:
        authority = f"{userinfo}@{authority}"
    return urlunsplit((scheme, authority, parts.path or "/", parts.query, parts.fragment))


def _rule_matches(rule: HostRule, host: str) -> bool:
    if rule.match == "suffix":
        return host == rule.pattern or host.endswith("." + rule.pattern)
    if rule.match == "regex":
        return re.fullmatch(rule.pattern, host) is not None
    labels = host.split(".")
    if rule.match == "label_contains":
        return any(rule.pattern in label for label in labels[:-1])
    if rule.match == "first_label":
        return len(labels) > 2 and labels[0] == rule.pattern
    raise ValueError(f"unknown host rule match: {rule.match}")


def match_host_rule(host: str) -> HostRule | None:
    for table in HOST_RULE_TABLES:
        for rule in table:
            if _rule_matches(rule, host):
                return rule
    return None


def is_platform_host(host: str) -> bool:
    rule = match_host_rule(str(host or "").lower())
    return bool(rule and rule.host_class == PLATFORM)


def _decode_proofpoint_v3(url: str) -> str:
    match = _V3_PATTERN.search(url)
    if not match:
        return ""
    embedded = re.sub(r"^(https?:)/(?!/)", r"\1//", unquote(match.group("url")), flags=re.I)
    encoded = match.group("bytes")
    try:
        replacements = list(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
        )
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return ""

    def substitute(token_match):
        token = token_match.group(0)
        if token == "*":
            count = 1
        else:
            count = _V3_RUN_LENGTHS.get(token[-1], 0)
        if count <= 0 or count > len(replacements):
            raise ValueError("proofpoint v3 replacement underflow")
        chunk = "".join(replacements[:count])
        del replacements[:count]
        return chunk

    try:
        return _V3_TOKEN.sub(substitute, embedded)
    except ValueError:
        return ""


def _decode_proofpoint(url: str) -> str:
    parts = urlsplit(url)
    path = parts.path.lower()
    if path.startswith("/v3/"):
        return _decode_proofpoint_v3(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    encoded = query.get("u", "")
    if not encoded:
        return ""
    if path.startswith("/v2/"):
        return html.unescape(unquote(encoded.replace("-", "%").replace("_", "/")))
    if path.startswith("/v1/"):
        return html.unescape(encoded)
    return ""


def _http_url_or_empty(value: str) -> str:
    text = str(value or "").strip()
    for _ in range(2):
        if re.match(r"^https?://", text, re.IGNORECASE):
            return text
        text = unquote(text)
    return ""


def _decode_query_target(url: str) -> str:
    try:
        pairs = parse_qsl(urlsplit(url).query, keep_blank_values=True)
    except ValueError:
        return ""
    for key, value in pairs:
        if key.lower() in REDIRECT_QUERY_KEYS:
            target = _http_url_or_empty(value)
            if target:
                return target
    return ""


WRAPPER_DECODERS = {
    "proofpoint": _decode_proofpoint,
    "safelinks": _decode_query_target,
}


def decode_wrapper_target(url: str, decoder: str = "") -> str:
    """离线解出包装链接的目标地址；解不出返回空串。"""
    decode = WRAPPER_DECODERS.get(decoder, _decode_query_target)
    try:
        target = decode(str(url or "").strip())
    except (ValueError, TypeError):
        return ""
    return _http_url_or_empty(target)


def _sender_domain(sender: str) -> str:
    _, address = email.utils.parseaddr(str(sender or ""))
    return address.rpartition("@")[2].strip().lower() if "@" in address else ""


def has_link_level_hint(url: str, anchor_text: str = "", sender: str = "") -> bool:
    anchor = str(anchor_text or "").lower()
    if any(token in anchor for token in LINK_HINT_ANCHOR_TOKENS):
        return True
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    path_and_query = f"{parts.path} {parts.query}".lower()
    if any(token in path_and_query for token in LINK_HINT_URL_TOKENS):
        return True
    return is_platform_host(_sender_domain(sender))


def _has_noise_marker(url: str, anchor_text: str) -> bool:
    anchor = str(anchor_text or "").lower()
    tokens = NOISE_ANCHOR_TOKENS
    if _path_extension(url) not in DIRECT_FILE_EXTENSIONS:
        tokens += WEB_VIEW_ANCHOR_TOKENS
    if any(token in anchor for token in tokens):
        return True
    path = urlsplit(url).path.lower()
    return any(token in path for token in NOISE_PATH_TOKENS)


def _path_extension(url: str) -> str:
    path = urlsplit(url).path.lower()
    dot = path.rfind(".")
    if dot < 0 or "/" in path[dot:]:
        return ""
    return path[dot:]


def classify_url(url: str, anchor_text: str = "", sender: str = "", *, _depth: int = 0) -> UrlVerdict:
    text = str(url or "").strip()
    link_hint = has_link_level_hint(text, anchor_text, sender)
    try:
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return UrlVerdict(NOISE, "unparseable_url", text, link_hint=link_hint)
    if scheme not in _DEFAULT_PORTS or not host:
        return UrlVerdict(NOISE, NON_HTTP_NOISE_RULE, text, link_hint=link_hint)

    rule = match_host_rule(host)
    if rule is not None and rule.host_class == PLATFORM:
        return UrlVerdict(PLATFORM, f"host:{rule.label}", text, link_hint=link_hint)

    if rule is not None and rule.label in WRAPPER_DECODERS:
        target = decode_wrapper_target(text, rule.label)
        if target and _depth < MAX_UNWRAP_DEPTH:
            inner = classify_url(target, anchor_text, sender, _depth=_depth + 1)
            return UrlVerdict(
                inner.host_class,
                inner.rule,
                inner.target_url,
                wrapped_by=rule.label,
                link_hint=link_hint or inner.link_hint,
            )
        return UrlVerdict(WRAPPER, f"host:{rule.label}:undecoded", text, link_hint=link_hint)

    if rule is not None and rule.host_class == NOISE:
        return UrlVerdict(NOISE, f"host:{rule.label}", text, link_hint=link_hint)

    if _has_noise_marker(text, anchor_text):
        return UrlVerdict(NOISE, "anchor_or_path:unsubscribe_or_privacy", text, link_hint=link_hint)

    extension = _path_extension(text)
    if extension in ASSET_EXTENSIONS:
        return UrlVerdict(NOISE, f"asset:{extension}", text, link_hint=link_hint)
    if extension in DIRECT_FILE_EXTENSIONS:
        return UrlVerdict(DIRECT_FILE, f"extension:{extension}", text, link_hint=link_hint)

    nested = decode_wrapper_target(text) if _depth < MAX_UNWRAP_DEPTH else ""
    if nested:
        inner = classify_url(nested, anchor_text, sender, _depth=_depth + 1)
        if inner.host_class in (PLATFORM, DIRECT_FILE) or (
            rule is not None and inner.host_class == NOISE
        ):
            return UrlVerdict(
                inner.host_class,
                inner.rule,
                inner.target_url,
                wrapped_by="query_param",
                link_hint=link_hint or inner.link_hint,
            )

    if rule is not None:
        return UrlVerdict(WRAPPER, f"host:{rule.label}", text, link_hint=link_hint)
    return UrlVerdict(UNKNOWN, "no_rule", text, link_hint=link_hint)
