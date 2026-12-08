"""铁路电子客票的本地解析。

优先读取 PDF 内嵌的财政部 XBRL 凭证（rai 分类标准）。没有内嵌凭证时，才按票面
版式锚点解析。任何字段缺失、超出已知业务范围或彼此矛盾，都返回 None，交给模型识别。
"""

import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal, InvalidOperation

VOUCHER_TYPE = "电子发票（铁路电子客票）"
KNOWN_BUSINESS_TYPES = frozenset({"售", "退"})
# 有值时说明是改签或部分退款，本地没有样本，交给模型。
UNSUPPORTED_WHEN_PRESENT = (
    "AmountRefunded",
    "FareOfOriginalRailwayTicket",
    "DepartureStationOfOriginalRailwayTicket",
    "DestinationStationOfOriginalRailwayTicket",
)
SELLER = "中国铁路"
DOCUMENT_TYPE = "火车票"

_XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
_MAX_XML_BYTES = 256 * 1024
_STATION_SPAN = re.compile(r"[一-鿿]{1,10}站")
_DATE_SPAN = re.compile(r"(20\d{2})年(\d{2})月(\d{2})日")
_INVOICE_NUMBER = re.compile(r"发票号码[:：]\s*(\d{20})")
_YUAN_AMOUNT = re.compile(r"[¥￥]\s*(\d+\.\d{2})")
_FARE_LABELS = ("票价", "退票费")
_PURCHASER = re.compile(r"([^\n:：]+)\n统一社会信用代码")


def parse_rail_ticket(doc, text):
    """doc 是已打开的 PyMuPDF 文档，text 是它的文本层全文。"""
    if VOUCHER_TYPE not in _nfc(text):
        return None
    xml_bytes = _embedded_rail_xbrl(doc)
    if xml_bytes is not None:
        fields = fields_from_xbrl(xml_bytes)
    else:
        fields = fields_from_layout(doc, text)
    if fields is None or not _agrees_with_text_layer(fields, doc, text):
        return None
    return {
        "is_invoice": True,
        "Date": fields["travel_date"],
        "Purchaser": fields["purchaser"],
        "Seller": SELLER,
        "Amount": fields["fare"],
        "InvoiceCode": "",
        "InvoiceNumber": fields["number"],
        "Type": DOCUMENT_TYPE,
        "category": DOCUMENT_TYPE,
        "Departure_Date": fields["travel_date"],
        "Departure_City": fields["departure"],
        "Destination_City": fields["destination"],
    }


def fields_from_xbrl(xml_bytes):
    if len(xml_bytes) > _MAX_XML_BYTES or b"<!DOCTYPE" in xml_bytes or b"<!ENTITY" in xml_bytes:
        return None
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return None
    values = {}
    for element in root.iter():
        name = str(element.tag).rsplit("}", 1)[-1]
        if element.get(_XSI_NIL) == "true":
            values.setdefault(name, "")
        else:
            values.setdefault(name, (element.text or "").strip())

    if values.get("TypeOfVoucher") != VOUCHER_TYPE:
        return None
    if values.get("TypeOfBusiness") not in KNOWN_BUSINESS_TYPES:
        return None
    if any(values.get(name) for name in UNSUPPORTED_WHEN_PRESENT):
        return None
    fare = _decimal(values.get("Fare"))
    excluding_tax = _decimal(values.get("TotalAmountExcludingTax"))
    tax = _decimal(values.get("TaxAmount"))
    if fare is None or excluding_tax is None or tax is None:
        return None
    if fare <= 0 or fare != excluding_tax + tax:
        return None
    fields = {
        "number": values.get("ElectronicInvoiceRailwayETicketNumber", ""),
        "travel_date": _iso_to_yyyymmdd(values.get("TravelDate", "")),
        "departure": _station(values.get("DepartureStation", "")),
        "destination": _station(values.get("DestinationStation", "")),
        "fare": f"{fare:.2f}",
        "purchaser": values.get("NameOfPurchaser", ""),
    }
    return fields if _complete(fields) else None


def fields_from_layout(doc, text):
    """票面版式锚点：字段标签、独占一行的乘车日期，以及左出发、右到达的站名位置。"""
    if len(doc) != 1:
        return None
    normalized = _nfc(text)
    numbers = set(_INVOICE_NUMBER.findall(normalized))
    amounts = set(_YUAN_AMOUNT.findall(normalized))
    purchasers = {match.strip() for match in _PURCHASER.findall(normalized)}
    purchasers = {name.replace("购买方名称", "").strip() for name in purchasers} - {""}
    if len(numbers) != 1 or len(amounts) != 1 or len(purchasers) != 1:
        return None
    if not any(label in normalized for label in _FARE_LABELS):
        return None

    stations = [(box, value) for box, value in _page_lines(doc) if _STATION_SPAN.fullmatch(value)]
    travel_dates = _printed_travel_dates(doc)
    if len(stations) != 2 or len(travel_dates) != 1:
        return None
    (left_box, left), (right_box, right) = sorted(stations, key=lambda item: item[0][0])
    same_row = abs((left_box[1] + left_box[3]) - (right_box[1] + right_box[3])) / 2 < 10
    if not same_row or left == right:
        return None
    fare = _decimal(amounts.pop())
    fields = {
        "number": numbers.pop(),
        "travel_date": travel_dates.pop(),
        "departure": left,
        "destination": right,
        "fare": f"{fare:.2f}" if fare and fare > 0 else "",
        "purchaser": purchasers.pop(),
    }
    return fields if _complete(fields) else None


def _embedded_rail_xbrl(doc):
    for index in range(doc.embfile_count()):
        name = str(doc.embfile_info(index).get("filename", "")).lower()
        if name.endswith(".xml"):
            return doc.embfile_get(index)
    return None


def _page_lines(doc):
    for block in doc[0].get_text("dict").get("blocks", []):
        for line in block.get("lines", []):
            value = _nfc("".join(span.get("text", "") for span in line.get("spans", [])))
            yield line["bbox"], re.sub(r"\s+", "", value)


def _printed_travel_dates(doc):
    """乘车日期在票面上独占一行；开票日期带标签，不会被算进来。"""
    return {
        "".join(date.groups())
        for date in (_DATE_SPAN.fullmatch(value) for _box, value in _page_lines(doc))
        if date
    }


def _agrees_with_text_layer(fields, doc, text):
    compact = re.sub(r"\s+", "", _nfc(text))
    return (
        fields["number"] in compact
        and any(f"{symbol}{fields['fare']}" in compact for symbol in ("¥", "￥"))
        and _printed_travel_dates(doc) == {fields["travel_date"]}
    )


def _complete(fields):
    return (
        re.fullmatch(r"\d{20}", fields["number"] or "") is not None
        and _valid_yyyymmdd(fields["travel_date"])
        and all(fields[key] for key in ("departure", "destination", "fare", "purchaser"))
    )


def _station(name):
    name = str(name or "").strip()
    return name if not name or name.endswith("站") else f"{name}站"


def _decimal(value):
    try:
        return Decimal(str(value or "").strip())
    except InvalidOperation:
        return None


def _iso_to_yyyymmdd(value):
    return re.sub(r"\D", "", str(value or ""))[:8]


def _valid_yyyymmdd(value):
    if not re.fullmatch(r"\d{8}", value or ""):
        return False
    try:
        datetime.strptime(value or "", "%Y%m%d")
    except ValueError:
        return False
    return True


def _nfc(value):
    return unicodedata.normalize("NFC", str(value or "")).replace("\xa0", " ")
