import imaplib
import socket
import ssl
import email
import email.utils
from email.header import decode_header
import json
import hashlib
import logging
import os
import re
import datetime
import time
import zipfile
from urllib.parse import parse_qsl, urlparse, unquote
from bs4 import BeautifulSoup
from PIL import Image
from io import BytesIO
from email_body_receipts import (
    build_email_body_receipt_filename,
    parse_email_body_receipt_fields,
    render_email_body_receipt_pdf_bytes,
)
from provider_baiwang import (
    build_baiwang_group_key,
    collect_baiwang_candidate_urls,
    extract_baiwang_email_fields as extract_baiwang_email_fields_helper,
    infer_baiwang_download_kind,
    is_baiwang_family_url,
    merge_expected_fields,
)
from provider_direct_invoice import (
    DIRECT_INVOICE_FAMILIES,
    build_direct_invoice_group_key,
    collect_direct_invoice_candidate_urls,
    extract_direct_invoice_email_fields,
    infer_direct_invoice_family,
    is_direct_invoice_family_url,
)
from pinned_http import PinnedHttpTransport
from url_classifier import DIRECT_FILE, NOISE, PLATFORM, classify_url
from url_security import PublicUrlPolicy
from url_trace_sanitizer import sanitize_url_for_log, stable_hash
from email_channel import server_date_search_supported
from mailbox_scanner import MailboxScanError, MailboxScanner, UnresolvedMailboxInputError
from run_progress import Phase
try:
    from pyzbar.pyzbar import decode
except ImportError:
    decode = None

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

STAGING_PATH_BUDGET = 240
STAGING_COLLISION_ATTEMPTS = 100
IMAP_TIMEOUT_SECONDS = 30
# 断线重连前的等待；停止请求会打断等待。
IMAP_RECONNECT_BACKOFF_SECONDS = 2.0


def _utf16_units(value):
    return len(str(value).encode("utf-16-le", errors="surrogatepass")) // 2


def _truncate_utf16(value, max_units):
    result = []
    used = 0
    for character in str(value):
        units = 2 if ord(character) > 0xFFFF else 1
        if used + units > max(0, int(max_units)):
            break
        result.append(character)
        used += units
    return "".join(result)


def _compact_email_staging_path(staging_dir, email_id):
    safe_uid = re.sub(r"[^A-Za-z0-9._-]+", "_", str(email_id or "")).strip(" ._")
    if not safe_uid:
        safe_uid = hashlib.sha256(str(email_id or "").encode("utf-8")).hexdigest()[:12]
    return os.path.join(staging_dir, f"m_{safe_uid[:24]}")


def _bounded_staging_filename(base_dir, filename, collision_index=0):
    original = os.path.basename(str(filename or "")) or "attachment"
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", original).strip(" .")
    safe_name = safe_name or "attachment"
    stem, ext = os.path.splitext(safe_name)
    if collision_index:
        safe_name = f"{stem}_{collision_index}{ext}"
        stem, ext = os.path.splitext(safe_name)

    available = STAGING_PATH_BUDGET - _utf16_units(os.path.abspath(base_dir)) - 1
    minimum = _utf16_units(ext) + 14
    if available < minimum:
        raise OSError("staging_root_path_too_long")
    if _utf16_units(safe_name) <= available:
        return safe_name

    digest = hashlib.sha256(
        f"{original}\0{collision_index}".encode("utf-8", errors="replace")
    ).hexdigest()[:12]
    suffix = f"_{digest}{ext}"
    prefix_units = max(1, available - _utf16_units(suffix))
    prefix = _truncate_utf16(stem, prefix_units) or "x"
    return f"{prefix}{suffix}"


def _stage_candidate_file(
    base_dir, filename, payload, *, max_attempts=STAGING_COLLISION_ATTEMPTS
):
    os.makedirs(base_dir, exist_ok=True)
    attempts = max(1, int(max_attempts))
    for collision_index in range(attempts):
        physical_name = _bounded_staging_filename(
            base_dir, filename, collision_index=collision_index
        )
        filepath = os.path.join(base_dir, physical_name)
        try:
            handle = open(filepath, "xb")
        except FileExistsError:
            continue
        try:
            with handle:
                handle.write(payload)
            return filepath
        except BaseException:
            try:
                os.remove(filepath)
            except OSError:
                pass
            raise
    raise FileExistsError("staging_collision_limit_exceeded")


def _safe_exception_identity(exc):
    exception_type = type(exc).__name__
    try:
        exception_detail = str(exc)
    except Exception:
        exception_detail = "<unprintable>"
    fingerprint = hashlib.sha256(
        f"{exception_type}:{exception_detail}".encode("utf-8", errors="replace")
    ).hexdigest()[:12]
    return exception_type, fingerprint


try:
    from zoneinfo import ZoneInfo

    LOCAL_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    LOCAL_TZ = datetime.timezone(datetime.timedelta(hours=8))

# 四层漏斗过滤进制 - 硬编码常量
TIER1_DOMAINS = ['@12306.cn', '@rails.com.cn', '@didichuxing.com', '@gaode.com', '@marriott.com', '@hworld.com', '@cits.com', '@meituan.com', '@carlsonwagonlit.com', '@mycwt.com', '@citsgbt.com']
KEYWORDS_SUBJECT = ['发票', '行程单', '账单', 'receipt', 'invoice']
KEYWORDS_BODY = ['发票', '报销', '行程', '差旅']
VALID_EXTENSIONS = ['.pdf', '.jpg', '.jpeg', '.png']
INLINE_IMAGE_EXTENSIONS = ['.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp']
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
SMALL_IMAGE_BYTES = 50 * 1024
TINY_IMAGE_BYTES = 10 * 1024
TRACKING_PIXEL_BYTES = 4 * 1024
TINY_IMAGE_DIMENSION = 32
TRACKING_PIXEL_DIMENSION = 2
DECORATIVE_NAME_KEYWORDS = [
    'logo', 'banner', 'icon', 'footer', 'header', 'signature', 'avatar',
    'wechat', 'weixin', 'qrcode_logo', 'thumb', 'sprite',
]
MARKETING_LINK_KEYWORDS = [
    'unsubscribe', 'optout', 'preference', 'privacy', 'track', 'tracking',
    'pixel', 'open', 'facebook', 'instagram', 'linkedin', 'twitter', 'weibo',
    'youtube', 'banner', 'logo',
]
DOCUMENT_LINK_HINTS = [
    '发票', '下载', 'pdf', '行程单', '账单', 'receipt', 'download', 'click',
    '点击查看', '获取', '打开链接', 'invoice', 'fapiao', 'ofd', 'xml',
    'chinatax', 'baiwang', 'nuonuo',
]
INVOICEISH_ATTACHMENT_KEYWORDS = (
    "invoice",
    "receipt",
    "fapiao",
    "发票",
    "账单",
    "行程单",
    "水单",
    "tax",
    "ofd",
    "xml",
)


def _contains_keyword_casefold(text, keywords):
    normalized = str(text or "").casefold()
    return any(str(keyword or "").casefold() in normalized for keyword in keywords)


def _classify_email_tier(sender, subject, body_text):
    _, sender_addr = email.utils.parseaddr(str(sender or ""))
    sender_domain = sender_addr.split("@")[-1].lower() if "@" in sender_addr else ""
    sender_domain = f"@{sender_domain}" if sender_domain else ""

    if any(domain in sender_domain for domain in TIER1_DOMAINS):
        return 1
    if _contains_keyword_casefold(subject, KEYWORDS_SUBJECT):
        return 2
    if _contains_keyword_casefold(body_text, KEYWORDS_BODY):
        return 3
    return 4
BAIWANG_STRONG_URL_TOKENS = (
    "downloadpdf",
    "downloadofd",
    "downloadxml",
    "previewinvoice",
    "previewinvoiceall",
    "wjgs=pdf",
    "wjgs=ofd",
    "wjgs=xml",
    "pdfurl=",
)
HTTP_URL_SCHEMES = {'http', 'https'}
KNOWN_BWJF_NAVIGATION_HOST = 'www.bwjf.cn'
KNOWN_BWJF_NAVIGATION_PATHS = {'/', '/productIntroduction', '/resourceCenter'}
KNOWN_APPLE_UTILITY_EXACT_PATHS = {
    ('account.apple.com', '/choose-your-country/'),
    ('www.apple.com', '/legal/internet-services/icloud/ww/'),
    ('www.apple.com', '/legal/privacy/szh/'),
    ('www.apple.com', '/support/icloud/ww'),
    ('www.icloud.com.cn', '/find'),
}
KNOWN_MEDIA_MARKETING_PATTERNS = {
    ('film.qq.com', '/act/jump.html'),
    ('v.qq.com', '/x/cover/'),
}
KNOWN_NUONUO_HOME_RULES = {
    ('www.nuonuo.com', '/nuonuo/web/aboutone/index/index.html', ''): 'A_KNOWN_NUONUO_PRODUCT_HOME_PAGE',
    ('fp.nuonuo.com', '/', '/'): 'A_KNOWN_NUONUO_PRODUCT_HOME_PAGE',
    ('ntf.nuonuo.com', '/', '/home'): 'A_KNOWN_NUONUO_PRODUCT_HOME_PAGE',
    ('bmjc.nuonuo.com', '/Contents/smartCode/web/index.html', '/index'): 'A_KNOWN_NUONUO_PRODUCT_HOME_PAGE',
    ('nst.nuonuo.com', '/', '/'): 'A_KNOWN_NUONUO_PRODUCT_HOME_PAGE',
    ('baoxiao.nuonuo.com', '/', ''): 'A_KNOWN_NUONUO_PRODUCT_HOME_PAGE',
}
KNOWN_URL_NOISE_EXACT_RULES = {
    ('support.apple.com', '/HT207594'): 'A_KNOWN_APPLE_UTILITY_PAGE',
    ('apple.com', '/support/icloud/ww'): 'A_KNOWN_APPLE_UTILITY_PAGE',
    ('www.apple.com', '/cn/privacy/'): 'A_KNOWN_APPLE_UTILITY_PAGE',
    ('accounts.google.com', '/AccountDisavow'): 'A_KNOWN_ACCOUNT_UTILITY_PAGE',
    ('myaccount.google.com', '/notifications'): 'A_KNOWN_ACCOUNT_UTILITY_PAGE',
    ('wx.mail.qq.com', '/list/readtemplate'): 'A_KNOWN_QQMAIL_PROXY_PAGE',
    ('wow.liepin.com', '/t1009287/index.html'): 'A_KNOWN_REDIRECT_NOISE_PAGE',
    ('support.battlenet.com.cn', '/'): 'A_KNOWN_GAME_HELP_LEGAL_PAGE',
    ('store.steampowered.com', '/'): 'A_KNOWN_GAME_HELP_LEGAL_PAGE',
    ('www.steampowered.com', '/getsteam'): 'A_KNOWN_GAME_HELP_LEGAL_PAGE',
}
KNOWN_URL_NOISE_PREFIX_RULES = {
    'click.mail.all.com': (
        ('path', '/u/', 'A_KNOWN_REDIRECT_NOISE_PAGE'),
    ),
    'store.steampowered.com': (
        ('normalized_path', '/account/', 'A_KNOWN_GAME_HELP_LEGAL_PAGE'),
        ('normalized_path', '/points/', 'A_KNOWN_GAME_HELP_LEGAL_PAGE'),
    ),
}
SHADOW_NOISE_PATH_PATTERNS = (
    '/account/',
    '/support/',
    '/help/',
    '/legal/',
    '/privacy/',
    '/tos',
    '/find',
    '/transactions/',
    '/act/jump.html',
    '/x/cover/',
    '/w/article/',
)
DEFINITE_NOISE_HOST_RULES = {
    "www.dmit.io": "B_DEFINITE_NOISE_DMIT_ACCOUNT_PAGE",
    "bandwagonhost.com": "B_DEFINITE_NOISE_BANDWAGON_ACCOUNT_PAGE",
    "bwhstatus.com": "B_DEFINITE_NOISE_BANDWAGON_STATUS_PAGE",
    "ping.pe": "B_DEFINITE_NOISE_BANDWAGON_STATUS_PAGE",
    "port.ping.pe": "B_DEFINITE_NOISE_BANDWAGON_STATUS_PAGE",
    "www.linkedin.com": "B_DEFINITE_NOISE_SOCIAL_PAGE",
    "facebook.com": "B_DEFINITE_NOISE_SOCIAL_PAGE",
    "instagram.com": "B_DEFINITE_NOISE_SOCIAL_PAGE",
    "twitter.com": "B_DEFINITE_NOISE_SOCIAL_PAGE",
    "x.com": "B_DEFINITE_NOISE_SOCIAL_PAGE",
    "mastodon.social": "B_DEFINITE_NOISE_SOCIAL_PAGE",
    "reddit.com": "B_DEFINITE_NOISE_SOCIAL_PAGE",
    "help.apple.com": "B_DEFINITE_NOISE_APPLE_UTILITY_PAGE",
    "www.securitytools.net": "B_DEFINITE_NOISE_SECURITY_UTILITY_PAGE",
    "account.proton.me": "B_DEFINITE_NOISE_PROTON_ACCOUNT_PAGE",
    "mail.proton.me": "B_DEFINITE_NOISE_PROTON_ACCOUNT_PAGE",
    "calendar.proton.me": "B_DEFINITE_NOISE_PROTON_ACCOUNT_PAGE",
    "wallet.proton.me": "B_DEFINITE_NOISE_PROTON_ACCOUNT_PAGE",
    "account.protonvpn.com": "B_DEFINITE_NOISE_PROTON_ACCOUNT_PAGE",
    "protonvpn.zendesk.com": "B_DEFINITE_NOISE_PROTON_SUPPORT_PAGE",
}
DEFINITE_NOISE_HOST_SUFFIX_RULES = {
    ".awstrack.me": "B_DEFINITE_NOISE_TRACKING_HOST",
}
DEFINITE_NOISE_EXACT_URL_RULES = {
    "https://t.me/bwhofficial2": "B_DEFINITE_NOISE_BANDWAGON_STATUS_PAGE",
    "http://3.cn/2-dc3zvv": "B_DEFINITE_NOISE_JD_SURVEY_REDIRECT",
}
DEFINITE_NOISE_HOST_PATH_PREFIX_RULES = {
    "bwh81.net": (
        ("/ipchange.php", "B_DEFINITE_NOISE_BANDWAGON_STATUS_PAGE"),
    ),
    "proton.me": (
        ("/blog", "B_DEFINITE_NOISE_PROTON_BLOG_PAGE"),
        ("/legal/", "B_DEFINITE_NOISE_PROTON_LEGAL_PAGE"),
        ("/support/", "B_DEFINITE_NOISE_PROTON_SUPPORT_PAGE"),
    ),
    "protonvpn.com": (
        ("/blog", "B_DEFINITE_NOISE_PROTON_BLOG_PAGE"),
        ("/support", "B_DEFINITE_NOISE_PROTON_SUPPORT_PAGE"),
        ("/support-form", "B_DEFINITE_NOISE_PROTON_SUPPORT_PAGE"),
    ),
    "tr.jd.com": (
        ("/jump/transfer", "B_DEFINITE_NOISE_JD_SURVEY_REDIRECT"),
    ),
    "i-mkt.jd.com": (
        ("/subscribe/index", "B_DEFINITE_NOISE_JD_SUBSCRIPTION_PAGE"),
    ),
}
# 链接分流结果到预筛动作的映射。wrapper 与 unknown 不在表里：有链接级提示才进入轻量探测。
URL_HOST_CLASS_ROUTES = {
    NOISE: ("retain_only", "B_URL_NOISE_HOST_RETAINED"),
    PLATFORM: ("main_chain", "B_LINK_PLATFORM_HOST"),
    DIRECT_FILE: ("main_chain", "B_LINK_DIRECT_FILE"),
}
BILLING_HINT_KEYWORDS = (
    "invoice",
    "receipt",
    "fapiao",
    "发票",
    "账单",
    "bill",
    "payment",
    "付款",
    "支付",
)

EMAIL_FETCH_LOOP_PAUSE_SECONDS = 0.05

def decode_str(s):
    """解码邮件头的字符串"""
    if not s:
        return ""
    decoded_parts = decode_header(s)
    result = ""
    for content, charset in decoded_parts:
        if isinstance(content, bytes):
            charset = charset or 'utf-8'
            try:
                result += content.decode(charset, errors='replace')
            except LookupError:
                result += content.decode('utf-8', errors='replace')
        else:
            result += content
    return result


def infer_link_type(url, anchor_text=""):
    """粗略判断链接对应的票据格式，未知时返回 unknown。"""
    lower_url = url.lower()
    lower_text = anchor_text.lower()

    if "wjgs=pdf" in lower_url or ".pdf" in lower_url or "pdf" in lower_text:
        return "pdf"
    if "wjgs=ofd" in lower_url or ".ofd" in lower_url or "ofd" in lower_text:
        return "ofd"
    if "wjgs=xml" in lower_url or ".xml" in lower_url or "xml" in lower_text:
        return "xml"
    return "unknown"


def build_link_group_key(url):
    """
    为同一张票据的多格式下载链接生成归并键。
    对已知税票链接按核心参数归并；未知链接按 URL 本身保留。
    """
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    path = parsed.path
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    query = dict(query_pairs)

    if any(key.lower() == "wjgs" for key, _ in query_pairs):
        filtered_pairs = [
            (key, value)
            for key, value in query_pairs
            if key.lower() not in {"wjgs", "czsj"}
        ]
        return (
            host,
            path,
            tuple(sorted(filtered_pairs)),
        )

    if "chinatax" in host and "exportdzfpwjewm" in path.lower():
        return (
            host,
            path,
            query.get("Fphm", ""),
            query.get("Kprq", ""),
            query.get("Jym", ""),
        )

    return url.strip()


def _looks_like_invoice_url(url):
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in HTTP_URL_SCHEMES:
        return False

    lower_url = url.lower()
    return any(token in lower_url for token in ('pdfurl=', 'downsigninvoice', 'fphm=', 'jflx=', 'sign='))


def _extract_nested_invoice_url(url):
    query_pairs = parse_qsl(urlparse(url.strip()).query, keep_blank_values=True)
    for key, value in query_pairs:
        if key.lower() != "pdfurl" or not value:
            continue

        canonical_url = unquote(value).strip()
        if canonical_url and urlparse(canonical_url).scheme.lower() in HTTP_URL_SCHEMES:
            return canonical_url
    return None


def _match_shadow_noise_page_type(url):
    path = urlparse(url.strip()).path.lower()
    for pattern in SHADOW_NOISE_PATH_PATTERNS:
        if pattern in path:
            return True, pattern
    return False, ""


_SHORTLINK_URL_POLICY = None
_SHORTLINK_PINNED_TRANSPORT = None


def _shortlink_security_stack():
    global _SHORTLINK_URL_POLICY, _SHORTLINK_PINNED_TRANSPORT
    if _SHORTLINK_URL_POLICY is None:
        _SHORTLINK_URL_POLICY = PublicUrlPolicy()
    if _SHORTLINK_PINNED_TRANSPORT is None:
        _SHORTLINK_PINNED_TRANSPORT = PinnedHttpTransport()
    return _SHORTLINK_URL_POLICY, _SHORTLINK_PINNED_TRANSPORT


def _expand_bwjf_shortlink(
    url,
    timeout=5,
    *,
    url_policy=None,
    pinned_transport=None,
    session=None,
    max_redirects=5,
    max_response_bytes=64 * 1024,
):
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    path_parts = [part for part in parsed.path.split('/') if part]
    if host != "fp.bwjf.cn" or len(path_parts) != 2 or path_parts[0].lower() != "u" or not path_parts[1]:
        return None

    owns_session = session is None
    try:
        import requests

        if url_policy is None or pinned_transport is None:
            default_policy, default_transport = _shortlink_security_stack()
        policy = url_policy or default_policy
        transport = pinned_transport or default_transport
        request_session = session or requests.Session()
        target = policy.validate(url.strip())
        redirected = False
        redirect_limit = max(0, min(int(max_redirects), 5))
        response_limit = max(1, min(int(max_response_bytes), 64 * 1024))

        for redirect_count in range(redirect_limit + 1):
            response = transport.request(
                request_session,
                "GET",
                target,
                timeout=timeout,
                max_response_bytes=response_limit,
                read_body=False,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
                    )
                },
            )
            status_code = int(getattr(response, "status_code", 0) or 0)
            location = str((getattr(response, "headers", {}) or {}).get("Location", "")).strip()
            if status_code not in {301, 302, 303, 307, 308} or not location:
                break
            if redirect_count >= redirect_limit:
                return None
            target = policy.resolve_redirect(target, location)
            redirected = True
        else:
            return None
    except Exception as exc:
        logging.warning(
            "Failed to expand bwjf shortlink %s (%s)",
            sanitize_url_for_log(url),
            type(exc).__name__,
        )
        return None
    finally:
        if owns_session and "request_session" in locals():
            request_session.close()

    if not redirected:
        return None

    resolved_location = target.url
    nested_invoice_url = _extract_nested_invoice_url(resolved_location)
    if nested_invoice_url:
        return nested_invoice_url

    if _looks_like_invoice_url(resolved_location):
        return resolved_location

    return None


def normalize_invoice_link_candidate(url):
    stripped_url = url.strip()
    nested_invoice_url = _extract_nested_invoice_url(stripped_url)
    if nested_invoice_url:
        return nested_invoice_url

    expanded_url = _expand_bwjf_shortlink(stripped_url)
    if expanded_url:
        return expanded_url

    return stripped_url


def _is_known_bwjf_navigation_link(url):
    parsed = urlparse(url.strip())
    if parsed.netloc.lower() != KNOWN_BWJF_NAVIGATION_HOST:
        return False

    if _looks_like_invoice_url(url):
        return False

    normalized_path = parsed.path.rstrip('/') or '/'
    return normalized_path in KNOWN_BWJF_NAVIGATION_PATHS


def _should_drop_baiwang_wrapper_url(url, *, sender_addr="", raw_attachment_exts=None):
    parsed = urlparse(url.strip())
    if parsed.netloc.lower() != "bwfp.baiwang.com":
        return False

    local_part, _, domain = sender_addr.lower().partition("@")
    if domain != "vip.baiwang.com" or not local_part.startswith("yun"):
        return False

    ext_sets = list((raw_attachment_exts or {}).values())
    has_pdf = any(".pdf" in ext_set for ext_set in ext_sets)
    has_companion = any(".xml" in ext_set or ".ofd" in ext_set for ext_set in ext_sets)
    return has_pdf and has_companion


def extract_baiwang_email_fields(body_text):
    return extract_baiwang_email_fields_helper(body_text)


def _detect_provider_family(url, *, sender_addr="", subject=""):
    direct_invoice_family = infer_direct_invoice_family(url)
    if direct_invoice_family:
        return direct_invoice_family
    if is_baiwang_family_url(url, sender_addr=sender_addr, subject=subject):
        return "baiwang"
    host = urlparse(url.strip()).netloc.lower()
    sender_addr = sender_addr.lower()
    subject = str(subject or "").lower()
    if "baiwang" in host or host.endswith("efapiao.com") or "baiwang" in sender_addr or "电子发票下载" in subject:
        return "baiwang"
    return ""


def _build_provider_expected_fields(url, *, sender_addr="", subject="", body_text=""):
    provider_family = _detect_provider_family(url, sender_addr=sender_addr, subject=subject)
    if provider_family == "baiwang":
        return provider_family, extract_baiwang_email_fields(body_text)
    if provider_family in DIRECT_INVOICE_FAMILIES:
        return provider_family, extract_direct_invoice_email_fields(body_text, url=url, subject=subject)
    return provider_family, {}


def _merge_provider_expected_fields(*field_maps):
    merged = merge_expected_fields(*field_maps)
    for field_map in field_maps:
        preferred_kind = str(dict(field_map or {}).get("preferred_kind") or "").strip().lower()
        if preferred_kind and "preferred_kind" not in merged:
            merged["preferred_kind"] = preferred_kind
    return {key: value for key, value in merged.items() if value}


def _collect_provider_group_urls(provider_family, candidate_urls):
    if provider_family == "baiwang":
        return collect_baiwang_candidate_urls("", candidate_urls)
    if provider_family in DIRECT_INVOICE_FAMILIES:
        return collect_direct_invoice_candidate_urls("", candidate_urls)
    return [str(candidate or "").strip() for candidate in candidate_urls if str(candidate or "").strip()]


def _build_provider_group_key(provider_family, *, email_id="", candidate_urls=None, expected_fields=None):
    if provider_family == "baiwang":
        return build_baiwang_group_key(email_id=email_id, candidate_urls=candidate_urls)
    if provider_family in DIRECT_INVOICE_FAMILIES:
        return build_direct_invoice_group_key(
            family=provider_family,
            email_id=email_id,
            expected_fields=expected_fields,
            candidate_urls=candidate_urls,
        )
    return ""


def _match_definite_noise_rule(url, anchor_text="", *, sender_addr="", subject=""):
    if is_baiwang_family_url(url, sender_addr=sender_addr, subject=subject):
        return None
    if is_direct_invoice_family_url(url):
        return None

    if _looks_like_invoice_url(url):
        return None

    normalized_url = str(url or "").strip().lower()
    exact_url_reason = DEFINITE_NOISE_EXACT_URL_RULES.get(normalized_url)
    if exact_url_reason:
        return exact_url_reason

    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    normalized_path = (parsed.path or "/").rstrip("/") or "/"
    combined_hint = f"{str(anchor_text or '').lower()} {str(subject or '').lower()}"
    has_billing_hint = any(keyword in combined_hint for keyword in BILLING_HINT_KEYWORDS)
    if has_billing_hint:
        return None

    exact_reason = DEFINITE_NOISE_HOST_RULES.get(host)
    if exact_reason:
        return exact_reason

    for suffix, reason_code in DEFINITE_NOISE_HOST_SUFFIX_RULES.items():
        if host.endswith(suffix):
            return reason_code

    for prefix, reason_code in DEFINITE_NOISE_HOST_PATH_PREFIX_RULES.get(host, ()):
        if normalized_path.startswith(prefix):
            return reason_code

    if host == "protonvpn.com" and normalized_path.startswith("/support/"):
        return "B_DEFINITE_NOISE_PROTON_SUPPORT_PAGE"

    if host == "proton.me" and normalized_path in {"/", "/mail", "/calendar", "/drive"}:
        return "B_DEFINITE_NOISE_PROTON_ACCOUNT_PAGE"

    return None


def _has_link_hint(text, keywords):
    sample = str(text or "").lower()
    return any(keyword in sample for keyword in keywords)


def _has_email_level_hint(*, sender_addr="", subject="", body_text=""):
    sample = " ".join([str(sender_addr or ""), str(subject or ""), str(body_text or "")])
    return _has_link_hint(sample, DOCUMENT_LINK_HINTS) or _has_link_hint(sample, BILLING_HINT_KEYWORDS)


def _augment_link_decision(decision, url, anchor_text, *, sender_addr="", subject="", body_text=""):
    provider_family, provider_expected_fields = _build_provider_expected_fields(
        url,
        sender_addr=sender_addr,
        subject=subject,
        body_text=body_text,
    )
    parsed = urlparse(url.strip())
    decision.update({
        "source_url": url.strip(),
        "anchor_text": str(anchor_text or "").strip(),
        "url_host": parsed.netloc.lower(),
        "url_path": parsed.path or "/",
        "provider_family": provider_family,
        "provider_expected_fields": provider_expected_fields,
    })
    return decision


def _match_known_noise_rule(url):
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    path = parsed.path or '/'
    normalized_path = path.rstrip('/') or '/'
    fragment = (parsed.fragment or '').strip()
    normalized_fragment = f"/{fragment.lstrip('/')}" if fragment else ''

    if _looks_like_invoice_url(url):
        return None

    if host == 'local-airchina.iemailforce.com' and normalized_path.startswith('/x/c'):
        return 'A_KNOWN_REDIRECT_NOISE_PAGE'

    if host == 'jump.liepin.com' and normalized_path == '/pc/mailclick':
        return 'A_KNOWN_REDIRECT_NOISE_PAGE'

    if (host, path) in KNOWN_APPLE_UTILITY_EXACT_PATHS:
        return 'A_KNOWN_APPLE_UTILITY_PAGE'

    if host == 'fmipmail.icloud.com.cn' and normalized_path.startswith('/fmipservice/mail/fmip'):
        return 'A_KNOWN_APPLE_UTILITY_PAGE'

    for rule_host, rule_path in KNOWN_MEDIA_MARKETING_PATTERNS:
        if host != rule_host:
            continue
        if rule_path.endswith('/') and normalized_path.startswith(rule_path.rstrip('/')):
            return 'A_KNOWN_MEDIA_MARKETING_PAGE'
        if normalized_path == rule_path:
            return 'A_KNOWN_MEDIA_MARKETING_PAGE'

    if host == 'help.steampowered.com':
        return 'A_KNOWN_GAME_HELP_LEGAL_PAGE'

    if host == 'store.steampowered.com' and (
        normalized_path.startswith('/steam_refunds') or normalized_path.startswith('/about')
    ):
        return 'A_KNOWN_GAME_HELP_LEGAL_PAGE'

    if host == 'www.valvesoftware.com' and normalized_path == '/en':
        return 'A_KNOWN_GAME_HELP_LEGAL_PAGE'

    if host == 'battlenet.com.cn' and normalized_path == '/':
        return 'A_KNOWN_GAME_HELP_LEGAL_PAGE'

    if host == 'support.battlenet.com.cn' and normalized_path.startswith('/w/article'):
        return 'A_KNOWN_GAME_HELP_LEGAL_PAGE'

    if host == 'account.battlenet.com.cn' and normalized_path.startswith('/transactions'):
        return 'A_KNOWN_GAME_HELP_LEGAL_PAGE'

    if host == 'legal.battlenet.com.cn' and normalized_path in {'/tos', '/privacy'}:
        return 'A_KNOWN_GAME_HELP_LEGAL_PAGE'

    if host == 'shop.battlenet.com.cn' and normalized_path == '/':
        return 'A_KNOWN_GAME_HELP_LEGAL_PAGE'

    nuonuo_reason = KNOWN_NUONUO_HOME_RULES.get((host, path, normalized_fragment))
    if nuonuo_reason:
        return nuonuo_reason

    explicit_reason = KNOWN_URL_NOISE_EXACT_RULES.get((host, path))
    if explicit_reason:
        return explicit_reason

    for prefix_kind, prefix_value, reason_code in KNOWN_URL_NOISE_PREFIX_RULES.get(host, ()):
        candidate_path = path if prefix_kind == 'path' else normalized_path
        if candidate_path.startswith(prefix_value):
            return reason_code

    return None


def prioritize_invoice_links(link_candidates):
    """
    仅去除精确重复链接，保留同组多格式候选，避免多链接被压成单候选。
    """
    seen = set()
    selected = []
    for url, anchor_text in link_candidates:
        dedupe_key = (url.strip(), anchor_text.strip().lower())
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        selected.append((url, anchor_text))
    return selected


def _normalize_prefilter_signals(strong_signals, weak_signals, extreme_signal=None):
    strong = sorted(set(strong_signals))
    weak = sorted(set(weak_signals))
    return {
        "extreme_negative_signal": extreme_signal,
        "strong_negative_signals": strong,
        "weak_negative_signals": weak,
    }


def _make_candidate_decision(bucket, action, reason_code, source_kind, strong_signals=None, weak_signals=None, extreme_signal=None, **extra):
    decision = {
        "candidate_bucket": bucket,
        "candidate_action": action,
        "prefilter_reason_code": reason_code,
        "source_kind": source_kind,
        "prefilter_signals": _normalize_prefilter_signals(strong_signals or [], weak_signals or [], extreme_signal),
    }
    decision.update(extra)
    return decision


def _apply_shadow_noise_metadata(decision, shadow_noise_page_type, shadow_noise_reason):
    prefilter_signals = dict(decision.get("prefilter_signals", {}))
    prefilter_signals["shadow_noise_page_type"] = bool(shadow_noise_page_type)
    prefilter_signals["shadow_noise_reason"] = shadow_noise_reason or ""
    decision["prefilter_signals"] = prefilter_signals
    decision["shadow_noise_page_type"] = bool(shadow_noise_page_type)
    decision["shadow_noise_reason"] = shadow_noise_reason or ""
    return decision


def _detect_image_characteristics(payload):
    try:
        img = Image.open(BytesIO(payload))
        width, height = img.size
        return {"width": width, "height": height}
    except Exception:
        return None


def _has_qr_code(payload):
    if decode is None:
        return None

    try:
        img = Image.open(BytesIO(payload))
        decoded_objs = decode(img)
        return bool(decoded_objs)
    except Exception:
        return None


def _is_decorative_filename(filename):
    lower_name = os.path.basename(filename).lower()
    return any(keyword in lower_name for keyword in DECORATIVE_NAME_KEYWORDS)


def _has_invoiceish_attachment_name(filename):
    lower_name = os.path.basename(str(filename or "")).lower()
    return any(keyword in lower_name for keyword in INVOICEISH_ATTACHMENT_KEYWORDS)


def _has_strong_baiwang_provider_signal(url, anchor_text="", *, sender_addr="", subject="", body_text=""):
    lower_url = str(url or "").lower()
    lower_anchor = str(anchor_text or "").lower()
    lower_sender = str(sender_addr or "").lower()
    lower_subject = str(subject or "").lower()
    lower_body = str(body_text or "").lower()

    if infer_baiwang_download_kind(url=url):
        return True

    if any(token in lower_url for token in BAIWANG_STRONG_URL_TOKENS):
        return True

    combined = " ".join([lower_anchor, lower_subject, lower_body])
    if any(token in combined for token in ("发票", "下载", "invoice", "download", "pdf", "ofd", "xml")):
        return any(marker in lower_url for marker in ("previewinvoice", "downloadpdf", "downloadxml", "downloadofd", "wjgs=pdf", "wjgs=ofd", "wjgs=xml", "pdfurl="))

    return "baiwang" in lower_sender and any(token in lower_url for token in ("previewinvoice", "downloadpdf", "downloadxml", "downloadofd"))


def _build_attachment_candidate_decision(filename, payload, *, tier, content_type="", content_disposition="", zip_context=None):
    ext = os.path.splitext(filename)[1].lower()
    size_bytes = len(payload) if payload else 0
    is_image = ext in INLINE_IMAGE_EXTENSIONS
    is_inline = "inline" in (content_disposition or "").lower() and content_type.startswith("image/")
    strong_signals = []
    weak_signals = []
    extreme_signal = None
    image_meta = _detect_image_characteristics(payload) if payload and is_image else None

    if is_inline:
        strong_signals.append("inline_image")
    if is_image and size_bytes < SMALL_IMAGE_BYTES:
        weak_signals.append("small_image_under_50kb")
    if is_image and size_bytes < TINY_IMAGE_BYTES:
        strong_signals.append("tiny_image_under_10kb")
    if _is_decorative_filename(filename):
        strong_signals.append("decorative_filename")
    if image_meta:
        width = image_meta["width"]
        height = image_meta["height"]
        if width <= TRACKING_PIXEL_DIMENSION and height <= TRACKING_PIXEL_DIMENSION and size_bytes <= TRACKING_PIXEL_BYTES:
            extreme_signal = "tracking_pixel"
        elif width <= TINY_IMAGE_DIMENSION and height <= TINY_IMAGE_DIMENSION:
            strong_signals.append("tiny_image_dimensions")

    if extreme_signal or len(set(strong_signals)) >= 2:
        reason_code = "A_EXTREME_NEGATIVE_SIGNAL" if extreme_signal else "A_TWO_STRONG_NEGATIVE_SIGNALS"
        return _make_candidate_decision(
            "A",
            "drop",
            reason_code,
            zip_context or "attachment",
            strong_signals=strong_signals,
            weak_signals=weak_signals,
            extreme_signal=extreme_signal,
            image_meta=image_meta,
        )

    if size_bytes > MAX_ATTACHMENT_BYTES:
        return _make_candidate_decision(
            "B",
            "retain_only",
            "B_ATTACHMENT_OVER_5MB_RETAIN",
            zip_context or "attachment",
            strong_signals=strong_signals,
            weak_signals=weak_signals + ["attachment_over_5mb"],
            image_meta=image_meta,
        )

    if zip_context == "zip_container_failed":
        return _make_candidate_decision(
            "B",
            "retain_only",
            "B_ZIP_UNPACK_FAILED_RETAIN",
            zip_context,
            strong_signals=strong_signals,
            weak_signals=weak_signals + ["zip_unpack_failed"],
            image_meta=image_meta,
        )

    if zip_context == "zip_container_filtered":
        return _make_candidate_decision(
            "B",
            "retain_only",
            "B_ZIP_FILTERED_TO_OUTER_CONTAINER",
            zip_context,
            strong_signals=strong_signals,
            weak_signals=weak_signals + ["zip_members_filtered"],
            image_meta=image_meta,
        )

    if is_image and tier == 4:
        has_qr = _has_qr_code(payload)
        weak_with_qr = list(weak_signals)
        if has_qr is False:
            weak_with_qr.append("missing_qr")
            if not _has_invoiceish_attachment_name(filename):
                return _make_candidate_decision(
                    "B",
                    "retain_only",
                    "B_TIER4_IMAGE_NO_QR_RETAIN",
                    zip_context or "attachment",
                    strong_signals=strong_signals,
                    weak_signals=weak_with_qr,
                    image_meta=image_meta,
                )
            return _make_candidate_decision(
                "B",
                "retain_only",
                "B_TIER4_IMAGE_NO_QR_RETAIN",
                zip_context or "attachment",
                strong_signals=strong_signals,
                weak_signals=weak_with_qr,
                image_meta=image_meta,
            )
        if has_qr is None:
            weak_with_qr.append("qr_detection_unavailable")
            if not _has_invoiceish_attachment_name(filename):
                return _make_candidate_decision(
                    "B",
                    "retain_only",
                    "B_TIER4_IMAGE_QR_UNKNOWN_RETAIN",
                    zip_context or "attachment",
                    strong_signals=strong_signals,
                    weak_signals=weak_with_qr,
                    image_meta=image_meta,
                )
            return _make_candidate_decision(
                "B",
                "retain_only",
                "B_TIER4_IMAGE_QR_UNKNOWN_RETAIN",
                zip_context or "attachment",
                strong_signals=strong_signals,
                weak_signals=weak_with_qr,
                image_meta=image_meta,
            )

    if is_image and weak_signals:
        if not _has_invoiceish_attachment_name(filename):
            return _make_candidate_decision(
                "B",
                "retain_only",
                "B_LOW_CONFIDENCE_IMAGE_RETAIN",
                zip_context or "attachment",
                strong_signals=strong_signals,
                weak_signals=weak_signals,
                image_meta=image_meta,
            )
        return _make_candidate_decision(
            "B",
            "retain_only",
            "B_LOW_CONFIDENCE_IMAGE_RETAIN",
            zip_context or "attachment",
            strong_signals=strong_signals,
            weak_signals=weak_signals,
            image_meta=image_meta,
        )

    return _make_candidate_decision(
        "B",
        "main_chain",
        "B_ATTACHMENT_MAIN_CHAIN",
        zip_context or "attachment",
        strong_signals=strong_signals,
        weak_signals=weak_signals,
        image_meta=image_meta,
    )


def _build_link_candidate_decision(url, anchor_text="", *, tier, sender_addr="", subject="", body_text=""):
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    lower_url = url.lower()
    lower_text = anchor_text.lower()
    shadow_noise_page_type, shadow_noise_reason = _match_shadow_noise_page_type(url)
    strong_signals = []
    weak_signals = []
    extreme_signal = None

    if scheme not in HTTP_URL_SCHEMES:
        extreme_signal = f"non_http_scheme_{scheme or 'unknown'}"

    provider_family, _provider_expected_fields = _build_provider_expected_fields(
        url,
        sender_addr=sender_addr,
        subject=subject,
        body_text=body_text,
    )

    if _is_known_bwjf_navigation_link(url):
        return _augment_link_decision(_apply_shadow_noise_metadata(_make_candidate_decision(
            "A",
            "drop",
            "A_KNOWN_BWJF_NAVIGATION_LINK",
            "url",
            strong_signals=["known_bwjf_navigation_link"],
            weak_signals=weak_signals,
            link_group_key=build_link_group_key(url),
        ), shadow_noise_page_type, shadow_noise_reason), url, anchor_text, sender_addr=sender_addr, subject=subject, body_text=body_text)

    known_noise_rule = _match_known_noise_rule(url)
    if known_noise_rule:
        return _augment_link_decision(_apply_shadow_noise_metadata(_make_candidate_decision(
            "A",
            "drop",
            known_noise_rule,
            "url",
            strong_signals=["known_noise_template"],
            weak_signals=weak_signals,
            link_group_key=build_link_group_key(url),
        ), shadow_noise_page_type, shadow_noise_reason), url, anchor_text, sender_addr=sender_addr, subject=subject, body_text=body_text)

    definite_noise_rule = _match_definite_noise_rule(
        url,
        anchor_text,
        sender_addr=sender_addr,
        subject=subject,
    )
    if definite_noise_rule:
        return _augment_link_decision(_apply_shadow_noise_metadata(_make_candidate_decision(
            "B",
            "retain_only",
            definite_noise_rule,
            "url",
            strong_signals=["definite_noise_url_family"],
            weak_signals=weak_signals,
            link_group_key=build_link_group_key(url),
        ), shadow_noise_page_type, shadow_noise_reason), url, anchor_text, sender_addr=sender_addr, subject=subject, body_text=body_text)

    if any(keyword in lower_url or keyword in lower_text for keyword in MARKETING_LINK_KEYWORDS):
        strong_signals.append("marketing_or_tracking_link")

    path_ext = os.path.splitext(parsed.path)[1].lower()
    if path_ext in {'.png', '.jpg', '.jpeg', '.gif', '.svg', '.ico', '.css', '.js'}:
        strong_signals.append("decorative_asset_link")

    verdict = classify_url(url, anchor_text, sender_addr)
    if not verdict.link_hint:
        weak_signals.append("missing_link_keywords")
    if _has_email_level_hint(sender_addr=sender_addr, subject=subject, body_text=body_text):
        weak_signals.append("email_level_document_hint")
    if tier in {1, 2, 3}:
        weak_signals.append(f"email_tier_{tier}")
    triage_fields = {
        "url_host_class": verdict.host_class,
        "url_triage_rule": verdict.rule,
    }

    if extreme_signal or len(set(strong_signals)) >= 2:
        reason_code = "A_EXTREME_NEGATIVE_SIGNAL" if extreme_signal else "A_TWO_STRONG_NEGATIVE_SIGNALS"
        return _augment_link_decision(_apply_shadow_noise_metadata(_make_candidate_decision(
            "A",
            "drop",
            reason_code,
            "url",
            strong_signals=strong_signals,
            weak_signals=weak_signals,
            extreme_signal=extreme_signal,
            link_group_key=build_link_group_key(url),
        ), shadow_noise_page_type, shadow_noise_reason), url, anchor_text, sender_addr=sender_addr, subject=subject, body_text=body_text)

    if provider_family in DIRECT_INVOICE_FAMILIES:
        return _augment_link_decision(_apply_shadow_noise_metadata(_make_candidate_decision(
            "B",
            "main_chain",
            "B_DIRECT_INVOICE_PROVIDER_RECOVERY",
            "url",
            strong_signals=[f"{provider_family}_provider_family"],
            weak_signals=weak_signals,
            link_group_key=build_link_group_key(url),
            **triage_fields,
        ), shadow_noise_page_type, shadow_noise_reason), url, anchor_text, sender_addr=sender_addr, subject=subject, body_text=body_text)

    if provider_family == "baiwang":
        if _has_strong_baiwang_provider_signal(
            url,
            anchor_text,
            sender_addr=sender_addr,
            subject=subject,
            body_text=body_text,
        ):
            return _augment_link_decision(_apply_shadow_noise_metadata(_make_candidate_decision(
                "B",
                "main_chain",
                "B_BAIWANG_PROVIDER_RECOVERY",
                "url",
                strong_signals=["baiwang_provider_family"],
                weak_signals=weak_signals,
                link_group_key=build_link_group_key(url),
                **triage_fields,
            ), shadow_noise_page_type, shadow_noise_reason), url, anchor_text, sender_addr=sender_addr, subject=subject, body_text=body_text)
        return _augment_link_decision(_apply_shadow_noise_metadata(_make_candidate_decision(
            "B",
            "main_chain",
            "B_BAIWANG_PROVIDER_RECOVERY",
            "url",
            strong_signals=["baiwang_provider_family"],
            weak_signals=weak_signals + ["missing_strong_baiwang_download_signal"],
            link_group_key=build_link_group_key(url),
            **triage_fields,
        ), shadow_noise_page_type, shadow_noise_reason), url, anchor_text, sender_addr=sender_addr, subject=subject, body_text=body_text)

    action, reason_code = URL_HOST_CLASS_ROUTES.get(verdict.host_class) or (
        ("main_chain", "B_LINK_DOCUMENT_HINT")
        if verdict.link_hint
        else ("retain_only", "B_NON_PROVIDER_LOW_CONFIDENCE_URL_RETAINED")
    )
    return _augment_link_decision(_apply_shadow_noise_metadata(_make_candidate_decision(
        "B",
        action,
        reason_code,
        "url",
        strong_signals=strong_signals,
        weak_signals=weak_signals,
        link_group_key=build_link_group_key(url),
        **triage_fields,
    ), shadow_noise_page_type, shadow_noise_reason), url, anchor_text, sender_addr=sender_addr, subject=subject, body_text=body_text)

class EmailFetcher:
    def __init__(self, email_address, auth_code, imap_server="imap.qq.com", imap_port=993, staging_dir="staging", monitoring_dir=None, progress_callback=None, phase_progress=None):
        self.email_address = email_address
        self.auth_code = auth_code
        self.imap_server = imap_server
        self.imap_port = imap_port
        self.staging_dir = os.path.abspath(staging_dir)
        self.monitoring_dir = os.path.abspath(monitoring_dir) if monitoring_dir else ""
        self.progress_callback = progress_callback
        self.phase_progress = phase_progress
        self.mail = None
        self._scanner = None
        self._deferred_date_window = ("", None, None, frozenset())
        self.date_rejected_after_download = 0
        self._abort_requested = False
        self.certificate_error = False
        self.timeout_error = False
        self.connection_error = None
        os.makedirs(self.staging_dir, exist_ok=True)

    def _emit_progress(self, message):
        if callable(self.progress_callback):
            try:
                self.progress_callback(str(message or ""))
            except Exception:
                pass

    def _report_phase(self, phase, done, total):
        if callable(self.phase_progress):
            try:
                self.phase_progress(phase, done, total)
            except Exception:
                pass

    def _monitoring_path(self, filename):
        if not self.monitoring_dir:
            return ""
        os.makedirs(self.monitoring_dir, exist_ok=True)
        return os.path.join(self.monitoring_dir, filename)

    def _append_jsonl_best_effort(self, path, payload):
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False, default=str))
                fh.write("\n")
        except Exception as exc:
            logging.warning(f"Failed to append monitoring event {path}: {exc}")

    def _emit_input_inventory_event(self, payload):
        self._append_jsonl_best_effort(
            self._monitoring_path("input_attachment_inventory.jsonl"),
            {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                **payload,
            },
        )

    def _emit_extract_attachments_diagnostic(self, payload):
        self._append_jsonl_best_effort(
            self._monitoring_path("extract_attachments_diagnostics.jsonl"),
            {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                **payload,
            },
        )

    @staticmethod
    def _attachment_pair_key(filename):
        name = os.path.basename(str(filename or ""))
        stem, _ = os.path.splitext(name)
        return stem.strip()

    @staticmethod
    def _safe_email_id(e_id):
        if isinstance(e_id, bytes):
            return e_id.decode(errors="ignore")
        return str(e_id or "")

    @staticmethod
    def _extract_fetch_bytes(msg_data):
        if not isinstance(msg_data, (list, tuple)):
            return b"", False

        has_tuple_payload = False
        for response_part in msg_data:
            if not isinstance(response_part, tuple):
                continue
            has_tuple_payload = True
            if len(response_part) < 2:
                continue
            candidate = response_part[1]
            if isinstance(candidate, bytearray):
                candidate = bytes(candidate)
            if isinstance(candidate, bytes) and candidate:
                return candidate, has_tuple_payload

        return b"", has_tuple_payload

    @staticmethod
    def _extract_fetch_sequence_id(response_header):
        if isinstance(response_header, bytes):
            header_text = response_header.decode("ascii", errors="ignore")
        else:
            header_text = str(response_header or "")
        match = re.match(r"\s*(\d+)\b", header_text)
        if not match:
            return b""
        return match.group(1).encode("ascii")

    @staticmethod
    def _to_local_naive(dt_value):
        if dt_value is None:
            return None
        if dt_value.tzinfo is not None:
            try:
                dt_value = dt_value.astimezone(LOCAL_TZ)
            except Exception:
                pass
        return dt_value.replace(tzinfo=None)

    @staticmethod
    def _extract_fetch_internaldate(response_header):
        if isinstance(response_header, bytes):
            header_text = response_header.decode("ascii", errors="ignore")
        else:
            header_text = str(response_header or "")
        match = re.search(r'INTERNALDATE\s+"([^"]+)"', header_text, flags=re.IGNORECASE)
        if not match:
            return None
        try:
            internal_dt = email.utils.parsedate_to_datetime(match.group(1))
        except Exception:
            return None
        return EmailFetcher._to_local_naive(internal_dt)

    def _fetch_message_bytes(self, e_id, fetch_command, mode_label):
        attempt = {
            "mode": mode_label,
            "status": "",
            "has_tuple_payload": False,
            "raw_bytes_len": 0,
            "error": "",
        }
        raw_bytes = b""

        try:
            fetched = self._mailbox_scanner().fetch_messages([e_id], query=fetch_command)
            raw_bytes = fetched.get(e_id, b"")
            attempt["status"] = "OK" if raw_bytes else "NO_PAYLOAD"
            attempt["has_tuple_payload"] = bool(raw_bytes)
            attempt["raw_bytes_len"] = len(raw_bytes)
            if not raw_bytes:
                attempt["error"] = "uid_fetch_no_payload"
        except MailboxScanError:
            raise
        except Exception as exc:
            attempt["status"] = "EXCEPTION"
            attempt["error"] = type(exc).__name__

        return raw_bytes, attempt

    def _emit_mailbox_scan_diagnostic(self, payload):
        self._append_jsonl_best_effort(
            self._monitoring_path("mailbox_scan_diagnostics.jsonl"),
            {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                **payload,
            },
        )

    def _mailbox_scanner(self):
        # 同一个扫描器记着选中的邮箱和它的 UIDVALIDITY，逐封重试与后续批次都靠它重连到同一个邮箱。
        if self._scanner is None:
            self._scanner = MailboxScanner(
                self.mail,
                diagnostic_callback=self._emit_mailbox_scan_diagnostic,
                progress_callback=lambda done, total: self._report_phase(Phase.SCAN, done, total),
                reconnect=self._reconnect,
            )
        self._scanner.mail = self.mail
        return self._scanner

    def _reconnect(self, mailbox):
        """给 MailboxScanner 用：换一条新连接并重新选中邮箱。已要求停止时返回 None。"""
        if self._abort_requested:
            return None
        self.disconnect()
        deadline = time.monotonic() + IMAP_RECONNECT_BACKOFF_SECONDS
        while not self._abort_requested and time.monotonic() < deadline:
            time.sleep(0.1)
        if self._abort_requested:
            return None
        if not self.connect():
            if self._abort_requested:
                return None
            raise ConnectionError("IMAP reconnect failed") from self.connection_error
        status, _ = self.mail.select(mailbox, readonly=True)
        if not MailboxScanner.is_ok_status(status):
            raise ConnectionError("IMAP SELECT after reconnect failed")
        return self.mail

    def connect(self):
        self.certificate_error = False
        self.timeout_error = False
        self.connection_error = None
        try:
            if self._abort_requested:
                raise ConnectionAbortedError("IMAP connection cancelled")
            logging.info(f"Connecting to IMAP server: {self.imap_server}:{self.imap_port}")
            self.mail = imaplib.IMAP4_SSL(
                self.imap_server,
                self.imap_port,
                ssl_context=ssl.create_default_context(),
                timeout=IMAP_TIMEOUT_SECONDS,
            )
            if self._abort_requested:
                raise ConnectionAbortedError("IMAP connection cancelled")
            self.mail.login(self.email_address, self.auth_code)
            if self._abort_requested:
                raise ConnectionAbortedError("IMAP connection cancelled")
            # 163 邮箱要求登录后发送 RFC 2971 ID 命令
            from email_channel import resolve_channel
            channel = resolve_channel(self.email_address)
            if channel.get("requires_id_cmd"):
                self._send_imap_id_command()
            logging.info("Successfully connected and logged in.")
            return True
        except Exception as e:
            self.connection_error = e
            self.certificate_error = isinstance(e, ssl.SSLCertVerificationError)
            self.timeout_error = isinstance(e, TimeoutError)
            mail, self.mail = self.mail, None
            if mail is not None:
                try:
                    mail.shutdown()
                except Exception:
                    pass
            logging.error("Failed to connect or log in: %s", type(e).__name__)
            return False

    def _send_imap_id_command(self):
        """发送 RFC 2971 ID 命令（163/Netease IMAP 登录后必需）。"""
        tag = self.mail._new_tag()
        deadline = time.monotonic() + IMAP_TIMEOUT_SECONDS
        self.mail.send(tag + b' ID ("name" "InvoiceFlowAI" "version" "1.0")\r\n')
        while time.monotonic() < deadline:
            if self._abort_requested:
                raise ConnectionAbortedError("IMAP ID command cancelled")
            line = self.mail.readline()
            if not line:
                raise ConnectionError("IMAP ID response ended before completion")
            if line.startswith(tag):
                if not line[len(tag):].strip().upper().startswith(b"OK"):
                    raise ConnectionError("IMAP ID command rejected")
                return
        raise TimeoutError("IMAP ID command timed out")

    def abort(self):
        """Wake an in-flight IMAP read when the owner cancels this run."""
        self._abort_requested = True
        mail = self.mail
        sock = getattr(mail, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def disconnect(self):
        mail, self.mail = self.mail, None
        if mail:
            try:
                shutdown = getattr(mail, "shutdown", None)
                if callable(shutdown):
                    shutdown()
                else:
                    mail.logout()
                logging.info("Closed IMAP connection.")
            except Exception as e:
                try:
                    mail.shutdown()
                except Exception:
                    pass
                logging.error("Error during logout: %s", type(e).__name__)

    def fetch_emails_by_date(self, since_date, before_date=None, mailbox="INBOX", *, defer_interior_dates=False):
        """返回按北京时间邮件日期落在窗口内的 UID。

        defer_interior_dates 只给随后调用 extract_attachments 的调用方用：INTERNALDATE 离窗口边界足够远的
        邮件不提前取 Date 头，extract_attachments 下载后按同一口径补判，窗口外的不进入后续流程。
        """
        if not self.mail:
            logging.error("Not connected to IMAP server.")
            return []

        def to_date(value, field_name):
            if value is None:
                return None
            if isinstance(value, datetime.datetime):
                return value.date()
            if isinstance(value, datetime.date):
                return value
            if isinstance(value, str):
                return datetime.datetime.strptime(value, "%Y-%m-%d").date()
            raise TypeError(f"{field_name} must be a date or YYYY-MM-DD string")

        since = to_date(since_date, "since_date")
        before = to_date(before_date, "before_date")
        self._emit_progress("正在读取邮箱 UID 并进行本地日期过滤。")
        try:
            refs = self._mailbox_scanner().scan(
                since,
                before,
                mailbox=mailbox,
                server_date_search=server_date_search_supported(self.imap_server),
                defer_interior_dates=defer_interior_dates,
            )
        except MailboxScanError:
            self.abort()
            self.disconnect()
            raise
        self._deferred_date_window = (
            mailbox,
            since,
            before,
            frozenset(ref.uid for ref in refs if ref.date_deferred),
        )
        email_ids = [ref.uid for ref in refs]
        logging.info("Local UID date filter retained %s emails.", len(email_ids))
        self._emit_progress(f"本地日期过滤完成，最终保留 {len(email_ids)} 封邮件。")
        return email_ids

    def _legacy_extract_attachments_pre_release_prep(self, email_ids, mailbox="INBOX"):
        """1.3 Extract direct file attachments via 4-tier funnel filtering"""
        return self.extract_attachments(email_ids, mailbox=mailbox)

        if not self.mail:
            return []
            
        self._mailbox_scanner().select_mailbox(mailbox)
        results = []

        def stage_candidate_file(base_dir, filename, payload):
            os.makedirs(base_dir, exist_ok=True)
            filepath = os.path.join(base_dir, filename)
            counter = 1
            while os.path.exists(filepath):
                name, ext = os.path.splitext(filename)
                filepath = os.path.join(base_dir, f"{name}_{counter}{ext}")
                counter += 1

            with open(filepath, "wb") as f:
                f.write(payload)
            return filepath
        
        chunk_size = 50
        for i in range(0, len(email_ids), chunk_size):
            chunk = email_ids[i:i+chunk_size]
            logging.info(f"Processing chunk {i//chunk_size + 1}/{max(1, (len(email_ids)+chunk_size-1)//chunk_size)}")
            
            for e_id in chunk:
                try:
                    raw_message = self._mailbox_scanner().fetch_messages([e_id]).get(e_id, b"")
                    if not raw_message:
                        continue
                    msg_data = [(b"UID FETCH", raw_message)]
                    for response_part in msg_data:
                        if isinstance(response_part, tuple):
                            msg = email.message_from_bytes(response_part[1])
                            subject = decode_str(msg["Subject"])
                            sender = decode_str(msg.get("From", ""))
                            _, sender_addr = email.utils.parseaddr(sender)
                            sender_domain_value = sender_addr.split("@")[-1].lower() if "@" in sender_addr else ""
                            email_id_str = e_id.decode(errors="ignore")
                            
                            safe_subject = re.sub(r'[\\/:*?"<>|]', '_', subject).strip(" .")
                            safe_subject = safe_subject[:50].strip(" .")
                            email_folder_name = f"{email_id_str}_{safe_subject or 'email'}".strip(" .")
                            email_staging_path = os.path.join(self.staging_dir, email_folder_name)
                            
                            body_text = ""
                            attachments_found = []
                            links_found = []
                            
                            # 第一遍：收集正文文本、链接和所有附件
                            for part in msg.walk():
                                content_type = part.get_content_type()
                                content_disposition = str(part.get("Content-Disposition"))
                                
                                if content_type == "text/plain" and "attachment" not in content_disposition:
                                    try:
                                        payload = part.get_payload(decode=True)
                                        if payload:
                                            charset = part.get_content_charset() or 'utf-8'
                                            body_text += payload.decode(charset, errors='ignore')
                                    except Exception:
                                        pass
                                elif content_type == "text/html" and "attachment" not in content_disposition:
                                    try:
                                        payload = part.get_payload(decode=True)
                                        if payload:
                                            charset = part.get_content_charset() or 'utf-8'
                                            html_content = payload.decode(charset, errors='ignore')
                                            soup = BeautifulSoup(html_content, 'html.parser')
                                            body_text += soup.get_text()
                                            
                                            for a in soup.find_all('a', href=True):
                                                url = a['href']
                                                text = a.get_text().strip().lower()
                                                if url:
                                                    normalized_url = normalize_invoice_link_candidate(url)
                                                    if normalized_url != url.strip():
                                                        logging.info(
                                                            "Normalized embedded invoice link: %s -> %s",
                                                            sanitize_url_for_log(url),
                                                            sanitize_url_for_log(normalized_url),
                                                        )
                                                    links_found.append((normalized_url, text))
                                    except Exception:
                                        pass
                                
                                filename = part.get_filename()
                                if filename:
                                    filename = decode_str(filename)
                                    payload = part.get_payload(decode=True)
                                    if payload:
                                        attachments_found.append({
                                            "filename": filename,
                                            "payload": payload,
                                            "content_type": content_type,
                                            "content_disposition": content_disposition,
                                            "email_id": email_id_str,
                                            "sender": sender,
                                            "subject": subject,
                                            "payload_size": len(payload),
                                            "zip_context": "direct_attachment",
                                        })

                            # 判定层级
                            tier = _classify_email_tier(sender, subject, body_text)

                            # --- ZIP / RAR 解包与整理队列 ---
                            process_queue = list(attachments_found)
                            processed_attachments = []
                            
                            while process_queue:
                                attachment_info = process_queue.pop(0)
                                filename = attachment_info["filename"]
                                payload = attachment_info["payload"]
                                ext = os.path.splitext(filename)[1].lower()
                                
                                if ext == '.zip':
                                    appended_members = 0
                                    try:
                                        with zipfile.ZipFile(BytesIO(payload)) as zf:
                                            for zname in zf.namelist():
                                                zext = os.path.splitext(zname)[1].lower()
                                                if zext in VALID_EXTENSIONS or zext in {'.zip', '.ofd', '.xml'}:
                                                    zdata = zf.read(zname)
                                                    process_queue.append({
                                                        "filename": os.path.basename(zname),
                                                        "payload": zdata,
                                                        "content_type": attachment_info.get("content_type", "application/zip"),
                                                        "content_disposition": attachment_info.get("content_disposition", ""),
                                                        "email_id": attachment_info.get("email_id", email_id_str),
                                                        "sender": attachment_info.get("sender", sender),
                                                        "subject": attachment_info.get("subject", subject),
                                                        "payload_size": len(zdata),
                                                        "zip_context": "zip_member_extracted",
                                                        "parent_zip_filename": filename,
                                                    })
                                                    appended_members += 1
                                    except Exception:
                                        processed_attachments.append({
                                            "filename": filename,
                                            "payload": payload,
                                            "ext": ext,
                                            "decision": _build_attachment_candidate_decision(
                                                filename,
                                                payload,
                                                tier=tier,
                                                content_type=attachment_info.get("content_type", ""),
                                                content_disposition=attachment_info.get("content_disposition", ""),
                                                zip_context="zip_container_failed",
                                            ),
                                            "email_id": attachment_info.get("email_id", email_id_str),
                                            "sender": attachment_info.get("sender", sender),
                                            "subject": attachment_info.get("subject", subject),
                                            "payload_size": len(payload),
                                            "content_type": attachment_info.get("content_type", ""),
                                            "content_disposition": attachment_info.get("content_disposition", ""),
                                            "zip_context": "zip_container_failed",
                                        })
                                        continue

                                    if appended_members == 0:
                                        processed_attachments.append({
                                            "filename": filename,
                                            "payload": payload,
                                            "ext": ext,
                                            "decision": _build_attachment_candidate_decision(
                                                filename,
                                                payload,
                                                tier=tier,
                                                content_type=attachment_info.get("content_type", ""),
                                                content_disposition=attachment_info.get("content_disposition", ""),
                                                zip_context="zip_container_filtered",
                                            ),
                                            "email_id": attachment_info.get("email_id", email_id_str),
                                            "sender": attachment_info.get("sender", sender),
                                            "subject": attachment_info.get("subject", subject),
                                            "payload_size": len(payload),
                                            "content_type": attachment_info.get("content_type", ""),
                                            "content_disposition": attachment_info.get("content_disposition", ""),
                                            "zip_context": "zip_container_filtered",
                                        })
                                    else:
                                        self._emit_input_inventory_event({
                                            "email_id": attachment_info.get("email_id", email_id_str),
                                            "sender": attachment_info.get("sender", sender),
                                            "subject": attachment_info.get("subject", subject),
                                            "original_filename": filename,
                                            "attachment_ext": ext,
                                            "payload_size": len(payload),
                                            "mime_content_type": attachment_info.get("content_type", ""),
                                            "content_disposition": attachment_info.get("content_disposition", ""),
                                            "attachment_pair_key": self._attachment_pair_key(filename),
                                            "sibling_pdf_present": False,
                                            "sibling_ofd_present": False,
                                            "sibling_xml_present": False,
                                            "provider_unzipped_pair_suspected": False,
                                            "zip_context": "direct_attachment",
                                            "candidate_action": "expanded",
                                            "inventory_status": "zip_container_expanded",
                                            "entered_main_chain": False,
                                            "zip_member_count": appended_members,
                                        })
                                    continue
                                
                                processed_attachments.append({
                                    "filename": filename,
                                    "payload": payload,
                                    "ext": ext,
                                    "decision": _build_attachment_candidate_decision(
                                        filename,
                                        payload,
                                        tier=tier,
                                        content_type=attachment_info.get("content_type", ""),
                                        content_disposition=attachment_info.get("content_disposition", ""),
                                        zip_context=attachment_info.get("zip_context"),
                                    ),
                                    "email_id": attachment_info.get("email_id", email_id_str),
                                    "sender": attachment_info.get("sender", sender),
                                    "subject": attachment_info.get("subject", subject),
                                    "payload_size": len(payload),
                                    "content_type": attachment_info.get("content_type", ""),
                                    "content_disposition": attachment_info.get("content_disposition", ""),
                                    "zip_context": attachment_info.get("zip_context", "direct_attachment"),
                                })

                            raw_attachment_exts = {}
                            for raw_attachment in attachments_found:
                                pair_key = self._attachment_pair_key(raw_attachment.get("filename"))
                                raw_attachment_exts.setdefault(pair_key, set()).add(
                                    os.path.splitext(raw_attachment.get("filename", ""))[1].lower()
                                )

                            processed_pair_exts = {}
                            for processed_attachment in processed_attachments:
                                pair_key = self._attachment_pair_key(processed_attachment.get("filename"))
                                processed_pair_exts.setdefault(pair_key, set()).add(processed_attachment.get("ext", ""))

                            # 处理文件类
                            for attachment_info in processed_attachments:
                                filename = attachment_info["filename"]
                                payload = attachment_info["payload"]
                                ext = attachment_info["ext"]
                                decision = attachment_info["decision"]
                                pair_key = self._attachment_pair_key(filename)
                                sibling_exts = processed_pair_exts.get(pair_key, set())
                                raw_exts = raw_attachment_exts.get(pair_key, set())
                                provider_unzipped_pair_suspected = (
                                    sender_domain_value == "rails.com.cn"
                                    and ".pdf" in raw_exts
                                    and ".ofd" in raw_exts
                                    and ".zip" not in raw_exts
                                )
                                inventory_payload = {
                                    "email_id": attachment_info.get("email_id", email_id_str),
                                    "sender": attachment_info.get("sender", sender),
                                    "subject": attachment_info.get("subject", subject),
                                    "original_filename": filename,
                                    "attachment_ext": ext,
                                    "payload_size": attachment_info.get("payload_size", len(payload)),
                                    "mime_content_type": attachment_info.get("content_type", ""),
                                    "content_disposition": attachment_info.get("content_disposition", ""),
                                    "attachment_pair_key": pair_key,
                                    "sibling_pdf_present": ".pdf" in sibling_exts or ".pdf" in raw_exts,
                                    "sibling_ofd_present": ".ofd" in sibling_exts or ".ofd" in raw_exts,
                                    "sibling_xml_present": ".xml" in sibling_exts or ".xml" in raw_exts,
                                    "provider_unzipped_pair_suspected": provider_unzipped_pair_suspected,
                                    "zip_context": attachment_info.get("zip_context", "direct_attachment"),
                                    "candidate_action": decision.get("candidate_action"),
                                    "candidate_bucket": decision.get("candidate_bucket"),
                                    "prefilter_reason_code": decision.get("prefilter_reason_code"),
                                }

                                if decision["candidate_action"] == "drop":
                                    self._emit_input_inventory_event({
                                        **inventory_payload,
                                        "inventory_status": "dropped_prefilter",
                                        "entered_main_chain": False,
                                    })
                                    logging.info(
                                        f"Dropped A-layer candidate: {filename} ({decision['prefilter_reason_code']})"
                                    )
                                    continue

                                if ext not in VALID_EXTENSIONS and ext != '.zip':
                                    self._emit_input_inventory_event({
                                        **inventory_payload,
                                        "inventory_status": "skipped_unsupported_extension",
                                        "entered_main_chain": False,
                                    })
                                    continue

                                filepath = stage_candidate_file(email_staging_path, filename, payload)
                                results.append({
                                    "filepath": filepath,
                                    "tier": tier,
                                    "subject": subject,
                                    "is_url": False,
                                    "candidate_bucket": decision["candidate_bucket"],
                                    "candidate_action": decision["candidate_action"],
                                    "source_kind": decision["source_kind"],
                                    "prefilter_reason_code": decision["prefilter_reason_code"],
                                    "prefilter_signals": decision["prefilter_signals"],
                                    "email_id": attachment_info.get("email_id", email_id_str),
                                    "sender": attachment_info.get("sender", sender),
                                    "original_filename": filename,
                                    "attachment_ext": ext,
                                    "payload_size": attachment_info.get("payload_size", len(payload)),
                                    "mime_content_type": attachment_info.get("content_type", ""),
                                    "content_disposition": attachment_info.get("content_disposition", ""),
                                    "attachment_pair_key": pair_key,
                                    "sibling_pdf_present": ".pdf" in sibling_exts or ".pdf" in raw_exts,
                                    "sibling_ofd_present": ".ofd" in sibling_exts or ".ofd" in raw_exts,
                                    "sibling_xml_present": ".xml" in sibling_exts or ".xml" in raw_exts,
                                    "provider_unzipped_pair_suspected": provider_unzipped_pair_suspected,
                                    "zip_context": attachment_info.get("zip_context", "direct_attachment"),
                                })
                                self._emit_input_inventory_event({
                                    **inventory_payload,
                                    "inventory_status": "staged_for_processing",
                                    "entered_main_chain": True,
                                    "staged_path": filepath,
                                })
                                logging.info(
                                    f"Queued {decision['candidate_bucket']}/{decision['candidate_action']} attachment: "
                                    f"{os.path.basename(filepath)}"
                                )
                                    
                            # 处理链接类
                            for link, anchor_text in prioritize_invoice_links(links_found):
                                decision = _build_link_candidate_decision(link, anchor_text, tier=tier)
                                if decision["candidate_action"] == "drop":
                                    logging.info(
                                        f"Dropped A-layer URL candidate: {link} ({decision['prefilter_reason_code']})"
                                    )
                                    continue

                                results.append({
                                    "filepath": link,
                                    "tier": tier, # 继承邮件的 Tier
                                    "subject": subject,
                                    "sender": sender,
                                    "email_id": email_id_str,
                                    "is_url": True,
                                    "candidate_bucket": decision["candidate_bucket"],
                                    "candidate_action": decision["candidate_action"],
                                    "source_kind": decision["source_kind"],
                                    "prefilter_reason_code": decision["prefilter_reason_code"],
                                    "prefilter_signals": decision["prefilter_signals"],
                                })
                                logging.info(
                                    "Discovered embedded invoice link: %s",
                                    sanitize_url_for_log(link),
                                )

                except Exception as e:
                    logging.error(f"Error processing email {e_id.decode()}: {e}")
            
            time.sleep(EMAIL_FETCH_LOOP_PAUSE_SECONDS)

        return results

    def extract_attachments(self, email_ids, mailbox="INBOX", on_email=None):
        """1.3 Extract direct file attachments via 4-tier funnel filtering

        on_email(email_id, candidates) 在每封邮件处理完时调用一次，候选是这封邮件产出的附件与链接；
        被跳过或读取失败的邮件也会以空列表调用，调用方据此按邮件推进后续处理。
        """
        if not self.mail:
            return []

        scanner = self._mailbox_scanner()
        scanner.select_mailbox(mailbox)
        results = []
        ordered_email_ids = MailboxScanner.normalize_uids(email_ids)
        unresolved_email_ids = []
        window_mailbox, window_since, window_before, deferred_uids = self._deferred_date_window
        if window_mailbox != mailbox:
            deferred_uids = frozenset()
        self.date_rejected_after_download = 0

        def stage_candidate_file(base_dir, filename, payload):
            return _stage_candidate_file(base_dir, filename, payload)

        def record_staging_result(email_diag, attachment_indices, filename, content_type, content_disposition, payload_size, staged, error_message=""):
            matched = False
            for diag_index in attachment_indices.get(filename, []):
                if email_diag["attachments"][diag_index].get("staged"):
                    continue
                email_diag["attachments"][diag_index]["staged"] = staged
                email_diag["attachments"][diag_index]["staging_error"] = error_message
                matched = True
                break

            if not matched:
                email_diag["attachments"].append({
                    "filename": filename,
                    "content_type": content_type,
                    "content_disposition": content_disposition,
                    "payload_bytes_len": int(payload_size or 0),
                    "staged": staged,
                    "staging_error": error_message,
                })

        batch_total = max(1, (len(ordered_email_ids) + scanner.body_batch_size - 1) // scanner.body_batch_size)
        for batch_index, message_batch in enumerate(
            scanner.iter_message_batches(ordered_email_ids, by_parts=True), start=1
        ):
            chunk = list(message_batch.requested_uids)
            prefetched_messages = dict(message_batch.messages)
            logging.info(f"Processing chunk {batch_index}/{batch_total}")

            for e_id in chunk:
                email_id_str = self._safe_email_id(e_id)
                email_result_start = len(results)
                email_diag = {
                    "email_id": email_id_str,
                    "sender": "",
                    "subject": "",
                    "fetch_attempts": [],
                    "selected_fetch_mode": "",
                    "fetch_has_usable_bytes": False,
                    "mime_parse_success": False,
                    "mime_structure_usable": False,
                    "mime_part_count": 0,
                    "attachment_detected": False,
                    "attachments": [],
                    "staging_write_count": 0,
                    "staging_write_failures": 0,
                    "entered_main_chain": False,
                    "terminal_status": "uninitialized",
                }
                processing_failure_diag = None

                try:
                    selected_msg = None
                    parts = []
                    last_parsed_msg = None
                    last_terminal_status = "fetch_no_usable_bytes"

                    fetch_plan = [
                        ("RFC822", "(RFC822)"),
                        ("RFC822_RETRY", "(RFC822)"),
                        ("BODY.PEEK[]", "(BODY.PEEK[])"),
                    ]

                    for attempt_index, (mode_label, fetch_command) in enumerate(fetch_plan):
                        if mode_label == "BODY.PEEK[]" and last_terminal_status not in {
                            "fetch_no_usable_bytes",
                            "mime_parse_failed",
                            "mime_structure_unusable",
                        }:
                            break

                        if attempt_index == 0 and e_id in prefetched_messages:
                            raw_message_bytes = prefetched_messages[e_id]
                            fetch_attempt = {
                                "mode": "UID_BATCH_PARTS" if e_id in message_batch.partial_uids else "UID_BATCH_RFC822",
                                "status": "OK",
                                "has_tuple_payload": True,
                                "raw_bytes_len": len(raw_message_bytes),
                                "error": "",
                            }
                        else:
                            raw_message_bytes, fetch_attempt = self._fetch_message_bytes(e_id, fetch_command, mode_label)
                        email_diag["fetch_attempts"].append(fetch_attempt)
                        if fetch_attempt["raw_bytes_len"] > 0:
                            email_diag["fetch_has_usable_bytes"] = True

                        if not raw_message_bytes:
                            last_terminal_status = "fetch_no_usable_bytes"
                            if attempt_index < 2:
                                continue
                            break

                        try:
                            msg_candidate = email.message_from_bytes(raw_message_bytes)
                            last_parsed_msg = msg_candidate
                            email_diag["mime_parse_success"] = True
                            email_diag["subject"] = decode_str(msg_candidate.get("Subject"))
                            email_diag["sender"] = decode_str(msg_candidate.get("From", ""))
                        except Exception:
                            raise

                        try:
                            parts_candidate = list(msg_candidate.walk())
                        except Exception:
                            raise

                        email_diag["mime_part_count"] = len(parts_candidate)
                        if not parts_candidate:
                            last_terminal_status = "mime_structure_unusable"
                            if attempt_index < 2:
                                continue
                            break

                        selected_msg = msg_candidate
                        parts = parts_candidate
                        email_diag["selected_fetch_mode"] = mode_label
                        email_diag["mime_structure_usable"] = True
                        last_terminal_status = "ready_for_attachment_scan"
                        break

                    if selected_msg is None:
                        if last_parsed_msg is not None:
                            email_diag["subject"] = email_diag["subject"] or decode_str(last_parsed_msg.get("Subject"))
                            email_diag["sender"] = email_diag["sender"] or decode_str(last_parsed_msg.get("From", ""))
                        email_diag["terminal_status"] = last_terminal_status
                        unresolved_email_ids.append(e_id)
                        continue

                    msg = selected_msg
                    if e_id in deferred_uids and not MailboxScanner.message_in_window(
                        MailboxScanner.parse_date_header(msg.get("Date")), window_since, window_before
                    ):
                        email_diag["terminal_status"] = "outside_date_window_after_download"
                        self.date_rejected_after_download += 1
                        continue
                    subject = email_diag["subject"]
                    sender = email_diag["sender"]
                    _, sender_addr = email.utils.parseaddr(sender)
                    sender_domain_value = sender_addr.split("@")[-1].lower() if "@" in sender_addr else ""

                    email_staging_path = _compact_email_staging_path(
                        self.staging_dir, email_id_str
                    )

                    body_text = ""
                    attachments_found = []
                    links_found = []
                    raw_attachment_indices = {}

                    for part in parts:
                        content_type = part.get_content_type()
                        content_disposition = str(part.get("Content-Disposition"))

                        if content_type == "text/plain" and "attachment" not in content_disposition:
                            payload = part.get_payload(decode=True)
                            if payload:
                                charset = part.get_content_charset() or 'utf-8'
                                body_text += payload.decode(charset, errors='ignore')
                        elif content_type == "text/html" and "attachment" not in content_disposition:
                            payload = part.get_payload(decode=True)
                            if payload:
                                charset = part.get_content_charset() or 'utf-8'
                                html_content = payload.decode(charset, errors='ignore')
                                soup = BeautifulSoup(html_content, 'html.parser')
                                body_text += soup.get_text()
                                for a in soup.find_all('a', href=True):
                                    url = a['href']
                                    text = a.get_text().strip().lower()
                                    if url:
                                        normalized_url = normalize_invoice_link_candidate(url)
                                        if normalized_url != url.strip():
                                            logging.info(
                                                "Normalized embedded invoice link: %s -> %s",
                                                sanitize_url_for_log(url),
                                                sanitize_url_for_log(normalized_url),
                                            )
                                        links_found.append((normalized_url, text))

                        filename = part.get_filename()
                        if not filename:
                            continue

                        filename = decode_str(filename)
                        payload = part.get_payload(decode=True)
                        email_diag["attachments"].append({
                            "filename": filename,
                            "content_type": content_type,
                            "content_disposition": content_disposition,
                            "payload_bytes_len": len(payload) if payload else 0,
                            "staged": False,
                            "staging_error": "",
                        })
                        raw_attachment_indices.setdefault(filename, []).append(len(email_diag["attachments"]) - 1)

                        if payload:
                            attachments_found.append({
                                "filename": filename,
                                "payload": payload,
                                "content_type": content_type,
                                "content_disposition": content_disposition,
                                "email_id": email_id_str,
                                "sender": sender,
                                "subject": subject,
                                "payload_size": len(payload),
                                "zip_context": "direct_attachment",
                            })

                    email_diag["attachment_detected"] = bool(email_diag["attachments"])

                    tier = _classify_email_tier(sender, subject, body_text)

                    process_queue = list(attachments_found)
                    processed_attachments = []

                    body_receipt_fields = parse_email_body_receipt_fields(
                        subject=subject,
                        sender=sender,
                        body_text=body_text,
                        email_date=msg.get("Date", ""),
                    )
                    if body_receipt_fields:
                        body_receipt_filename = build_email_body_receipt_filename(email_id_str, body_receipt_fields)
                        body_receipt_payload = render_email_body_receipt_pdf_bytes(
                            body_receipt_fields,
                            body_text,
                            source_email_id=email_id_str,
                        )
                        try:
                            body_receipt_path = stage_candidate_file(
                                email_staging_path,
                                body_receipt_filename,
                                body_receipt_payload,
                            )
                            email_diag["entered_main_chain"] = True
                            email_diag["staging_write_count"] += 1
                            results.append({
                                "filepath": body_receipt_path,
                                "tier": tier,
                                "subject": subject,
                                "is_url": False,
                                "candidate_bucket": "B",
                                "candidate_action": "main_chain",
                                "source_kind": "email_body_receipt",
                                "prefilter_reason_code": "B_EMAIL_BODY_RECEIPT_MAIN_CHAIN",
                                "prefilter_signals": _normalize_prefilter_signals(["email_body_receipt_fields"], []),
                                "email_id": email_id_str,
                                "sender": sender,
                                "original_filename": body_receipt_filename,
                                "attachment_ext": ".pdf",
                                "payload_size": len(body_receipt_payload),
                                "mime_content_type": "application/pdf",
                                "content_disposition": "generated-email-body-receipt",
                                "attachment_pair_key": os.path.splitext(body_receipt_filename)[0],
                                "sibling_pdf_present": True,
                                "sibling_ofd_present": False,
                                "sibling_xml_present": False,
                                "provider_unzipped_pair_suspected": False,
                                "zip_context": "email_body_receipt",
                            })
                            self._emit_input_inventory_event({
                                "email_id": email_id_str,
                                "sender": sender,
                                "subject": subject,
                                "original_filename": body_receipt_filename,
                                "attachment_ext": ".pdf",
                                "payload_size": len(body_receipt_payload),
                                "mime_content_type": "application/pdf",
                                "content_disposition": "generated-email-body-receipt",
                                "attachment_pair_key": os.path.splitext(body_receipt_filename)[0],
                                "sibling_pdf_present": True,
                                "sibling_ofd_present": False,
                                "sibling_xml_present": False,
                                "provider_unzipped_pair_suspected": False,
                                "zip_context": "email_body_receipt",
                                "candidate_action": "main_chain",
                                "candidate_bucket": "B",
                                "prefilter_reason_code": "B_EMAIL_BODY_RECEIPT_MAIN_CHAIN",
                                "inventory_status": "staged_for_processing",
                                "entered_main_chain": True,
                                "staged_path": body_receipt_path,
                                "source_kind": "email_body_receipt",
                                "body_receipt_fields": body_receipt_fields,
                            })
                        except Exception:
                            email_diag["staging_write_failures"] += 1
                            raise

                    while process_queue:
                        attachment_info = process_queue.pop(0)
                        filename = attachment_info["filename"]
                        payload = attachment_info["payload"]
                        ext = os.path.splitext(filename)[1].lower()

                        if ext == '.zip':
                            appended_members = 0
                            try:
                                with zipfile.ZipFile(BytesIO(payload)) as zf:
                                    for zname in zf.namelist():
                                        zext = os.path.splitext(zname)[1].lower()
                                        if zext in VALID_EXTENSIONS or zext in {'.zip', '.ofd', '.xml'}:
                                            zdata = zf.read(zname)
                                            process_queue.append({
                                                "filename": os.path.basename(zname),
                                                "payload": zdata,
                                                "content_type": attachment_info.get("content_type", "application/zip"),
                                                "content_disposition": attachment_info.get("content_disposition", ""),
                                                "email_id": attachment_info.get("email_id", email_id_str),
                                                "sender": attachment_info.get("sender", sender),
                                                "subject": attachment_info.get("subject", subject),
                                                "payload_size": len(zdata),
                                                "zip_context": "zip_member_extracted",
                                                "parent_zip_filename": filename,
                                            })
                                            appended_members += 1
                            except Exception:
                                processed_attachments.append({
                                    "filename": filename,
                                    "payload": payload,
                                    "ext": ext,
                                    "decision": _build_attachment_candidate_decision(
                                        filename,
                                        payload,
                                        tier=tier,
                                        content_type=attachment_info.get("content_type", ""),
                                        content_disposition=attachment_info.get("content_disposition", ""),
                                        zip_context="zip_container_failed",
                                    ),
                                    "email_id": attachment_info.get("email_id", email_id_str),
                                    "sender": attachment_info.get("sender", sender),
                                    "subject": attachment_info.get("subject", subject),
                                    "payload_size": len(payload),
                                    "content_type": attachment_info.get("content_type", ""),
                                    "content_disposition": attachment_info.get("content_disposition", ""),
                                    "zip_context": "zip_container_failed",
                                })
                                continue

                            if appended_members == 0:
                                processed_attachments.append({
                                    "filename": filename,
                                    "payload": payload,
                                    "ext": ext,
                                    "decision": _build_attachment_candidate_decision(
                                        filename,
                                        payload,
                                        tier=tier,
                                        content_type=attachment_info.get("content_type", ""),
                                        content_disposition=attachment_info.get("content_disposition", ""),
                                        zip_context="zip_container_filtered",
                                    ),
                                    "email_id": attachment_info.get("email_id", email_id_str),
                                    "sender": attachment_info.get("sender", sender),
                                    "subject": attachment_info.get("subject", subject),
                                    "payload_size": len(payload),
                                    "content_type": attachment_info.get("content_type", ""),
                                    "content_disposition": attachment_info.get("content_disposition", ""),
                                    "zip_context": "zip_container_filtered",
                                })
                            else:
                                self._emit_input_inventory_event({
                                    "email_id": attachment_info.get("email_id", email_id_str),
                                    "sender": attachment_info.get("sender", sender),
                                    "subject": attachment_info.get("subject", subject),
                                    "original_filename": filename,
                                    "attachment_ext": ext,
                                    "payload_size": len(payload),
                                    "mime_content_type": attachment_info.get("content_type", ""),
                                    "content_disposition": attachment_info.get("content_disposition", ""),
                                    "attachment_pair_key": self._attachment_pair_key(filename),
                                    "sibling_pdf_present": False,
                                    "sibling_ofd_present": False,
                                    "sibling_xml_present": False,
                                    "provider_unzipped_pair_suspected": False,
                                    "zip_context": "direct_attachment",
                                    "candidate_action": "expanded",
                                    "inventory_status": "zip_container_expanded",
                                    "entered_main_chain": False,
                                    "zip_member_count": appended_members,
                                })
                            continue

                        processed_attachments.append({
                            "filename": filename,
                            "payload": payload,
                            "ext": ext,
                            "decision": _build_attachment_candidate_decision(
                                filename,
                                payload,
                                tier=tier,
                                content_type=attachment_info.get("content_type", ""),
                                content_disposition=attachment_info.get("content_disposition", ""),
                                zip_context=attachment_info.get("zip_context"),
                            ),
                            "email_id": attachment_info.get("email_id", email_id_str),
                            "sender": attachment_info.get("sender", sender),
                            "subject": attachment_info.get("subject", subject),
                            "payload_size": len(payload),
                            "content_type": attachment_info.get("content_type", ""),
                            "content_disposition": attachment_info.get("content_disposition", ""),
                            "zip_context": attachment_info.get("zip_context", "direct_attachment"),
                        })

                    raw_attachment_exts = {}
                    for raw_attachment in attachments_found:
                        pair_key = self._attachment_pair_key(raw_attachment.get("filename"))
                        raw_attachment_exts.setdefault(pair_key, set()).add(
                            os.path.splitext(raw_attachment.get("filename", ""))[1].lower()
                        )

                    processed_pair_exts = {}
                    for processed_attachment in processed_attachments:
                        pair_key = self._attachment_pair_key(processed_attachment.get("filename"))
                        processed_pair_exts.setdefault(pair_key, set()).add(processed_attachment.get("ext", ""))

                    for attachment_info in processed_attachments:
                        filename = attachment_info["filename"]
                        payload = attachment_info["payload"]
                        ext = attachment_info["ext"]
                        decision = attachment_info["decision"]
                        pair_key = self._attachment_pair_key(filename)
                        sibling_exts = processed_pair_exts.get(pair_key, set())
                        raw_exts = raw_attachment_exts.get(pair_key, set())
                        provider_unzipped_pair_suspected = (
                            sender_domain_value == "rails.com.cn"
                            and ".pdf" in raw_exts
                            and ".ofd" in raw_exts
                            and ".zip" not in raw_exts
                        )
                        inventory_payload = {
                            "email_id": attachment_info.get("email_id", email_id_str),
                            "sender": attachment_info.get("sender", sender),
                            "subject": attachment_info.get("subject", subject),
                            "original_filename": filename,
                            "attachment_ext": ext,
                            "payload_size": attachment_info.get("payload_size", len(payload)),
                            "mime_content_type": attachment_info.get("content_type", ""),
                            "content_disposition": attachment_info.get("content_disposition", ""),
                            "attachment_pair_key": pair_key,
                            "sibling_pdf_present": ".pdf" in sibling_exts or ".pdf" in raw_exts,
                            "sibling_ofd_present": ".ofd" in sibling_exts or ".ofd" in raw_exts,
                            "sibling_xml_present": ".xml" in sibling_exts or ".xml" in raw_exts,
                            "provider_unzipped_pair_suspected": provider_unzipped_pair_suspected,
                            "zip_context": attachment_info.get("zip_context", "direct_attachment"),
                            "candidate_action": decision.get("candidate_action"),
                            "candidate_bucket": decision.get("candidate_bucket"),
                            "prefilter_reason_code": decision.get("prefilter_reason_code"),
                        }

                        if decision["candidate_action"] == "drop":
                            self._emit_input_inventory_event({
                                **inventory_payload,
                                "inventory_status": "dropped_prefilter",
                                "entered_main_chain": False,
                            })
                            logging.info(f"Dropped A-layer candidate: {filename} ({decision['prefilter_reason_code']})")
                            continue

                        if ext not in VALID_EXTENSIONS and ext != '.zip':
                            self._emit_input_inventory_event({
                                **inventory_payload,
                                "inventory_status": "skipped_unsupported_extension",
                                "entered_main_chain": False,
                            })
                            continue

                        try:
                            filepath = stage_candidate_file(email_staging_path, filename, payload)
                        except Exception:
                            email_diag["staging_write_failures"] += 1
                            raise

                        email_diag["staging_write_count"] += 1
                        email_diag["entered_main_chain"] = True
                        record_staging_result(
                            email_diag,
                            raw_attachment_indices,
                            filename,
                            attachment_info.get("content_type", ""),
                            attachment_info.get("content_disposition", ""),
                            attachment_info.get("payload_size", len(payload)),
                            True,
                            "",
                        )
                        results.append({
                            "filepath": filepath,
                            "tier": tier,
                            "subject": subject,
                            "is_url": False,
                            "candidate_bucket": decision["candidate_bucket"],
                            "candidate_action": decision["candidate_action"],
                            "source_kind": decision["source_kind"],
                            "prefilter_reason_code": decision["prefilter_reason_code"],
                            "prefilter_signals": decision["prefilter_signals"],
                            "email_id": attachment_info.get("email_id", email_id_str),
                            "sender": attachment_info.get("sender", sender),
                            "original_filename": filename,
                            "attachment_ext": ext,
                            "payload_size": attachment_info.get("payload_size", len(payload)),
                            "mime_content_type": attachment_info.get("content_type", ""),
                            "content_disposition": attachment_info.get("content_disposition", ""),
                            "attachment_pair_key": pair_key,
                            "sibling_pdf_present": ".pdf" in sibling_exts or ".pdf" in raw_exts,
                            "sibling_ofd_present": ".ofd" in sibling_exts or ".ofd" in raw_exts,
                            "sibling_xml_present": ".xml" in sibling_exts or ".xml" in raw_exts,
                            "provider_unzipped_pair_suspected": provider_unzipped_pair_suspected,
                            "zip_context": attachment_info.get("zip_context", "direct_attachment"),
                        })
                        self._emit_input_inventory_event({
                            **inventory_payload,
                            "inventory_status": "staged_for_processing",
                            "entered_main_chain": True,
                            "staged_path": filepath,
                        })
                        logging.info(
                            f"Queued {decision['candidate_bucket']}/{decision['candidate_action']} attachment: "
                            f"{os.path.basename(filepath)}"
                        )

                    kept_url_candidates = []
                    provider_groups = {}
                    emitted_provider_groups = set()
                    emitted_fallback_groups = set()
                    for link, anchor_text in prioritize_invoice_links(links_found):
                        if _should_drop_baiwang_wrapper_url(
                            link,
                            sender_addr=sender_addr,
                            raw_attachment_exts=raw_attachment_exts,
                        ):
                            decision = _augment_link_decision(
                                _make_candidate_decision(
                                    "A",
                                    "drop",
                                    "A_BAIWANG_REDUNDANT_URL_WITH_ATTACHMENT",
                                    "url",
                                    strong_signals=["baiwang_wrapper_url_with_attachment_bundle"],
                                    link_group_key=build_link_group_key(link),
                                ),
                                link,
                                anchor_text,
                                sender_addr=sender_addr,
                                subject=subject,
                                body_text=body_text,
                            )
                        else:
                            decision = _build_link_candidate_decision(
                                link,
                                anchor_text,
                                tier=tier,
                                sender_addr=sender_addr,
                                subject=subject,
                                body_text=body_text,
                            )
                        if decision["candidate_action"] == "drop":
                            logging.info(
                                "Dropped A-layer URL candidate: %s (%s)",
                                sanitize_url_for_log(link),
                                decision["prefilter_reason_code"],
                            )
                            continue

                        provider_family = decision.get("provider_family", "")
                        if provider_family == "baiwang" or provider_family in DIRECT_INVOICE_FAMILIES:
                            group_key = _build_provider_group_key(
                                provider_family,
                                email_id=email_id_str,
                                candidate_urls=[decision.get("source_url", link)],
                                expected_fields=decision.get("provider_expected_fields", {}),
                            )
                            group_state = provider_groups.setdefault(
                                group_key,
                                {
                                    "provider_family": provider_family,
                                    "candidate_urls": [],
                                    "expected_fields": {},
                                },
                            )
                            group_state["candidate_urls"] = _collect_provider_group_urls(
                                provider_family,
                                [*group_state["candidate_urls"], decision.get("source_url", link)],
                            )
                            group_state["expected_fields"] = _merge_provider_expected_fields(
                                group_state["expected_fields"],
                                decision.get("provider_expected_fields", {}),
                            )
                            decision = dict(decision)
                            decision["provider_group_key"] = group_key

                        kept_url_candidates.append((link, anchor_text, decision))

                    for link, anchor_text, decision in kept_url_candidates:
                        provider_group_key = decision.get("provider_group_key", "")
                        if provider_group_key:
                            if provider_group_key in emitted_provider_groups:
                                logging.info(
                                    "Skipped duplicate provider-group URL candidate: %s (%s)",
                                    sanitize_url_for_log(link),
                                    stable_hash(provider_group_key),
                                )
                                continue
                            emitted_provider_groups.add(provider_group_key)
                        else:
                            fallback_group_key = (
                                decision.get("link_group_key", build_link_group_key(link)),
                                decision.get("candidate_action", ""),
                                decision.get("provider_family", ""),
                            )
                            if fallback_group_key in emitted_fallback_groups:
                                logging.info(
                                    "Skipped duplicate URL candidate: %s",
                                    sanitize_url_for_log(link),
                                )
                                continue
                            emitted_fallback_groups.add(fallback_group_key)

                        email_diag["entered_main_chain"] = True
                        result_payload = {
                            "filepath": link,
                            "tier": tier,
                            "subject": subject,
                            "sender": sender,
                            "email_id": email_id_str,
                            "is_url": True,
                            "candidate_bucket": decision["candidate_bucket"],
                            "candidate_action": decision["candidate_action"],
                            "source_kind": decision["source_kind"],
                            "prefilter_reason_code": decision["prefilter_reason_code"],
                            "prefilter_signals": decision["prefilter_signals"],
                            "source_url": decision.get("source_url", link),
                            "anchor_text": decision.get("anchor_text", anchor_text),
                            "url_host": decision.get("url_host", ""),
                            "url_path": decision.get("url_path", ""),
                            "provider_family": decision.get("provider_family", ""),
                            "provider_expected_fields": decision.get("provider_expected_fields", {}),
                            "url_host_class": decision.get("url_host_class", ""),
                            "url_triage_rule": decision.get("url_triage_rule", ""),
                        }
                        provider_group_state = provider_groups.get(provider_group_key, {})
                        if provider_group_key:
                            result_payload.update({
                                "provider_group_key": provider_group_key,
                                "provider_candidate_urls": provider_group_state.get("candidate_urls", []),
                                "provider_expected_fields": _merge_provider_expected_fields(
                                    provider_group_state.get("expected_fields", {}),
                                    decision.get("provider_expected_fields", {}),
                                ),
                            })
                        results.append(result_payload)
                        logging.info(
                            "Discovered embedded invoice link: %s",
                            sanitize_url_for_log(link),
                        )

                    if email_diag["entered_main_chain"]:
                        email_diag["terminal_status"] = "entered_main_chain"
                    elif email_diag["attachment_detected"]:
                        email_diag["terminal_status"] = "attachments_found_but_not_staged"
                    else:
                        email_diag["terminal_status"] = "no_attachment_parts_detected"

                except MailboxScanError:
                    raise
                except Exception as exc:
                    exception_type, exception_fingerprint = _safe_exception_identity(exc)
                    uid_hash = hashlib.sha256(e_id).hexdigest()[:12]
                    processing_failure_diag = {
                        "event": "message_processing_exception",
                        "terminal_status": "processing_exception",
                        "exception_type": exception_type,
                        "exception_fingerprint": exception_fingerprint,
                        "uid_hash": uid_hash,
                    }
                    unresolved_email_ids.append(e_id)
                    logging.error(
                        "Message processing failed [%s:%s]",
                        exception_type,
                        exception_fingerprint,
                    )
                finally:
                    if processing_failure_diag is not None:
                        self._emit_mailbox_scan_diagnostic(processing_failure_diag)
                        self._emit_extract_attachments_diagnostic(processing_failure_diag)
                    else:
                        sanitized_attachments = []
                        for attachment_diag in email_diag["attachments"]:
                            sanitized_attachments.append({
                                "filename": attachment_diag.get("filename", ""),
                                "content_type": attachment_diag.get("content_type", ""),
                                "content_disposition": attachment_diag.get("content_disposition", ""),
                                "payload_bytes_len": int(attachment_diag.get("payload_bytes_len", 0) or 0),
                                "staged": bool(attachment_diag.get("staged")),
                                "staging_error": attachment_diag.get("staging_error", ""),
                            })
                        email_diag["attachments"] = sanitized_attachments
                        if email_diag["terminal_status"] == "uninitialized":
                            email_diag["terminal_status"] = "processing_exception"
                        self._emit_extract_attachments_diagnostic(email_diag)
                    selected_msg = None
                    last_parsed_msg = None
                    msg_candidate = None
                    msg = None
                    raw_message_bytes = b""
                    parts = []
                    attachments_found = []
                    process_queue = []
                    processed_attachments = []
                    attachment_info = None
                    processed_attachment = None
                    payload = None
                    if on_email is not None:
                        on_email(email_id_str, results[email_result_start:])

            time.sleep(EMAIL_FETCH_LOOP_PAUSE_SECONDS)
            prefetched_messages.clear()
            del prefetched_messages
            del message_batch

        if unresolved_email_ids:
            unresolved_error = UnresolvedMailboxInputError(unresolved_email_ids)
            self._emit_mailbox_scan_diagnostic(unresolved_error.diagnostic_payload())
            raise unresolved_error

        return results
