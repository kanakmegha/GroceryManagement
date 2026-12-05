"""Privacy-aware PII detection and redaction for receipt OCR text and logs."""

from __future__ import annotations

import re

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_UPI_ID_RE = re.compile(
    r"\b[A-Za-z0-9._-]{2,}@(?:ok\w+|upi|ybl|ibl|axl|paytm|icici|hdfcbank|sbi|kotak|fbl)\b",
    re.IGNORECASE,
)
_PHONE_RE = re.compile(r"(?:(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3,5}\)?[\s.-]?)?\d{3,5}[\s.-]?\d{4,5})")
_STANDALONE_PHONE_RE = re.compile(r"(?:\+91[\s.-]?|\b0)?[6-9]\d{9}\b")
_ADDRESS_LABEL_RE = re.compile(
    r"^(?:deliver(?:y|ed)?\s+to|ship\s+to|billing\s+address|shipping\s+address|address)\s*[:\-]",
    re.IGNORECASE,
)
_NAME_LABEL_RE = re.compile(
    r"^(?:customer\s*name|customer|recipient|billed\s+to|buyer\s+name|name)\s*[:\-]\s*\S+",
    re.IGNORECASE,
)
_TXN_ID_RE = re.compile(
    r"\b(?:utr(?:\s*no)?|upi\s*ref(?:\s*no)?|txn\s*id|transaction\s*id|ref(?:erence)?\s*no|order\s*id|invoice\s*no)\s*[:.\-#\s]*[A-Za-z0-9\-]{6,36}\b",
    re.IGNORECASE,
)
_LOYALTY_OR_ACCOUNT_RE = re.compile(
    r"\b(?:loyalty\s*(?:id|no|number|#)|member(?:ship)?\s*(?:id|no|number|#)|clubcard|customer\s*(?:id|no)|account\s*(?:id|no)|cust\s*id)\s*[:.\-#\s]*[A-Za-z0-9\-]{4,32}\b",
    re.IGNORECASE,
)
_QR_BARCODE_RE = re.compile(
    r"\b(?:qr\s*code|barcode|upi://pay\?\S+|https?://\S+)\b",
    re.IGNORECASE,
)
_PINCODE_LINE_RE = re.compile(r"\b\d{6}\b")


def redact_pii_text(text: str) -> tuple[str, list[str]]:
    """Mask emails, phone numbers, and delivery address lines without touching product/price lines.

    Returns (redacted_text, list_of_redacted_categories).
    """
    if not text:
        return "", []

    redacted_types: set[str] = set()
    out_lines: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line
        lower = line.strip().lower()

        # Never mask lines that clearly carry monetary totals or item prices
        has_money = bool(re.search(r"(?:₹|rs\.?|inr|\$|€|£)\s*\d|\d+\.\d{2}\s*$", lower))

        if _EMAIL_RE.search(line):
            line = _EMAIL_RE.sub("[REDACTED_EMAIL]", line)
            redacted_types.add("email")

        if _UPI_ID_RE.search(line):
            line = _UPI_ID_RE.sub("[REDACTED_UPI]", line)
            redacted_types.add("upi_id")

        if _TXN_ID_RE.search(line):
            line = _TXN_ID_RE.sub("[REDACTED_TXN_ID]", line)
            redacted_types.add("transaction_id")

        if _LOYALTY_OR_ACCOUNT_RE.search(line):
            line = _LOYALTY_OR_ACCOUNT_RE.sub("[REDACTED_ACCOUNT_ID]", line)
            redacted_types.add("account_or_loyalty_id")

        if _QR_BARCODE_RE.search(line):
            line = _QR_BARCODE_RE.sub("[REDACTED_QR_OR_URL]", line)
            redacted_types.add("qr_or_barcode")

        if _NAME_LABEL_RE.match(lower) and not has_money:
            label = line.split(":", 1)[0] if ":" in line else "Name"
            line = f"{label}: [REDACTED_NAME]"
            redacted_types.add("name")
        elif _ADDRESS_LABEL_RE.match(lower) and not has_money:
            label = line.split(":", 1)[0] if ":" in line else "Address"
            line = f"{label}: [REDACTED_ADDRESS]"
            redacted_types.add("address")
        elif (
            not has_money
            and any(k in lower for k in ("phone", "mob:", "mobile", "tel:", "contact"))
            and _PHONE_RE.search(line)
        ):
            line = _PHONE_RE.sub("[REDACTED_PHONE]", line)
            redacted_types.add("phone")
        elif not has_money and _STANDALONE_PHONE_RE.search(line):
            line = _STANDALONE_PHONE_RE.sub("[REDACTED_PHONE]", line)
            redacted_types.add("phone")
        elif (
            not has_money
            and _PINCODE_LINE_RE.search(line)
            and any(
                k in lower
                for k in (
                    "road",
                    "street",
                    "lane",
                    "apt",
                    "flat",
                    "floor",
                    "sector",
                    "nagar",
                    "layout",
                    "cross",
                    "main",
                )
            )
        ):
            line = "[REDACTED_ADDRESS_LINE]"
            redacted_types.add("address")

        out_lines.append(line)

    return "\n".join(out_lines), sorted(redacted_types)
