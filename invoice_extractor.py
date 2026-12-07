import os
import re
import json
import base64
import copy
import hashlib
import logging
import shutil
import threading
import datetime as dt
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import combinations
import fitz  # PyMuPDF
from document_types import MANUAL_REVIEW_FOLDER, get_document_type_names, normalize_document_type
from email_body_receipts import CANONICAL_MARKER
from glm_runtime import GlmRuntime
from invoice_domain import DocumentIdentity, InvoiceRecord
from non_invoice_rules import match_non_invoice_rule, read_pdf_facts
from provider_direct_invoice import parse_direct_invoice_xml_fields
from rail_ticket import parse_rail_ticket

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# 多页发票的价税合计常在最后一页，本地解析读全部页面，只为异常长的文档设上限。
LOCAL_TEXT_MAX_PAGES = 10
_PAGE_COUNT_DECLARATION = re.compile(r"共(\d+)页")
_SMALL_AMOUNT_MARKER = re.compile(r"[（(]小写[）)]")
_SUBTOTAL_AND_TAX = re.compile(r"(?<!价税)合计¥?(-?\d+\.\d{2})¥?(-?\d+\.\d{2})")


@dataclass(frozen=True)
class LocalExtractionProbe:
    status: str
    result: dict | None = None
    reason_code: str = ""
    engine: str = ""

OCR_COMPAT_TRANSLATION = str.maketrans({
    "⻔": "门",
    "⻝": "食",
    "⻨": "麦",
    "⻆": "角",
})


def normalize_ocr_compat_text(value):
    return unicodedata.normalize("NFKC", str(value or "")).translate(OCR_COMPAT_TRANSLATION)

class InvoiceExtractor:
    def __init__(
        self,
        api_key=None,
        output_dir="extracted_invoices",
        *,
        glm_runtime=None,
        glm_settings=None,
        close_glm_runtime=True,
    ):
        """
        初始化大模型提取器, 使用 GLM-4.5V 解决图文识别发票信息并结构化
        """
        self.api_key = api_key or ""
        self.model = "glm-4.5v"
        self.glm_runtime = glm_runtime or GlmRuntime(self.api_key, settings=glm_settings)
        self._close_glm_runtime = bool(close_glm_runtime)
        self._close_lock = threading.Lock()
        self._closed = False
        self.output_dir = os.path.abspath(output_dir)
        self.processed_records_file = os.path.join(self.output_dir, "processed_records.json")
        self.last_extraction_trace = {}
        self.last_route_trace = {}
        self.last_timing_trace = {}
        os.makedirs(self.output_dir, exist_ok=True)

    def close(self):
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        if self._close_glm_runtime:
            close_runtime = getattr(self.glm_runtime, "close", None)
            if callable(close_runtime):
                close_runtime()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        del exc_type, exc_value, traceback
        self.close()
        return False

    @staticmethod
    def _valid_types():
        return get_document_type_names()

    @staticmethod
    def _normalize_type_from_text(value):
        return normalize_document_type(value)

    @staticmethod
    def _adapt_extraction_result(payload, pdf_path=None, document_context=None):
        """Validate an extractor result through the typed boundary without changing its legacy shape."""
        if payload is None:
            return None
        context = document_context or {}
        source_locator = os.path.abspath(pdf_path) if pdf_path else ""
        source_filename = str(context.get("original_filename") or (os.path.basename(pdf_path) if pdf_path else ""))
        identity = DocumentIdentity(
            document_id=str(context.get("document_id") or source_locator or source_filename or "extraction-result"),
            source_message_uid=str(context.get("email_id") or context.get("source_email_id") or ""),
            source_filename=source_filename,
            source_locator=source_locator,
            source_kind=str(context.get("source_kind") or "extraction"),
            provider_group_key=str(context.get("provider_group_key") or ""),
        )
        return InvoiceRecord.from_legacy(payload, identity).to_legacy()


    def pdf_to_base64_image(self, pdf_path):
        """3.1 Convert all pages of each standardized PDF into a list of Base64 image streams"""
        if not os.path.exists(pdf_path):
            logging.error(f"PDF file not found: {pdf_path}")
            return None
            
        try:
            with fitz.open(pdf_path) as doc:
                # 限制最多渲染 2 页，避免大体积长文档打爆后端和本地内存
                pages_to_render = min(2, len(doc))
                # 降低缩放比由 2.0 降到 1.5 降低 Payload 体积
                zoom = 1.5
                mat = fitz.Matrix(zoom, zoom)
                
                from PIL import Image
                import io
                
                base64_images = []
                for i in range(pages_to_render):
                    page = doc.load_page(i)
                    pix = page.get_pixmap(matrix=mat, alpha=False)
                    img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    
                    # 转成字节流再转Base64
                    buffered = io.BytesIO()
                    img.save(buffered, format="PNG")
                    img_bytes = buffered.getvalue()
                    
                    b64_str = base64.b64encode(img_bytes).decode('utf-8')
                    base64_images.append(b64_str)
            
            if not base64_images:
                return None
                
            return base64_images
        except Exception as e:
            logging.error(f"Failed to convert PDF to base64 images: {pdf_path}, Error: {e}")
            return None

    def _extract_embedded_pdf_text(self, pdf_path, max_pages=LOCAL_TEXT_MAX_PAGES):
        if not pdf_path or not os.path.exists(pdf_path):
            return ""
        try:
            parts = []
            with fitz.open(pdf_path) as doc:
                for page_index in range(min(max_pages, len(doc))):
                    parts.append(doc.load_page(page_index).get_text("text") or "")
            return "\n".join(part for part in parts if part).strip()
        except Exception as exc:
            logging.warning(f"Failed to read embedded PDF text for fast path: {exc}")
            return ""

    def _reconcile_train_ticket_embedded_fields(self, payload, pdf_path):
        """Prefer deterministic ticket fields over nondeterministic model dates."""
        if not isinstance(payload, dict):
            return payload
        text = self._extract_embedded_pdf_text(pdf_path)
        if "铁路电子客票" not in text or "发票号码" not in text:
            return payload

        date_matches = list(re.finditer(r"(20\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日", text))
        travel_date_match = next(
            (
                match
                for match in date_matches
                if "开票日期" not in text[max(0, match.start() - 12):match.start()]
            ),
            None,
        )
        if travel_date_match is None:
            return payload

        result = copy.deepcopy(payload)
        travel_date = (
            f"{travel_date_match.group(1)}"
            f"{int(travel_date_match.group(2)):02d}"
            f"{int(travel_date_match.group(3)):02d}"
        )
        result.update(
            {
                "Date": travel_date,
                "Departure_Date": travel_date,
                "Seller": "中国铁路",
                "Type": "火车票",
                "category": "火车票",
            }
        )
        return result

    @staticmethod
    def _parse_english_ordinal_date_to_yyyymmdd(value):
        text = re.sub(r"\b(\d{1,2})(st|nd|rd|th)\b", r"\1", str(value or ""), flags=re.IGNORECASE).strip()
        for pattern in (
            r"([A-Za-z]+)\s+(\d{1,2}),\s*(20\d{2})",
            r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})",
        ):
            match = re.search(pattern, text)
            if not match:
                continue
            if pattern.startswith("([A-Za-z]"):
                months = {
                    "jan": 1, "january": 1,
                    "feb": 2, "february": 2,
                    "mar": 3, "march": 3,
                    "apr": 4, "april": 4,
                    "may": 5,
                    "jun": 6, "june": 6,
                    "jul": 7, "july": 7,
                    "aug": 8, "august": 8,
                    "sep": 9, "sept": 9, "september": 9,
                    "oct": 10, "october": 10,
                    "nov": 11, "november": 11,
                    "dec": 12, "december": 12,
                }
                month = months.get(match.group(1).lower())
                if month:
                    return f"{int(match.group(3)):04d}{month:02d}{int(match.group(2)):02d}"
            else:
                return f"{int(match.group(1)):04d}{int(match.group(2)):02d}{int(match.group(3)):02d}"
        return ""

    def _try_extract_foreign_invoice_from_pdf_text(self, pdf_path):
        text = self._extract_embedded_pdf_text(pdf_path)
        if not text or "Invoice #" not in text or "Invoice Date:" not in text:
            return None

        lines = [line.strip() for line in text.splitlines() if line.strip()]
        number_match = re.search(r"Invoice\s+#\s*([0-9A-Za-z-]+)", text, re.IGNORECASE)
        date_match = re.search(r"Invoice Date:\s*([^\n\r]+)", text, re.IGNORECASE)
        if not (number_match and date_match):
            return None

        seller = ""
        status_tokens = {"paid", "unpaid", "cancelled", "canceled", "refunded", "overdue"}
        for line in lines[:10]:
            lowered = line.lower()
            if lowered in status_tokens:
                continue
            if re.search(r"invoice\s+#", line, re.IGNORECASE):
                break
            if re.match(r"^\d{1,6}[-\s]", line) or lowered in {"canada", "united states"}:
                continue
            seller = line
            break

        purchaser = "个人"
        for index, line in enumerate(lines):
            if line.lower() == "invoiced to":
                for candidate in lines[index + 1:index + 5]:
                    if candidate and not re.search(r"\d{3,}", candidate):
                        purchaser = candidate
                        break
                break

        money = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{2})?"
        amounts = []
        for index, line in enumerate(lines):
            if line.lower() == "transactions":
                break
            if line.lower() == "total":
                for candidate in lines[index + 1:index + 4]:
                    amount_match = re.search(
                        rf"(?<![\d,.])(?:\$\s*)?({money})\s*(?:USD)?(?![\d,.])",
                        candidate,
                        re.IGNORECASE,
                    )
                    if amount_match:
                        amounts.append(amount_match.group(1))
                        break
        if not amounts:
            amounts = re.findall(
                rf"(?<![\d,.])\$\s*({money})\s*USD(?![\d,.])", text, re.IGNORECASE
            )

        date_value = self._parse_english_ordinal_date_to_yyyymmdd(date_match.group(1))
        amount = f"{Decimal(amounts[-1].replace(',', '')):.2f}" if amounts else ""
        if not (seller and date_value and amount):
            return None

        return {
            "is_invoice": True,
            "Date": date_value,
            "Purchaser": purchaser,
            "Seller": seller,
            "Amount": amount,
            "InvoiceCode": "",
            "InvoiceNumber": number_match.group(1),
            "Type": "其他",
            "category": "其他",
            "Departure_Date": "",
            "Departure_City": "",
            "Destination_City": "",
        }

    @staticmethod
    def _parse_cits_date_to_yyyymmdd(value):
        text = str(value or "")
        match = re.search(r"(20\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日", text)
        if match:
            return f"{match.group(1)}{int(match.group(2)):02d}{int(match.group(3)):02d}"
        match = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", text)
        if match:
            return f"{match.group(1)}{int(match.group(2)):02d}{int(match.group(3)):02d}"
        match = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{2})\b", text)
        if match:
            return f"20{int(match.group(3)):02d}{int(match.group(2)):02d}{int(match.group(1)):02d}"
        month_map = {
            "JAN": 1,
            "FEB": 2,
            "MAR": 3,
            "APR": 4,
            "MAY": 5,
            "JUN": 6,
            "JUL": 7,
            "AUG": 8,
            "SEP": 9,
            "OCT": 10,
            "NOV": 11,
            "DEC": 12,
        }
        match = re.search(r"\b(\d{1,2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})\b", text, re.IGNORECASE)
        if match:
            month = month_map.get(match.group(2).upper())
            if month:
                return f"20{int(match.group(3)):02d}{month:02d}{int(match.group(1)):02d}"
        return ""

    @staticmethod
    def _extract_cits_total_amount(text):
        amount_token = r"([0-9]{1,3}(?:,[0-9]{3})*\.\d{2}|[0-9]+\.\d{2})"
        patterns = [
            rf"Total:\s*CNY\s*{amount_token}",
            rf"Amount Received:\s*CNY\s*{amount_token}",
            rf"Grand Total:\s*(?:.|\n){{0,120}}?{amount_token}",
            rf"{amount_token}\s*CNY\s*(?:[^\n\r]{{0,100}})?\s*\n\s*总价[:：]?",
            rf"总价[:：]?\s*\n?{amount_token}\s*CNY",
            rf"总价[:：]?\s*CNY\s*{amount_token}",
            rf"机票总价[:：]?\s*CNY\s*{amount_token}",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
            if match:
                try:
                    return f"{float(match.group(1).replace(',', '')):.2f}"
                except ValueError:
                    return match.group(1).replace(",", "")
        fallback_text = re.sub(r"Tax Detail:[^\n\r]+", "", text, flags=re.IGNORECASE)
        match = re.search(rf"CNY\s*{amount_token}", fallback_text, flags=re.IGNORECASE)
        if match:
            try:
                return f"{float(match.group(1).replace(',', '')):.2f}"
            except ValueError:
                return match.group(1).replace(",", "")
        return ""

    @staticmethod
    def _extract_cits_hotel_name(text):
        line_match = re.search(r"([^\n\r]{2,80}?酒店(?:（[^）]+）)?)\s*\n\s*电话[:：]", text)
        if line_match:
            value = line_match.group(1)
        else:
            value = ""
            for line in str(text or "").splitlines():
                candidate = line.strip()
                if "酒店" not in candidate:
                    continue
                if any(token in candidate for token in ["如酒店", "酒店将", "下榻", "酒店是", "酒店前台"]):
                    continue
                value = candidate
                break
        value = re.sub(r"（[^）]*协议[^）]*）", "", value)
        value = re.sub(r"\([^)]*协议[^)]*\)", "", value, flags=re.IGNORECASE)
        return re.sub(r"\s+", " ", value).strip(" ：:")

    @staticmethod
    def _infer_cits_month_day_date(text, pdf_path="", document_context=None):
        context = document_context or {}
        context_text = "\n".join(
            str(item or "")
            for item in [
                text,
                os.path.basename(str(pdf_path or "")),
                os.path.basename(os.path.dirname(str(pdf_path or ""))) if pdf_path else "",
                context.get("subject", ""),
                context.get("file_name", ""),
                context.get("original_filename", ""),
            ]
        )
        month_day = re.search(r"(?<!\d)(\d{1,2})月(\d{1,2})日", context_text)
        if not month_day:
            return ""

        ref_date = None
        mail_date = str(context.get("mail_date_local") or context.get("mail_date") or "").strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            if not mail_date:
                break
            try:
                ref_date = dt.datetime.strptime(mail_date[:19] if fmt.endswith("%S") else mail_date[:10], fmt).date()
                break
            except ValueError:
                continue
        if ref_date is None and pdf_path:
            try:
                ref_date = dt.datetime.fromtimestamp(os.path.getmtime(pdf_path)).date()
            except Exception:
                ref_date = None
        if ref_date is None:
            parsed_full = InvoiceExtractor._parse_cits_date_to_yyyymmdd(context_text)
            return parsed_full

        month = int(month_day.group(1))
        day = int(month_day.group(2))
        try:
            candidate = dt.date(ref_date.year, month, day)
        except ValueError:
            return ""
        if candidate > ref_date + dt.timedelta(days=31):
            try:
                candidate = dt.date(ref_date.year - 1, month, day)
            except ValueError:
                return ""
        return candidate.strftime("%Y%m%d")

    @staticmethod
    def _looks_like_cits_hotel_itinerary(text, context_text=""):
        combined = f"{text}\n{context_text}"
        return (
            "酒店" in combined
            and ("行程单" in combined or "国内行程" in text)
            and any(marker in text for marker in ["入住日期", "离店日期", "预订详情", "价格及付款信息", "支付方式"])
        )

    def _try_extract_cits_gbt_from_pdf_text(self, pdf_path, document_context=None):
        """Local parser for CITS/GBT travel invoices and personal itinerary attachments."""
        if not pdf_path or not os.path.exists(pdf_path):
            return None
        if not str(pdf_path).lower().endswith(".pdf"):
            return None

        text = self._extract_embedded_pdf_text(pdf_path).replace("\xa0", " ")
        if not text:
            return None
        compact_text = re.sub(r"\s+", "", text)
        if not any(marker in compact_text for marker in ["CITSGBT", "CITS-AmericanExpress", "国旅运通"]):
            return None

        invoice_match = re.search(r"\b(SCCT[0-9]+)\b", text)
        amount = self._extract_cits_total_amount(text)
        purchaser = "辉瑞投资有限公司" if "辉瑞投资有限公司" in text or "PFIZER" in text.upper() else "个人"
        context = document_context or {}
        context_text = "\n".join(
            str(item or "")
            for item in [
                pdf_path,
                context.get("subject", ""),
                context.get("file_name", ""),
                context.get("original_filename", ""),
            ]
        )

        if invoice_match:
            date_match = re.search(r"Date:\s*\n?.*?(\d{1,2}/\d{1,2}/\d{2})", text, flags=re.DOTALL)
            date_value = self._parse_cits_date_to_yyyymmdd(date_match.group(1) if date_match else text)
            has_air_markers = any(
                marker in text
                for marker in ["Online Dom Air", "Flight No", "Airline", "Origin", "Destination", "首段行程", "机场"]
            )
            invoice_type = "机票" if has_air_markers else "其他"
            if not (date_value and amount):
                return None
            return {
                "is_invoice": True,
                "Date": date_value,
                "Purchaser": purchaser,
                "Seller": "CITS GBT",
                "Amount": amount,
                "InvoiceCode": "",
                "InvoiceNumber": invoice_match.group(1),
                "Type": invoice_type,
                "category": invoice_type,
                "Departure_Date": "",
                "Departure_City": "",
                "Destination_City": "",
            }

        if self._looks_like_cits_hotel_itinerary(text, context_text):
            date_value = self._infer_cits_month_day_date(text, pdf_path, context)
            seller = self._extract_cits_hotel_name(text) or "CITS GBT"
            if not (date_value and amount):
                return None
            return {
                "is_invoice": True,
                "Date": date_value,
                "Purchaser": purchaser,
                "Seller": seller,
                "Amount": amount,
                "InvoiceCode": "",
                "InvoiceNumber": "",
                "Type": "住宿水单",
                "category": "住宿水单",
                "Departure_Date": "",
                "Departure_City": "",
                "Destination_City": "",
                "_is_folio": True,
            }

        if "行程" not in text or not any(marker in text for marker in ["航班号", "机票总价", "客票价格", "航空公司"]):
            return None
        date_match = re.search(r"出发[:：]?\s*(20\d{2}年\d{1,2}月\d{1,2}日)", text)
        date_value = self._parse_cits_date_to_yyyymmdd(date_match.group(1) if date_match else text)
        if not amount:
            amount_match = re.search(r"机票总价[:：]?\s*CNY\s*([0-9]{1,3}(?:,[0-9]{3})*\.\d{2}|[0-9]+\.\d{2})", text)
            amount = f"{float(amount_match.group(1).replace(',', '')):.2f}" if amount_match else ""
        if not (date_value and amount):
            return None
        return {
            "is_invoice": True,
            "Date": date_value,
            "Purchaser": purchaser,
            "Seller": "CITS GBT",
            "Amount": amount,
            "InvoiceCode": "",
            "InvoiceNumber": "",
            "Type": "非目标公司发票",
            "category": "非目标公司发票",
            "Departure_Date": "",
            "Departure_City": "",
            "Destination_City": "",
        }

    @staticmethod
    def _looks_like_useful_embedded_pdf_text(text):
        normalized = str(text or "").strip()
        if len(normalized) < 120:
            return False
        lowered = normalized.lower()
        primary_markers = (
            "发票",
            "电子发票",
            "开票日期",
            "价税合计",
            "购买方",
            "销售方",
            "tax invoice",
            "invoice number",
            "invoice code",
            "buyer",
            "seller",
            "purchaser",
        )
        has_primary_marker = any(token in lowered for token in primary_markers)
        hotel_markers = (
            "folio no.",
            "arrival",
            "departure",
            "room charge",
            "balance",
            "结账单",
            "入住日期",
            "离店日期",
            "消费合计",
            "付款合计",
        )
        hotel_marker_hits = sum(1 for token in hotel_markers if token in lowered)
        has_hotel_layout = hotel_marker_hits >= 3
        if not has_primary_marker and not has_hotel_layout:
            return False
        has_amount = bool(re.search(r"(?:¥|￥)?\s*\d{1,8}(?:,\d{3})*\.\d{2}", normalized))
        has_date = bool(re.search(r"20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}|\d{2}/\d{2}/\d{2}", normalized))
        if "folio" in lowered and "tax invoice" not in lowered and "电子发票" not in normalized:
            return has_hotel_layout and (has_amount or has_date)
        return (has_primary_marker or has_hotel_layout) and (has_amount or has_date)

    def _try_extract_didi_invoice_from_pdf_text(self, pdf_path):
        """Local fallback for the stable Didi ride invoice PDF layout."""
        if not pdf_path or not os.path.exists(pdf_path):
            return None
        if not str(pdf_path).lower().endswith(".pdf"):
            return None
        if "滴滴电子发票" not in os.path.basename(pdf_path):
            return None

        text = self._extract_embedded_pdf_text(pdf_path).replace("\xa0", " ")
        if not text:
            return None

        markers = [
            "电子发票（普通发票）",
            "旅客运输服务",
            "发票号码",
            "开票日期",
            "价税合计",
            "滴滴",
        ]
        if any(marker not in text for marker in markers):
            return None

        if not _SMALL_AMOUNT_MARKER.search(text):
            return None
        invoice_number_match = re.search(r"发票号码[:：]\s*([0-9]{8,})", text)
        date_match = re.search(r"开票日期[:：]\s*(\d{4})年(\d{1,2})月(\d{1,2})日", text)
        amount_value = self._standard_einvoice_total(text, pdf_path)
        name_matches = re.findall(r"名称[:：]\s*([^\n]+)", text)

        if not invoice_number_match or not date_match or not amount_value or len(name_matches) < 2:
            return None

        purchaser = name_matches[0].strip()
        seller_raw = name_matches[1].strip()
        if not purchaser or not seller_raw or "滴滴" not in seller_raw:
            return None

        date_value = f"{date_match.group(1)}{int(date_match.group(2)):02d}{int(date_match.group(3)):02d}"

        return {
            "is_invoice": True,
            "Date": date_value,
            "Purchaser": purchaser,
            "Seller": "滴滴出行",
            "Amount": amount_value,
            "InvoiceCode": "",
            "InvoiceNumber": invoice_number_match.group(1),
            "Type": "打车",
            "category": "打车",
            "Departure_Date": "",
            "Departure_City": "",
            "Destination_City": "",
        }

    def _try_extract_ride_itinerary_from_pdf_text(self, pdf_path):
        if not pdf_path or not os.path.exists(pdf_path):
            return None
        if not str(pdf_path).lower().endswith(".pdf"):
            return None
        text = normalize_ocr_compat_text(self._extract_embedded_pdf_text(pdf_path)).replace("\xa0", " ")
        if not text or "行程单" not in text:
            return None
        compact = re.sub(r"\s+", "", text)
        is_gaode = "高德地图" in text or "AMAP" in text.upper()
        is_didi = "滴滴" in text or "DIDI TRAVEL" in text.upper()
        if not is_gaode and not is_didi:
            return None

        amount_match = (
            re.search(r"合计\s*([0-9]+(?:\.[0-9]{1,2})?)\s*元", text)
            or re.search(r"合计([0-9]+(?:\.[0-9]{1,2})?)元", compact)
        )
        date_match = (
            re.search(r"行程(?:起止)?时间[:：]\s*(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", text)
            or re.search(r"行程起止日期[:：]\s*(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", text)
            or re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", text)
        )
        if not amount_match or not date_match:
            return None
        return {
            "is_invoice": False,
            "Date": f"{date_match.group(1)}{int(date_match.group(2)):02d}{int(date_match.group(3)):02d}",
            "Purchaser": "个人",
            "Seller": "高德地图" if is_gaode else "滴滴出行",
            "Amount": f"{float(amount_match.group(1)):.2f}",
            "InvoiceCode": "",
            "InvoiceNumber": "",
            "Type": "打车",
            "category": "打车",
            "Departure_Date": "",
            "Departure_City": "",
            "Destination_City": "",
            "_is_itinerary": True,
        }

    def _try_extract_standard_china_einvoice_from_pdf_text(self, pdf_path):
        """High-confidence fast path for standard Chinese electronic invoices with labeled buyer/seller fields."""
        if not pdf_path or not os.path.exists(pdf_path):
            return None
        if not str(pdf_path).lower().endswith(".pdf"):
            return None

        text = normalize_ocr_compat_text(self._extract_embedded_pdf_text(pdf_path)).replace("\xa0", " ")
        if not text:
            return None
        if "电子发票" not in text or "发票号码" not in text or "开票日期" not in text:
            return None

        invoice_number_match = re.search(r"发票号码[:：]?\s*([0-9]{8,})", text)
        date_match = re.search(r"开票日期[:：]?\s*(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日", text)
        amount_value = self._standard_einvoice_total(text, pdf_path)
        if not invoice_number_match or not date_match or not amount_value:
            return None

        compact_text = re.sub(r"\s+", "", text)
        item_markers = {
            "餐饮": ["*餐饮服务*", "餐费", "餐饮服务"],
            "住宿发票": ["*住宿服务*", "住宿服务", "房费", "住宿费"],
            "打车": ["*运输服务*", "客运服务费", "旅客运输服务", "滴滴"],
            "过路费": ["通行费", "过路费"],
        }
        invoice_type = "其他"
        for candidate_type, markers in item_markers.items():
            if any(marker in compact_text for marker in markers):
                invoice_type = candidate_type
                break

        tail_text = text[date_match.end():]
        pair_pattern = re.compile(r"([A-Za-z0-9\u4e00-\u9fff（）()·\-]{2,})\s*\n\s*([0-9A-Z]{10,24})")
        pairs = []
        seen_names = set()
        for match in pair_pattern.finditer(tail_text):
            name = re.sub(r"\s+", "", match.group(1) or "").strip()
            tax_id = re.sub(r"\s+", "", match.group(2) or "").strip()
            if (
                not name
                or name in seen_names
                or name in {"名称", "销售信息", "购买方信息", "销售方信息", "购买方", "销售方"}
                or re.fullmatch(r"[0-9A-Z]{10,24}", name)
            ):
                continue
            seen_names.add(name)
            pairs.append((name, tax_id))
            if len(pairs) >= 2:
                break

        if len(pairs) < 2:
            return None

        purchaser = pairs[0][0]
        seller = pairs[1][0]
        if purchaser == seller:
            return None

        date_value = f"{date_match.group(1)}{int(date_match.group(2)):02d}{int(date_match.group(3)):02d}"
        invoice_code_match = re.search(r"发票代码[:：]?\s*([0-9]{8,})", text)

        return {
            "is_invoice": True,
            "Date": date_value,
            "Purchaser": purchaser,
            "Seller": seller,
            "Amount": amount_value,
            "InvoiceCode": invoice_code_match.group(1) if invoice_code_match else "",
            "InvoiceNumber": invoice_number_match.group(1),
            "Type": invoice_type,
            "category": invoice_type,
            "Departure_Date": "",
            "Departure_City": "",
            "Destination_City": "",
        }

    def _looks_like_company_name_line(self, line):
        line = re.sub(r"\s+", "", normalize_ocr_compat_text(line)).strip()
        line = re.sub(r"^(名称|名\s*称)[:：]?", "", line)
        if not line:
            return False
        if re.fullmatch(r"[0-9A-Z]{10,24}", line):
            return False
        if re.search(r"\d{4}年\d{1,2}月\d{1,2}日|\d+\.\d{2}|¥|￥", line):
            return False
        excluded_tokens = [
            "名称",
            "发票",
            "开票",
            "购买方",
            "销售方",
            "合计",
            "价税",
            "规格型号",
            "项目名称",
            "单位",
            "数量",
            "税率",
            "税额",
            "备注",
            "下载次数",
            "国家税务总局",
        ]
        if any(token in line for token in excluded_tokens):
            return False
        return bool(re.search(r"[\u4e00-\u9fff]", line)) and any(
            token in line
            for token in ["公司", "有限公司", "酒店", "分公司", "辉瑞", "银行", "集团", "中心", "商行", "个体工商户", "火锅店", "饭店", "餐厅"]
            + ["饮品", "烧烤", "串串", "食府", "涮肉", "小吃", "面馆", "餐馆", "咖啡", "海鲜", "肯德基", "麦当劳", "金拱", "盒马"]
        )

    @staticmethod
    def _clean_standard_invoice_party_line(line):
        line = re.sub(r"\s+", "", normalize_ocr_compat_text(line)).strip()
        return re.sub(r"^(名称|名\s*称)[:：]?", "", line).strip()

    @staticmethod
    def _extract_standard_invoice_tax_id(line):
        match = re.search(r"([0-9A-Z]{15,24})$", re.sub(r"\s+", "", str(line or "")))
        return match.group(1) if match else ""

    def _extract_wrapped_standard_invoice_parties(self, compact_lines, date_line_index):
        if date_line_index < 0:
            return None
        tail_lines = compact_lines[date_line_index + 1: date_line_index + 24]
        company_names = []
        for line in tail_lines:
            if self._extract_standard_invoice_tax_id(line):
                continue
            cleaned = self._clean_standard_invoice_party_line(line)
            if self._looks_like_company_name_line(cleaned):
                company_names.append(cleaned)
        if len(company_names) >= 2:
            return company_names[0], company_names[1]
        return None

    def _extract_parallel_standard_invoice_parties(self, compact_lines):
        tax_indices = [
            index
            for index, line in enumerate(compact_lines)
            if self._extract_standard_invoice_tax_id(line)
        ]
        for first_tax_index, second_tax_index in zip(tax_indices, tax_indices[1:]):
            if second_tax_index - first_tax_index > 3:
                continue
            window_start = max(0, first_tax_index - 12)
            company_candidates = [
                (index, self._clean_standard_invoice_party_line(compact_lines[index]))
                for index in range(window_start, first_tax_index)
                if self._looks_like_company_name_line(self._clean_standard_invoice_party_line(compact_lines[index]))
            ]
            if len(company_candidates) < 2:
                continue
            first_company = company_candidates[-2]
            second_company = company_candidates[-1]
            label_text = "".join(compact_lines[max(0, first_company[0] - 32): first_company[0]])
            seller_label_pos = label_text.find("销售方信息")
            buyer_label_pos = label_text.find("购买方信息")
            if seller_label_pos >= 0 and buyer_label_pos >= 0:
                if seller_label_pos < buyer_label_pos:
                    return second_company[1], first_company[1]
                return first_company[1], second_company[1]
        return None

    def _standard_einvoice_total(self, text, pdf_path=None):
        """价税合计取最后一处“（小写）”的金额，并与“合计”行的金额加税额交叉校验。

        金额同时从线性文本和票面坐标两处读取。两处结果互相矛盾、与“合计”行对不上，
        或文档声明多页却找不到“（小写）”时，返回空字符串，由调用方退回模型。
        找不到“合计”行（例如免税票的税额是星号）时无法校验，沿用取到的金额。
        """
        normalized_text = normalize_ocr_compat_text(text)
        compact_text = re.sub(r"\s+", "", normalized_text)
        text_small = ""
        window_amounts = []
        markers = list(_SMALL_AMOUNT_MARKER.finditer(compact_text))
        if markers:
            # 有的版式在“（小写）”之后先输出金额和税额，再输出价税合计，所以取窗口里绝对值最大的数。
            window = compact_text[markers[-1].end(): markers[-1].end() + 80]
            window_amounts = [
                value.replace(",", "")
                for value in re.findall(r"-?\d{1,3}(?:,\d{3})+\.\d{2}|-?\d+\.\d{2}", window)
            ]
            if window_amounts:
                text_small = max(window_amounts, key=lambda value: abs(Decimal(value)))
        row_small, row_subtotal = self._einvoice_amount_rows(pdf_path)
        if text_small and row_small and Decimal(text_small) != Decimal(row_small):
            return ""
        text_subtotal = _SUBTOTAL_AND_TAX.search(compact_text)
        subtotal_pairs = [pair for pair in (text_subtotal.groups() if text_subtotal else None, row_subtotal) if pair]
        if text_small and len(window_amounts) > 1 and not row_small and not subtotal_pairs:
            # 窗口里有多个数时取最大值只是猜测：没有坐标或“合计”行印证，就要求窗口里另有两个数恰好是金额和税额。
            others = list(window_amounts)
            others.remove(text_small)
            subtotal_pairs = [
                pair
                for pair in combinations(others, 2)
                if abs(Decimal(text_small) - Decimal(pair[0]) - Decimal(pair[1])) <= Decimal("0.01")
            ]
            if not subtotal_pairs:
                return ""
        total = text_small or row_small
        if not total:
            if any(int(count) > 1 for count in _PAGE_COUNT_DECLARATION.findall(compact_text)):
                return ""
            compact_lines = [re.sub(r"\s+", "", line) for line in normalized_text.splitlines()]
            total = self._largest_yuan_amount(normalized_text, [line for line in compact_lines if line])
            if not total:
                return ""
        for pair in subtotal_pairs:
            if abs(Decimal(total) - Decimal(pair[0]) - Decimal(pair[1])) > Decimal("0.01"):
                return ""
        return total

    @staticmethod
    def _einvoice_amount_rows(pdf_path):
        """按坐标读“（小写）”行和“合计”行的金额，返回 (价税合计, (金额, 税额))，读不到的部分为 None。

        全电发票的文本层常把标签和数值分开输出，只有按同一行对齐才能确定哪个数属于哪一栏。
        """
        if not pdf_path or not str(pdf_path).lower().endswith(".pdf"):
            return None, None
        small = subtotal = None
        try:
            with fitz.open(pdf_path) as doc:
                for page in list(doc)[:LOCAL_TEXT_MAX_PAGES]:
                    lines = []
                    for block in page.get_text("dict").get("blocks", []):
                        for line in block.get("lines", []):
                            value = "".join(span.get("text", "") for span in line.get("spans", []))
                            value = re.sub(r"\s+", "", normalize_ocr_compat_text(value))
                            lines.append((value, line["bbox"]))

                    def amounts_right_of(label_box):
                        middle = (label_box[1] + label_box[3]) / 2
                        found = []
                        for value, box in lines:
                            if box[0] < label_box[2] - 1 or abs((box[1] + box[3]) / 2 - middle) > 4:
                                continue
                            match = re.fullmatch(r"¥?(-?\d+\.\d{2})", value)
                            if match:
                                found.append((box[0], match.group(1)))
                        return [amount for _x, amount in sorted(found)]

                    for value, box in lines:
                        marker = _SMALL_AMOUNT_MARKER.search(value)
                        if marker and "大写" not in value:
                            inline = re.match(r"¥?(-?\d+\.\d{2})", value[marker.end():])
                            amounts = [inline.group(1)] if inline else amounts_right_of(box)
                            if amounts:
                                small = amounts[0]
                        if value in {"合计", "合"}:
                            amounts = amounts_right_of(box)
                            if len(amounts) == 2:
                                subtotal = (amounts[0], amounts[1])
        except Exception:
            return None, None
        return small, subtotal

    @staticmethod
    def _largest_yuan_amount(normalized_text, compact_lines):
        amount_values = []
        for match in re.finditer(r"[¥￥]\s*([0-9]+\.[0-9]{2})", normalized_text):
            amount_values.append(match.group(1))

        for index, line in enumerate(compact_lines):
            if line in {"¥", "￥"} and index > 0 and re.fullmatch(r"[0-9]+\.[0-9]{2}", compact_lines[index - 1]):
                amount_values.append(compact_lines[index - 1])

        if not amount_values:
            for match in re.finditer(r"\b([0-9]+\.[0-9]{2})\b", normalized_text):
                amount_values.append(match.group(1))

        if not amount_values:
            return ""
        return max(amount_values, key=lambda value: abs(float(value)))

    def _try_extract_standard_china_einvoice_from_pdf_text_v2(self, pdf_path):
        """ASCII-safe parser for standard Chinese electronic invoice PDFs."""
        if not pdf_path or not os.path.exists(pdf_path):
            return None
        if not str(pdf_path).lower().endswith(".pdf"):
            return None

        text = normalize_ocr_compat_text(self._extract_embedded_pdf_text(pdf_path)).replace("\xa0", " ")
        if not text:
            return None

        marker_invoice = "\u7535\u5b50\u53d1\u7968"
        marker_number = "\u53d1\u7968\u53f7\u7801"
        marker_date = "\u5f00\u7968\u65e5\u671f"
        if marker_invoice not in text or marker_number not in text or marker_date not in text:
            return None

        compact_lines = [re.sub(r"\s+", "", line or "") for line in text.splitlines()]
        compact_lines = [line for line in compact_lines if line]

        invoice_number_match = re.search(r"\u53d1\u7968\u53f7\u7801[:\uff1a]?\s*([0-9]{8,})", text)
        invoice_candidates = [line for line in compact_lines if re.fullmatch(r"[0-9]{8,}", line)]
        invoice_number = invoice_number_match.group(1) if invoice_number_match else next((line for line in invoice_candidates if len(line) >= 20), "")
        if not invoice_number and invoice_candidates:
            invoice_number = invoice_candidates[0]
        if not invoice_number:
            return None

        date_match = None
        date_line_index = -1
        for index, line in enumerate(compact_lines):
            match = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", line)
            if match:
                date_match = match
                date_line_index = index
                break
        if not date_match:
            return None

        amount_value = self._standard_einvoice_total(text, pdf_path)
        if not amount_value:
            return None

        compact_text = re.sub(r"\s+", "", text)
        item_markers = {
            "\u9910\u996e": ["*\u9910\u996e\u670d\u52a1*", "\u9910\u8d39", "\u9910\u996e\u670d\u52a1"],
            "\u4f4f\u5bbf\u53d1\u7968": ["*\u4f4f\u5bbf\u670d\u52a1*", "\u4f4f\u5bbf\u670d\u52a1", "\u623f\u8d39", "\u4f4f\u5bbf\u8d39"],
            "\u6253\u8f66": ["*\u8fd0\u8f93\u670d\u52a1*", "\u5ba2\u8fd0\u670d\u52a1\u8d39", "\u65c5\u5ba2\u8fd0\u8f93\u670d\u52a1", "\u6ef4\u6ef4"],
            "\u8fc7\u8def\u8d39": ["\u901a\u884c\u8d39", "\u8fc7\u8def\u8d39"],
        }
        invoice_type = "\u5176\u4ed6"
        for candidate_type, markers in item_markers.items():
            if any(marker in compact_text for marker in markers):
                invoice_type = candidate_type
                break

        tail_lines = compact_lines[date_line_index + 1:] if date_line_index >= 0 else compact_lines
        parties = (
            self._extract_wrapped_standard_invoice_parties(compact_lines, date_line_index)
            or self._extract_parallel_standard_invoice_parties(compact_lines)
        )
        if parties:
            purchaser, seller = parties
        else:
            pairs = []
            seen_names = set()
            pair_pattern = re.compile(r"([A-Za-z0-9\u4e00-\u9fff\uff08\uff09()·\-]{2,})\s*\n\s*([0-9A-Z]{10,24})")
            excluded_names = {
                "\u540d\u79f0",
                "\u9500\u552e\u4fe1\u606f",
                "\u8d2d\u4e70\u65b9\u4fe1\u606f",
                "\u9500\u552e\u65b9\u4fe1\u606f",
                "\u8d2d\u4e70\u65b9",
                "\u9500\u552e\u65b9",
            }
            for match in pair_pattern.finditer("\n".join(tail_lines)):
                name = self._clean_standard_invoice_party_line(match.group(1))
                tax_id = self._extract_standard_invoice_tax_id(match.group(2))
                if (
                    not name
                    or name in seen_names
                    or name in excluded_names
                    or re.fullmatch(r"[0-9A-Z]{10,24}", name)
                    or not self._looks_like_company_name_line(name)
                ):
                    continue
                seen_names.add(name)
                pairs.append((name, tax_id))
                if len(pairs) >= 2:
                    break
            if len(pairs) < 2:
                return None
            purchaser = pairs[0][0]
            seller = pairs[1][0]
        if purchaser == seller:
            return None

        invoice_code_match = re.search(r"\u53d1\u7968\u4ee3\u7801[:\uff1a]?\s*([0-9]{8,})", text)
        return {
            "is_invoice": True,
            "Date": f"{date_match.group(1)}{int(date_match.group(2)):02d}{int(date_match.group(3)):02d}",
            "Purchaser": purchaser,
            "Seller": seller,
            "Amount": amount_value,
            "InvoiceCode": invoice_code_match.group(1) if invoice_code_match else "",
            "InvoiceNumber": invoice_number,
            "Type": invoice_type,
            "category": invoice_type,
            "Departure_Date": "",
            "Departure_City": "",
            "Destination_City": "",
        }

    def _parse_hotel_folio_date(self, text):
        month_map = {
            "JAN": 1,
            "FEB": 2,
            "MAR": 3,
            "APR": 4,
            "MAY": 5,
            "JUN": 6,
            "JUL": 7,
            "AUG": 8,
            "SEP": 9,
            "OCT": 10,
            "NOV": 11,
            "DEC": 12,
        }
        for label in ["打印日期", "离店日期"]:
            match = re.search(label + r"\s*[:：]?\s*(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})", text)
            if match:
                return f"{match.group(1)}{int(match.group(2)):02d}{int(match.group(3)):02d}"

        printed = re.search(r"PRINTED\s+ON\s+(\d{1,2})-([A-Za-z]{3})-(\d{2})", text, re.IGNORECASE)
        if printed:
            month = month_map.get(printed.group(2).upper())
            if month:
                year = 2000 + int(printed.group(3))
                return f"{year:04d}{month:02d}{int(printed.group(1)):02d}"

        for pattern in [r"GD:(20\d{2})-(\d{1,2})-(\d{1,2})", r'"depDate"\s*:\s*"(\d{1,2})/(\d{1,2})/(\d{2})"']:
            match = re.search(pattern, text, re.IGNORECASE)
            if not match:
                continue
            if pattern.startswith("GD"):
                return f"{match.group(1)}{int(match.group(2)):02d}{int(match.group(3)):02d}"
            year = 2000 + int(match.group(3))
            return f"{year:04d}{int(match.group(2)):02d}{int(match.group(1)):02d}"

        if "marriott" in text.lower() or "万豪" in text:
            date_match = re.search(r"\b(\d{2})-(\d{2})-(\d{2})\b", text)
            if date_match:
                year = 2000 + int(date_match.group(3))
                return f"{year:04d}{int(date_match.group(1)):02d}{int(date_match.group(2)):02d}"

        return ""

    def _try_extract_generic_hotel_folio_from_pdf_text(self, pdf_path):
        text = self._extract_embedded_pdf_text(pdf_path).replace("\xa0", " ")
        if not text:
            return None
        compact_text = re.sub(r"\s+", "", text).lower()
        if "电子发票" in compact_text or "发票号码" in compact_text:
            return None
        has_folio_marker = any(
            marker in compact_text
            for marker in ["结账单", "住宿明细", "宾客账单", "guestfolio", "folio", "balance"]
        )
        has_hotel_marker = any(marker in compact_text for marker in ["酒店", "hotel", "入住日期", "arrival", "departure"])
        if not has_folio_marker or not has_hotel_marker:
            return None

        lines = [re.sub(r"\s+", " ", line or "").strip(" :：") for line in text.splitlines()]
        lines = [line for line in lines if line]
        seller = lines[0] if lines else ""
        if " " in seller and "hotel" in seller.lower():
            seller = seller.split("  ")[0].strip() or seller

        purchaser = ""
        match = re.search(r"客人姓名\s*[:：]?\s*([\u4e00-\u9fffA-Za-z, ]{1,40})", text)
        if match:
            purchaser = match.group(1).strip(" :：")
        if not purchaser:
            gn = re.search(r"GN:([^|]+).*?GF:([^|]+)", text)
            if gn:
                purchaser = f"{gn.group(1).strip()}, {gn.group(2).strip()}"
        if not purchaser:
            fn = re.search(r'"firstName"\s*:\s*"([^"]+)".*?"lastName"\s*:\s*"([^"]+)"', text, re.DOTALL)
            if fn:
                purchaser = f"{fn.group(2).strip()}, {fn.group(1).strip()}"

        def _nonzero_amount(value):
            raw = str(value or "").replace(",", "").strip()
            if not raw:
                return ""
            try:
                return f"{float(raw):.2f}" if abs(float(raw)) > 0 else ""
            except ValueError:
                return raw

        amount_value = ""
        total_match = re.search(
            r"Total\s*\n\s*([0-9]{1,3}(?:,[0-9]{3})*\.\d{2}|[0-9]+\.\d{2})",
            text,
            re.IGNORECASE,
        )
        if total_match:
            amount_value = _nonzero_amount(total_match.group(1))
        if not amount_value:
            folio_match = re.search(r"\[FOLIO:([^\]]+)\]", text, re.IGNORECASE | re.DOTALL)
            if folio_match:
                detail_amounts = re.findall(r"\|([0-9]+(?:\.[0-9]{2}))", folio_match.group(1))
                if detail_amounts:
                    amount_value = _nonzero_amount(sum(float(value) for value in detail_amounts))
        if not amount_value:
            table_charge = re.search(
                r"\b\d{2}-\d{2}-\d{2}\b\s*\n\s*([0-9]{1,3}(?:,[0-9]{3})*\.\d{2}|[0-9]+\.\d{2})\s*\n\s*([0-9]{1,3}(?:,[0-9]{3})*\.\d{2}|[0-9]+\.\d{2})",
                text,
            )
            if table_charge:
                amount_value = _nonzero_amount(table_charge.group(1))
        if not amount_value:
            for pattern, flags in [
                (r"付款合计\s*([0-9]+(?:\.[0-9]{2})?)", 0),
                (r"消费合计\s*([0-9]+(?:\.[0-9]{2})?)", 0),
                (r"Balance\s+(?:CNY\s*)?([0-9]{1,3}(?:,[0-9]{3})*\.\d{2})", re.IGNORECASE),
                (r'"balance"\s*:\s*"([0-9]{1,3}(?:,[0-9]{3})*\.\d{2})"', re.IGNORECASE),
            ]:
                amount_match = re.search(pattern, text, flags)
                if amount_match:
                    amount_value = _nonzero_amount(amount_match.group(1))
                    if amount_value:
                        break
        folio_date = self._parse_hotel_folio_date(text)
        if not seller or not amount_value or not folio_date:
            return None

        return {
            "is_invoice": True,
            "Date": folio_date,
            "Purchaser": purchaser or "个人",
            "Seller": seller,
            "Amount": amount_value,
            "InvoiceCode": "",
            "InvoiceNumber": "",
            "Type": "住宿水单",
            "category": "住宿水单",
            "Departure_Date": "",
            "Departure_City": "",
            "Destination_City": "",
        }

    def _try_extract_ihg_folio_from_pdf_text(self, pdf_path):
        """Conservative local parser for the recurring IHG folio layout."""
        if not pdf_path or not os.path.exists(pdf_path):
            return None
        if not str(pdf_path).lower().endswith(".pdf"):
            return None

        generic_result = self._try_extract_generic_hotel_folio_from_pdf_text(pdf_path)
        if generic_result:
            return generic_result

        text = self._extract_embedded_pdf_text(pdf_path).replace("\xa0", " ")
        if not text:
            return None

        lowered = text.lower()
        required_markers = ("folio no.", "arrival", "departure", "room charge", "reference", "ihg reward club")
        if any(marker not in lowered for marker in required_markers):
            return None

        compact_lines = [re.sub(r"\s+", " ", line or "").strip(" :") for line in text.splitlines()]
        compact_lines = [line for line in compact_lines if line]

        date_match = re.search(r"\b(\d{2})/(\d{2})/(\d{2})\b", text)
        amount_match = re.search(r"Balance\s+([0-9]{1,3}(?:,[0-9]{3})*\.\d{2})", text, re.IGNORECASE | re.DOTALL)
        if not amount_match:
            amount_match = re.search(r"Total\s+([0-9]{1,3}(?:,[0-9]{3})*\.\d{2})", text, re.IGNORECASE | re.DOTALL)
        if not date_match or not amount_match:
            return None

        purchaser = ""
        seller = ""
        for index, line in enumerate(compact_lines):
            if line.lower() != "reference":
                continue
            tail_lines = compact_lines[index + 1:index + 6]
            meaningful_lines = [
                candidate
                for candidate in tail_lines
                if candidate and candidate not in {"Reference", "Guest Signature _____________________"}
            ]
            if len(meaningful_lines) >= 2:
                purchaser = meaningful_lines[0]
                seller = meaningful_lines[1]
                break
        if not purchaser or not seller:
            return None

        year = 2000 + int(date_match.group(3))
        return {
            "is_invoice": True,
            "Date": f"{year:04d}{int(date_match.group(1)):02d}{int(date_match.group(2)):02d}",
            "Purchaser": purchaser,
            "Seller": seller,
            "Amount": amount_match.group(1).replace(",", ""),
            "InvoiceCode": "",
            "InvoiceNumber": "",
            "Type": "住宿水单",
            "category": "住宿水单",
            "Departure_Date": "",
            "Departure_City": "",
            "Destination_City": "",
        }

    def _try_extract_email_body_receipt_from_pdf_text(self, pdf_path):
        if not pdf_path or not os.path.exists(pdf_path):
            return None
        if not str(pdf_path).lower().endswith(".pdf"):
            return None
        text = self._extract_embedded_pdf_text(pdf_path).replace("\xa0", " ")
        if CANONICAL_MARKER not in text:
            return None

        def _field(label):
            match = re.search(rf"{re.escape(label)}[ \t]*[:：][ \t]*([^\n\r]*)", text)
            return (match.group(1).strip() if match else "")

        amount = _field("价税合计")
        if amount:
            try:
                amount = f"{float(amount.replace(',', '')):.2f}"
            except ValueError:
                pass

        result = {
            "is_invoice": True,
            "Date": re.sub(r"\D", "", _field("开票日期"))[:8],
            "Purchaser": _field("购买方名称") or "未知购买方",
            "Seller": _field("销售方名称") or "未知开票方",
            "Amount": amount or "0.00",
            "InvoiceCode": _field("发票代码"),
            "InvoiceNumber": _field("发票号码"),
            "Type": _field("票据类型") or "其他",
            "category": _field("票据类型") or "其他",
            "Departure_Date": "",
            "Departure_City": "",
            "Destination_City": "",
        }
        if not result["Date"] or not result["Seller"] or not result["Amount"]:
            return None
        return result

    def _local_pdf_parsers(self, abs_pdf_path, document_context=None):
        """本地解析器按顺序排成一张表，预检与旧的一体化识别入口共用。"""
        return (
            (
                "local_email_body_receipt_pdf",
                "LOCAL_EMAIL_BODY_RECEIPT_PDF_FAST_PATH",
                lambda: self._try_extract_email_body_receipt_from_pdf_text(abs_pdf_path),
            ),
            (
                "local_rail_ticket_pdf",
                "LOCAL_RAIL_TICKET_PDF_FAST_PATH",
                lambda: self._try_extract_rail_ticket_from_pdf(abs_pdf_path),
            ),
            (
                "local_foreign_invoice_pdf",
                "LOCAL_FOREIGN_INVOICE_PDF_FAST_PATH",
                lambda: self._try_extract_foreign_invoice_from_pdf_text(abs_pdf_path),
            ),
            (
                "local_cits_gbt_pdf",
                "LOCAL_CITS_GBT_PDF_FAST_PATH",
                lambda: self._try_extract_cits_gbt_from_pdf_text(
                    abs_pdf_path, document_context=document_context
                ),
            ),
            (
                "local_ride_itinerary_pdf",
                "LOCAL_RIDE_ITINERARY_PDF_FAST_PATH",
                lambda: self._try_extract_ride_itinerary_from_pdf_text(abs_pdf_path),
            ),
            (
                "local_ihg_folio_pdf",
                "LOCAL_IHG_FOLIO_PDF_FAST_PATH",
                lambda: self._try_extract_ihg_folio_from_pdf_text(abs_pdf_path),
            ),
            (
                "local_standard_einvoice_pdf",
                "LOCAL_STANDARD_EINVOICE_PDF_FAST_PATH",
                lambda: self._try_extract_standard_china_einvoice_from_pdf_text_v2(
                    abs_pdf_path
                )
                or self._try_extract_standard_china_einvoice_from_pdf_text(abs_pdf_path),
            ),
            (
                "local_didi_pdf",
                "LOCAL_DIDI_PDF_FAST_PATH",
                lambda: self._try_extract_didi_invoice_from_pdf_text(abs_pdf_path),
            ),
        )

    @staticmethod
    def _try_extract_rail_ticket_from_pdf(pdf_path):
        if not str(pdf_path).lower().endswith(".pdf"):
            return None
        try:
            with fitz.open(pdf_path) as doc:
                text = "\n".join(
                    page.get_text("text") or "" for page in list(doc)[:LOCAL_TEXT_MAX_PAGES]
                )
                return parse_rail_ticket(doc, text)
        except Exception as exc:
            logging.warning(f"Local rail ticket parser failed to read PDF: {type(exc).__name__}")
            return None

    @staticmethod
    def _match_non_invoice_rule(pdf_path, document_context=None):
        if not str(pdf_path).lower().endswith(".pdf"):
            return None
        try:
            facts = read_pdf_facts(
                pdf_path, document_context, max_pages=LOCAL_TEXT_MAX_PAGES
            )
        except Exception:
            return None
        return match_non_invoice_rule(facts)

    def probe_local_only(self, pdf_path, document_context=None):
        """Run deterministic extraction paths without touching the GLM runtime."""
        if not pdf_path or not os.path.exists(pdf_path):
            return LocalExtractionProbe("invalid", reason_code="LOCAL_SOURCE_MISSING")
        abs_pdf_path = os.path.abspath(pdf_path)
        if os.path.splitext(abs_pdf_path)[1].lower() == ".xml":
            try:
                with open(abs_pdf_path, "rb") as handle:
                    fields = parse_direct_invoice_xml_fields(handle.read())
            except OSError:
                fields = {}
            required = ("invoice_number", "seller", "amount", "invoice_date")
            valid_fields = all(fields.get(key) for key in required)
            valid_fields = bool(
                valid_fields
                and re.fullmatch(r"\d{8,20}", fields["invoice_number"])
            )
            try:
                dt.datetime.strptime(fields.get("invoice_date", ""), "%Y-%m-%d")
                valid_fields = valid_fields and Decimal(fields["amount"]) > 0
            except (ValueError, InvalidOperation):
                valid_fields = False
            if valid_fields:
                document_type = normalize_document_type(fields.get("item_name", ""))
                if document_type == "其他":
                    document_type = normalize_document_type(fields["seller"])
                result = {
                    "is_invoice": True,
                    "Date": re.sub(r"\D", "", fields["invoice_date"])[:8],
                    "Purchaser": fields.get("purchaser", ""),
                    "Seller": fields["seller"],
                    "Amount": fields["amount"],
                    "InvoiceCode": fields.get("invoice_code", ""),
                    "InvoiceNumber": fields["invoice_number"],
                    "Type": document_type,
                    "category": document_type,
                    "Departure_Date": "",
                    "Departure_City": "",
                    "Destination_City": "",
                }
                return LocalExtractionProbe(
                    "resolved",
                    result=self._adapt_extraction_result(
                        result,
                        pdf_path=abs_pdf_path,
                        document_context=document_context,
                    ),
                    reason_code="LOCAL_DIRECT_INVOICE_XML_FAST_PATH",
                    engine="local_direct_invoice_xml",
                )
            return LocalExtractionProbe(
                "invalid", reason_code="LOCAL_DIRECT_INVOICE_XML_INVALID"
            )
        for engine, reason_code, probe in self._local_pdf_parsers(
            abs_pdf_path, document_context
        ):
            result = probe()
            if result:
                return LocalExtractionProbe(
                    "resolved",
                    result=self._adapt_extraction_result(
                        result,
                        pdf_path=abs_pdf_path,
                        document_context=document_context,
                    ),
                    reason_code=reason_code,
                    engine=engine,
                )
        rule = self._match_non_invoice_rule(abs_pdf_path, document_context)
        if rule is not None:
            return LocalExtractionProbe(
                "invalid", reason_code=rule.code, engine="non_invoice_rules"
            )
        if os.path.getsize(abs_pdf_path) < 1000:
            return LocalExtractionProbe("invalid", reason_code="LOCAL_SOURCE_TOO_SMALL")
        return LocalExtractionProbe("needs_remote", reason_code="LOCAL_PROBE_UNRESOLVED")

    def extract_remote_only(
        self, base64_images, custom_rules="", pdf_path=None, document_context=None
    ):
        return self.extract_info_via_llm(
            base64_images,
            custom_rules=custom_rules,
            pdf_path=pdf_path,
            document_context=document_context,
            _allow_local_probe=False,
        )

    def extract_info_via_llm(
        self,
        base64_images,
        custom_rules="",
        pdf_path=None,
        document_context=None,
        *,
        _allow_local_probe=True,
    ):
        """3.2 Construct the Vision/OCR API payload and extract structured JSON using dual engines"""
        import time

        extraction_trace = {
            "engine": None,
            "reason_code": None,
            "track_a": {"status": "not_started", "reason_code": None, "message": None},
            "track_b": {"status": "not_started", "reason_code": None, "message": None},
            "result": None,
        }
        self.last_extraction_trace = copy.deepcopy(extraction_trace)
        self.last_timing_trace = {}
        timing_trace = {}
        run_started_at = time.perf_counter()

        def _elapsed_ms(started_at):
            return round((time.perf_counter() - started_at) * 1000.0, 1)

        def _finalize_timing():
            timing_trace["total_ms"] = _elapsed_ms(run_started_at)
            extraction_trace["timing_ms"] = copy.deepcopy(timing_trace)
            self.last_timing_trace = copy.deepcopy(timing_trace)

        def _adapt_result(result):
            result = self._reconcile_train_ticket_embedded_fields(result, pdf_path)
            return self._adapt_extraction_result(result, pdf_path=pdf_path, document_context=document_context)

        # 兼容单张图片的传入情况
        if isinstance(base64_images, str):
            base64_images = [base64_images]
            
        type_choices = repr(self._valid_types())
        prompt_text = """
        请从以下提取出的票据文本中提取关键信息，并严格且只能输出一个合法的 JSON 对象。绝对不要输出任何 markdown 标记（如 ```json），直接返回大括号 {} 包裹的内容。
        
        【补丁规则】：
        1. 商家名称净化：在提取 `Seller`（销售方/商家）时，必须去除冗余的后缀（如“xx分店”、“xx餐饮管理有限公司”等），保留核心品牌名（例如将“北京麦当劳食品有限公司南京路分店”简化为“北京麦当劳”）。这样生成的文件夹和文件名会更整洁。
        2. 金额强约束：在提取 `Amount` 时，必须寻找票据上标注为“价税合计”或“小写金额”的数值。如果发现有负数金额（红字对冲票），请在 Amount 前保留负号。
        3. 火车票字段兜底：若判定 Type 为火车票，必须提取 [出发城市] 和 [到达城市]。如果票据模糊无法确认城市，请在对应字段（Departure_City, Destination_City）填入 "未知"，严禁胡乱猜测。
        4. 日期识别补丁：注意：外资酒店账单(Folio)日期常采用 DD/MM/YY 格式（如 25/09/25 实际是 2025年9月25日）。请结合上下文推断年份，切勿将'日'当成'年'，统一提取为 YYYYMMDD 格式。

        必须提取并包含以下精确字段：
        {
            "is_invoice": true或false (布尔值，是否为有效发票、收据或行程单等凭证),
            "Date": "严格使用YYYYMMDD格式，例如20260215",
            "Purchaser": "购买方抬头全称。如果票面只有个人姓名或无公司名，请据实提取姓名或填'个人'。",
            "Seller": "开出该票据的商户或机构名称。遵循商家名称净化规则。如果是火车票/高铁票，固定填'中国铁路'；机票填对应航空公司；滴滴填'滴滴出行'。",
            "Amount": "遵循金额强约束规则提取的数字，保留两位小数。如145.00或-145.00，无金额则返回0.00",
            "InvoiceCode": "发票代码(如有则提供，否则返回空字符串\"\")",
            "InvoiceNumber": "发票号码(如有则提供，否则返回空字符串\"\")",
            "Type": "必须从 {TYPE_CHOICES} 中选择。注意：带税务局监制章的选'住宿发票'；酒店打印的消费明细/宾客账单选'住宿水单'。",
            "category": "结合整体信息的归档分类短词，如'打车'、'火车票'、'餐饮'等",
            "Departure_Date": "仅当 Type 为火车票时提供，格式如同Date，其他为空",
            "Departure_City": "仅当 Type 为火车票时提供。遵循火车票字段兜底规则，模糊则填'未知'",
            "Destination_City": "仅当 Type 为火车票时提供。遵循火车票字段兜底规则，模糊则填'未知'"
        }
        """.replace("{TYPE_CHOICES}", type_choices)
        
        if custom_rules and len(custom_rules.strip()) > 0:
            prompt_text += f"\n此外要求：\n{custom_rules}\n"

        def _parse_json_result(content):
            # Clean markdown formatting explicitly before regex search
            content = content.replace("```json", "").replace("```", "").strip()
            
            # Use regex to forcibly extract dict block even if there is surrounding chatter
            # 支持一层嵌套的 JSON 对象（发票字段为 flat JSON 结构）
            json_match = re.search(r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}', content, re.DOTALL)
            if json_match:
                content = json_match.group(0)
            
            try:
                result = json.loads(content)
            except json.JSONDecodeError as e:
                # 极端情况下若JSON严重破损，不直接崩溃，返回一个兜底包让 Manual_Check 接手
                response_fingerprint = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()[:12]
                logging.warning(
                    "Failed to decode LLM JSON: %s; response_fingerprint=%s",
                    type(e).__name__,
                    response_fingerprint,
                )
                return {"Type": "解析失败", "Date": "未知", "Seller": "无法读取商户", "Amount": "0.00"}
            
            # Type constraint validation heuristic fallback
            result["Type"] = self._normalize_type_from_text(result.get("Type", ""))
                    
            # 强化兜底：不再直接因为缺少 Date/Seller/Amount 就报错抛弃，而是填入未知并放行。
            # 分类白名单拦截网或者 Manual_Check 机制会自然处理这些"半残"发票。
            if "Date" not in result:
                result["Date"] = "未知日期"
            if "Seller" not in result:
                result["Seller"] = "未知开票方"
            if "Amount" not in result:
                result["Amount"] = "0.00"
            if "Type" not in result:
                result["Type"] = "未知分类"
            if "Purchaser" not in result:
                result["Purchaser"] = "暂无抬头"
            
            return result

        def _call_track_a_ocr(file_path):
            logging.info("Track A - Calling OCR (glm-ocr layout_parsing)...")
            print(">>> [进度] 开始 OCR 提取...")
            try:
                # layout_parsing 的 base64 模式不支持 PDF 二进制，但支持 PNG 图片
                # 因此先将 PDF 第一页转为 PNG，再用 image/png base64 提交
                ext = str(file_path).lower().split('.')[-1]
                if ext == 'pdf':
                    embedded_text = self._extract_embedded_pdf_text(file_path)
                    if self._looks_like_useful_embedded_pdf_text(embedded_text):
                        print(">>> [进度] 命中 PDF 文本快路径，直接复用内嵌文本")
                        return embedded_text
                    import fitz
                    from PIL import Image
                    import io as _io
                    doc = fitz.open(file_path)
                    page = doc.load_page(0)
                    pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), alpha=False)
                    img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    doc.close()
                    buffered = _io.BytesIO()
                    img.save(buffered, format="PNG")
                    img_bytes = buffered.getvalue()
                    img_b64 = base64.b64encode(img_bytes).decode('utf-8')
                    file_data_uri = f"data:image/png;base64,{img_b64}"
                    print(f">>> [进度] PDF 已转为 PNG ({len(img_bytes):,} bytes)，准备提交 OCR")
                else:
                    # 非 PDF 文件直接读取图片 base64
                    with open(file_path, 'rb') as f:
                        file_bytes = f.read()
                    img_b64 = base64.b64encode(file_bytes).decode('utf-8')
                    mime_map = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'png': 'image/png'}
                    mime_type = mime_map.get(ext, 'image/png')
                    file_data_uri = f"data:{mime_type};base64,{img_b64}"
                
                payload = {
                    "file": file_data_uri
                }

                def _parse_ocr_response(body):
                    text = body.get("md_results", "") if isinstance(body, dict) else ""
                    if not text or len(text.strip()) < 5:
                        raise ValueError("OCR text missing or too short")
                    return text

                text = self.glm_runtime.request(
                    "ocr",
                    payload,
                    _parse_ocr_response,
                    attempts=2,
                    timeout_seconds=90,
                )
            except Exception as e:
                print(f">>> [错误] 模型调用失败，原因: {e}")
                raise
            print(">>> [进度] OCR 提取完成")
            return text

        def _call_track_a_llm(ocr_text):
            payload = {
                "messages": [
                    {"role": "system", "content": prompt_text},
                    {"role": "user", "content": f"以下是提取出的票据文本，请提取信息并输出严格 JSON:\n\n{ocr_text}"}
                ],
                "temperature": 0.1
            }
            logging.info("Track A - Calling Text LLM (glm-4-flash)...")
            print(">>> [进度] 开始 LLM 分类及字段提取...")
            try:
                result = self.glm_runtime.request(
                    "text",
                    payload,
                    lambda body: _parse_json_result(body["choices"][0]["message"]["content"]),
                    attempts=3,
                    timeout_seconds=45,
                )
            except Exception as e:
                print(f">>> [错误] 模型调用失败，原因: {e}")
                raise
            print(">>> [进度] LLM 分类完成")
            return result

        def _call_track_b_vision(b64_list):
            import threading
            messages_content = [{"type": "text", "text": prompt_text}]
            for b64 in b64_list:
                messages_content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
            payload = {
                "messages": [{"role": "user", "content": messages_content}],
                "temperature": 0.1
            }
            logging.info("Track B - Falling back to Vision LLM (glm-4.5v)...")
            print(">>> [进度] Track A 失败，开始调用 GLM-4.5V 进行视觉提取...")
            
            stop_event = threading.Event()
            def breathing_light():
                while not stop_event.is_set():
                    print(">>> [等待中] GLM-4.5V 正在解析票据视觉信息...")
                    stop_event.wait(5.0)
                    
            t = threading.Thread(target=breathing_light, daemon=True)
            t.start()
            
            try:
                result = self.glm_runtime.request(
                    "vision_quality",
                    payload,
                    lambda body: _parse_json_result(body["choices"][0]["message"]["content"]),
                    attempts=3,
                    timeout_seconds=60,
                )
            except Exception as e:
                print(f">>> [错误] 模型调用失败，原因: {e}")
                raise
            finally:
                stop_event.set()
                t.join(timeout=1.0)
                
            print(">>> [进度] 视觉提取完成")
            return result

        def _print_success_summary(res_dict):
            if res_dict:
                seller = res_dict.get("Seller", "未知")
                amount = res_dict.get("Amount", "0.00")
                inv_type = res_dict.get("Type", "未知")
                print(f">>> [解析成功] 识别到: {seller} | 金额: {amount} | 类型: {inv_type}")

        # Execution Pipeline
        track_a_success = False
        track_a_result = None
        
        try:
            if not pdf_path or not os.path.exists(pdf_path):
                raise ValueError("未提供有效的 pdf_path，Track A 无法读取原始文件。")

            abs_pdf_path = os.path.abspath(pdf_path)
            actual_size = os.path.getsize(abs_pdf_path)

            # 强制日志输出物理校验信息
            print(f">>> [物理校验] 绝对路径: {abs_pdf_path} | 真实字节: {actual_size}")

            local_parsers = (
                self._local_pdf_parsers(abs_pdf_path, document_context)
                if _allow_local_probe
                else ()
            )
            for engine, reason_code, parse in local_parsers:
                local_result = parse()
                if not local_result:
                    continue
                local_result = _adapt_result(local_result)
                extraction_trace["engine"] = engine
                extraction_trace["reason_code"] = reason_code
                extraction_trace["result"] = copy.deepcopy(local_result)
                timing_trace[f"{engine}_ms"] = _elapsed_ms(run_started_at)
                _finalize_timing()
                self.last_extraction_trace = copy.deepcopy(extraction_trace)
                _print_success_summary(local_result)
                return local_result

            if actual_size < 1000:
                raise ValueError(f"文件大小异常: 仅 {actual_size} bytes，拒绝处理。")

            track_a_ocr_started_at = time.perf_counter()
            try:
                full_ocr_text = _call_track_a_ocr(abs_pdf_path)
            finally:
                timing_trace["track_a_ocr_ms"] = _elapsed_ms(track_a_ocr_started_at)

            track_a_llm_started_at = time.perf_counter()
            try:
                track_a_result = _call_track_a_llm(full_ocr_text)
            finally:
                timing_trace["track_a_llm_ms"] = _elapsed_ms(track_a_llm_started_at)
            track_a_result = _adapt_result(track_a_result)
            track_a_success = True
            extraction_trace["track_a"] = {"status": "success", "reason_code": None, "message": None}
        except Exception as e:
            print(f">>> [错误] Track A 处理异常，原因: {e}")
            logging.warning(f"Track A (OCR+LLM) failed: {e}")
            extraction_trace["track_a"] = {
                "status": "failed",
                "reason_code": "TRACK_A_FAILED",
                "message": str(e),
            }

        if track_a_success and track_a_result:
            extraction_trace["engine"] = "track_a"
            extraction_trace["result"] = copy.deepcopy(track_a_result)
            _finalize_timing()
            self.last_extraction_trace = copy.deepcopy(extraction_trace)
            _print_success_summary(track_a_result)
            return track_a_result

        # Track B Fallback
        try:
            track_b_started_at = time.perf_counter()
            try:
                track_b_result = _call_track_b_vision(base64_images)
            finally:
                timing_trace["track_b_vision_ms"] = _elapsed_ms(track_b_started_at)
            track_b_result = _adapt_result(track_b_result)
            extraction_trace["track_b"] = {"status": "success", "reason_code": None, "message": None}
            extraction_trace["engine"] = "track_b"
            extraction_trace["reason_code"] = "TRACK_A_FAILED_TRACK_B_FALLBACK"
            extraction_trace["result"] = copy.deepcopy(track_b_result)
            _finalize_timing()
            self.last_extraction_trace = copy.deepcopy(extraction_trace)
            if track_b_result:
                _print_success_summary(track_b_result)
            return track_b_result
        except Exception as e:
            logging.error(f"Track B (Vision 4.6v fallback) permanently failed: {e}")
            extraction_trace["track_b"] = {
                "status": "failed",
                "reason_code": "TRACK_B_FAILED",
                "message": str(e),
            }
            local_fallback_result = (
                self._try_extract_didi_invoice_from_pdf_text(pdf_path)
                if _allow_local_probe
                else None
            )
            if local_fallback_result:
                local_fallback_result = _adapt_result(local_fallback_result)
                extraction_trace["engine"] = "local_didi_pdf_fallback"
                extraction_trace["reason_code"] = "TRACK_A_TRACK_B_FAILED_LOCAL_DIDI_PDF_FALLBACK"
                extraction_trace["result"] = copy.deepcopy(local_fallback_result)
                _finalize_timing()
                self.last_extraction_trace = copy.deepcopy(extraction_trace)
                _print_success_summary(local_fallback_result)
                return local_fallback_result

            extraction_trace["reason_code"] = "EXTRACTOR_ALL_ENGINES_FAILED"
            _finalize_timing()
            self.last_extraction_trace = copy.deepcopy(extraction_trace)
            return None

    def load_processed_records(self):
        """加载已处理的去重记录"""
        if os.path.exists(self.processed_records_file):
            try:
                with open(self.processed_records_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception:
                return {}
        return {}

    def save_processed_records(self, records):
        """保存去重记录"""
        with open(self.processed_records_file, 'w', encoding='utf-8') as f:
            json.dump(records, f, ensure_ascii=False, indent=2)

    def is_duplicate(self, code, number, records):
        """3.3 Implement deduplication using 'Invoice Code + Invoice Number'"""
        # 有些行程单可能没有发票代码，只用发票号码来排重
        if not code and not number:
            return False
            
        key = f"{code}_{number}"
        return key in records

    def safe_filename(self, name):
        """清理文件名中的非法字符、多余空格和特殊标记"""
        if not name:
            return ""
        name = str(name).strip()
        # Remove common invalid path characters
        name = re.sub(r'[\\/:*?"<>|\r\n]', '_', name)
        # Squeeze spaces
        name = re.sub(r'\s+', ' ', name)
        return name

    def _has_minimum_archive_fields(self, invoice_info):
        """Only archive records that look like a real invoice after normalization."""
        if not invoice_info or not isinstance(invoice_info, dict):
            return False

        def _normalized_text(value):
            return str(value or "").strip()

        def _has_meaningful_date(value):
            text = _normalized_text(value)
            if not text or text in {"未知", "未知日期", "UnknownDate"}:
                return False
            digits = re.sub(r"\D", "", text)
            return len(digits) >= 8

        def _has_meaningful_seller(value):
            text = _normalized_text(value)
            if not text:
                return False
            normalized = text.lower()
            invalid_tokens = {
                "未知开票方",
                "unknownseller",
                "无法读取商户",
                "暂无抬头",
                "未知",
            }
            return normalized not in invalid_tokens

        def _has_positive_amount(value):
            text = _normalized_text(value).replace(",", "")
            match = re.search(r"-?\d+(?:\.\d+)?", text)
            if not match:
                return False
            try:
                return float(match.group(0)) > 0
            except ValueError:
                return False

        invoice_type = _normalized_text(invoice_info.get("Type", ""))
        date_value = invoice_info.get("Departure_Date") if invoice_type == "火车票" else invoice_info.get("Date")
        if invoice_type == "非目标公司发票":
            return _has_meaningful_date(date_value) and _has_positive_amount(invoice_info.get("Amount"))
        return (
            _has_meaningful_date(date_value)
            and _has_meaningful_seller(invoice_info.get("Seller"))
            and _has_positive_amount(invoice_info.get("Amount"))
        )

    def route_and_rename_file(self, pdf_path, invoice_info, custom_rules=None):
        """3.4 Implement the renaming and folder routing logic with Manual_Check rescuing"""
        import uuid

        route_trace = {
            "status": "not_started",
            "reason_code": None,
            "target_folder": None,
            "display_type": None,
            "candidate_filename": None,
            "final_filename": None,
            "final_path": None,
            "collision_resolved": False,
            "used_manual_check": False,
        }
        self.last_route_trace = copy.deepcopy(route_trace)
        
        def save_to_manual_check(reason_prefix):
            target_folder = MANUAL_REVIEW_FOLDER
            new_filename = f"{reason_prefix}_{os.path.basename(pdf_path)}"
            final_dir = os.path.join(self.output_dir, target_folder)
            os.makedirs(final_dir, exist_ok=True)
            
            final_path = os.path.join(final_dir, new_filename)
            original_new_filename = new_filename
            while os.path.exists(final_path):
                name, ext = os.path.splitext(original_new_filename)
                short_uuid = str(uuid.uuid4())[:4]
                new_filename = f"{name}_{short_uuid}{ext}"
                final_path = os.path.join(final_dir, new_filename)
                route_trace["collision_resolved"] = True
                
            try:
                shutil.copy2(pdf_path, final_path)
                logging.warning(f"File rescued to {MANUAL_REVIEW_FOLDER}: {final_path}")
                route_trace.update({
                    "status": "manual_check",
                    "reason_code": "ROUTE_TO_MANUAL_CHECK",
                    "target_folder": target_folder,
                    "display_type": reason_prefix,
                    "candidate_filename": original_new_filename,
                    "final_filename": new_filename,
                    "final_path": final_path,
                    "used_manual_check": True,
                })
                self.last_route_trace = copy.deepcopy(route_trace)
                return True, final_path
            except Exception as e:
                route_trace.update({
                    "status": "failed",
                    "reason_code": "MANUAL_CHECK_COPY_FAILED",
                    "target_folder": target_folder,
                    "display_type": reason_prefix,
                    "candidate_filename": original_new_filename,
                    "final_filename": new_filename,
                    "final_path": final_path,
                    "used_manual_check": True,
                    "error_message": str(e),
                })
                self.last_route_trace = copy.deepcopy(route_trace)
                return False, str(e)
                
        if not invoice_info or not isinstance(invoice_info, dict):
            logging.warning(f"No valid LLM info returned for {pdf_path}. Moving to {MANUAL_REVIEW_FOLDER}.")
            return save_to_manual_check("Unrecognized")

        if not self._has_minimum_archive_fields(invoice_info):
            logging.warning(f"Invoice info missing minimum archive fields for {pdf_path}. Moving to {MANUAL_REVIEW_FOLDER}.")
            route_trace["reason_code"] = "LOW_CONFIDENCE_INVOICE_FIELDS"
            self.last_route_trace = copy.deepcopy(route_trace)
            return save_to_manual_check("NeedsReview")
            
        inv_type = self.safe_filename(invoice_info.get("Type", "未知分类"))
        _, ext = os.path.splitext(pdf_path)
        
        if inv_type == "火车票":
            date = self.safe_filename(invoice_info.get("Departure_Date", invoice_info.get("Date", "UnknownDate")))
            dep_city = self.safe_filename(invoice_info.get("Departure_City", "未知起始"))
            dest_city = self.safe_filename(invoice_info.get("Destination_City", "未知终点"))
            new_filename = f"{date}-{dep_city}-{dest_city}-火车票{ext}"
        else:
            date = self.safe_filename(invoice_info.get("Date", "UnknownDate"))
            seller = self.safe_filename(invoice_info.get("Seller", "UnknownSeller"))
            amount = self.safe_filename(str(invoice_info.get("Amount", "0.00")))
            
            # 行程单/水单在文件名中保留类型标识，供 Phase 2 撮合使用
            if invoice_info.get("_is_itinerary"):
                display_type = f"{inv_type}行程单"
            elif invoice_info.get("_is_folio"):
                display_type = "住宿水单"
            else:
                display_type = inv_type
            new_filename = f"{date}_{display_type}_{amount}_{seller}{ext}"
        route_trace["display_type"] = display_type if inv_type != "火车票" else inv_type
            
        # Routing Logics (Use Type as folder, fallback to '其他')
        target_folder = inv_type if inv_type else "其他"
        
        # Apply custom rules if provided
        if custom_rules:
            for keyword, folder_name in custom_rules.items():
                if keyword in target_folder:
                    target_folder = folder_name
                    break
                    
        final_dir = os.path.join(self.output_dir, target_folder)
        os.makedirs(final_dir, exist_ok=True)
        route_trace["target_folder"] = target_folder
        route_trace["candidate_filename"] = new_filename
        
        final_path = os.path.join(final_dir, new_filename)
        
        # Handle filename collisions with UUID
        original_new_filename = new_filename
        while os.path.exists(final_path):
            name, f_ext = os.path.splitext(original_new_filename)
            short_uuid = str(uuid.uuid4())[:4]
            new_filename = f"{name}_{short_uuid}{f_ext}"
            final_path = os.path.join(final_dir, new_filename)
            route_trace["collision_resolved"] = True
            
        try:
            # Move and rename
            shutil.copy2(pdf_path, final_path)
            logging.info(f"Archived: {final_path}")
            print(f">>> [进度] 文件重命名归档完成: {new_filename}")
            route_trace.update({
                "status": "archived",
                "reason_code": None,
                "final_filename": new_filename,
                "final_path": final_path,
                "used_manual_check": False,
            })
            self.last_route_trace = copy.deepcopy(route_trace)
            
            # Since we removed `key` generation from here earlier in favor of app_api.py persistent state tracking,
            # we just return successfully.
            return True, final_path
        except Exception as e:
            logging.error(f"Failed to move file {pdf_path}: {e}")
            print(f">>> [错误] 文件重命名或移动失败，原因: {e}")
            route_trace.update({
                "status": "failed",
                "reason_code": "ARCHIVE_COPY_FAILED",
                "final_filename": new_filename,
                "final_path": final_path,
                "used_manual_check": False,
                "error_message": str(e),
            })
            self.last_route_trace = copy.deepcopy(route_trace)
            return False, str(e)
