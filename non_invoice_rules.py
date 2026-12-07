"""附件侧的非发票判定规则表。

只在全部本地解析器都没有解出文档之后才使用。命中的文档直接留档，不送模型，
也不进待人工复核。每条规则带一个原因码和一句中文说明，诊断里能看到是哪条规则做的判定。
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
_AMOUNT_SHAPES = re.compile(
    r"\d+\.\d{1,2}(?!\d)|[¥￥]\s*\d|\d\s*(?:元|CNY|RMB)|(?:CNY|RMB)\s*\d",
    re.IGNORECASE,
)
_CANCELLATION_TITLE = re.compile(r"取消(?:知会|通知)")


@dataclass(frozen=True)
class PdfFacts:
    compact_text: str
    image_count: int
    max_drawings_per_page: int
    filename: str

    @property
    def has_invoice_marker(self):
        lowered = self.compact_text.lower()
        return any(marker.lower() in lowered for marker in INVOICE_MARKERS)

    @property
    def has_amount(self):
        return _AMOUNT_SHAPES.search(self.compact_text) is not None

    @property
    def from_travel_agency(self):
        return any(marker in self.compact_text for marker in TRAVEL_AGENCY_MARKERS)


@dataclass(frozen=True)
class NonInvoiceRule:
    code: str
    reason: str
    applies: Callable[[PdfFacts], bool]


NON_INVOICE_RULES = (
    NonInvoiceRule(
        "NONINVOICE_BLANK_PDF",
        "文本层不足 20 个字符，页面没有图片，也没有大量矢量图形，没有可识别的内容",
        lambda facts: len(facts.compact_text) < BLANK_TEXT_MAX_CHARS
        and facts.image_count == 0
        and facts.max_drawings_per_page <= BLANK_MAX_DRAWINGS_PER_PAGE,
    ),
    NonInvoiceRule(
        "NONINVOICE_BOOKING_CANCELLATION",
        "附件名是预订取消知会或取消通知，正文没有任何发票标识",
        lambda facts: _CANCELLATION_TITLE.search(facts.filename) is not None
        and not facts.has_invoice_marker,
    ),
    NonInvoiceRule(
        "NONINVOICE_TRAVEL_AGENCY_NO_NUMBER_NO_AMOUNT",
        "差旅服务商文件，正文既没有发票标识，也没有任何金额",
        lambda facts: facts.from_travel_agency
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
    texts = []
    image_count = 0
    max_drawings = 0
    with fitz.open(pdf_path) as doc:
        for page in list(doc)[:max_pages]:
            texts.append(page.get_text("text") or "")
            image_count += len(page.get_images())
            max_drawings = max(max_drawings, len(page.get_drawings()))
    return PdfFacts(
        compact_text=re.sub(r"\s+", "", "".join(texts)),
        image_count=image_count,
        max_drawings_per_page=max_drawings,
        filename=filename,
    )


def match_non_invoice_rule(facts):
    return next((rule for rule in NON_INVOICE_RULES if rule.applies(facts)), None)
