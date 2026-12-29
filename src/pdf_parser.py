from __future__ import annotations

import io
import logging
import re
from typing import Any, Optional

import pdfplumber
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    ContentStream,
    NameObject,
    NumberObject,
    TextStringObject,
)

logger = logging.getLogger(__name__)

# ICICI Nov 2026+ statements obfuscate transaction amounts using embedded CFF
# /VartaSet* fonts (no /ToUnicode CMap) overlaid on an invisible `3 Tr` decoy layer.
_ICICI_VARTASET_MAPS: dict[str, dict[int, int]] = {
    # Verified against /VartaSet4 CFF charstrings: B..J -> 1..9, K -> 0.
    "vartaset4": str.maketrans("BCDEFGHIJK", "1234567890"),
}

_ICICI_SUMMARY_RE = re.compile(
    r"Previous\s+Balance\s+Purchases\s*/\s*Charges\s+Cash\s+Advances\s+Payments\s*/\s*Credits\s*\n"
    r"[^\n]*?([0-9,]+\.\d{2})\s+\D*([0-9,]+\.\d{2})\s+\D*([0-9,]+\.\d{2})\s+\D*([0-9,]+\.\d{2})",
    re.I,
)

_ICICI_TX_ROW_RE = re.compile(
    r"(\d{2}/\d{2}/\d{4})\s+\d{8,14}\s+(.+?)\s+"
    r"(?:-?\d+\s+)?([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})\s*(CR|DR)?\s*$",
    re.I,
)


class PDFDecryptionError(Exception):
    """Raised when none of the configured passwords can unlock an encrypted PDF."""


def find_pdf_password(pdf_bytes: bytes, candidate_passwords: list[str]) -> Optional[str]:
    """Return the password that unlocks pdf_bytes ('' if unencrypted), or raise PDFDecryptionError."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    if not reader.is_encrypted:
        return ""

    # Create a fresh PdfReader per attempt because pypdf 7.x mutates decryption state on failed attempts.
    for pwd in ["", *candidate_passwords]:
        try:
            r = PdfReader(io.BytesIO(pdf_bytes))
            res = r.decrypt(pwd)
            if res != 0:
                return pwd
        except Exception:
            continue

    raise PDFDecryptionError(
        "Unable to decrypt PDF with any configured password. "
        "Check `pdf_profile` / `pdf_passwords` in secrets/config.yaml."
    )


def decrypt_pdf_bytes(pdf_bytes: bytes, candidate_passwords: list[str]) -> bytes:
    """Return decrypted PDF bytes. If already unencrypted, returns input bytes unchanged."""
    pwd = find_pdf_password(pdf_bytes, candidate_passwords)
    if pwd == "":
        r = PdfReader(io.BytesIO(pdf_bytes))
        if not r.is_encrypted:
            return pdf_bytes

    reader = PdfReader(io.BytesIO(pdf_bytes))
    if reader.is_encrypted:
        reader.decrypt(pwd or "")

    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _has_vartaset_fonts(pdf_bytes: bytes, pwd: str) -> bool:
    """Return True if any page embeds an ICICI /VartaSet* obfuscation font."""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        if reader.is_encrypted:
            reader.decrypt(pwd or "")
        for pg in reader.pages:
            res = pg.get("/Resources") or {}
            if hasattr(res, "get_object"):
                res = res.get_object()
            fonts = res.get("/Font") or {}
            if hasattr(fonts, "get_object"):
                fonts = fonts.get_object()
            for fref in fonts.values():
                fobj = fref.get_object() if hasattr(fref, "get_object") else fref
                bf = str(fobj.get("/BaseFont", "")).lstrip("/")
                if bf.lower().startswith("vartaset"):
                    return True
    except Exception:
        return False
    return False


def _translate_pdf_string(obj: Any, table: dict[int, int]) -> TextStringObject:
    raw = obj.decode("latin1") if isinstance(obj, (bytes, bytearray)) else str(obj)
    return TextStringObject(raw.translate(table))


def _rewrite_icici_vartaset_pdf(
    pdf_bytes: bytes, pwd: str, decode_known: bool = True
) -> tuple[bytes, list[str]]:
    """Strip invisible `3 Tr` decoy text and optionally decode known /VartaSet* fonts.

    Returns (cleaned_pdf_bytes, unknown_vartaset_font_names).
    """
    reader = PdfReader(io.BytesIO(pdf_bytes))
    if reader.is_encrypted:
        reader.decrypt(pwd or "")

    writer = PdfWriter()
    unknown_sets: list[str] = []

    for pg in reader.pages:
        res = pg.get("/Resources") or {}
        if hasattr(res, "get_object"):
            res = res.get_object()
        fonts = res.get("/Font") or {}
        if hasattr(fonts, "get_object"):
            fonts = fonts.get_object()

        varta_fonts: dict[str, str] = {}
        fallback_font_key: Optional[str] = None

        for k, v in fonts.items():
            fobj = v.get_object() if hasattr(v, "get_object") else v
            bf = str(fobj.get("/BaseFont", "")).lstrip("/")
            bf_l = bf.lower()
            if bf_l.startswith("vartaset"):
                varta_fonts[str(k)] = bf_l
                if bf_l not in _ICICI_VARTASET_MAPS:
                    unknown_sets.append(bf)
            elif fallback_font_key is None and "mulish" in bf_l and "bold" not in bf_l:
                fallback_font_key = str(k)

        if fallback_font_key is None:
            for k, v in fonts.items():
                fobj = v.get_object() if hasattr(v, "get_object") else v
                bf_l = str(fobj.get("/BaseFont", "")).lstrip("/").lower()
                if (
                    not bf_l.startswith("vartaset")
                    and "wingding" not in bf_l
                    and "rupee" not in bf_l
                    and "allandnone" not in bf_l
                ):
                    fallback_font_key = str(k)
                    break

        if not varta_fonts:
            writer.add_page(pg)
            continue

        cs = ContentStream(pg.get_contents(), reader)
        stack: list[tuple[int, Optional[str], Any]] = []
        tr = 0
        cur_font: Optional[str] = None
        cur_size: Any = None
        new_ops = []

        for operands, operator in cs.operations:
            op = operator.decode("latin1") if isinstance(operator, bytes) else str(operator)
            if op == "q":
                stack.append((tr, cur_font, cur_size))
                new_ops.append((operands, operator))
            elif op == "Q":
                if stack:
                    tr, cur_font, cur_size = stack.pop()
                new_ops.append((operands, operator))
            elif op == "Tr":
                try:
                    tr = int(operands[0])
                except Exception:
                    tr = 0
                new_ops.append((operands, operator))
            elif op == "Tf":
                cur_font = str(operands[0])
                cur_size = operands[1]
                if (
                    decode_known
                    and cur_font in varta_fonts
                    and varta_fonts[cur_font] in _ICICI_VARTASET_MAPS
                    and fallback_font_key
                ):
                    new_ops.append(([NameObject(fallback_font_key), cur_size], operator))
                else:
                    new_ops.append((operands, operator))
            elif op in ("Tj", "TJ", "'", '"'):
                # Drop PDF rendering mode 3 (invisible) decoy layer completely
                if tr == 3:
                    continue
                if decode_known and cur_font in varta_fonts:
                    table = _ICICI_VARTASET_MAPS.get(varta_fonts[cur_font])
                    if table:
                        if op in ("Tj", "'"):
                            new_ops.append(([_translate_pdf_string(operands[0], table)], operator))
                            continue
                        if op == '"':
                            new_ops.append(
                                (
                                    [operands[0], operands[1], _translate_pdf_string(operands[2], table)],
                                    operator,
                                )
                            )
                            continue
                        if op == "TJ":
                            arr = ArrayObject()
                            for item in operands[0]:
                                if isinstance(item, (int, float, NumberObject)):
                                    arr.append(item)
                                else:
                                    arr.append(_translate_pdf_string(item, table))
                            new_ops.append(([arr], operator))
                            continue
                new_ops.append((operands, operator))
            else:
                new_ops.append((operands, operator))

        cs.operations = new_ops
        pg[NameObject("/Contents")] = cs
        writer.add_page(pg)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), unknown_sets


def _verify_icici_summary_crosscheck(text: str) -> bool:
    """Cross-check decoded ICICI transaction amounts against the plain-text Statement Summary."""
    m_sum = _ICICI_SUMMARY_RE.search(text)
    if not m_sum:
        return True
    printed_purchases = float(m_sum.group(2).replace(",", ""))
    printed_payments = float(m_sum.group(4).replace(",", ""))

    decoded_debits = 0.0
    decoded_credits = 0.0
    for line in text.splitlines():
        m = _ICICI_TX_ROW_RE.search(line)
        if not m:
            continue
        amt = float(m.group(3).replace(",", ""))
        crdr = (m.group(4) or "").upper()
        if crdr.startswith("C"):
            decoded_credits += amt
        else:
            decoded_debits += amt

    return (
        abs(decoded_debits - printed_purchases) <= 1.0
        and abs(decoded_credits - printed_payments) <= 1.0
    )


def _extract_pages_with_pdfplumber(
    pdf_bytes: bytes, pwd: str, filename: str
) -> list[str]:
    pages_text: list[str] = []
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes), password=pwd or "") as pdf:
            for page in pdf.pages:
                txt = page.extract_text(layout=True) or page.extract_text() or ""
                if txt.strip():
                    pages_text.append(txt)
    except Exception as exc:
        logger.warning("pdfplumber failed on %s (%s); falling back to pypdf", filename, exc)
    return pages_text


def extract_text_from_pdf(
    pdf_bytes: bytes,
    candidate_passwords: list[str],
    filename: str = "statement.pdf",
) -> str:
    """Unlock (if needed) and extract full text page-by-page using pdfplumber with pypdf fallback.

    For ICICI statements using /VartaSet* font obfuscation, strips the invisible `3 Tr` decoy
    layer, decodes known /VartaSet* glyphs, and cross-checks totals against the plain-text
    Statement Summary before accepting decoded amounts.
    """
    pwd = find_pdf_password(pdf_bytes, candidate_passwords)

    if _has_vartaset_fonts(pdf_bytes, pwd or ""):
        try:
            cleaned_bytes, unknown_sets = _rewrite_icici_vartaset_pdf(
                pdf_bytes, pwd or "", decode_known=True
            )
            cleaned_pages = _extract_pages_with_pdfplumber(cleaned_bytes, "", filename)
            candidate_text = "\n\n--- PAGE BREAK ---\n\n".join(cleaned_pages)
            if cleaned_pages and not unknown_sets and _verify_icici_summary_crosscheck(candidate_text):
                return candidate_text
            logger.warning(
                "ICICI /VartaSet* decode on %s failed verification (unknown=%s); "
                "falling back to visible-only text without glyph substitution.",
                filename,
                unknown_sets,
            )
            visible_bytes, _ = _rewrite_icici_vartaset_pdf(
                pdf_bytes, pwd or "", decode_known=False
            )
            visible_pages = _extract_pages_with_pdfplumber(visible_bytes, "", filename)
            if visible_pages:
                return "\n\n--- PAGE BREAK ---\n\n".join(visible_pages)
        except Exception as exc:
            logger.warning("ICICI /VartaSet* handling failed on %s (%s); using standard extraction", filename, exc)

    pages_text = _extract_pages_with_pdfplumber(pdf_bytes, pwd or "", filename)

    if not pages_text:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        if reader.is_encrypted:
            reader.decrypt(pwd or "")
        for page in reader.pages:
            txt = page.extract_text() or ""
            if txt.strip():
                pages_text.append(txt)

    return "\n\n--- PAGE BREAK ---\n\n".join(pages_text)


def detect_bank_key(
    sender: str,
    subject: str,
    body: str,
    banks_config: dict,
) -> tuple[str, str]:
    """Identify (bank_key, display_name) from email metadata & content."""
    sender_l = (sender or "").lower()
    haystack = f"{sender} {subject} {body[:2000]}".lower()
    banks = banks_config.get("banks", {})

    # 1. Exact sender domain match (most reliable)
    for key, info in banks.items():
        for dom in info.get("sender_domains", []):
            if dom.lower() in sender_l:
                return key, info.get("display_name", key.upper())

    # 2. Keyword match in subject/body
    for key, info in banks.items():
        for kw in info.get("keywords", []):
            if kw.lower() in haystack:
                return key, info.get("display_name", key.upper())

    return "unknown", "Unknown Bank"
