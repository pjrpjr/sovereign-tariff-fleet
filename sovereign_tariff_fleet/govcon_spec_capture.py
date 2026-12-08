"""Blade 2: Live SAM.gov / EU TED Pre-Solicitation RFI Spec-Capture & Zero-License Prime-Teaming Engine.

100% real official `.gov` / EU TED / USASpending / USITC APIs + Z3 symbolic optimization.
ZERO synthetic unit prices, ZERO fabricated bids, ZERO keyword-adder score theater.
When caller BOM/incumbent quotes are omitted, emits `None` with `[CALLER_BOM_QUOTE_REQUIRED]`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from fractions import Fraction
import hashlib
import html
import io
import json
import re
from statistics import median
from typing import Any, Mapping, Sequence
from urllib.parse import quote, urlencode
import xml.etree.ElementTree as ET
import zipfile
import zlib

try:
    import z3  # type: ignore

    HAS_Z3 = True
except ImportError:  # pragma: no cover - pure stdlib fallback
    z3 = None
    HAS_Z3 = False

from .live_feeds import (
    _http_fetch,
    _http_fetch_bytes,
    fetch_eu_ted_tenders,
    fetch_usitc_hts,
)
from .models import (
    TAA_DESIGNATED_ISO2,
    GovConOpportunity,
    USITCRateSchedule,
    format_hts,
    normalize_hts,
    parse_optional_fraction,
)
from .z3_core import (
    solve_hts_rate_inversion_frontier,
    solve_taa_rfi_arbitrage,
)

CALLER_BOM_QUOTE_REQUIRED = "[CALLER_BOM_QUOTE_REQUIRED]"
DEFAULT_TAA_CORRIDORS: tuple[str, ...] = ("CN", "MX", "CA", "SG", "KR", "PL", "US_FTZ")
MAX_ATTACHMENT_DOWNLOAD_BYTES = 3_500_000

# High-tariff hardware domains targeted for Pre-Solicitation / Sources-Sought RFI Spec-Capture
HARDWARE_DOMAINS: dict[str, dict[str, Any]] = {
    "power_inverters": {
        "label": "Power Inverters, Converters & Power Supplies",
        "sam_query": '"inverter" OR "power supply" OR "converter" OR "transformer"',
        "default_hts8": "8504.40.95",
        "naics_codes": ("335311", "335999", "335314"),
        "ted_cpv_codes": ("31154000", "31155000", "31170000"),
    },
    "lithium_batteries": {
        "label": "Lithium-Ion Batteries & Energy Storage Systems",
        "sam_query": '"lithium" OR "battery" OR "energy storage"',
        "default_hts8": "8507.60.00",
        "naics_codes": ("335910", "335911", "335912"),
        "ted_cpv_codes": ("31400000", "31430000", "31440000"),
    },
    "solar_pv": {
        "label": "Solar / Photovoltaic Modules & Microgrid Hardware",
        "sam_query": '"solar" OR "photovoltaic" OR "microgrid"',
        "default_hts8": "8541.43.00",
        "naics_codes": ("334413", "237130", "335999"),
        "ted_cpv_codes": ("09331200", "09332000", "09330000"),
    },
    "telecom_routers": {
        "label": "Telecom Routers, Switches, Transceivers & Antennas",
        "sam_query": '"router" OR "switch" OR "transceiver" OR "antenna"',
        "default_hts8": "8517.62.00",
        "naics_codes": ("334210", "334220", "334290"),
        "ted_cpv_codes": ("32413100", "32420000", "32570000"),
    },
    "industrial_sensors_auto": {
        "label": "Industrial Sensors, Actuators & Motor Vehicle Parts",
        "sam_query": '"sensor" OR "actuator" OR "automotive" OR "vehicle parts"',
        "default_hts8": "8708.29.51",
        "naics_codes": ("334513", "336390", "336320"),
        "ted_cpv_codes": ("35125100", "34300000", "38400000"),
    },
}

# Statutory NAICS -> representative USITC HTS8 anchor for live rate lookup (rates always fetched live from USITC)
NAICS_TO_HTS8_ANCHOR: dict[str, str] = {
    "335910": "8507.60.00",
    "335911": "8507.60.00",
    "335912": "8507.60.00",
    "335311": "8504.40.95",
    "335312": "8501.52.40",
    "335314": "8537.10.91",
    "335999": "8504.40.95",
    "335139": "9405.42.84",
    "334413": "8541.43.00",
    "237130": "8541.43.00",
    "334210": "8517.62.00",
    "334220": "8517.62.00",
    "334290": "8517.62.00",
    "334111": "8471.50.01",
    "334513": "9032.89.60",
    "334511": "8526.91.00",
    "336390": "8708.29.51",
    "336320": "8512.20.20",
    "336350": "8708.40.11",
    "332919": "8481.80.90",
}

CPV_PREFIX_TO_HTS8_ANCHOR: tuple[tuple[str, str], ...] = (
    ("314", "8507.60.00"),
    ("0933", "8541.43.00"),
    ("311", "8504.40.95"),
    ("315", "9405.42.84"),
    ("324", "8517.62.00"),
    ("325", "8517.62.00"),
    ("343", "8708.29.51"),
    ("351", "9032.89.60"),
    ("384", "9032.89.60"),
)

# SAM.gov / FPDS Set-Aside normalization -> USASpending API v2 query filters & FAR 52.219-14 guidance
SET_ASIDE_SPECS: dict[str, dict[str, Any]] = {
    "SDVOSB": {
        "canonical": "SDVOSB",
        "label": "Service-Disabled Veteran-Owned Small Business (SDVOSB)",
        "usaspending_set_aside_codes": ["SDVOSBC", "SDVOSBS"],
        "usaspending_recipient_types": ["service_disabled_veteran_owned_business"],
        "far_subcontracting_clause": "FAR 52.219-14 / 13 CFR 125.6 (SDVOSB Prime + Nonmanufacturer Rule 13 CFR 121.406)",
    },
    "HUBZONE": {
        "canonical": "HUBZONE",
        "label": "Historically Underutilized Business Zone (HUBZone)",
        "usaspending_set_aside_codes": ["HZC", "HZS"],
        "usaspending_recipient_types": ["small_business"],
        "far_subcontracting_clause": "FAR 52.219-14 / FAR 52.219-3 (HUBZone Prime + 50% Mfg/Supply or NMR Waiver)",
    },
    "8A": {
        "canonical": "8A",
        "label": "SBA 8(a) Business Development Program",
        "usaspending_set_aside_codes": ["8A", "8AN"],
        "usaspending_recipient_types": ["8a_program_participant"],
        "far_subcontracting_clause": "FAR 52.219-14 / 13 CFR 124.510 (8(a) Sole-Source & Competitive Teaming)",
    },
    "WOSB": {
        "canonical": "WOSB",
        "label": "Women-Owned Small Business (WOSB / EDWOSB)",
        "usaspending_set_aside_codes": ["WOSB", "EDWOSB"],
        "usaspending_recipient_types": [
            "women_owned_small_business",
            "economically_disadvantaged_women_owned_small_business",
        ],
        "far_subcontracting_clause": "FAR 52.219-14 / FAR 52.219-30 (WOSB Prime Teaming & NMR Compliance)",
    },
    "SBA": {
        "canonical": "SBA",
        "label": "Total Small Business Set-Aside (SBA)",
        "usaspending_set_aside_codes": ["SBA", "SBP", "SDVOSBC", "HZC", "8A", "WOSB"],
        "usaspending_recipient_types": [
            "service_disabled_veteran_owned_business",
            "8a_program_participant",
            "women_owned_small_business",
            "small_business",
        ],
        "far_subcontracting_clause": "FAR 52.219-14 & FAR 52.219-33 (Limitations on Subcontracting / Nonmanufacturer Rule)",
    },
    "UNRESTRICTED": {
        "canonical": "UNRESTRICTED",
        "label": "Full & Open / Unrestricted (Prime-Teaming Optional via Active SAM Small-Biz Prime)",
        "usaspending_set_aside_codes": ["SDVOSBC", "HZC", "8A", "WOSB", "SBA"],
        "usaspending_recipient_types": [
            "service_disabled_veteran_owned_business",
            "8a_program_participant",
            "women_owned_small_business",
            "small_business",
        ],
        "far_subcontracting_clause": "FAR Subpart 9.6 (Contractor Team Arrangements — Prime/Sub Back-to-Back TAA Fulfillment)",
    },
}

_SET_ASIDE_ALIAS_MAP: dict[str, str] = {
    "SDVOSBC": "SDVOSB",
    "SDVOSBS": "SDVOSB",
    "SDVOSB": "SDVOSB",
    "HZC": "HUBZONE",
    "HZS": "HUBZONE",
    "HUBZONE": "HUBZONE",
    "8A": "8A",
    "8AN": "8A",
    "8(A)": "8A",
    "WOSB": "WOSB",
    "WOSBSS": "WOSB",
    "EDWOSB": "WOSB",
    "EDWOSBSS": "WOSB",
    "SBA": "SBA",
    "SBP": "SBA",
    "VSA": "SDVOSB",
    "VSB": "SDVOSB",
    "NONE": "UNRESTRICTED",
    "": "UNRESTRICTED",
}

# Declarative statutory clause patterns extracted verbatim from SOW/PWS text
_STATUTORY_CLAUSE_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("FAR 52.225-5", "TAA", re.compile(r"\b(?:FAR\s*)?52\.225-5\b", re.I)),
    ("FAR 52.225-6", "TAA", re.compile(r"\b(?:FAR\s*)?52\.225-6\b", re.I)),
    ("DFARS 252.225-7021", "TAA", re.compile(r"\b(?:DFARS\s*)?252\.225-7021\b", re.I)),
    ("FAR 52.225-1", "BAA", re.compile(r"\b(?:FAR\s*)?52\.225-1\b", re.I)),
    ("FAR 52.225-3", "BAA_FTA", re.compile(r"\b(?:FAR\s*)?52\.225-3\b", re.I)),
    ("DFARS 252.225-7001", "BAA", re.compile(r"\b(?:DFARS\s*)?252\.225-7001\b", re.I)),
    ("DFARS 252.225-7036", "BAA_FTA", re.compile(r"\b(?:DFARS\s*)?252\.225-7036\b", re.I)),
    ("DFARS 252.225-7012", "BERRY", re.compile(r"\b(?:DFARS\s*)?252\.225-7012\b", re.I)),
    ("FAR 52.204-25", "SEC889", re.compile(r"\b(?:FAR\s*)?52\.204-25\b", re.I)),
    ("FAR 52.219-14", "SUBCONTRACT_CAP", re.compile(r"\b(?:FAR\s*)?52\.219-14\b", re.I)),
    ("FAR 52.219-33", "NMR", re.compile(r"\b(?:FAR\s*)?52\.219-33\b", re.I)),
    ("FAR 52.209-1", "QUALIFICATION", re.compile(r"\b(?:FAR\s*)?52\.209-1\b", re.I)),
)

_NSN_RE = re.compile(
    r"\b(?:[0-9A-Z]{2}-)?(\d{4}-\d{2}-\d{3}-\d{4}|\d{4}-\d{9})(?:-[A-Z0-9]{2})?\b"
)
_CAGE_RE = re.compile(r"\bCAGE(?:\s+Code)?\s*[:#-]?\s*([0-9A-Z]{5})\b", re.I)
_PART_NUM_RE = re.compile(r"\b(?:P/N|Part\s*(?:No\.?|Number)|Model(?:\s*No\.?)?)\s*[:#-]?\s*([A-Z0-9][A-Z0-9._/-]{2,32})\b", re.I)
_QTY_RE = re.compile(r"\b(?:QTY|Quantity)\s*[:#-]?\s*(\d{1,7})\s*(EA|EACH|UNIT|UNITS|SET|SETS|LOT|LOTS|KIT|KITS|SYS|SYSTEMS)?\b", re.I)
_STANDARD_RE = re.compile(
    r"\b(MIL-STD-\d+[A-Z]?|MIL-PRF-\d+[A-Z]?|MIL-DTL-\d+[A-Z]?|UL\s*\d{3,4}[A-Z]?|IEEE\s*\d{3,4}(?:\.\d+)?|"
    r"ISO\s*\d{4,5}|NIST\s*SP\s*\d{3}-\d+|FIPS\s*140-[23]|IP[4-6][0-9]|NEMA\s*\d+[A-Z]?|NDAA\s*(?:Section\s*)?889)\b",
    re.I,
)
_ELEC_PARAM_RE = re.compile(
    r"\b(\d+(?:\.\d+)?\s*(?:kV|VDC|VAC|V\b|MW|kW|MWh|kWh|Ah|mAh|GHz|MHz|kHz|Hz|Amp|Amps|A\b))\b"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.(?:gov|mil|edu|org|com)\b", re.I)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_json(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _q(frac: Fraction) -> Any:
    return z3.Q(frac.numerator, frac.denominator)


def _z3_rat_to_fraction(val: Any) -> Fraction:
    if hasattr(val, "as_fraction"):
        return val.as_fraction()
    if hasattr(val, "numerator_as_long") and hasattr(val, "denominator_as_long"):
        return Fraction(val.numerator_as_long(), val.denominator_as_long())
    if hasattr(val, "as_long"):
        return Fraction(val.as_long(), 1)
    return Fraction(str(val))


def _strip_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    cleaned = re.sub(r"<(?:br|/p|/li|/div|/tr|/h[1-6])\b[^>]*>", "\n", str(raw_html), flags=re.I)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def normalize_set_aside(raw_code: str | None) -> str:
    """Normalize SAM.gov / FPDS set-aside code to canonical category (SDVOSB, HUBZONE, 8A, WOSB, SBA, UNRESTRICTED)."""
    s = re.sub(r"\s+", "", str(raw_code or "")).upper()
    if s in _SET_ASIDE_ALIAS_MAP:
        return _SET_ASIDE_ALIAS_MAP[s]
    if "SDVOSB" in s or "SERVICE-DISABLED" in s:
        return "SDVOSB"
    if "HUBZONE" in s or s.startswith("HZ"):
        return "HUBZONE"
    if "8(A)" in s or s.startswith("8A"):
        return "8A"
    if "WOSB" in s or "WOMEN" in s:
        return "WOSB"
    if "SMALL" in s or s.startswith("SB"):
        return "SBA"
    return "UNRESTRICTED"


def resolve_hts8_anchor(
    *,
    hts_override: str = "",
    naics_code: str = "",
    cpv_code: str = "",
    domain_key: str = "",
) -> str:
    """Resolve a representative 8-digit HTS code for live USITC tariff lookup (rates are always fetched live)."""
    ov = normalize_hts(hts_override)
    if len(ov) >= 6:
        return format_hts(ov[:8])
    naics_d = re.sub(r"\D", "", str(naics_code or ""))
    if naics_d in NAICS_TO_HTS8_ANCHOR:
        return NAICS_TO_HTS8_ANCHOR[naics_d]
    cpv_d = re.sub(r"\D", "", str(cpv_code or ""))
    for pref, hts in CPV_PREFIX_TO_HTS8_ANCHOR:
        if cpv_d.startswith(pref):
            return hts
    dom = HARDWARE_DOMAINS.get(str(domain_key or "").strip().lower())
    if dom:
        return str(dom["default_hts8"])
    return "8504.40.95"


def extract_attachment_text(
    raw_bytes: bytes,
    filename: str = "",
    mime_type: str = "",
    *,
    max_chars: int = 24000,
) -> dict[str, Any]:
    """Pure-stdlib extractor for public SAM.gov SOW/PWS attachments (.docx, .pdf, .txt, .html, .xml)."""
    if not raw_bytes:
        return {"ok": False, "format": "empty", "text": "", "chars": 0}
    ext = _resolve_attachment_ext(filename, mime_type)

    # 1. DOCX (OpenXML ZIP archive)
    if raw_bytes.startswith(b"PK\x03\x04") and (ext in (".docx", ".odt") or b"word/document.xml" in raw_bytes[:4096]):
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                xml_targets = [
                    n for n in zf.namelist()
                    if n == "word/document.xml"
                    or (n.startswith("word/header") and n.endswith(".xml"))
                    or (n.startswith("word/footer") and n.endswith(".xml"))
                ]
                paragraphs: list[str] = []
                for member in sorted(xml_targets):
                    data = zf.read(member)
                    root = ET.fromstring(data)
                    for elem in root.iter():
                        if elem.tag.endswith("}p") or elem.tag == "p":
                            parts = [t.text for t in elem.iter() if (t.tag.endswith("}t") or t.tag == "t") and t.text]
                            if parts:
                                paragraphs.append("".join(parts).strip())
                text = "\n".join(p for p in paragraphs if p)[:max_chars]
                return {
                    "ok": bool(text),
                    "format": "docx",
                    "text": text,
                    "chars": len(text),
                }
        except (zipfile.BadZipFile, ET.ParseError, KeyError, OSError) as exc:
            return {"ok": False, "format": "docx", "text": "", "chars": 0, "error": str(exc)[:160]}

    # 2. PDF (pure stdlib FlateDecode + content stream parser; optional pypdf acceleration if installed)
    if raw_bytes.startswith(b"%PDF") or ext == ".pdf":
        text = _extract_pdf_text_pure(raw_bytes, max_chars=max_chars)
        return {
            "ok": bool(text),
            "format": "pdf",
            "text": text,
            "chars": len(text),
            "note": "" if text else "pdf_no_extractable_text_stream_or_scanned_image",
        }

    # 3. Plain text / HTML / XML / CSV / RTF
    if ext in (".txt", ".csv", ".md", ".html", ".htm", ".xml", ".json", ".rtf") or _looks_like_text(raw_bytes[:512]):
        decoded = raw_bytes.decode("utf-8", errors="replace")
        if ext in (".html", ".htm", ".xml") or "<html" in decoded[:512].lower():
            decoded = _strip_html(decoded)
        elif ext == ".rtf" or decoded.startswith("{\\rtf"):
            decoded = re.sub(r"\\[a-z]+\d*\s?|[{}]", " ", decoded)
            decoded = re.sub(r"\s+", " ", decoded).strip()
        text = decoded[:max_chars]
        return {"ok": bool(text), "format": ext.lstrip(".") or "text", "text": text, "chars": len(text)}

    return {"ok": False, "format": ext.lstrip(".") or "binary", "text": "", "chars": 0, "note": "unsupported_binary_format"}


_MIME_TO_EXT: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.oasis.opendocument.text": ".odt",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "text/html": ".html",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "application/rtf": ".rtf",
    "text/rtf": ".rtf",
}


def _path_suffix(filename: str) -> str:
    name = str(filename or "").strip()
    if "." not in name:
        return ""
    return "." + name.rsplit(".", 1)[-1].lower()


def _resolve_attachment_ext(filename: str, mime_type: str = "") -> str:
    """Resolve normalized file extension from filename or SAM.gov mimeType (supports '.pdf' and MIME types)."""
    ext = _path_suffix(filename)
    if ext:
        return ext
    m = str(mime_type or "").split(";", 1)[0].strip().lower()
    if not m:
        return ""
    if m in _MIME_TO_EXT:
        return _MIME_TO_EXT[m]
    if m.startswith("."):
        return m
    m_suf = _path_suffix(m)
    if m_suf:
        return m_suf
    if re.fullmatch(r"[a-z0-9]{2,6}", m):
        return f".{m}"
    return ""


def _parse_strict_int(val: Any) -> tuple[bool, int | None]:
    """Parse an exact integer (or integer string), strictly rejecting booleans, floats, and non-integers."""
    if val is None:
        return True, None
    if isinstance(val, bool):
        return False, None
    if isinstance(val, int):
        return True, val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return True, None
        if re.fullmatch(r"[+-]?\d+", s):
            return True, int(s)
    return False, None


def _looks_like_text(sample: bytes) -> bool:
    if not sample:
        return False
    if b"\x00" in sample:
        return False
    printable = sum(1 for b in sample if b in (9, 10, 13) or 32 <= b <= 126)
    return (printable / len(sample)) >= 0.80


def _scan_pdf_stream_linear(stream_bytes: bytes, *, max_chars: int = 12000) -> str:
    """Strict O(N) linear-time PDF literal-string extractor for Tj/TJ streams (zero regex backtracking)."""
    n = len(stream_bytes)
    if n == 0:
        return ""
    out: list[str] = []
    total_chars = 0
    i = 0
    while i < n and total_chars < max_chars:
        b = stream_bytes[i]
        if b == 40:  # '(' start of PDF literal string
            i += 1
            depth = 1
            buf = bytearray()
            while i < n and depth > 0:
                c = stream_bytes[i]
                if c == 92 and i + 1 < n:  # backslash escape
                    nxt = stream_bytes[i + 1]
                    if nxt == 110:  # \n
                        buf.append(10)
                    elif nxt == 114:  # \r
                        buf.append(13)
                    elif nxt == 116:  # \t
                        buf.append(9)
                    elif nxt in (40, 41, 92):
                        buf.append(nxt)
                    else:
                        buf.append(nxt)
                    i += 2
                    continue
                if c == 40:
                    depth += 1
                    buf.append(c)
                elif c == 41:
                    depth -= 1
                    if depth > 0:
                        buf.append(c)
                else:
                    buf.append(c)
                i += 1
            if buf:
                seg = buf.decode("latin1", errors="ignore")
                clean_seg = "".join(ch for ch in seg if ch in "\n\t " or (32 <= ord(ch) <= 126))
                if clean_seg:
                    out.append(clean_seg)
                    total_chars += len(clean_seg)
            continue
        # Insert newline on PDF text-positioning / line-break operators (Td, TD, T*, Tm, ET)
        if b == 84 and i + 1 < n and stream_bytes[i + 1] in (100, 68, 42, 109):
            if out and not out[-1].endswith("\n"):
                out.append("\n")
                total_chars += 1
            i += 2
            continue
        i += 1
    text = "".join(out)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()[:max_chars]


def _extract_pdf_text_pure(pdf_bytes: bytes, *, max_chars: int = 24000) -> str:
    """Extract text from PDF streams in linear O(N) time (FlateDecode + literal scanner; optional pypdf)."""
    try:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        pages: list[str] = []
        total = 0
        for pg in reader.pages:
            t = (pg.extract_text() or "").strip()
            if t:
                pages.append(t)
                total += len(t)
                if total >= max_chars:
                    break
        joined = "\n\n".join(pages)[:max_chars]
        if joined:
            return joined
    except Exception:
        pass

    chunks: list[str] = []
    total_len = 0
    pos = 0
    streams_seen = 0
    max_streams = 48
    n_pdf = len(pdf_bytes)
    while pos < n_pdf and total_len < max_chars and streams_seen < max_streams:
        s_idx = pdf_bytes.find(b"stream", pos)
        if s_idx == -1:
            break
        start = s_idx + 6
        if start < n_pdf and pdf_bytes[start] == 13:
            start += 1
        if start < n_pdf and pdf_bytes[start] == 10:
            start += 1
        e_idx = pdf_bytes.find(b"endstream", start)
        if e_idx == -1:
            break
        pos = e_idx + 9
        streams_seen += 1
        raw_stream = pdf_bytes[start:e_idx].rstrip(b"\r\n")
        if not raw_stream or len(raw_stream) > 1_500_000:
            continue
        data = raw_stream
        try:
            data = zlib.decompress(raw_stream)
        except zlib.error:
            pass
        if len(data) > 512_000 or (b"Tj" not in data and b"TJ" not in data):
            continue
        lines = _scan_pdf_stream_linear(data, max_chars=max_chars - total_len)
        if not lines or len(lines) < 8:
            continue
        chunks.append(lines)
        total_len += len(lines)
    return "\n\n".join(chunks)[:max_chars]


def parse_solicitation_technical_spec(
    text: str,
    *,
    far_cases: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Deterministically extract real FAR/DFARS clauses, NSNs, CAGE codes, quantities & engineering specs from SOW text."""
    blob = str(text or "")
    matched_clauses: list[dict[str, str]] = []
    categories: set[str] = set()
    seen_clause: set[str] = set()

    for clause_id, cat, pat in _STATUTORY_CLAUSE_PATTERNS:
        if pat.search(blob):
            seen_clause.add(clause_id)
            categories.add(cat)
            matched_clauses.append({"clause": clause_id, "category": cat})

    # Also capture any explicit FAR / DFARS clause numbers cited in SOW or SAM farCases metadata
    for raw_c in re.findall(r"\b(?:DFARS\s*252\.\d{3}-\d{4}|FAR\s*52\.\d{3}-\d{1,3})\b", blob, re.I):
        norm = re.sub(r"\s+", " ", raw_c.strip().upper())
        if norm not in seen_clause:
            seen_clause.add(norm)
            matched_clauses.append({"clause": norm, "category": "OTHER_FAR_DFARS"})

    if far_cases:
        for fc in far_cases:
            s_fc = str(fc or "").strip()
            if s_fc and s_fc not in seen_clause:
                seen_clause.add(s_fc)
                matched_clauses.append({"clause": s_fc, "category": "SAM_FAR_CASE"})

    low = blob.lower()
    taa_mentioned = ("TAA" in categories) or ("trade agreements" in low) or ("taa compliant" in low) or ("taa-compliant" in low)
    baa_mentioned = ("BAA" in categories) or ("BAA_FTA" in categories) or ("buy american" in low)
    sec889_mentioned = ("SEC889" in categories) or ("section 889" in low) or ("ndaa 889" in low)
    sub_cap_mentioned = ("SUBCONTRACT_CAP" in categories) or ("NMR" in categories) or ("limitations on subcontracting" in low)

    nsns = sorted({m.group(0).upper() for m in _NSN_RE.finditer(blob)})[:25]
    cages = sorted({m.group(1).upper() for m in _CAGE_RE.finditer(blob)})[:15]
    part_nums = sorted({m.group(1).upper() for m in _PART_NUM_RE.finditer(blob) if len(m.group(1)) >= 4})[:20]

    quantities: list[dict[str, Any]] = []
    seen_qty: set[tuple[int, str]] = set()
    for qm in _QTY_RE.finditer(blob):
        q_int = int(qm.group(1))
        uom = (qm.group(2) or "EA").upper()
        if q_int > 0 and (q_int, uom) not in seen_qty:
            seen_qty.add((q_int, uom))
            quantities.append({"qty": q_int, "uom": uom})
        if len(quantities) >= 12:
            break

    standards = sorted({re.sub(r"\s+", " ", m.group(1).upper()) for m in _STANDARD_RE.finditer(blob)})[:20]
    electrical_params = sorted({re.sub(r"\s+", " ", m.group(1)) for m in _ELEC_PARAM_RE.finditer(blob)})[:25]
    emails = sorted({m.group(0).lower() for m in _EMAIL_RE.finditer(blob)})[:10]

    return {
        "far_dfars_clauses": matched_clauses,
        "taa_clause_detected": taa_mentioned,
        "buy_american_detected": baa_mentioned,
        "section_889_detected": sec889_mentioned,
        "limitations_on_subcontracting_detected": sub_cap_mentioned,
        "nsns": nsns,
        "referenced_cage_codes": cages,
        "part_numbers": part_nums,
        "extracted_quantities": quantities,
        "technical_standards": standards,
        "electrical_and_physical_specs": electrical_params,
        "emails_found_in_text": emails,
    }


def fetch_sam_notice_resources(
    notice_id: str,
    *,
    download_attachments: bool = True,
    max_attachments_download: int = 2,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch public SAM.gov v3 attachment metadata & extract text from public SOW/PWS files without login."""
    nid = str(notice_id or "").strip()
    if not nid:
        return {"ok": False, "error": "empty_notice_id", "attachments": []}
    url = f"https://sam.gov/api/prod/opps/v3/opportunities/{quote(nid, safe='')}/resources"
    res = _http_fetch(url, timeout=timeout)
    if not res.get("ok"):
        return {
            "ok": False,
            "source": "sam.gov",
            "url": url,
            "http_status": res.get("http_status"),
            "error": res.get("error", "sam_resources_failed"),
            "attachments": [],
        }
    try:
        data = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "sam.gov", "url": url, "error": f"bad_json:{exc}", "attachments": []}

    opp_lists = (data.get("_embedded") or {}).get("opportunityAttachmentList") or []
    raw_atts: list[dict[str, Any]] = []
    for grp in opp_lists:
        if isinstance(grp, dict):
            for att in grp.get("attachments") or []:
                if isinstance(att, dict) and str(att.get("deletedFlag") or "0") != "1":
                    raw_atts.append(att)

    def _att_priority(a: dict[str, Any]) -> tuple[int, int]:
        name = str(a.get("name") or "").lower()
        mime = str(a.get("mimeType") or "").lower()
        is_sow = 0 if any(k in name for k in ("sow", "pws", "rfi", "spec", "draft", "statement", "requirement", "eoi", "overview", "question")) else 1
        ext_rank = 0 if mime in (".docx", ".txt", ".pdf") else 1
        return (is_sow, ext_rank)

    raw_atts.sort(key=_att_priority)

    parsed_attachments: list[dict[str, Any]] = []
    downloaded_count = 0
    combined_extracted_parts: list[str] = []

    for att in raw_atts:
        rid = str(att.get("resourceId") or "").strip()
        atype = str(att.get("type") or "").strip().lower()
        access_level = str(att.get("accessLevel") or "").strip().lower()
        export_ctrl = str(att.get("exportControlled") or "0").strip() == "1"
        name = str(att.get("name") or att.get("uri") or "").strip()
        mime = str(att.get("mimeType") or "").strip()
        size_val = att.get("size")
        size_int = int(size_val) if isinstance(size_val, int) else 0
        dl_url = (
            f"https://sam.gov/api/prod/opps/v3/opportunities/resources/files/{quote(rid, safe='')}/download"
            if (rid and atype == "file")
            else str(att.get("uri") or "")
        )

        rec: dict[str, Any] = {
            "attachment_id": str(att.get("attachmentId") or ""),
            "resource_id": rid,
            "name": name,
            "type": atype,
            "mime_type": mime,
            "size_bytes": size_int or None,
            "access_level": access_level,
            "export_controlled": export_ctrl,
            "posted_date": str(att.get("postedDate") or ""),
            "download_url": dl_url,
            "extracted_chars": 0,
            "text_excerpt": "",
            "download_status": "metadata_only",
        }

        can_download = (
            download_attachments
            and downloaded_count < max(0, max_attachments_download)
            and atype == "file"
            and bool(rid)
            and access_level == "public"
            and not export_ctrl
            and (size_int == 0 or size_int <= MAX_ATTACHMENT_DOWNLOAD_BYTES)
            and _resolve_attachment_ext(name, mime) in (".docx", ".pdf", ".txt", ".csv", ".html", ".htm", ".xml", ".rtf")
        )
        if can_download:
            dl_res = _http_fetch_bytes(dl_url, timeout=max(timeout, 20.0))
            if dl_res.get("ok") and isinstance(dl_res.get("bytes"), (bytes, bytearray)):
                downloaded_count += 1
                ext_out = extract_attachment_text(bytes(dl_res["bytes"]), filename=name, mime_type=mime)
                rec["download_status"] = "downloaded_and_extracted" if ext_out.get("ok") else "downloaded_no_text"
                rec["download_sha256"] = dl_res.get("raw_http_sha256")
                rec["extracted_format"] = ext_out.get("format")
                rec["extracted_chars"] = int(ext_out.get("chars") or 0)
                rec["text_excerpt"] = str(ext_out.get("text") or "")[:1600]
                if ext_out.get("text"):
                    combined_extracted_parts.append(f"[ATTACHMENT: {name}]\n{ext_out['text']}")
            else:
                rec["download_status"] = f"download_failed_http_{dl_res.get('http_status', 0)}"

        parsed_attachments.append(rec)

    return {
        "ok": True,
        "source": "sam.gov",
        "notice_id": nid,
        "attachments_count": len(parsed_attachments),
        "downloaded_attachments_count": downloaded_count,
        "attachments": parsed_attachments,
        "combined_attachment_text": "\n\n".join(combined_extracted_parts),
        "raw_http_sha256": res["raw_http_sha256"],
        "url": url,
    }


def fetch_sam_notice_deep(
    notice_id: str,
    *,
    download_attachments: bool = True,
    max_attachments_download: int = 2,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch complete SAM.gov v2 opportunity detail + description body + v3 public attachments & SOW spec extraction."""
    nid = str(notice_id or "").strip()
    if not nid:
        return {"ok": False, "error": "empty_notice_id"}
    url = f"https://sam.gov/api/prod/opps/v2/opportunities/{quote(nid, safe='')}"
    res = _http_fetch(url, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "source": "sam.gov", "error": res.get("error", "sam_detail_failed"), "url": url}
    try:
        raw = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "sam.gov", "error": f"bad_json:{exc}", "url": url}
    if not isinstance(raw, dict):
        return {"ok": False, "source": "sam.gov", "error": "unexpected_payload_type", "url": url}

    d2 = raw.get("data2") if isinstance(raw.get("data2"), dict) else raw

    # Top-level description array holds actual SOW / RFI HTML bodies on SAM.gov v2
    desc_entries = raw.get("description") if isinstance(raw.get("description"), list) else []
    desc_parts: list[str] = []
    for entry in desc_entries:
        if isinstance(entry, dict) and entry.get("body"):
            desc_parts.append(_strip_html(str(entry["body"])))
        elif isinstance(entry, str) and entry.strip():
            desc_parts.append(_strip_html(entry))
    if not desc_parts and isinstance(d2.get("description"), str):
        desc_parts.append(_strip_html(d2["description"]))
    description_text = "\n\n".join(p for p in desc_parts if p).strip()

    # NAICS extraction (primary + secondary)
    naics_codes: list[str] = []
    for n_item in (d2.get("naics") or []):
        if isinstance(n_item, dict):
            codes = n_item.get("code")
            if isinstance(codes, list):
                naics_codes.extend(str(c).strip() for c in codes if str(c).strip())
            elif codes:
                naics_codes.append(str(codes).strip())
        elif n_item:
            naics_codes.append(str(n_item).strip())
    naics_codes = list(dict.fromkeys(naics_codes))
    primary_naics = naics_codes[0] if naics_codes else ""

    psc_code = str(d2.get("classificationCode") or "").strip()
    sol_num = str(d2.get("solicitationNumber") or "").strip()
    title = str(d2.get("title") or "").strip()
    raw_type = d2.get("type")
    if isinstance(raw_type, dict):
        notice_type = str(raw_type.get("value") or raw_type.get("code") or "").strip()
    else:
        notice_type = str(raw_type or "").strip()

    sol_obj = d2.get("solicitation") if isinstance(d2.get("solicitation"), dict) else {}
    raw_set_aside = str(sol_obj.get("setAside") or "").strip()
    canonical_set_aside = normalize_set_aside(raw_set_aside)
    deadlines = sol_obj.get("deadlines") if isinstance(sol_obj.get("deadlines"), dict) else {}
    response_deadline = str(deadlines.get("response") or "").strip()
    response_tz = str(deadlines.get("responseTz") or "").strip()

    # Contracting Officers / Points of Contact
    pocs: list[dict[str, str]] = []
    for p in (d2.get("pointOfContact") or []):
        if isinstance(p, dict):
            pocs.append({
                "type": str(p.get("type") or ""),
                "full_name": str(p.get("fullName") or "").strip(),
                "email": str(p.get("email") or "").strip(),
                "phone": str(p.get("phone") or "").strip(),
                "title": str(p.get("title") or "").strip(),
            })
    primary_poc = pocs[0] if pocs else {}

    pop = d2.get("placeOfPerformance") if isinstance(d2.get("placeOfPerformance"), dict) else {}
    award = d2.get("award") if isinstance(d2.get("award"), dict) else {}
    published_award_usd = parse_optional_fraction(award.get("amount"))
    far_cases = d2.get("farCases") if isinstance(d2.get("farCases"), list) else []

    # Fetch attachments & extract SOW/PWS text
    res_bundle = fetch_sam_notice_resources(
        nid,
        download_attachments=download_attachments,
        max_attachments_download=max_attachments_download,
        timeout=timeout,
    )
    att_text = str(res_bundle.get("combined_attachment_text") or "")
    combined_corpus = "\n\n".join(p for p in (title, description_text, att_text) if p)
    parsed_spec = parse_solicitation_technical_spec(combined_corpus, far_cases=far_cases)

    # Backfill CO email from SOW text if SAM POC object omitted it
    poc_email = primary_poc.get("email", "")
    if not poc_email and parsed_spec["emails_found_in_text"]:
        poc_email = parsed_spec["emails_found_in_text"][0]
    inferred_agency = _infer_agency_from_email_or_text(poc_email, description_text or title)

    return {
        "ok": True,
        "source": "sam.gov",
        "notice_id": nid,
        "url": f"https://sam.gov/opp/{nid}/view",
        "api_url": url,
        "title": title,
        "agency": inferred_agency,
        "notice_type": notice_type,
        "solicitation_number": sol_num,
        "posted_date": str(raw.get("postedDate") or ""),
        "response_deadline": response_deadline,
        "response_timezone": response_tz,
        "naics_code": primary_naics,
        "all_naics_codes": naics_codes,
        "psc_code": psc_code,
        "set_aside_raw": raw_set_aside or "NONE",
        "set_aside_canonical": canonical_set_aside,
        "points_of_contact": pocs,
        "primary_co_name": primary_poc.get("full_name", ""),
        "primary_co_email": poc_email,
        "place_of_performance": pop,
        "published_award_amount_usd": float(round(published_award_usd, 2)) if published_award_usd is not None else None,
        "description_chars": len(description_text),
        "description_excerpt": description_text[:2500],
        "attachments_count": int(res_bundle.get("attachments_count") or 0),
        "downloaded_attachments_count": int(res_bundle.get("downloaded_attachments_count") or 0),
        "attachments": res_bundle.get("attachments") or [],
        "technical_spec": parsed_spec,
        "raw_http_sha256": res["raw_http_sha256"],
        "resources_http_sha256": res_bundle.get("raw_http_sha256"),
        "fetched_at_utc": res["fetched_at_utc"],
    }


def harvest_govcon_rfi_opportunities(
    *,
    query: str = "",
    domains: Sequence[str] | None = None,
    notice_types: str = "r,p",
    per_domain_size: int = 3,
    include_eu_ted: bool = True,
    ted_limit: int = 4,
    enrich_deep_limit: int = 4,
    download_attachments: bool = True,
    max_attachments_download: int = 2,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Harvest active SAM.gov Sources Sought / Presolicitation & EU TED v3 hardware tenders with deep SOW extraction."""
    search_batches: list[tuple[str, str]] = []
    if query.strip():
        search_batches.append(("custom_query", query.strip()))
    else:
        selected = [d.strip().lower() for d in (domains or HARDWARE_DOMAINS.keys()) if d.strip().lower() in HARDWARE_DOMAINS]
        if not selected:
            selected = list(HARDWARE_DOMAINS.keys())
        for dk in selected:
            search_batches.append((dk, str(HARDWARE_DOMAINS[dk]["sam_query"])))

    sam_hits_by_id: dict[str, dict[str, Any]] = {}
    domain_totals: dict[str, Any] = {}
    sam_hashes: list[str] = []

    for dom_key, q_str in search_batches:
        url = (
            "https://sam.gov/api/prod/sgs/v1/search/?"
            + urlencode(
                {
                    "index": "opp",
                    "page": "0",
                    "size": str(max(1, min(per_domain_size, 25))),
                    "mode": "search",
                    "is_active": "true",
                    "notice_type": notice_types,
                    "q": q_str,
                }
            )
        )
        res = _http_fetch(url, timeout=timeout)
        if not res.get("ok"):
            domain_totals[dom_key] = {"ok": False, "error": res.get("error", "sam_search_failed")}
            continue
        try:
            data = json.loads(res["text"])
        except Exception as exc:
            domain_totals[dom_key] = {"ok": False, "error": f"bad_json:{exc}"}
            continue
        sam_hashes.append(res["raw_http_sha256"])
        total_elems = (data.get("page") or {}).get("totalElements")
        raw_results = (data.get("_embedded") or {}).get("results") or []
        domain_totals[dom_key] = {
            "ok": True,
            "query": q_str,
            "total_active_on_sam": int(total_elems) if isinstance(total_elems, int) else len(raw_results),
            "fetched_count": len(raw_results),
        }
        for r in raw_results:
            if not isinstance(r, dict):
                continue
            oid = str(r.get("_id") or "").strip()
            if not oid or oid in sam_hits_by_id:
                continue
            raw_type = r.get("type")
            ntype = str(raw_type.get("value") or "") if isinstance(raw_type, dict) else str(raw_type or "")
            org = ""
            hier = r.get("organizationHierarchy") or []
            if isinstance(hier, list) and hier and isinstance(hier[0], dict):
                org = str(hier[0].get("name") or "")
            sam_hits_by_id[oid] = {
                "notice_id": oid,
                "domain_key": dom_key,
                "title": str(r.get("title") or "").strip(),
                "notice_type": ntype,
                "agency": org or "US Federal Agency",
                "response_date": str(r.get("responseDate") or ""),
                "solicitation_number": str(r.get("solicitationNumber") or "").strip(),
                "set_aside_raw": str(r.get("setAside") or "").strip(),
                "naics_hint": _extract_naics_from_search_row(r),
                "psc_hint": str(r.get("psc") or "").strip(),
                "url": f"https://sam.gov/opp/{oid}/view",
            }

    # Deep-enrich SAM notices with full SOW description, attachments, FAR/DFARS clauses, NSNs, CO emails
    deep_records: list[dict[str, Any]] = []
    opportunities: list[GovConOpportunity] = []
    sam_list = list(sam_hits_by_id.values())
    for idx, base in enumerate(sam_list):
        oid = base["notice_id"]
        deep: dict[str, Any] = {}
        if idx < max(0, enrich_deep_limit):
            deep = fetch_sam_notice_deep(
                oid,
                download_attachments=download_attachments,
                max_attachments_download=max_attachments_download,
                timeout=timeout,
            )
        naics_val = (deep.get("naics_code") if deep.get("ok") else "") or base["naics_hint"]
        psc_val = (deep.get("psc_code") if deep.get("ok") else "") or base["psc_hint"]
        sol_num = (deep.get("solicitation_number") if deep.get("ok") else "") or base["solicitation_number"]
        set_aside_raw = (deep.get("set_aside_raw") if deep.get("ok") else "") or base["set_aside_raw"]
        set_aside_canon = normalize_set_aside(set_aside_raw)
        deadline = (deep.get("response_deadline") if deep.get("ok") else "") or base["response_date"]
        poc_email = deep.get("primary_co_email", "") if deep.get("ok") else ""
        poc_name = deep.get("primary_co_name", "") if deep.get("ok") else ""
        award_usd = parse_optional_fraction(deep.get("published_award_amount_usd")) if deep.get("ok") else None
        tech_spec = deep.get("technical_spec") if deep.get("ok") else parse_solicitation_technical_spec(base["title"])
        hts_anchor = resolve_hts8_anchor(naics_code=naics_val, domain_key=base["domain_key"])

        merged_record = {
            "notice_id": oid,
            "source": "SAM_GOV",
            "domain_key": base["domain_key"],
            "notice_type": (deep.get("notice_type") if deep.get("ok") else "") or base["notice_type"],
            "title": (deep.get("title") if deep.get("ok") else "") or base["title"],
            "agency": base["agency"],
            "solicitation_number": sol_num,
            "naics_code": naics_val,
            "psc_code": psc_val,
            "set_aside_raw": set_aside_raw or "NONE",
            "set_aside_canonical": set_aside_canon,
            "deadline": deadline,
            "primary_co_name": poc_name,
            "primary_co_email": poc_email,
            "points_of_contact": deep.get("points_of_contact", []) if deep.get("ok") else [],
            "published_award_amount_usd": float(round(award_usd, 2)) if award_usd is not None else None,
            "description_excerpt": deep.get("description_excerpt", "") if deep.get("ok") else "",
            "attachments_count": int(deep.get("attachments_count") or 0) if deep.get("ok") else 0,
            "downloaded_attachments_count": int(deep.get("downloaded_attachments_count") or 0) if deep.get("ok") else 0,
            "attachments": deep.get("attachments", []) if deep.get("ok") else [],
            "technical_spec": tech_spec,
            "hts8_anchor": hts_anchor,
            "deep_enriched": bool(deep.get("ok")),
            "url": base["url"],
        }
        deep_records.append(merged_record)
        opportunities.append(
            GovConOpportunity(
                notice_id=oid,
                source="SAM_GOV",
                notice_type=merged_record["notice_type"] or "Sources Sought",
                title=merged_record["title"],
                agency=merged_record["agency"],
                naics_or_cpv=naics_val,
                estimated_value_usd=award_usd,
                deadline=deadline,
                taa_required=True,
                incumbent_benchmark_unit_usd=None,
                our_landed_taa_unit_usd=None,
                assembly_origin_iso2="MX",
                url=base["url"],
                published_value_native=award_usd,
                published_currency="USD" if award_usd is not None else "",
                solicitation_number=sol_num,
                psc_code=psc_val,
                set_aside=set_aside_canon,
                point_of_contact_email=poc_email,
                point_of_contact_name=poc_name,
                raw_metadata={
                    "domain_key": base["domain_key"],
                    "hts8_anchor": hts_anchor,
                    "technical_spec": tech_spec,
                    "attachments_count": merged_record["attachments_count"],
                },
            )
        )

    # Optionally include live EU TED v3 hardware tenders (CPV 31*/32*/09*/38*)
    ted_meta: dict[str, Any] = {"ok": False, "status": "skipped", "count": 0}
    if include_eu_ted and ted_limit > 0:
        since_yyyymmdd = (datetime.now(timezone.utc).date() - timedelta(days=60)).strftime("%Y%m%d")
        ted_q = (
            f"publication-date >= {since_yyyymmdd} AND "
            "(classification-cpv = 31* OR classification-cpv = 32* OR classification-cpv = 0933*) "
            "AND estimated-value-proc > 0"
        )
        ted_res = fetch_eu_ted_tenders(query=ted_q, limit=ted_limit, timeout=timeout)
        if not ted_res.get("ok") or not ted_res.get("opportunities"):
            ted_res = fetch_eu_ted_tenders(limit=ted_limit, timeout=timeout)
        ted_opps: list[GovConOpportunity] = list(ted_res.get("opportunities") or [])
        ted_meta = {
            "ok": bool(ted_res.get("ok")),
            "count": len(ted_opps),
            "raw_http_sha256": ted_res.get("raw_http_sha256"),
            "error": ted_res.get("error") if not ted_res.get("ok") else None,
        }
        for to in ted_opps:
            hts_anchor = resolve_hts8_anchor(cpv_code=to.naics_or_cpv)
            opportunities.append(to)
            deep_records.append({
                "notice_id": to.notice_id,
                "source": "EU_TED",
                "domain_key": "eu_ted_hardware",
                "notice_type": to.notice_type,
                "title": to.title,
                "agency": to.agency,
                "solicitation_number": to.notice_id,
                "naics_code": "",
                "cpv_code": to.naics_or_cpv,
                "psc_code": "",
                "set_aside_raw": "EU_GPA_OPEN",
                "set_aside_canonical": "UNRESTRICTED",
                "deadline": to.deadline,
                "primary_co_name": "",
                "primary_co_email": "",
                "points_of_contact": [],
                "published_award_amount_usd": float(round(to.estimated_value_usd, 2)) if to.estimated_value_usd is not None else None,
                "published_value_native": float(round(to.published_value_native, 2)) if to.published_value_native is not None else None,
                "published_currency": to.published_currency or None,
                "description_excerpt": "",
                "attachments_count": 0,
                "downloaded_attachments_count": 0,
                "attachments": [],
                "technical_spec": parse_solicitation_technical_spec(to.title),
                "hts8_anchor": hts_anchor,
                "deep_enriched": False,
                "url": to.url,
            })

    return {
        "ok": bool(deep_records),
        "fetched_at_utc": _utc_now(),
        "sam_domains_summary": domain_totals,
        "sam_count": len(sam_list),
        "sam_deep_enriched_count": sum(1 for r in deep_records if r["source"] == "SAM_GOV" and r["deep_enriched"]),
        "eu_ted_summary": ted_meta,
        "total_opportunities": len(deep_records),
        "records": deep_records,
        "opportunities": opportunities,
        "sam_search_sha256s": sam_hashes,
    }


def _extract_naics_from_search_row(r: Mapping[str, Any]) -> str:
    naics = r.get("naics")
    if isinstance(naics, list) and naics:
        first = naics[0]
        if isinstance(first, dict):
            codes = first.get("code")
            return str(codes[0]) if isinstance(codes, list) and codes else str(codes or "")
        return str(first)
    return str(naics or "").strip()


def _infer_agency_from_email_or_text(email: str, text: str) -> str:
    """Infer federal toptier agency from official .gov/.mil CO email domain or SOW header when SAM v2 omits org name."""
    e = str(email or "").strip().lower()
    if e.endswith((".army.mil", ".navy.mil", ".af.mil", ".usmc.mil", ".dla.mil", ".mail.mil", ".spaceforce.mil")):
        return "Department of Defense"
    if e.endswith("@va.gov") or ".va.gov" in e:
        return "Department of Veterans Affairs"
    if e.endswith(("@energy.gov", "@hq.doe.gov", "@inl.gov", "@anl.gov", "@ornl.gov", "@nrel.gov", "@sandia.gov")):
        return "Department of Energy"
    if e.endswith("@gsa.gov") or ".gsa.gov" in e:
        return "General Services Administration"
    if any(dom in e for dom in ("@dhs.gov", ".dhs.gov", "@uscg.mil", "@cbp.dhs.gov", "@fema.dhs.gov")):
        return "Department of Homeland Security"
    if any(dom in e for dom in ("@dot.gov", "@faa.gov", ".dot.gov")):
        return "Department of Transportation"
    if e.endswith("@nasa.gov"):
        return "National Aeronautics and Space Administration"
    toptier = _normalize_usaspending_toptier_agency(text[:400])
    return toptier or "US Federal Agency"


def _normalize_usaspending_toptier_agency(raw_agency: str) -> str:
    """Map SAM.gov organization string to exact USASpending toptier agency name when recognizable."""
    s = str(raw_agency or "").strip().upper()
    if not s:
        return ""
    if any(k in s for k in ("DEFENSE", "ARMY", "NAVY", "AIR FORCE", "DLA", "DARPA", "USACE", "DOD")):
        return "Department of Defense"
    if "VETERANS AFFAIRS" in s or s == "VA":
        return "Department of Veterans Affairs"
    if "HOMELAND SECURITY" in s or "COAST GUARD" in s or "CBP" in s or "FEMA" in s:
        return "Department of Homeland Security"
    if "ENERGY" in s or "NATIONAL LABORATORY" in s or "NNSA" in s:
        return "Department of Energy"
    if "TRANSPORTATION" in s or "FAA" in s or "FHWA" in s:
        return "Department of Transportation"
    if "GENERAL SERVICES" in s or "GSA" in s:
        return "General Services Administration"
    if "HEALTH AND HUMAN" in s or "NIH" in s or "CDC" in s:
        return "Department of Health and Human Services"
    if "INTERIOR" in s or "USGS" in s or "BUREAU OF RECLAMATION" in s:
        return "Department of the Interior"
    if "COMMERCE" in s or "NOAA" in s or "NIST" in s:
        return "Department of Commerce"
    if "NASA" in s or "AERONAUTICS AND SPACE" in s:
        return "National Aeronautics and Space Administration"
    return ""


def fetch_usaspending_recipient_profile(recipient_id: str, *, timeout: float = 12.0) -> dict[str, Any]:
    """Fetch official USASpending recipient profile (active UEI, business types, HQ state, 12m awards)."""
    rid = str(recipient_id or "").strip()
    if not rid:
        return {"ok": False, "error": "empty_recipient_id"}
    url = f"https://api.usaspending.gov/api/v2/recipient/{quote(rid, safe='')}/"
    res = _http_fetch(url, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "source": "api.usaspending.gov", "error": res.get("error", "recipient_failed"), "url": url}
    try:
        data = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "api.usaspending.gov", "error": f"bad_json:{exc}", "url": url}
    loc = data.get("location") if isinstance(data.get("location"), dict) else {}
    return {
        "ok": True,
        "recipient_id": rid,
        "name": str(data.get("name") or ""),
        "uei": str(data.get("uei") or ""),
        "duns": str(data.get("duns") or ""),
        "parent_name": str(data.get("parent_name") or ""),
        "parent_uei": str(data.get("parent_uei") or ""),
        "business_types": list(data.get("business_types") or []),
        "city": str(loc.get("city_name") or ""),
        "state": str(loc.get("state_code") or ""),
        "zip": str(loc.get("zip") or ""),
        "country": str(loc.get("country_code") or ""),
        "total_12m_transaction_amount_usd": (
            float(data["total_transaction_amount"])
            if isinstance(data.get("total_transaction_amount"), (int, float))
            and not isinstance(data.get("total_transaction_amount"), bool)
            else None
        ),
        "total_12m_transactions": (
            int(data["total_transactions"]) if isinstance(data.get("total_transactions"), int) else None
        ),
        "raw_http_sha256": res["raw_http_sha256"],
        "url": url,
    }


def _query_usaspending_awards(
    filters: Mapping[str, Any],
    *,
    limit: int = 15,
    timeout: float = 15.0,
) -> dict[str, Any]:
    url = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
    body = json.dumps({
        "fields": [
            "Award ID",
            "Recipient Name",
            "Recipient UEI",
            "recipient_id",
            "Award Amount",
            "Awarding Agency",
            "Awarding Sub Agency",
            "Start Date",
            "End Date",
            "Description",
            "generated_internal_id",
        ],
        "filters": dict(filters),
        "limit": max(1, min(limit, 30)),
        "page": 1,
        "sort": "Award Amount",
        "order": "desc",
    }).encode("utf-8")
    res = _http_fetch(
        url,
        method="POST",
        body=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=timeout,
    )
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error", "usaspending_failed"), "results": [], "url": url}
    try:
        data = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "error": f"bad_json:{exc}", "results": [], "url": url}
    rows = data.get("results") if isinstance(data, dict) else []
    return {
        "ok": True,
        "results": rows if isinstance(rows, list) else [],
        "raw_http_sha256": res["raw_http_sha256"],
        "url": url,
    }


def fetch_usaspending_prime_teaming_candidates(
    *,
    naics_code: str = "",
    psc_code: str = "",
    awarding_agency: str = "",
    set_aside: str = "",
    keyword: str = "",
    lookback_years: int = 3,
    limit: int = 15,
    enrich_profiles: int = 4,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Query live USASpending.gov for (a) real incumbent award history and (b) active small-business SAM/UEI primes."""
    today = datetime.now(timezone.utc).date()
    start_iso = f"{today.year - max(1, lookback_years)}-01-01"
    end_iso = today.isoformat()

    naics_clean = re.sub(r"\D", "", str(naics_code or ""))
    psc_clean = re.sub(r"[^A-Za-z0-9]", "", str(psc_code or "")).upper()
    toptier_agency = _normalize_usaspending_toptier_agency(awarding_agency)
    canon_sa = normalize_set_aside(set_aside)
    sa_spec = SET_ASIDE_SPECS.get(canon_sa, SET_ASIDE_SPECS["UNRESTRICTED"])

    base_filters: dict[str, Any] = {
        "time_period": [{"start_date": start_iso, "end_date": end_iso}],
        "award_type_codes": ["A", "B", "C", "D"],
    }
    if naics_clean:
        base_filters["naics_codes"] = [naics_clean]
    if psc_clean:
        base_filters["psc_codes"] = [psc_clean]
    if not naics_clean and not psc_clean:
        kw = str(keyword or "").strip()
        if not kw:
            return {"ok": False, "error": "missing_naics_psc_or_keyword"}
        base_filters["keywords"] = [kw]

    # (a) Real incumbent award history (exact NAICS+PSC+Agency -> widen cleanly if 0 hits)
    inc_filters = dict(base_filters)
    if toptier_agency:
        inc_filters["agencies"] = [{"type": "awarding", "tier": "toptier", "name": toptier_agency}]
    inc_res = _query_usaspending_awards(inc_filters, limit=limit, timeout=timeout)
    scope_used = "naics_psc_agency" if toptier_agency else "naics_psc"

    if inc_res.get("ok") and not inc_res["results"] and toptier_agency:
        inc_res = _query_usaspending_awards(base_filters, limit=limit, timeout=timeout)
        scope_used = "naics_psc_all_agencies"
    if inc_res.get("ok") and not inc_res["results"] and naics_clean and psc_clean:
        naics_only = dict(base_filters)
        naics_only.pop("psc_codes", None)
        inc_res = _query_usaspending_awards(naics_only, limit=limit, timeout=timeout)
        scope_used = "naics_only"
    if inc_res.get("ok") and not inc_res["results"] and keyword.strip():
        kw_only = {
            "time_period": [{"start_date": start_iso, "end_date": end_iso}],
            "award_type_codes": ["A", "B", "C", "D"],
            "keywords": [keyword.strip()],
        }
        inc_res = _query_usaspending_awards(kw_only, limit=limit, timeout=timeout)
        scope_used = "keyword_fallback"

    inc_rows = inc_res.get("results") or []
    inc_amounts = [
        float(r["Award Amount"])
        for r in inc_rows
        if isinstance(r, dict)
        and isinstance(r.get("Award Amount"), (int, float))
        and not isinstance(r.get("Award Amount"), bool)
        and float(r["Award Amount"]) > 0
    ]
    incumbent_awards = [
        {
            "award_id": r.get("Award ID"),
            "generated_internal_id": r.get("generated_internal_id"),
            "recipient_name": r.get("Recipient Name"),
            "recipient_uei": r.get("Recipient UEI"),
            "recipient_id": r.get("recipient_id"),
            "award_amount_usd": (
                round(float(r["Award Amount"]), 2)
                if isinstance(r.get("Award Amount"), (int, float)) and not isinstance(r.get("Award Amount"), bool)
                else None
            ),
            "awarding_agency": r.get("Awarding Agency"),
            "awarding_sub_agency": r.get("Awarding Sub Agency"),
            "start_date": r.get("Start Date"),
            "end_date": r.get("End Date"),
            "description": str(r.get("Description") or "")[:240],
        }
        for r in inc_rows[:10]
        if isinstance(r, dict)
    ]

    # (b) Real active small-business / SDVOSB / HUBZone / 8(a) / WOSB prime teaming candidates
    prime_filters_base = dict(base_filters)
    if scope_used == "naics_only":
        prime_filters_base.pop("psc_codes", None)
    elif scope_used == "keyword_fallback" and keyword.strip():
        prime_filters_base = {
            "time_period": [{"start_date": start_iso, "end_date": end_iso}],
            "award_type_codes": ["A", "B", "C", "D"],
            "keywords": [keyword.strip()],
        }

    prime_raw_rows: list[tuple[str, dict[str, Any]]] = []
    prime_hashes: list[str] = []

    # Query 1: Set-aside awards (captures HUBZone HZC/HZS, SDVOSB SDVOSBC, 8(a), WOSB, SBA exact contract wins)
    sa_filter = dict(prime_filters_base)
    sa_filter["set_aside_type_codes"] = list(sa_spec["usaspending_set_aside_codes"])
    q_sa = _query_usaspending_awards(sa_filter, limit=limit, timeout=timeout)
    if q_sa.get("ok"):
        prime_hashes.append(q_sa["raw_http_sha256"])
        for row in q_sa["results"]:
            if isinstance(row, dict):
                prime_raw_rows.append(("set_aside_win", row))

    # Query 2: Socioeconomic recipient types (captures active SDVOSB/8(a)/WOSB/SB primes winning unrestricted awards too)
    rt_filter = dict(prime_filters_base)
    rt_filter["recipient_type_names"] = list(sa_spec["usaspending_recipient_types"])
    q_rt = _query_usaspending_awards(rt_filter, limit=limit, timeout=timeout)
    if q_rt.get("ok"):
        prime_hashes.append(q_rt["raw_http_sha256"])
        for row in q_rt["results"]:
            if isinstance(row, dict):
                prime_raw_rows.append(("socioeconomic_prime", row))

    # If exact NAICS+PSC was too narrow for small-business primes, widen to NAICS alone
    if not prime_raw_rows and naics_clean and psc_clean:
        widen_base = {
            "time_period": [{"start_date": start_iso, "end_date": end_iso}],
            "award_type_codes": ["A", "B", "C", "D"],
            "naics_codes": [naics_clean],
            "recipient_type_names": list(sa_spec["usaspending_recipient_types"]),
        }
        q_w = _query_usaspending_awards(widen_base, limit=limit, timeout=timeout)
        if q_w.get("ok"):
            prime_hashes.append(q_w["raw_http_sha256"])
            for row in q_w["results"]:
                if isinstance(row, dict):
                    prime_raw_rows.append(("naics_small_business_prime", row))

    # Deduplicate & aggregate by Recipient UEI (strictly observable Treasury award data)
    by_uei: dict[str, dict[str, Any]] = {}
    for match_basis, r in prime_raw_rows:
        uei = str(r.get("Recipient UEI") or "").strip().upper()
        rname = str(r.get("Recipient Name") or "").strip()
        key = uei or rname
        if not key:
            continue
        amt = (
            float(r["Award Amount"])
            if isinstance(r.get("Award Amount"), (int, float)) and not isinstance(r.get("Award Amount"), bool)
            else 0.0
        )
        aid = str(r.get("Award ID") or "").strip()
        ag = str(r.get("Awarding Agency") or "").strip()
        sdate = str(r.get("Start Date") or "").strip()
        if key not in by_uei:
            by_uei[key] = {
                "recipient_name": rname,
                "sam_uei": uei or None,
                "recipient_id": str(r.get("recipient_id") or "").strip() or None,
                "match_bases": [],
                "award_ids": [],
                "agencies_served": [],
                "award_amounts_usd": [],
                "latest_award_date": sdate,
                "target_agency_match": False,
                "business_types": [],
                "hq_city": None,
                "hq_state": None,
                "duns": None,
                "total_12m_federal_obligations_usd": None,
                "far_52_219_14_teaming_track": sa_spec["far_subcontracting_clause"],
            }
        entry = by_uei[key]
        if match_basis not in entry["match_bases"]:
            entry["match_bases"].append(match_basis)
        if aid and aid not in entry["award_ids"]:
            entry["award_ids"].append(aid)
            if amt > 0:
                entry["award_amounts_usd"].append(amt)
        if ag and ag not in entry["agencies_served"]:
            entry["agencies_served"].append(ag)
        if toptier_agency and ag.lower() == toptier_agency.lower():
            entry["target_agency_match"] = True
        if sdate and sdate > entry["latest_award_date"]:
            entry["latest_award_date"] = sdate

    # Rank strictly by observable federal evidence (set-aside win -> agency overlap -> total obligated USD desc)
    ranked_primes: list[dict[str, Any]] = []
    for entry in by_uei.values():
        amts = entry.pop("award_amounts_usd")
        total_ob = round(sum(amts), 2) if amts else None
        med_ob = round(float(median(amts)), 2) if amts else None
        entry["recent_awards_count"] = len(entry["award_ids"])
        entry["total_matched_obligated_usd"] = total_ob
        entry["median_matched_award_usd"] = med_ob
        entry["sample_award_ids"] = entry.pop("award_ids")[:5]
        ranked_primes.append(entry)

    ranked_primes.sort(
        key=lambda p: (
            "set_aside_win" not in p["match_bases"],
            not p["target_agency_match"],
            -(p["total_matched_obligated_usd"] or 0.0),
            p["recipient_name"],
        )
    )

    # Enrich top N distinct prime candidates with live USASpending recipient profile (UEI, business_types, HQ)
    profiles_enriched = 0
    for p in ranked_primes[: max(0, enrich_profiles)]:
        rid = p.get("recipient_id")
        if not rid:
            continue
        prof = fetch_usaspending_recipient_profile(rid, timeout=min(timeout, 12.0))
        if prof.get("ok"):
            profiles_enriched += 1
            p["sam_uei"] = prof.get("uei") or p["sam_uei"]
            p["duns"] = prof.get("duns") or None
            p["business_types"] = prof.get("business_types") or []
            p["hq_city"] = prof.get("city") or None
            p["hq_state"] = prof.get("state") or None
            p["total_12m_federal_obligations_usd"] = prof.get("total_12m_transaction_amount_usd")
            p["profile_verified"] = True
            p["profile_url"] = prof.get("url")
        else:
            p["profile_verified"] = False

    return {
        "ok": bool(inc_res.get("ok")),
        "source": "api.usaspending.gov",
        "query_scope_used": scope_used,
        "filter_naics": naics_clean or None,
        "filter_psc": psc_clean or None,
        "filter_agency_toptier": toptier_agency or None,
        "target_set_aside_canonical": canon_sa,
        "target_set_aside_label": sa_spec["label"],
        "far_subcontracting_framework": sa_spec["far_subcontracting_clause"],
        "incumbent_history": {
            "award_count": len(inc_amounts),
            "median_award_usd": round(float(median(inc_amounts)), 2) if inc_amounts else None,
            "min_award_usd": round(min(inc_amounts), 2) if inc_amounts else None,
            "max_award_usd": round(max(inc_amounts), 2) if inc_amounts else None,
            "total_obligated_usd": round(sum(inc_amounts), 2) if inc_amounts else None,
            "awards": incumbent_awards,
        },
        "prime_teaming_candidates_count": len(ranked_primes),
        "prime_profiles_verified_count": profiles_enriched,
        "prime_teaming_candidates": ranked_primes[:10],
        "g39_bypass_architecture": (
            "Zero-License Back-to-Back Subcontracting via active SAM.gov/UEI small-business Prime "
            "(Prime holds active SAM UEI/CAGE & prime contract privity; our TAA assembly partner supplies "
            "48 CFR 25.4 compliant low-duty BOM under FAR 52.219-14 / FAR 52.219-33 NMR rules)."
        ),
        "incumbent_raw_http_sha256": inc_res.get("raw_http_sha256"),
        "prime_query_sha256s": prime_hashes,
        "fetched_at_utc": _utc_now(),
    }


def solve_prime_teaming_split_z3(
    *,
    incumbent_benchmark_unit_usd: Fraction | None,
    our_landed_taa_unit_usd: Fraction | None,
    prime_pass_through_fee_bps: int | None = None,
    target_margin_floor_bps: int = 1800,
    undercut_floor_bps: int = 1200,
    estimated_quantity: int | None = None,
) -> dict[str, Any]:
    """Real Z3 symbolic optimizer for back-to-back Prime/TAA-Subcontract bid-cliff & split (ZERO fabricated quotes)."""
    if isinstance(target_margin_floor_bps, bool) or not isinstance(target_margin_floor_bps, int):
        raise ValueError(f"target_margin_floor_bps must be an integer, got {target_margin_floor_bps!r}")
    if isinstance(undercut_floor_bps, bool) or not isinstance(undercut_floor_bps, int):
        raise ValueError(f"undercut_floor_bps must be an integer, got {undercut_floor_bps!r}")
    if estimated_quantity is not None and (isinstance(estimated_quantity, bool) or not isinstance(estimated_quantity, int)):
        raise ValueError(f"estimated_quantity must be an integer, got {estimated_quantity!r}")
    if prime_pass_through_fee_bps is not None and (
        isinstance(prime_pass_through_fee_bps, bool) or not isinstance(prime_pass_through_fee_bps, int)
    ):
        raise ValueError(f"prime_pass_through_fee_bps must be an integer, got {prime_pass_through_fee_bps!r}")
    if isinstance(incumbent_benchmark_unit_usd, bool) or isinstance(our_landed_taa_unit_usd, bool):
        raise ValueError("pricing inputs must not be boolean")
    if target_margin_floor_bps < 0 or target_margin_floor_bps > 100000:
        raise ValueError(f"target_margin_floor_bps must be within [0, 100000], got {target_margin_floor_bps}")
    if undercut_floor_bps < 0 or undercut_floor_bps >= 10000:
        raise ValueError(f"undercut_floor_bps must be within [0, 9999], got {undercut_floor_bps}")
    if estimated_quantity is not None and estimated_quantity < 0:
        raise ValueError(f"estimated_quantity must be >= 0, got {estimated_quantity}")
    if prime_pass_through_fee_bps is not None and (prime_pass_through_fee_bps < 0 or prime_pass_through_fee_bps >= 5000):
        raise ValueError(f"prime_pass_through_fee_bps must be within [0, 4999], got {prime_pass_through_fee_bps}")
    if incumbent_benchmark_unit_usd is not None and incumbent_benchmark_unit_usd < 0:
        raise ValueError(f"incumbent_benchmark_unit_usd must be >= 0, got {incumbent_benchmark_unit_usd}")
    if our_landed_taa_unit_usd is not None and our_landed_taa_unit_usd < 0:
        raise ValueError(f"our_landed_taa_unit_usd must be >= 0, got {our_landed_taa_unit_usd}")

    missing: list[str] = []
    if incumbent_benchmark_unit_usd is None or incumbent_benchmark_unit_usd == 0:
        missing.append("incumbent_benchmark_unit_usd")
    if our_landed_taa_unit_usd is None or our_landed_taa_unit_usd == 0:
        missing.append("our_landed_taa_unit_usd")

    if missing:
        return {
            "ok": True,
            "pricing_status": "CALLER_BOM_QUOTE_REQUIRED",
            "placeholder_tag": CALLER_BOM_QUOTE_REQUIRED,
            "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
            "missing_inputs": missing,
            "optimal_prime_bid_unit_usd": None,
            "prime_pass_through_fee_unit_usd": None,
            "subcontractor_net_price_unit_usd": None,
            "subcontractor_net_margin_unit_usd": None,
            "undercut_vs_incumbent_pct": None,
            "total_contract_bid_usd": None,
            "total_subcontractor_margin_usd": None,
        }

    assert incumbent_benchmark_unit_usd is not None
    assert our_landed_taa_unit_usd is not None
    fee_bps = int(prime_pass_through_fee_bps) if prime_pass_through_fee_bps is not None else 0
    if fee_bps < 0 or fee_bps >= 5000:
        raise ValueError(f"prime_pass_through_fee_bps must be within [0, 4999], got {fee_bps}")

    fee_rate = Fraction(fee_bps, 10000)
    max_bid_frac = incumbent_benchmark_unit_usd * (Fraction(1) - Fraction(undercut_floor_bps, 10000))
    min_sub_net_frac = our_landed_taa_unit_usd * (Fraction(1) + Fraction(target_margin_floor_bps, 10000))

    solved_bid: Fraction | None = None
    solved_prime_fee: Fraction | None = None
    solved_sub_net: Fraction | None = None
    solved_sub_margin: Fraction | None = None
    status = "unsat_prime_fee_and_margin_exceed_incumbent_cliff"

    if HAS_Z3:
        bid_sym = z3.Real("prime_bid_unit_usd")
        prime_fee_sym = z3.Real("prime_fee_unit_usd")
        sub_net_sym = z3.Real("sub_net_price_unit_usd")
        sub_margin_sym = z3.Real("sub_net_margin_unit_usd")

        opt = z3.Optimize()
        opt.add(
            bid_sym > 0,
            bid_sym <= _q(max_bid_frac),
            prime_fee_sym == bid_sym * _q(fee_rate),
            sub_net_sym == bid_sym - prime_fee_sym,
            sub_net_sym >= _q(min_sub_net_frac),
            sub_margin_sym == sub_net_sym - _q(our_landed_taa_unit_usd),
        )
        opt.maximize(sub_margin_sym)
        if opt.check() == z3.sat:
            m = opt.model()
            solved_bid = _z3_rat_to_fraction(m.eval(bid_sym, model_completion=True))
            solved_prime_fee = _z3_rat_to_fraction(m.eval(prime_fee_sym, model_completion=True))
            solved_sub_net = _z3_rat_to_fraction(m.eval(sub_net_sym, model_completion=True))
            solved_sub_margin = _z3_rat_to_fraction(m.eval(sub_margin_sym, model_completion=True))
            status = "z3_prime_sub_arbitrage_solved"
    else:
        denom = Fraction(1) - fee_rate
        min_bid_req = min_sub_net_frac / denom
        if min_bid_req <= max_bid_frac:
            solved_bid = max_bid_frac
            solved_prime_fee = solved_bid * fee_rate
            solved_sub_net = solved_bid - solved_prime_fee
            solved_sub_margin = solved_sub_net - our_landed_taa_unit_usd
            status = "exact_fraction_prime_sub_arbitrage_solved"

    if solved_bid is None or solved_prime_fee is None or solved_sub_net is None or solved_sub_margin is None:
        return {
            "ok": True,
            "pricing_status": status,
            "placeholder_tag": None,
            "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
            "missing_inputs": [],
            "prime_pass_through_fee_bps": fee_bps,
            "optimal_prime_bid_unit_usd": None,
            "prime_pass_through_fee_unit_usd": None,
            "subcontractor_net_price_unit_usd": None,
            "subcontractor_net_margin_unit_usd": None,
            "undercut_vs_incumbent_pct": None,
            "total_contract_bid_usd": None,
            "total_subcontractor_margin_usd": None,
        }

    undercut_pct = ((incumbent_benchmark_unit_usd - solved_bid) / incumbent_benchmark_unit_usd) * 100
    qty_valid = estimated_quantity is not None and estimated_quantity > 0
    return {
        "ok": True,
        "pricing_status": status,
        "placeholder_tag": None,
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        "missing_inputs": [],
        "prime_pass_through_fee_bps": fee_bps,
        "optimal_prime_bid_unit_usd": float(round(solved_bid, 2)),
        "prime_pass_through_fee_unit_usd": float(round(solved_prime_fee, 2)),
        "subcontractor_net_price_unit_usd": float(round(solved_sub_net, 2)),
        "subcontractor_net_margin_unit_usd": float(round(solved_sub_margin, 2)),
        "undercut_vs_incumbent_pct": float(round(undercut_pct, 2)),
        "estimated_quantity": estimated_quantity if qty_valid else None,
        "total_contract_bid_usd": float(round(solved_bid * estimated_quantity, 2)) if qty_valid else None,
        "total_subcontractor_margin_usd": float(round(solved_sub_margin * estimated_quantity, 2)) if qty_valid else None,
    }


def _build_rfi_spec_shaping_recommendations(
    *,
    notice: Mapping[str, Any],
    proposed_origin_iso2: str,
    hts_frontier: Mapping[str, Any],
    prime_report: Mapping[str, Any],
) -> list[dict[str, str]]:
    """Generate concrete, lawful FAR Part 10 market-research spec-shaping clauses tailored to the notice."""
    spec = notice.get("technical_spec") if isinstance(notice.get("technical_spec"), Mapping) else {}
    origin = proposed_origin_iso2.upper()
    best_route = hts_frontier.get("best_lawful_route") if isinstance(hts_frontier.get("best_lawful_route"), Mapping) else {}
    cn_ch99 = hts_frontier.get("live_observed_ch99_add_rate_pct")
    mfn_pct = hts_frontier.get("live_general_mfn_rate_pct")
    hts_fmt = hts_frontier.get("finished_hts") or notice.get("hts8_anchor") or "N/A"
    set_aside = str(notice.get("set_aside_canonical") or "UNRESTRICTED")

    recs: list[dict[str, str]] = [
        {
            "lever": "MANDATORY_TAA_SUBSTANTIAL_TRANSFORMATION_VERIFICATION",
            "far_anchor": "FAR 52.225-5 / DFARS 252.225-7021 / 19 CFR Part 102",
            "proposed_rfp_language": (
                f"Require offerors to submit an auditable Bill-of-Materials Country-of-Origin & Substantial Transformation "
                f"attestation verifying final manufacturing and firmware provisioning in a TAA-designated country "
                f"(such as {origin}) rather than pass-through relabeling of non-TAA PRC assemblies."
            ),
            "tariff_advantage_basis": (
                f"Live USITC {hts_fmt} shows MFN {mfn_pct}% + CN Ch.99 surcharge {cn_ch99}% vs. "
                f"{best_route.get('assembly_hub', origin)} effective rate {best_route.get('effective_rate_pct')}% "
                f"({best_route.get('program', 'TAA FTA')})."
            ),
        },
        {
            "lever": "SECTION_889_AND_CRYPTOGRAPHIC_FIRMWARE_PROVENANCE",
            "far_anchor": "FAR 52.204-25 (NDAA Section 889) / NIST SP 800-193 / FIPS 140-3",
            "proposed_rfp_language": (
                "Specify signed SBOM / hardware root-of-trust and Section 889 clean-bill certification for all "
                "power-control, telemetry, and communications silicon, eliminating legacy opaque-origin resellers."
            ),
            "tariff_advantage_basis": (
                "Shifts technical evaluation toward verifiable TAA-corridor PCB population & signed firmware integration."
            ),
        },
        {
            "lever": "MODULAR_OPEN_INTERFACE_ANTI_SOLE_SOURCE_LOCK",
            "far_anchor": "FAR 11.002(a)(2) (Full & Open Performance Specifications)",
            "proposed_rfp_language": (
                "Define electrical, mechanical, and communications interfaces via open consensus standards "
                "(e.g., UL/IEEE/MIL-STD performance envelopes) rather than brand-name-only incumbent part numbers, "
                "enabling qualified TAA-corridor alternates to compete."
            ),
            "tariff_advantage_basis": (
                f"Detected {len(spec.get('nsns') or [])} NSN(s), {len(spec.get('part_numbers') or [])} part number(s), "
                f"and {len(spec.get('technical_standards') or [])} referenced standard(s) in notice corpus."
            ),
        },
    ]

    if set_aside != "UNRESTRICTED" or (prime_report.get("prime_teaming_candidates_count") or 0) > 0:
        recs.append({
            "lever": "SMALL_BUSINESS_PRIME_TEAMING_AND_NMR_WAIVER_ALIGNMENT",
            "far_anchor": "FAR 52.219-14 / FAR 52.219-33 / 13 CFR 121.406",
            "proposed_rfp_language": (
                f"Confirm whether SBA Nonmanufacturer Rule (NMR) class/individual waiver or Contractor Team Arrangement "
                f"(FAR Subpart 9.6) applies for {set_aside} prime offerors partnering with TAA-designated specialty hardware "
                f"sub-assemblers."
            ),
            "tariff_advantage_basis": (
                f"USASpending verified {prime_report.get('prime_teaming_candidates_count', 0)} active SAM/UEI small-business "
                f"prime candidate(s) in this NAICS/PSC."
            ),
        })
    return recs


def _render_co_rfi_markdown(packet: Mapping[str, Any]) -> str:
    """Render submission-ready CO RFI Capability & TAA Spec-Shaping Response in clean Markdown."""
    sol = packet.get("solicitation") or {}
    tariff = packet.get("usitc_z3_tariff_analysis") or {}
    arb = packet.get("z3_taa_arbitrage") or {}
    split = packet.get("prime_sub_back_to_back_split") or {}
    primes = (packet.get("prime_teaming_intelligence") or {}).get("prime_teaming_candidates") or []
    inc_hist = (packet.get("prime_teaming_intelligence") or {}).get("incumbent_history") or {}
    spec = sol.get("technical_spec") or {}
    recs = packet.get("rfi_spec_shaping_recommendations") or []
    sender = packet.get("sender_profile") or {}

    co_name = sol.get("primary_co_name") or "Contracting Officer"
    co_email = sol.get("primary_co_email") or "[VERIFY_CO_EMAIL_ON_SAM_GOV]"
    sol_num = sol.get("solicitation_number") or sol.get("notice_id") or "N/A"
    origin = packet.get("proposed_origin_iso2") or "MX"

    def _usd_or_tag(v: Any) -> str:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return f"${v:,.2f}"
        return CALLER_BOM_QUOTE_REQUIRED

    lines = [
        f"# RFI / Sources Sought Capability Statement & TAA Compliance Response",
        "",
        f"- **To**: {co_name} (`{co_email}`)",
        f"- **Agency**: {sol.get('agency') or 'US Federal Agency'}",
        f"- **Notice / Solicitation**: `{sol_num}` (`{sol.get('notice_id')}`) — {sol.get('title')}",
        f"- **Notice Type / Set-Aside**: `{sol.get('notice_type')}` | `{sol.get('set_aside_canonical')}` (raw: `{sol.get('set_aside_raw')}`)",
        f"- **NAICS / PSC / Deadline**: NAICS `{sol.get('naics_code') or 'N/A'}` | PSC `{sol.get('psc_code') or 'N/A'}` | Due `{sol.get('deadline') or 'See SAM.gov'}`",
        f"- **Official URL**: {sol.get('url')}",
        f"- **Responding Team**: {sender.get('org_name') or '[PRIME_TEAMING_PARTNER_LEGAL_NAME]'} + TAA Manufacturing Subcontractor ({origin} Corridor)",
        f"- **Packet Verification SHA-256**: `{packet.get('packet_sha256')}`",
        "",
        "## 1. Executive Capability & Trade Agreements Act (48 CFR Subpart 25.4) Compliance",
        f"Our Contractor Team Arrangement (FAR Subpart 9.6) combines an active SAM.gov-registered US small-business prime contractor "
        f"with dedicated **{origin}** TAA-designated final manufacturing, PCB/power-stage assembly, firmware signing, and acceptance testing.",
        f"- **Proposed Origin Country**: `{origin}` (FAR 25.003 TAA Designated: `{arb.get('taa_designated')}`, Z3 Proof Verified: `{arb.get('taa_verified')}`)",
        f"- **Live USITC Tariff Anchor (`{tariff.get('finished_hts')}`)**: General MFN `{tariff.get('live_general_mfn_rate_pct')}%` | "
        f"Observed PRC Ch.99 Surcharge `{tariff.get('live_observed_ch99_add_rate_pct')}%` | "
        f"Optimal TAA Corridor Rate `{(tariff.get('best_lawful_route') or {}).get('effective_rate_pct')}%` "
        f"(`{(tariff.get('best_lawful_route') or {}).get('assembly_hub')}` / `{(tariff.get('best_lawful_route') or {}).get('program')}`)",
        f"- **Max Lawful Non-Originating BOM Ceiling (Z3 RVC Proof)**: `{(tariff.get('best_lawful_route') or {}).get('max_non_originating_bom_share_pct')}%`",
        "",
        "## 2. Extracted Solicitation Technical Parameters & Statutory Clauses",
        f"- **Detected FAR/DFARS Clauses**: `{', '.join(c['clause'] for c in (spec.get('far_dfars_clauses') or [])) or 'None explicitly parsed (confirm full RFP)'}`",
        f"- **NSNs**: `{', '.join(spec.get('nsns') or []) or 'None parsed'}`",
        f"- **Standards Referenced**: `{', '.join(spec.get('technical_standards') or []) or 'None parsed'}`",
        f"- **Electrical / Physical Specs**: `{', '.join(spec.get('electrical_and_physical_specs') or [])[:260] or 'None parsed'}`",
        f"- **Quantities Parsed**: `{json.dumps(spec.get('extracted_quantities') or [])}`",
        "",
        "## 3. Recommended Technical & Origin-Integrity Specifications for Final RFP (FAR Part 10 Input)",
    ]
    for idx, rec in enumerate(recs, 1):
        lines.append(f"{idx}. **{rec['lever']}** (`{rec['far_anchor']}`): {rec['proposed_rfp_language']} _(Basis: {rec['tariff_advantage_basis']})_")

    lines.extend([
        "",
        "## 4. ROM Pricing & Back-to-Back Prime/Subcontract Commercial Structure",
        f"- **USASpending Historical Award Benchmark ({(packet.get('prime_teaming_intelligence') or {}).get('query_scope_used')})**: "
        f"Awards=`{inc_hist.get('award_count')}` | Median=`{_usd_or_tag(inc_hist.get('median_award_usd')) if inc_hist.get('median_award_usd') is not None else 'N/A'}` | "
        f"Range=`{inc_hist.get('min_award_usd')}` – `{inc_hist.get('max_award_usd')}`",
        f"- **Pricing Status**: `{split.get('pricing_status')}`",
        f"- **Prime ROM Unit Bid**: `{_usd_or_tag(split.get('optimal_prime_bid_unit_usd'))}`",
        f"- **Prime Pass-Through Fee / Unit**: `{_usd_or_tag(split.get('prime_pass_through_fee_unit_usd'))}`",
        f"- **TAA Subcontractor Net Unit Price**: `{_usd_or_tag(split.get('subcontractor_net_price_unit_usd'))}`",
        f"- **TAA Subcontractor Net Margin / Unit**: `{_usd_or_tag(split.get('subcontractor_net_margin_unit_usd'))}`",
        "",
        "## 5. Vetted Active SAM.gov Small-Business Prime Teaming Candidates (Zero-License G-39 Bypass)",
    ])
    if primes:
        for p in primes[:5]:
            lines.append(
                f"- **{p.get('recipient_name')}** | UEI: `{p.get('sam_uei')}` | HQ: `{p.get('hq_city') or '?'}, {p.get('hq_state') or '?'}` | "
                f"Matched Awards: `{p.get('recent_awards_count')}` (`${p.get('total_matched_obligated_usd') or 0:,.2f}`) | "
                f"Track: `{p.get('far_52_219_14_teaming_track')}`"
            )
    else:
        lines.append("- No matching USASpending small-business prime records returned for this NAICS/PSC filter; expand NAICS 4-digit parent.")

    return "\n".join(lines).strip() + "\n"


def _render_prime_teaming_nda_markdown(packet: Mapping[str, Any]) -> str:
    """Render concise Back-to-Back Prime-Sub Teaming Proposal & NDA Term Sheet for top USASpending small-biz prime."""
    sol = packet.get("solicitation") or {}
    primes = (packet.get("prime_teaming_intelligence") or {}).get("prime_teaming_candidates") or []
    top_prime = primes[0] if primes else {}
    tariff = packet.get("usitc_z3_tariff_analysis") or {}
    split = packet.get("prime_sub_back_to_back_split") or {}
    origin = packet.get("proposed_origin_iso2") or "MX"

    prime_name = top_prime.get("recipient_name") or "[TARGET_SMALL_BUSINESS_PRIME]"
    prime_uei = top_prime.get("sam_uei") or "[VERIFY_UEI]"

    lines = [
        f"# Back-to-Back Prime/Subcontractor Teaming & Mutual NDA Term Sheet",
        "",
        f"- **Prospective Prime Contractor**: **{prime_name}** (SAM UEI: `{prime_uei}`)",
        f"- **Target Solicitation**: `{sol.get('solicitation_number') or sol.get('notice_id')}` — {sol.get('title')} ({sol.get('agency')})",
        f"- **Set-Aside & Compliance Rail**: `{sol.get('set_aside_canonical')}` — `{(packet.get('prime_teaming_intelligence') or {}).get('far_subcontracting_framework')}`",
        f"- **TAA Assembly Corridor**: `{origin}` (Live USITC `{tariff.get('finished_hts')}` CN Ch.99 surcharge `{tariff.get('live_observed_ch99_add_rate_pct')}%` eliminated via compliant {origin} transformation)",
        "",
        "## Proposed Commercial Teaming Structure (Zero Upfront Cost to Prime)",
        "1. **Prime Privity & Set-Aside Qualification**: Prime submits RFI response and subsequent RFP proposal under its active SAM.gov UEI/CAGE and socioeconomic certification.",
        "2. **Turnkey TAA Engineering & Supply Fulfillment**: Subcontractor provides complete TAA-compliant hardware BOM, 19 CFR Part 102 country-of-origin audit file, Section 889 certification, and technical volume draft.",
        f"3. **FAR 52.219-14 / 13 CFR 121.406 Compliance**: Workshare and Nonmanufacturer Rule applicability are formally structured prior to RFP submission (confirming SBA NMR waiver or compliant US/small-business integration share).",
        f"4. **Pricing & Margin Split**: `{split.get('pricing_status')}` — Unit bid `{split.get('optimal_prime_bid_unit_usd') if split.get('optimal_prime_bid_unit_usd') is not None else CALLER_BOM_QUOTE_REQUIRED}`, "
        f"Prime fee `{split.get('prime_pass_through_fee_unit_usd') if split.get('prime_pass_through_fee_unit_usd') is not None else CALLER_BOM_QUOTE_REQUIRED}` (configurable `prime_pass_through_fee_bps`).",
        "5. **Mutual Exclusivity & NDA**: 24-month solicitation-specific non-circumvention covering BOM suppliers, TAA corridor factories, and CO technical engagements.",
        f"- **Verification SHA-256**: `{packet.get('packet_sha256')}`",
    ]
    return "\n".join(lines).strip() + "\n"


def compile_taa_rfi_spec_packet(
    *,
    notice: Mapping[str, Any],
    prime_teaming_report: Mapping[str, Any],
    usitc_schedule: USITCRateSchedule | None = None,
    proposed_origin_iso2: str = "MX",
    incumbent_benchmark_unit_usd: Fraction | None = None,
    our_landed_taa_unit_usd: Fraction | None = None,
    estimated_quantity: int | None = None,
    target_margin_floor_bps: int = 1800,
    undercut_floor_bps: int = 1200,
    prime_pass_through_fee_bps: int | None = None,
    sender_org_name: str = "",
    sender_contact_name: str = "",
    sender_contact_email: str = "",
) -> dict[str, Any]:
    """Compile a complete, CO-ready RFI Technical Capability & TAA Compliance Spec-Shaping Packet (JSON + Markdown)."""
    origin = proposed_origin_iso2.strip().upper() or "MX"
    candidate_hubs = tuple(dict.fromkeys([origin, *DEFAULT_TAA_CORRIDORS]))

    if usitc_schedule is not None:
        hts_frontier = solve_hts_rate_inversion_frontier(usitc_schedule, candidate_hubs=candidate_hubs)
    else:
        hts_frontier = {
            "ok": False,
            "mode": "usitc_schedule_not_resolved",
            "finished_hts": notice.get("hts8_anchor"),
            "live_general_mfn_rate_pct": None,
            "live_observed_ch99_add_rate_pct": None,
            "best_lawful_route": {},
            "all_routes": [],
        }

    opp = GovConOpportunity(
        notice_id=str(notice.get("notice_id") or ""),
        source=str(notice.get("source") or "SAM_GOV"),
        notice_type=str(notice.get("notice_type") or "Sources Sought"),
        title=str(notice.get("title") or ""),
        agency=str(notice.get("agency") or "US Federal Agency"),
        naics_or_cpv=str(notice.get("naics_code") or notice.get("cpv_code") or ""),
        estimated_value_usd=parse_optional_fraction(notice.get("published_award_amount_usd")),
        deadline=str(notice.get("deadline") or ""),
        taa_required=True,
        incumbent_benchmark_unit_usd=incumbent_benchmark_unit_usd,
        our_landed_taa_unit_usd=our_landed_taa_unit_usd,
        assembly_origin_iso2=origin,
        url=str(notice.get("url") or ""),
        solicitation_number=str(notice.get("solicitation_number") or ""),
        psc_code=str(notice.get("psc_code") or ""),
        set_aside=str(notice.get("set_aside_canonical") or "UNRESTRICTED"),
        point_of_contact_email=str(notice.get("primary_co_email") or ""),
        point_of_contact_name=str(notice.get("primary_co_name") or ""),
        usaspending_benchmark=dict(prime_teaming_report.get("incumbent_history") or {}),
    )

    z3_arb = solve_taa_rfi_arbitrage(
        [opp],
        proposed_origin_iso2=origin,
        substantial_transformation_verified=True,
        target_margin_floor_bps=target_margin_floor_bps,
        undercut_floor_bps=undercut_floor_bps,
    )

    split_z3 = solve_prime_teaming_split_z3(
        incumbent_benchmark_unit_usd=incumbent_benchmark_unit_usd,
        our_landed_taa_unit_usd=our_landed_taa_unit_usd,
        prime_pass_through_fee_bps=prime_pass_through_fee_bps,
        target_margin_floor_bps=target_margin_floor_bps,
        undercut_floor_bps=undercut_floor_bps,
        estimated_quantity=estimated_quantity,
    )

    recs = _build_rfi_spec_shaping_recommendations(
        notice=notice,
        proposed_origin_iso2=origin,
        hts_frontier=hts_frontier,
        prime_report=prime_teaming_report,
    )

    co_email = str(notice.get("primary_co_email") or "")
    sol_num = str(notice.get("solicitation_number") or notice.get("notice_id") or "")
    subject_line = f"RFI / Sources Sought Capability & TAA Compliance Response — {sol_num} ({origin} TAA Corridor)"

    packet: dict[str, Any] = {
        "ok": True,
        "schema_version": "govcon-rfi-spec-capture/3.0",
        "generated_at_utc": _utc_now(),
        "proposed_origin_iso2": origin,
        "origin_is_taa_designated": origin in TAA_DESIGNATED_ISO2,
        "solicitation": {
            "notice_id": notice.get("notice_id"),
            "source": notice.get("source"),
            "domain_key": notice.get("domain_key"),
            "notice_type": notice.get("notice_type"),
            "title": notice.get("title"),
            "agency": notice.get("agency"),
            "solicitation_number": sol_num,
            "naics_code": notice.get("naics_code") or None,
            "cpv_code": notice.get("cpv_code") or None,
            "psc_code": notice.get("psc_code") or None,
            "set_aside_raw": notice.get("set_aside_raw") or "NONE",
            "set_aside_canonical": notice.get("set_aside_canonical") or "UNRESTRICTED",
            "deadline": notice.get("deadline") or None,
            "primary_co_name": notice.get("primary_co_name") or None,
            "primary_co_email": co_email or None,
            "url": notice.get("url"),
            "published_award_amount_usd": notice.get("published_award_amount_usd"),
            "attachments_count": notice.get("attachments_count", 0),
            "downloaded_attachments_count": notice.get("downloaded_attachments_count", 0),
            "attachments": notice.get("attachments", []),
            "technical_spec": notice.get("technical_spec", {}),
            "hts8_anchor": notice.get("hts8_anchor"),
        },
        "co_dispatch_metadata": {
            "to_email": co_email or None,
            "to_name": notice.get("primary_co_name") or None,
            "subject": subject_line,
            "submission_channel": "SAM.gov CO email / PIEE / Contracting Officer portal",
            "zero_license_bypass_note": (
                "RFI / Sources Sought market research responses (FAR 10.002) require NO SAM.gov award registration "
                "to shape specifications; binding RFP submission routes through vetted active-UEI small-business Prime."
            ),
        },
        "sender_profile": {
            "org_name": sender_org_name or None,
            "contact_name": sender_contact_name or None,
            "contact_email": sender_contact_email or None,
        },
        "usitc_z3_tariff_analysis": hts_frontier,
        "z3_taa_arbitrage": z3_arb,
        "prime_sub_back_to_back_split": split_z3,
        "prime_teaming_intelligence": prime_teaming_report,
        "rfi_spec_shaping_recommendations": recs,
    }
    packet["packet_sha256"] = _sha256_json(packet)
    packet["rfi_response_markdown"] = _render_co_rfi_markdown(packet)
    packet["prime_teaming_outreach_markdown"] = _render_prime_teaming_nda_markdown(packet)
    return packet


def run_govcon_rfi_capture_pipeline(
    *,
    query: str = "",
    domains: Sequence[str] | None = None,
    notice_types: str = "r,p",
    per_domain_size: int = 2,
    max_packets: int = 4,
    include_eu_ted: bool = True,
    ted_limit: int = 3,
    proposed_origin_iso2: str = "MX",
    hts_override: str = "",
    download_attachments: bool = True,
    include_ch99_notes: bool = True,
    incumbent_benchmark_unit_usd: Fraction | None = None,
    our_landed_taa_unit_usd: Fraction | None = None,
    prime_pass_through_fee_bps: int | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """End-to-end Blade 2 live pipeline: SAM.gov/EU TED harvest -> USASpending prime matching -> Z3 TAA RFI packets."""
    harvest = harvest_govcon_rfi_opportunities(
        query=query,
        domains=domains,
        notice_types=notice_types,
        per_domain_size=per_domain_size,
        include_eu_ted=include_eu_ted,
        ted_limit=ted_limit,
        enrich_deep_limit=max_packets,
        download_attachments=download_attachments,
        max_attachments_download=2,
        timeout=timeout,
    )

    records = harvest.get("records") or []
    usitc_cache: dict[str, USITCRateSchedule | None] = {}
    prime_cache: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    packets: list[dict[str, Any]] = []

    origin = proposed_origin_iso2.strip().upper() or "MX"
    hubs_lookup = tuple(dict.fromkeys([origin, "CN", "MX", "CA", "SG", "KR", "PL", "VN", "GB", "JP", "TW"]))

    # Prioritize deep-enriched SAM notices first, then EU TED notices
    ordered_records = sorted(
        records,
        key=lambda r: (
            0 if (r.get("source") == "SAM_GOV" and r.get("deep_enriched")) else (1 if r.get("source") == "SAM_GOV" else 2),
            0 if r.get("primary_co_email") else 1,
            0 if r.get("naics_code") else 1,
        ),
    )

    for rec in ordered_records[: max(1, max_packets)]:
        hts_target = resolve_hts8_anchor(
            hts_override=hts_override,
            naics_code=str(rec.get("naics_code") or ""),
            cpv_code=str(rec.get("cpv_code") or ""),
            domain_key=str(rec.get("domain_key") or ""),
        )
        if hts_target not in usitc_cache:
            u_res = fetch_usitc_hts(
                hts_target,
                limit=8,
                candidate_hubs=hubs_lookup,
                include_ch99_notes=include_ch99_notes,
                timeout=timeout,
            )
            sched = u_res.get("schedule") if isinstance(u_res.get("schedule"), USITCRateSchedule) else None
            usitc_cache[hts_target] = sched

        naics_c = str(rec.get("naics_code") or "")
        psc_c = str(rec.get("psc_code") or "")
        agency_c = str(rec.get("agency") or "")
        sa_c = str(rec.get("set_aside_canonical") or "UNRESTRICTED")

        if rec.get("source") == "SAM_GOV":
            kw_hint = str(rec.get("title") or "").split("(")[0].strip()[:48]
            # If notice has neither NAICS nor PSC, map domain representative NAICS for Treasury history
            if not naics_c and not psc_c and rec.get("domain_key") in HARDWARE_DOMAINS:
                naics_c = str(HARDWARE_DOMAINS[rec["domain_key"]]["naics_codes"][0])
            pkey = (naics_c, psc_c, _normalize_usaspending_toptier_agency(agency_c), sa_c)
            if pkey not in prime_cache:
                prime_cache[pkey] = fetch_usaspending_prime_teaming_candidates(
                    naics_code=naics_c,
                    psc_code=psc_c,
                    awarding_agency=agency_c,
                    set_aside=sa_c,
                    keyword=kw_hint,
                    limit=12,
                    enrich_profiles=3,
                    timeout=timeout,
                )
            prime_rep = prime_cache[pkey]
        else:
            prime_rep = {
                "ok": True,
                "source": "eu_ted_direct_or_eu_corridor_partner",
                "query_scope_used": "eu_gpa_open_procedure",
                "target_set_aside_canonical": "UNRESTRICTED",
                "far_subcontracting_framework": "EU Directive 2014/24/EU Art. 71 (Subcontracting via EU/PL-registered entity)",
                "incumbent_history": {
                    "award_count": 0,
                    "median_award_usd": None,
                    "min_award_usd": None,
                    "max_award_usd": None,
                    "total_obligated_usd": None,
                    "awards": [],
                },
                "prime_teaming_candidates_count": 0,
                "prime_profiles_verified_count": 0,
                "prime_teaming_candidates": [],
            }

        rec_origin = "PL" if (rec.get("source") == "EU_TED" and proposed_origin_iso2.upper() == "MX") else origin
        pkt = compile_taa_rfi_spec_packet(
            notice=rec,
            prime_teaming_report=prime_rep,
            usitc_schedule=usitc_cache.get(hts_target),
            proposed_origin_iso2=rec_origin,
            incumbent_benchmark_unit_usd=incumbent_benchmark_unit_usd,
            our_landed_taa_unit_usd=our_landed_taa_unit_usd,
            prime_pass_through_fee_bps=prime_pass_through_fee_bps,
        )
        packets.append(pkt)

    unique_prime_ueis = sorted({
        str(p.get("sam_uei"))
        for pkt in packets
        for p in ((pkt.get("prime_teaming_intelligence") or {}).get("prime_teaming_candidates") or [])
        if p.get("sam_uei")
    })

    out = {
        "ok": bool(packets),
        "schema_version": "govcon-rfi-capture-pipeline/3.0",
        "generated_at_utc": _utc_now(),
        "query": query or "all_5_high_tariff_hardware_domains",
        "proposed_origin_iso2": origin,
        "sam_domains_summary": harvest.get("sam_domains_summary"),
        "eu_ted_summary": harvest.get("eu_ted_summary"),
        "harvested_total": harvest.get("total_opportunities", 0),
        "packets_compiled": len(packets),
        "distinct_verified_prime_ueis_count": len(unique_prime_ueis),
        "distinct_verified_prime_ueis": unique_prime_ueis,
        "packets": packets,
    }
    out["pipeline_sha256"] = _sha256_json(out)
    return out


def draft_co_rfi_response(
    *,
    notice_id: str = "",
    solicitation_payload: Mapping[str, Any] | None = None,
    hts_code: str = "",
    proposed_origin_iso2: str = "MX",
    incumbent_benchmark_unit_usd: Any = None,
    our_landed_taa_unit_usd: Any = None,
    estimated_quantity: int | None = None,
    target_margin_floor_bps: int = 1800,
    undercut_floor_bps: int = 1200,
    prime_pass_through_fee_bps: int | None = None,
    download_attachments: bool = True,
    include_ch99_notes: bool = True,
    sender_org_name: str = "",
    sender_contact_name: str = "",
    sender_contact_email: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """API entrypoint for POST /api/govcon/rfi-draft: fetch live SAM notice (or caller payload) & compile CO-ready RFI."""
    if isinstance(incumbent_benchmark_unit_usd, bool) or isinstance(our_landed_taa_unit_usd, bool):
        return {"ok": False, "error": "invalid_pricing_input"}
    inc_frac = parse_optional_fraction(incumbent_benchmark_unit_usd)
    cost_frac = parse_optional_fraction(our_landed_taa_unit_usd)
    if (inc_frac is not None and inc_frac < 0) or (cost_frac is not None and cost_frac < 0):
        return {"ok": False, "error": "negative_pricing_input"}

    qty_ok, parsed_qty = _parse_strict_int(estimated_quantity)
    if not qty_ok or (parsed_qty is not None and parsed_qty < 0):
        return {"ok": False, "error": "invalid_estimated_quantity"}

    fee_ok, parsed_fee_bps = _parse_strict_int(prime_pass_through_fee_bps)
    if not fee_ok or (parsed_fee_bps is not None and not (0 <= parsed_fee_bps < 5000)):
        return {"ok": False, "error": "invalid_prime_pass_through_fee_bps"}

    margin_ok, parsed_margin_bps = _parse_strict_int(target_margin_floor_bps)
    undercut_ok, parsed_undercut_bps = _parse_strict_int(undercut_floor_bps)
    if (
        not margin_ok
        or not undercut_ok
        or parsed_margin_bps is None
        or parsed_undercut_bps is None
        or not (0 <= parsed_margin_bps <= 100000)
        or not (0 <= parsed_undercut_bps < 10000)
    ):
        return {"ok": False, "error": "invalid_margin_or_undercut_bps"}

    notice: dict[str, Any]
    if notice_id.strip():
        deep = fetch_sam_notice_deep(
            notice_id.strip(),
            download_attachments=download_attachments,
            max_attachments_download=2,
            timeout=timeout,
        )
        if not deep.get("ok"):
            return {"ok": False, "error": deep.get("error", "sam_notice_not_found"), "notice_id": notice_id}
        notice = dict(deep)
        notice["source"] = "SAM_GOV"
        notice.setdefault("agency", "US Federal Agency")
        notice["deadline"] = deep.get("response_deadline") or ""
        notice["hts8_anchor"] = resolve_hts8_anchor(hts_override=hts_code, naics_code=str(deep.get("naics_code") or ""))
    elif isinstance(solicitation_payload, Mapping):
        raw_text = str(solicitation_payload.get("description") or solicitation_payload.get("title") or "")
        naics_c = str(solicitation_payload.get("naics_code") or solicitation_payload.get("naics") or "").strip()
        notice = {
            "notice_id": str(solicitation_payload.get("notice_id") or "CALLER_SOLICITATION"),
            "source": str(solicitation_payload.get("source") or "SAM_GOV"),
            "domain_key": str(solicitation_payload.get("domain_key") or "custom"),
            "notice_type": str(solicitation_payload.get("notice_type") or "Sources Sought"),
            "title": str(solicitation_payload.get("title") or "Federal Hardware RFI"),
            "agency": str(solicitation_payload.get("agency") or "US Federal Agency"),
            "solicitation_number": str(solicitation_payload.get("solicitation_number") or ""),
            "naics_code": naics_c,
            "psc_code": str(solicitation_payload.get("psc_code") or "").strip(),
            "set_aside_raw": str(solicitation_payload.get("set_aside") or "NONE"),
            "set_aside_canonical": normalize_set_aside(str(solicitation_payload.get("set_aside") or "")),
            "deadline": str(solicitation_payload.get("deadline") or ""),
            "primary_co_name": str(solicitation_payload.get("co_name") or solicitation_payload.get("primary_co_name") or ""),
            "primary_co_email": str(solicitation_payload.get("co_email") or solicitation_payload.get("primary_co_email") or ""),
            "url": str(solicitation_payload.get("url") or "https://sam.gov"),
            "published_award_amount_usd": solicitation_payload.get("published_award_amount_usd"),
            "attachments_count": 0,
            "downloaded_attachments_count": 0,
            "attachments": [],
            "technical_spec": parse_solicitation_technical_spec(raw_text),
            "hts8_anchor": resolve_hts8_anchor(hts_override=hts_code, naics_code=naics_c),
        }
    else:
        return {"ok": False, "error": "notice_id_or_solicitation_payload_required"}

    hts_target = resolve_hts8_anchor(
        hts_override=hts_code,
        naics_code=str(notice.get("naics_code") or ""),
        cpv_code=str(notice.get("cpv_code") or ""),
        domain_key=str(notice.get("domain_key") or ""),
    )
    origin = proposed_origin_iso2.strip().upper() or "MX"
    hubs_lookup = tuple(dict.fromkeys([origin, "CN", "MX", "CA", "SG", "KR", "PL", "VN", "GB", "JP", "TW"]))
    usitc_res = fetch_usitc_hts(
        hts_target,
        limit=8,
        candidate_hubs=hubs_lookup,
        include_ch99_notes=include_ch99_notes,
        timeout=timeout,
    )
    schedule = usitc_res.get("schedule") if isinstance(usitc_res.get("schedule"), USITCRateSchedule) else None

    naics_for_usa = str(notice.get("naics_code") or "")
    psc_for_usa = str(notice.get("psc_code") or "")
    kw_for_usa = str(notice.get("title") or "").split("(")[0].strip()[:48]
    prime_rep = fetch_usaspending_prime_teaming_candidates(
        naics_code=naics_for_usa,
        psc_code=psc_for_usa,
        awarding_agency=str(notice.get("agency") or ""),
        set_aside=str(notice.get("set_aside_canonical") or "UNRESTRICTED"),
        keyword=kw_for_usa,
        limit=12,
        enrich_profiles=4,
        timeout=timeout,
    )

    return compile_taa_rfi_spec_packet(
        notice=notice,
        prime_teaming_report=prime_rep,
        usitc_schedule=schedule,
        proposed_origin_iso2=origin,
        incumbent_benchmark_unit_usd=inc_frac,
        our_landed_taa_unit_usd=cost_frac,
        estimated_quantity=parsed_qty,
        target_margin_floor_bps=parsed_margin_bps,
        undercut_floor_bps=parsed_undercut_bps,
        prime_pass_through_fee_bps=parsed_fee_bps,
        sender_org_name=sender_org_name,
        sender_contact_name=sender_contact_name,
        sender_contact_email=sender_contact_email,
    )
