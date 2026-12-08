"""附件侧的非发票判定规则表。

只在全部本地解析器都没有解出文档之后才使用。命中的文档直接留档，不送模型，
也不进待人工复核。规则码就是诊断里的原因码，能看出是哪条规则做的判定。
"""

import os
import re
from dataclasses import dataclass
from typing import Callable

import fitz

TRAVEL_AGENCY_MARKERS = ("CITSGBT", "CITS-AmericanExpress", "国旅运通")
INVOICE_MARKERS = ("发票号码", "电子发票", "发票代码", "invoice")
BLANK_TEXT_MAX_CHARS = 20
BLANK_MAX_DRAWINGS_PER_PAGE = 50
# 页眉标志一般只占页面百分之几；图片超过一成面积就可能装着票面，文本层看不到。
TEXT_PAGE_MAX_IMAGE_SHARE = 0.1
_AMOUNT_SHAPES = re.compile(
    r"\d+\.\d{1,2}(?!\d)|[¥￥]\s*\d|\d\s*(?:元|CNY|RMB)|(?:CNY|RMB)\s*\d",
    re.IGNORECASE,
)
_CANCELLATION_TITLE = re.compile(r"取消(?:知会|通知)")


@dataclass(frozen=True)
class PdfFacts:
    compact_text: str
    looks_blank: bool
    filename: str
    covers_all_pages: bool
    every_page_readable_as_text: bool

    @property
    def has_invoice_marker(self):
        lowered = self.compact_text.lower()
        return any(marker.lower() in lowered for marker in INVOICE_MARKERS)

    @property
    def has_text_layer(self):
        return self.every_page_readable_as_text and len(self.compact_text) >= BLANK_TEXT_MAX_CHARS

    @property
    def has_amount(self):
        return _AMOUNT_SHAPES.search(self.compact_text) is not None

    @property
    def from_travel_agency(self):
        return any(marker in self.compact_text for marker in TRAVEL_AGENCY_MARKERS)


@dataclass(frozen=True)
class NonInvoiceRule:
    code: str
    applies: Callable[[PdfFacts], bool]


NON_INVOICE_RULES = (
    NonInvoiceRule(
        "NONINVOICE_BLANK_PDF",
        lambda facts: facts.looks_blank,
    ),
    NonInvoiceRule(
        "NONINVOICE_BOOKING_CANCELLATION",
        lambda facts: _CANCELLATION_TITLE.search(facts.filename) is not None
        and facts.has_text_layer
        and not facts.has_invoice_marker,
    ),
    NonInvoiceRule(
        "NONINVOICE_TRAVEL_AGENCY_NO_NUMBER_NO_AMOUNT",
        lambda facts: facts.from_travel_agency
        and facts.has_text_layer
        and not facts.has_invoice_marker
        and not facts.has_amount,
    ),
)
NON_INVOICE_RULE_CODES = frozenset(rule.code for rule in NON_INVOICE_RULES)


def read_pdf_facts(pdf_path, document_context=None, *, max_pages=10):
    context = document_context or {}
    filename = str(
        context.get("original_filename")
        or context.get("file_name")
        or os.path.basename(str(pdf_path or ""))
    )
    with fitz.open(pdf_path) as doc:
        pages = list(doc)[:max_pages]
        page_texts = [re.sub(r"\s+", "", page.get_text("text") or "") for page in pages]
        compact_text = "".join(page_texts)
        looks_blank = len(compact_text) < BLANK_TEXT_MAX_CHARS and all(
            _page_looks_blank(page) for page in pages
        )
        every_page_readable_as_text = all(
            _page_looks_blank(page) or _page_readable_as_text(page, text)
            for page, text in zip(pages, page_texts)
        )
        covers_all_pages = len(doc) <= max_pages
    return PdfFacts(
        compact_text=compact_text,
        looks_blank=looks_blank,
        filename=filename,
        covers_all_pages=covers_all_pages,
        every_page_readable_as_text=every_page_readable_as_text,
    )


def _page_looks_blank(page):
    # get_images 只列出 XObject 图片，扫描件常用的内联图片要靠 get_image_info 才看得到。
    return not page.get_image_info() and len(page.get_drawings()) <= BLANK_MAX_DRAWINGS_PER_PAGE


def _page_readable_as_text(page, compact_text):
    if len(compact_text) < BLANK_TEXT_MAX_CHARS:
        return False
    image_area = sum(fitz.Rect(info["bbox"]).get_area() for info in page.get_image_info())
    return image_area <= TEXT_PAGE_MAX_IMAGE_SHARE * page.rect.get_area()


def match_non_invoice_rule(facts):
    if not facts.covers_all_pages:
        return None
    return next((rule for rule in NON_INVOICE_RULES if rule.applies(facts)), None)
