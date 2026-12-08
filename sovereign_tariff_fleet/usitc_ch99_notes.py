"""Live Official USITC Chapter 99 Subchapter III U.S. Notes & exportList Ingestion Engine (Pure Stdlib).

Fetches and parses live USITC HTS release metadata (`releaseList`), Chapter 99 heading rates (`exportList`),
and official `Chapter 99` Subchapter III U.S. Notes PDF text with zero external binary/package dependencies
and release-keyed atomic disk caching. ZERO hardcoded HTS-to-tariff lookup tables.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Callable, Mapping, Sequence
import zlib

from .models import (
    EU27_ISO2,
    classify_ch99_entry,
    normalize_hts,
    parse_ch99_rate_details,
)

USITC_RELEASE_LIST_URL = "https://hts.usitc.gov/reststop/releaseList"
USITC_CH99_EXPORT_URL = (
    "https://hts.usitc.gov/reststop/exportList?from=9903.01.01&to=9903.99.99&format=JSON&styles=false"
)
USITC_CH99_PDF_URL = "https://hts.usitc.gov/reststop/file?release=currentRelease&filename=Chapter%2099"

INDEX_SCHEMA_VERSION = "usitc-ch99-notes-index/1.3"

_DEFAULT_HUBS_FOR_NOTE52: tuple[str, ...] = ("CN", "MX", "CA", "SG", "KR", "PL", "VN", "GB", "JP", "TW")

# In-process memory cache keyed by release_name (or "latest") for sub-millisecond warm lookups
_MEM_INDEX_CACHE: dict[str, dict[str, Any]] = {}

_PDF_TOKEN_RE = re.compile(
    r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)"
    r"\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+Tm"
    r"|(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+T[dD]"
    r"|\(((?:\\.|[^\\)])*)\)\s*Tj"
    r"|\[((?:[^\[\]]|\((?:\\.|[^\\)])*\))*)\]\s*TJ"
)

_PAGE_HEADER_RE = re.compile(
    r"Harmoniz\s*ed\s+Tariff\s+Schedule\s+of\s+the\s+United\s+States\s+Re\s*vision\s+\d+\s+\(\d{4}\)\s*\n"
    r"Annotated\s+for\s+Statistical\s+Reporting\s+Purposes\s*\n"
    r"XXII\s*\n"
    r"99\s*-\s*III\s*-\s*\d+\s*\n"
    r"(?:U\.S\.\s+Notes(?:\s*\(con\.\))?\s*\n)?",
    re.IGNORECASE,
)

_MONTHS: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_DATE_PAT = r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),\s*(\d{4})"


def _parse_us_date_token(month_str: str, day_str: str, year_str: str) -> date | None:
    m = _MONTHS.get(month_str.strip().rstrip(".").lower())
    if not m:
        return None
    try:
        return date(int(year_str), m, int(day_str))
    except ValueError:
        return None


def evaluate_ch99_temporal_status(
    text: str,
    *,
    as_of: date | None = None,
) -> tuple[str, str | None, str | None]:
    """Dynamically determine whether a Ch.99 heading/note text is active, expired, suspended, or future_effective."""
    today = as_of or datetime.now(timezone.utc).date()
    s = re.sub(r"\s+", " ", text or "").strip()
    if not s:
        return "active", None, None

    # Check explicit USITC compiler notes (handle both ASCII apostrophe and PDF symbol glyphs)
    for cm in re.finditer(r"\[Compiler.{0,4}s\s+note:([^\]]+)\]", s, re.IGNORECASE):
        body = cm.group(1).lower()
        if "suspended" in body:
            return "suspended", None, None
        if "terminated" in body or "have expired" in body or "has expired" in body or re.search(r"\bexpired\b", body):
            # Ignore notes that explicitly state only earlier subdivisions expired while current ones remain in effect
            if "now in effect" not in body:
                return "expired", None, None

    # Also catch explicit USITC exportList footnotes stating suspension/expiration without [Compiler's note:] brackets
    if re.search(r"\b(?:heading|subheading|provision)s?[^.;]{0,80}\b(?:are|is|have\s+been)\s+suspended\b", s, re.I):
        return "suspended", None, None
    if re.search(r"\bprovisions?\s+of\s+this\s+(?:heading|subheading)[^.;]{0,60}\bhave\s+expired\b", s, re.I):
        return "expired", None, None

    eff_from: date | None = None
    eff_until: date | None = None
    is_before_exclusive = False

    m_from = re.search(
        rf"(?:on\s+or\s+after(?:\s+12:01\s+a\.?m\.?[^.,;]{{0,40}}\bon)?)\s+{_DATE_PAT}",
        s,
        re.IGNORECASE,
    )
    if m_from:
        eff_from = _parse_us_date_token(m_from.group(1), m_from.group(2), m_from.group(3))

    m_before = re.search(
        rf"(?:(?:and|,)\s+(?:before|prior\s+to)|entered[^\.;]{{0,100}}\b(?:before|prior\s+to))"
        rf"(?:\s+12:01\s+a\.?m\.?[^.,;]{{0,40}}\bon)?\s+{_DATE_PAT}",
        s,
        re.IGNORECASE,
    )
    if m_before:
        dt_b = _parse_us_date_token(m_before.group(1), m_before.group(2), m_before.group(3))
        if dt_b is not None:
            eff_until = dt_b
            is_before_exclusive = True

    if eff_until is None:
        m_close = re.search(
            rf"\b(?:no\s+rate\s+of\s+duty|expired)[^.;]{{0,120}}\bafter\s+the\s+close\s+of\s+{_DATE_PAT}",
            s,
            re.IGNORECASE,
        )
        if m_close:
            eff_until = _parse_us_date_token(m_close.group(1), m_close.group(2), m_close.group(3))
            is_before_exclusive = False

    if eff_until is None:
        m_thru = re.search(rf"\bthrough\s+{_DATE_PAT}", s, re.IGNORECASE)
        if m_thru:
            eff_until = _parse_us_date_token(m_thru.group(1), m_thru.group(2), m_thru.group(3))
            is_before_exclusive = False

    from_iso = eff_from.isoformat() if eff_from else None
    until_iso = eff_until.isoformat() if eff_until else None

    if eff_until is not None:
        if (is_before_exclusive and today >= eff_until) or (not is_before_exclusive and today > eff_until):
            return "expired", from_iso, until_iso
    if eff_from is not None and today < eff_from:
        return "future_effective", from_iso, until_iso
    return "active", from_iso, until_iso


def _unescape_pdf_literal(s: str) -> str:
    return re.sub(r"\\([()\\])", r"\1", s)


def _extract_pdf_page_lines(raw_content: bytes) -> str:
    """Extract top-to-bottom, left-to-right text lines from a decompressed PDF page content stream."""
    txt = raw_content.decode("latin1", "replace")
    spans: list[tuple[float, float, str]] = []
    cur_x = 0.0
    cur_y = 0.0
    for tok in _PDF_TOKEN_RE.finditer(txt):
        if tok.group(5) is not None:
            cur_x = float(tok.group(5))
            cur_y = float(tok.group(6))
        elif tok.group(7) is not None:
            cur_x += float(tok.group(7))
            cur_y += float(tok.group(8))
        elif tok.group(9) is not None:
            spans.append((cur_y, cur_x, _unescape_pdf_literal(tok.group(9))))
        elif tok.group(10) is not None:
            parts = re.findall(r"\(((?:\\.|[^\\)])*)\)", tok.group(10))
            spans.append((cur_y, cur_x, "".join(_unescape_pdf_literal(p) for p in parts)))

    by_y: dict[float, list[tuple[float, str]]] = {}
    for y, x, text_chunk in spans:
        yk = round(y / 1.5) * 1.5
        by_y.setdefault(yk, []).append((x, text_chunk))

    out_lines: list[str] = []
    for yk in sorted(by_y.keys(), reverse=True):
        row = sorted(by_y[yk], key=lambda pair: pair[0])
        buf: list[str] = []
        prev_end: float | None = None
        for x, chunk in row:
            if prev_end is not None and (x - prev_end) > 12.0:
                buf.append("  ")
            buf.append(chunk)
            prev_end = x + len(chunk) * 4.2
        out_lines.append("".join(buf))
    return "\n".join(out_lines)


def extract_subchapter_iii_us_notes_text(pdf_bytes: bytes) -> str:
    """Extract ordered Subchapter III U.S. Notes plain text from official USITC Chapter 99 PDF (pure stdlib, low RAM)."""
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        return ""

    # Store (start, end) byte-slice offsets into pdf_bytes instead of copying 1,700+ stream buffers into RAM
    obj_spans: dict[int, tuple[int, int]] = {}
    unpacked_objs: dict[int, bytes] = {}
    obj_re = re.compile(rb"(\d+)\s+\d+\s+obj\b(.*?)endobj", re.S)
    for m in obj_re.finditer(pdf_bytes):
        obj_spans[int(m.group(1))] = (m.start(2), m.end(2))

    def _get_obj(num: int) -> bytes:
        if num in unpacked_objs:
            return unpacked_objs[num]
        sp = obj_spans.get(num)
        return pdf_bytes[sp[0] : sp[1]] if sp is not None else b""

    def _stream_filters(header_bytes: bytes) -> list[bytes]:
        m_arr = re.search(rb"/Filter\s*\[([^\]]*)\]", header_bytes)
        if m_arr:
            return re.findall(rb"/([A-Za-z0-9]+)", m_arr.group(1))
        m_one = re.search(rb"/Filter\s*/([A-Za-z0-9]+)", header_bytes)
        return [m_one.group(1)] if m_one else []

    # Unpack PDF 1.5/1.6 compressed Object Streams (/Type /ObjStm) so /Catalog & /Pages tree resolve in order
    for num, (s_off, e_off) in list(obj_spans.items()):
        head_probe = pdf_bytes[s_off : min(e_off, s_off + 256)]
        if b"/ObjStm" not in head_probe:
            continue
        body = pdf_bytes[s_off:e_off]
        m_first = re.search(rb"/First\s+(\d+)", body)
        m_n = re.search(rb"/N\s+(\d+)", body)
        ms = re.search(rb"stream\r?\n(.*?)\r?\nendstream", body, re.S)
        if not (m_first and m_n and ms):
            continue
        filters = _stream_filters(body[: ms.start()])
        if filters and filters != [b"FlateDecode"]:
            continue
        first = int(m_first.group(1))
        n_objs = int(m_n.group(1))
        raw = ms.group(1)
        if filters == [b"FlateDecode"]:
            try:
                raw = zlib.decompress(raw)
            except zlib.error:
                continue
        if first < 0 or first > len(raw) or n_objs <= 0:
            continue
        try:
            hdr_nums = [int(x) for x in raw[:first].split()]
        except ValueError:
            continue
        if len(hdr_nums) < 2 * n_objs:
            continue
        pairs = [(hdr_nums[2 * i], hdr_nums[2 * i + 1]) for i in range(n_objs)]
        content = raw[first:]
        for i, (onum, off) in enumerate(pairs):
            end_off = pairs[i + 1][1] if (i + 1 < len(pairs)) else len(content)
            if 0 <= off <= end_off <= len(content):
                unpacked_objs[onum] = content[off:end_off]

    # Walk /Catalog -> /Pages -> /Page leaves in exact statutory document order
    all_nums = sorted(set(obj_spans.keys()) | set(unpacked_objs.keys()))
    catalog_num = next((k for k in all_nums if re.search(rb"/Type\s*/Catalog\b", _get_obj(k)[:512])), None)
    page_nums: list[int] = []
    if catalog_num is not None:
        m_root = re.search(rb"/Pages\s+(\d+)\s+\d+\s+R", _get_obj(catalog_num))
        if m_root:
            visited: set[int] = set()

            def _walk_pages(node: int) -> None:
                if node in visited:
                    return
                visited.add(node)
                b = _get_obj(node)
                if re.search(rb"/Type\s*/Pages\b", b):
                    mk = re.search(rb"/Kids\s*\[(.*?)\]", b, re.S)
                    if mk:
                        for km in re.finditer(rb"(\d+)\s+\d+\s+R", mk.group(1)):
                            _walk_pages(int(km.group(1)))
                elif re.search(rb"/Type\s*/Page\b", b):
                    page_nums.append(node)

            _walk_pages(int(m_root.group(1)))

    if not page_nums:
        page_nums = [
            k
            for k in all_nums
            if re.search(rb"/Type\s*/Page\b", _get_obj(k)[:512]) and not re.search(rb"/Type\s*/Pages\b", _get_obj(k)[:512])
        ]

    def _page_raw_bytes(pnum: int) -> bytes:
        b = _get_obj(pnum)
        m_arr = re.search(rb"/Contents\s*\[(.*?)\]", b, re.S)
        if m_arr:
            refs = [int(x) for x in re.findall(rb"(\d+)\s+\d+\s+R", m_arr.group(1))]
        else:
            m_one = re.search(rb"/Contents\s+(\d+)\s+\d+\s+R", b)
            refs = [int(m_one.group(1))] if m_one else []
        chunks: list[bytes] = []
        for ref in refs:
            cb = _get_obj(ref)
            ms = re.search(rb"stream\r?\n(.*?)\r?\nendstream", cb, re.S)
            if not ms:
                continue
            filters = _stream_filters(cb[: ms.start()])
            if filters and filters != [b"FlateDecode"]:
                continue
            r = ms.group(1)
            if filters == [b"FlateDecode"]:
                try:
                    r = zlib.decompress(r)
                except zlib.error:
                    continue
            chunks.append(r)
        return b"\n".join(chunks)

    pages_out: list[str] = []
    in_sub3 = False
    for pnum in page_nums:
        raw = _page_raw_bytes(pnum)
        if not raw:
            continue
        if not in_sub3:
            if b"SUBCHAPTER III" in raw and (b"99-III-1" in raw or b"Notes" in raw):
                in_sub3 = True
            else:
                continue
        if b"99-III-" not in raw and b"99 - III -" not in raw and b"SUBCHAPTER III" not in raw:
            break
        # Stop cleanly once Subchapter III Tariff Table starts (no "Notes" header)
        if b"( Notes)" not in raw and b"U.S. Notes" not in raw and b"Notes)" not in raw:
            break
        pages_out.append(_extract_pdf_page_lines(raw))

    if not pages_out:
        # Minimal-PDF fallback (e.g. unit-test synthetic PDFs containing Subchapter III notes without page headers)
        for pnum in page_nums:
            raw = _page_raw_bytes(pnum)
            if raw:
                pages_out.append(_extract_pdf_page_lines(raw))

    joined = "\n".join(pages_out)
    return _PAGE_HEADER_RE.sub("\n", joined)


def _extract_non99_hts_codes(text: str, *, allow_4_and_6: bool = False) -> list[str]:
    """Extract normalized non-Ch.98/99 HTS codes (8/10-digit, or optionally 4/6/8/10-digit) preserving order."""
    if allow_4_and_6:
        pat = r"\b(\d{4}(?:\.\d{2}(?:\.\d{2}(?:\d{2})?)?)?)\b"
    else:
        pat = r"\b(\d{4}\.\d{2}\.\d{2}(?:\d{2})?)\b"
    out: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(pat, text):
        tok = m.group(1)
        digits = normalize_hts(tok)
        if len(digits) < 4:
            continue
        if digits.startswith(("98", "99")):
            continue
        # When matching 4-digit tokens, ignore years (1900-2099) or section/FR numbers unless standalone HTS heading
        if len(digits) == 4:
            val = int(digits)
            if 1900 <= val <= 2099:
                continue
            # Require it to appear on a tabular code line (bounded by whitespace/start/end, not inside prose like "CFR 1465")
            st, en = m.start(), m.end()
            before = text[max(0, st - 18) : st]
            after = text[en : min(len(text), en + 12)]
            if re.search(r"(?:FR|Reg\.|CFR|U\.S\.C\.|Proclamation|Order|Note|heading|subdivision)\s*$", before, re.I):
                continue
            if re.match(r"^\s*(?:to|through|and|of|kg|cm|mm|m|W|V|A|%|MW|GB)", after):
                continue
        if digits not in seen:
            seen.add(digits)
            out.append(digits)
    return out


_NOTE_HEADER_CUES_RE = re.compile(
    r"(?:\(a\)|\[Note\s+deleted|Action\s+Applicable|\[Compiler|The\s+following\s+provisions|"
    r"Import\s+quotas|This\s+(?:subchapter|note)|(?:Heading|Headings|Subheading|Subheadings)\s+9903\.|"
    r"For\s+the\s+purposes\s+of\s+(?:heading|subheading)|Effective\s+with\s+respect\s+to)",
    re.IGNORECASE,
)


def _slice_us_note(notes_text: str, note_num: int, next_note_candidates: Sequence[int] = ()) -> str:
    """Locate and slice a specific numbered Subchapter III U.S. Note cleanly (immune to skipped note numbers)."""
    start_pos: int | None = None
    for m in re.finditer(rf"(?m)^\s*{note_num}\.\s*", notes_text):
        window = notes_text[m.start() : m.start() + 200]
        if _NOTE_HEADER_CUES_RE.search(window):
            start_pos = m.start()
            break
    if start_pos is None:
        return ""

    end_pos = len(notes_text)
    explicit_set = set(next_note_candidates)
    for m in re.finditer(r"(?m)^\s*(\d{1,2})\.\s*", notes_text[start_pos + 20 :]):
        cand_num = int(m.group(1))
        if cand_num <= note_num:
            continue
        # Accept explicit candidates OR any higher top-level note number (handles deleted/skipped note numbers)
        if explicit_set and cand_num not in explicit_set and cand_num > note_num + 12:
            continue
        abs_p = start_pos + 20 + m.start()
        window = notes_text[abs_p : abs_p + 200]
        if _NOTE_HEADER_CUES_RE.search(window):
            end_pos = abs_p
            break
    return notes_text[start_pos:end_pos]


def _expand_9903_heading_refs(text: str) -> set[str]:
    """Expand single 9903.XX.YY citations and inclusive ranges ('9903.04.15 through 9903.04.55' or '9903.45.01±9903.45.06')."""
    out: set[str] = set()
    for m in re.finditer(
        r"\b(9903\.\d{2})\.(\d{2})\s*(?:through|to|[±–-])\s*(?:9903\.(\d{2})\.)?(\d{2})\b",
        text,
        re.IGNORECASE,
    ):
        pref = m.group(1)
        sub_a = int(m.group(2))
        mid_b = m.group(3)
        sub_b = int(m.group(4))
        if mid_b and mid_b != pref.split(".")[1]:
            out.add(f"{pref}.{sub_a:02d}")
            out.add(f"9903.{mid_b}.{sub_b:02d}")
        elif sub_a <= sub_b and (sub_b - sub_a) <= 90:
            for v in range(sub_a, sub_b + 1):
                out.add(f"{pref}.{v:02d}")
    for m in re.finditer(r"\b(9903\.\d{2}\.\d{2})\b", text):
        out.add(m.group(1))
    return out


def _extract_direct_scope_codes(desc: str) -> list[str]:
    """Extract ONLY explicitly scoped non-Ch.99 HTS codes ('provided for in subheading ...'), never 'other than' exclusions."""
    out: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(
        r"\b(?:provided\s+for\s+in|classified\s+in|described\s+in)\s+"
        r"(?:subheadings?|headings?|statistical\s+reporting\s+numbers?)\s+([^);]+)",
        desc,
        re.IGNORECASE,
    ):
        for code in _extract_non99_hts_codes(m.group(1), allow_4_and_6=False):
            if code not in seen:
                seen.add(code)
                out.append(code)
    return out


def _add_map_entry(mapping: dict[str, list[dict[str, Any]]], key: str, item: dict[str, Any]) -> None:
    bucket = mapping.setdefault(key, [])
    h = item.get("htsno")
    cond = bool(item.get("conditional_end_use", False))
    for existing in bucket:
        if existing.get("htsno") == h and bool(existing.get("conditional_end_use", False)) == cond:
            return
    bucket.append(item)


def build_ch99_notes_index(
    export_items: Sequence[Mapping[str, Any]],
    notes_text: str,
    *,
    release_name: str = "",
    release_date: str = "",
    exportlist_sha256: str = "",
    pdf_sha256: str = "",
    as_of: date | None = None,
) -> dict[str, Any]:
    """Compile live USITC `exportList` + Subchapter III U.S. Notes text into a compact, zero-hardcoding JSON index."""
    today = as_of or datetime.now(timezone.utc).date()

    # Step 1: Index every 9903.* heading from official USITC exportList (inheriting superior parent rows + footnotes)
    headings: dict[str, dict[str, Any]] = {}
    exact_hts8_rules: dict[str, list[dict[str, Any]]] = {}
    prefix_rules: dict[str, list[dict[str, Any]]] = {}
    active_exclusions: dict[str, list[dict[str, Any]]] = {}
    future_notices: dict[str, list[dict[str, Any]]] = {}
    partial_subheading_caveats: dict[str, list[dict[str, Any]]] = {}

    # Pre-scan Subchapter III U.S. Notes for explicit executive suspensions & sunset expirations
    note_forced_status: dict[str, str] = {}
    # Note 5: explicitly suspended legacy provisions (e.g. 9903.04.05-55, 9903.41.25, 9903.41.35-45)
    n5_text = _slice_us_note(notes_text, 5, (6, 7, 13))
    if n5_text and "suspended" in n5_text.lower():
        for h_susp in _expand_9903_heading_refs(n5_text):
            note_forced_status[h_susp] = "suspended"
    # Note 14 (2009 tires sunset), Note 17 (washers expired), Note 18 (CSPV Sec.201 expired)
    for exp_note_num, nxt_cands in ((14, (15, 16)), (17, (18, 19)), (18, (19, 20))):
        nt = _slice_us_note(notes_text, exp_note_num, nxt_cands)
        if not nt:
            continue
        n_st, _, _ = evaluate_ch99_temporal_status(nt[:1800], as_of=today)
        if n_st in ("expired", "suspended"):
            for h_exp in _expand_9903_heading_refs(nt[:1800]):
                note_forced_status[h_exp] = n_st
    # Note 2 compiler notes terminating/expiring IEEPA/Sec.122 headings (e.g., 9903.01.43-89, 9903.03.01-11)
    n2_text = _slice_us_note(notes_text, 2, (3, 4, 5, 6))
    if n2_text:
        for cm in re.finditer(r"\[Compiler.{0,4}s\s+note:([^\]]+)\]", n2_text, re.IGNORECASE):
            body = cm.group(1)
            low_b = body.lower()
            if "suspended" in low_b:
                for h_s in _expand_9903_heading_refs(body):
                    note_forced_status[h_s] = "suspended"
            elif "terminated" in low_b or "expired" in low_b:
                for h_e in _expand_9903_heading_refs(body):
                    note_forced_status[h_e] = "expired"

    superior_stack: list[tuple[int, str]] = []
    for row in export_items:
        if not isinstance(row, Mapping):
            continue
        htsno = str(row.get("htsno") or "").strip()
        raw_indent = row.get("indent")
        try:
            indent = int(raw_indent) if raw_indent is not None and str(raw_indent).strip() != "" else 0
        except (TypeError, ValueError):
            indent = 0
        desc = re.sub(r"<[^>]+>", " ", str(row.get("description") or "")).strip()
        while superior_stack and superior_stack[-1][0] >= indent:
            superior_stack.pop()
        if not htsno:
            if desc:
                superior_stack.append((indent, desc))
            continue

        digits = normalize_hts(htsno)
        if not digits.startswith("9903") or len(digits) < 8:
            continue
        parent_descs = [p_desc for _, p_desc in superior_stack]
        full_desc = " | ".join(parent_descs + [desc]) if parent_descs else desc
        fn_list = row.get("footnotes") or []
        fn_text = " ".join(
            str(fn.get("value") or "").strip()
            for fn in fn_list
            if isinstance(fn, Mapping) and fn.get("value")
        ).strip()

        gen_raw = str(row.get("general") or "").strip()
        spec_raw = str(row.get("special") or "").strip()
        rate_det = parse_ch99_rate_details(gen_raw)
        spec_det = parse_ch99_rate_details(spec_raw)
        status, eff_from, eff_until = evaluate_ch99_temporal_status(
            f"{full_desc} {fn_text}".strip(),
            as_of=today,
        )
        if htsno in note_forced_status and status == "active":
            status = note_forced_status[htsno]
        has_surcharge = bool(
            (rate_det["ad_valorem_rate"] is not None and rate_det["ad_valorem_rate"] > 0)
            or rate_det["specific_duty_text"]
        )
        spec_has_surcharge = bool(
            (spec_det["ad_valorem_rate"] is not None and spec_det["ad_valorem_rate"] > 0)
            or spec_det["specific_duty_text"]
        )
        headings[htsno] = {
            "htsno": htsno,
            "hts_digits": digits,
            "general": gen_raw,
            "special": spec_raw,
            "description": full_desc,
            "status": status,
            "effective_from": eff_from,
            "effective_until": eff_until,
            "has_surcharge": has_surcharge,
        }

        # Capture explicit scope HTS citations ("provided for in subheading ...") on active Note-backed / special-applicable surcharges
        has_note_ref = bool(re.search(r"\bnote\s+\d+\b", full_desc, re.IGNORECASE))
        if has_surcharge and status == "active" and (has_note_ref or spec_has_surcharge):
            body_desc = re.sub(r"^Except\s+(?:as\s+provided|for\s+products)[^,]+,", "", desc, flags=re.IGNORECASE)
            direct_codes = _extract_direct_scope_codes(body_desc)
            for code in direct_codes:
                code8 = code[:8]
                _add_map_entry(
                    exact_hts8_rules,
                    code8,
                    {"htsno": htsno, "note_ref": "exportList_direct_scope"},
                )

    # Step 2: Parse U.S. Note 20 (Section 301 China Lists 1-4A + 9903.88.04 Partial List 3 + Active Exclusions 9903.88.69/70)
    n20_text = _slice_us_note(notes_text, 20, (21, 22, 30))
    if n20_text:
        # Step 2A: Active Section 301 tariff list subdivisions ("(b) Heading 9903.88.01 applies to ..." & "(g) For the purposes of heading 9903.88.04...")
        n20_pat = re.compile(
            r"(?m)^\s*\(([a-z]{1,4})\)\s*"
            r"(?=(?:\(i\)\s*)?(?:Heading\s+9903\.88|For\s+the\s+purposes\s+of\s+heading\s+9903\.88|The\s+U\.S\.))"
        )
        n20_marks = list(n20_pat.finditer(n20_text))
        for i, m in enumerate(n20_marks):
            sub = m.group(1)
            st = m.start()
            en = n20_marks[i + 1].start() if (i + 1 < len(n20_marks)) else len(n20_text)
            sec = n20_text[st:en]
            hdr = sec[:360]

            m_list = re.search(r"Heading\s+(9903\.88\.\d{2})\s+applies\s+to", hdr)
            if m_list:
                h_code = m_list.group(1)
                h_meta = headings.get(h_code)
                if not h_meta or not h_meta["has_surcharge"]:
                    continue
                sub_status, _, _ = evaluate_ch99_temporal_status(hdr, as_of=today)
                if h_meta["status"] != "active" or sub_status != "active":
                    continue
                list_body = sec[m_list.end() :]
                colon_idx = list_body.find(":")
                if colon_idx != -1 and colon_idx < 1400:
                    list_body = list_body[colon_idx + 1 :]
                for code in _extract_non99_hts_codes(list_body, allow_4_and_6=False):
                    _add_map_entry(
                        exact_hts8_rules,
                        code[:8],
                        {"htsno": h_code, "note_ref": f"U.S. Note 20({sub})"},
                    )
                continue

            # Handle U.S. Note 20(g) partial-subheading list: "For the purposes of heading 9903.88.04, products of China..."
            m_partial = re.search(r"For\s+the\s+purposes\s+of\s+heading\s+(9903\.88\.\d{2})\b", hdr, re.IGNORECASE)
            if m_partial and re.search(r"are\s+the\s+following\s+products\s+of\s+China\s*:", sec[:1600], re.IGNORECASE):
                h_code = m_partial.group(1)
                h_meta = headings.get(h_code)
                if not h_meta or not h_meta["has_surcharge"] or h_meta["status"] != "active":
                    continue
                m_body_start = re.search(r"are\s+the\s+following\s+products\s+of\s+China\s*:", sec, re.IGNORECASE)
                m_body_end = re.search(r"Notwithstanding\s+U\.S\.\s+note\s+1", sec[m_body_start.end() :], re.IGNORECASE) if m_body_start else None
                if not m_body_start:
                    continue
                part_body = sec[m_body_start.end() : (m_body_start.end() + m_body_end.start()) if m_body_end else len(sec)]
                # Parse numbered clauses ("1. ... provided for in [subheading] 8517.62.00, except for ... 8517.62.0090;")
                item_marks = list(re.finditer(r"(?m)^\s*\d+\.\s+", part_body))
                for j, im in enumerate(item_marks):
                    ist = im.start()
                    ien = item_marks[j + 1].start() if (j + 1 < len(item_marks)) else len(part_body)
                    clause = re.sub(r"\s+", " ", part_body[ist:ien]).strip()
                    m_cov = re.search(
                        r"provided\s+for\s+in\s+(?:\[?subheading\]?\s+)?(\d{4}\.\d{2}\.\d{2})\b",
                        clause,
                        re.IGNORECASE,
                    )
                    if not m_cov:
                        continue
                    cov8 = normalize_hts(m_cov.group(1))[:8]
                    if cov8.startswith(("98", "99")):
                        continue
                    _add_map_entry(
                        exact_hts8_rules,
                        cov8,
                        {"htsno": h_code, "note_ref": f"U.S. Note 20({sub})"},
                    )
                    m_exc = re.search(r"except\s+for\s+[^;]+", clause[m_cov.end() :], re.IGNORECASE)
                    if m_exc:
                        exc_stats = [
                            normalize_hts(t)
                            for t in re.findall(r"\b\d{4}\.\d{2}\.\d{4}\b", m_exc.group(0))
                            if not normalize_hts(t).startswith(("98", "99"))
                        ]
                        if exc_stats:
                            bucket = partial_subheading_caveats.setdefault(cov8, [])
                            entry_c = {
                                "htsno": h_code,
                                "note_ref": f"U.S. Note 20({sub})",
                                "excluded_stat10": sorted(set(exc_stats)),
                            }
                            if entry_c not in bucket:
                                bucket.append(entry_c)

        # Step 2B: Active USTR Section 301 Exclusions — Note 20(vvv) -> 9903.88.69, Note 20(www) -> 9903.88.70
        # (Note: in USITC Chapter 99 PDF, (vvv)(i) and (www) can follow closing parens on the same line.)
        ex_starts = list(re.finditer(r"(?:^|\s)\((vvv|www)\)\s*(?:\(i\)\s*)?The\s+U\.S\.", n20_text))
        for i, em in enumerate(ex_starts):
            sub = em.group(1)
            st = em.start()
            en = ex_starts[i + 1].start() if (i + 1 < len(ex_starts)) else len(n20_text)
            sec = n20_text[st:en]
            m_ex_h = re.search(r"heading\s+(9903\.88\.(?:69|70))", sec[:1500], re.IGNORECASE)
            if not m_ex_h:
                continue
            ex_h = m_ex_h.group(1)
            ex_meta = headings.get(ex_h)
            if not ex_meta or ex_meta["status"] != "active":
                continue
            until_s = ex_meta.get("effective_until") or "active"
            for sm in re.finditer(r"(.{0,160}?)\b(\d{4}\.\d{2}\.\d{4})\b", sec):
                stat10 = normalize_hts(sm.group(2))
                if stat10.startswith(("98", "99")):
                    continue
                hts8 = stat10[:8]
                snip = re.sub(r"\s+", " ", sm.group(1)).strip()[-100:]
                bucket = active_exclusions.setdefault(hts8, [])
                if not any(x.get("htsno") == ex_h and x.get("stat10") == stat10 for x in bucket):
                    bucket.append(
                        {
                            "htsno": ex_h,
                            "note_ref": f"U.S. Note 20({sub})",
                            "stat10": stat10,
                            "effective_until": until_s,
                            "excerpt": snip,
                        }
                    )

    # Step 3: Parse U.S. Note 31 (2024-2026 Section 301 China Tariff Increases 9903.91.* & 9903.92.10)
    n31_text = _slice_us_note(notes_text, 31, (32, 33))
    if n31_text:
        n31_pat = re.compile(r"(?m)^\s*\(([b-l])\)\s*(?=(?:\(i\)\s*)?(?:Heading|Subheading)\s+9903\.9[12]\.\d{2})")
        n31_marks = list(n31_pat.finditer(n31_text))
        for i, m in enumerate(n31_marks):
            sub = m.group(1)
            st = m.start()
            en = n31_marks[i + 1].start() if (i + 1 < len(n31_marks)) else len(n31_text)
            sec = n31_text[st:en]
            m_hdg = re.search(r"(?:Heading|Subheading)\s+(9903\.9[12]\.\d{2})\s+applies\s+to", sec[:400])
            if not m_hdg:
                continue
            h_code = m_hdg.group(1)
            h_meta = headings.get(h_code)
            if not h_meta or not h_meta["has_surcharge"]:
                continue
            sub_status, eff_from, eff_until = evaluate_ch99_temporal_status(sec[:600], as_of=today)
            eff_status = h_meta["status"] if h_meta["status"] != "active" else sub_status
            if eff_status in ("expired", "suspended"):
                continue
            body_codes = _extract_non99_hts_codes(sec[m_hdg.end() :], allow_4_and_6=False)
            for code in body_codes:
                hts8 = code[:8]
                if eff_status == "future_effective":
                    bucket = future_notices.setdefault(hts8, [])
                    if not any(x.get("htsno") == h_code for x in bucket):
                        bucket.append(
                            {
                                "htsno": h_code,
                                "note_ref": f"U.S. Note 31({sub})",
                                "effective_from": h_meta.get("effective_from") or eff_from,
                                "general": h_meta["general"],
                            }
                        )
                else:
                    entry: dict[str, Any] = {
                        "htsno": h_code,
                        "note_ref": f"U.S. Note 31({sub})",
                    }
                    if len(code) == 10:
                        entry["stat10_scope"] = code
                    _add_map_entry(exact_hts8_rules, hts8, entry)

    # Step 4: Parse U.S. Note 33 (2025-2026 Section 232 Automobiles & Auto Parts 9903.94.*)
    n33_text = _slice_us_note(notes_text, 33, (34, 35, 36, 37))
    if n33_text:
        # Dynamically identify active passenger-vehicle & auto-parts headings from exportList
        n33_part_headings = [
            h
            for h, meta in headings.items()
            if h.startswith("9903.94.")
            and meta["has_surcharge"]
            and meta["status"] == "active"
            and (
                h == "9903.94.05"
                or (
                    "parts" in meta["description"].lower()
                    and any(tok in meta["description"] for tok in ("subdivision (g)", "subdivisions (g)", "subdivision (j)", "subdivision (l)", "subdivision (o)"))
                )
            )
        ]
        n33_veh_headings = [
            h
            for h, meta in headings.items()
            if h.startswith("9903.94.")
            and meta["has_surcharge"]
            and meta["status"] == "active"
            and h in ("9903.94.01", "9903.94.31", "9903.94.41", "9903.94.51", "9903.94.61")
        ]
        # Slice Note 33(b) (passenger vehicles) and Note 33(g) (auto parts)
        m33b = re.search(r"(?m)^\s*\(b\)\s+The\s+rates\s+of\s+duty\s+set\s+forth\s+in\s+headings\s+9903\.94\.01", n33_text)
        m33c = re.search(r"(?m)^\s*\(c\)\s+Heading\s+9903\.94\.02", n33_text)
        if m33b and m33c and m33c.start() > m33b.start():
            sec_b = n33_text[m33b.start() : m33c.start()]
            for code in _extract_non99_hts_codes(sec_b, allow_4_and_6=True):
                for h_code in n33_veh_headings:
                    _add_map_entry(
                        prefix_rules,
                        code,
                        {"htsno": h_code, "note_ref": "U.S. Note 33(b)"},
                    )

        m33g = re.search(r"(?m)^\s*\(g\)\s+[\s\S]{0,280}?9903\.94\.05", n33_text)
        m33h = re.search(r"(?m)^\s*\(h\)\s+Heading\s+9903\.94\.06", n33_text)
        if m33g and m33h and m33h.start() > m33g.start():
            sec_g = n33_text[m33g.start() : m33h.start()]
            # Verify USMCA exemption exists in Note 33(h) -> 9903.94.06
            has_usmca_exempt = "USMCA" in n33_text[m33h.start() : m33h.start() + 900]
            # Slice after introductory colon so Proclamation number (10925 / 18899) isn't scanned
            colon_g = sec_g.find(":")
            body_g = sec_g[colon_g + 1 :] if colon_g != -1 else sec_g
            for code in _extract_non99_hts_codes(body_g, allow_4_and_6=True):
                # Inherently automotive Ch.87 headings (8706/8707/8708) are unconditional; non-Ch.87 dual-use headings
                # (e.g. 8471 computers, 8507.60 batteries) are exempt under 9903.94.06 / Note 33(h)(ii) when non-automotive
                is_inherently_auto = code.startswith(("8706", "8707", "8708"))
                for h_code in n33_part_headings:
                    rule: dict[str, Any] = {
                        "htsno": h_code,
                        "note_ref": "U.S. Note 33(g)",
                    }
                    if h_code == "9903.94.05" and has_usmca_exempt:
                        rule["exempt_countries"] = ["MX", "CA"]
                    if not is_inherently_auto:
                        # Emit single clean conditional notice on primary heading 9903.94.05 (avoid 6x duplicate caveats)
                        if h_code != "9903.94.05":
                            continue
                        rule["conditional_end_use"] = True
                        rule["conditional_note"] = (
                            "U.S. Note 33(g)/(h)(ii): 9903.94.05 (+25% Sec. 232 auto parts; USMCA exempt via 9903.94.06; "
                            "EU/JP/KR/TW 15% cap, UK 10% cap) applies ONLY if imported as parts of passenger vehicles/light trucks; "
                            "non-automotive goods exempt under 9903.94.06."
                        )
                    _add_map_entry(prefix_rules, code, rule)

    # Step 5: Parse U.S. Note 38 (Medium/Heavy Vehicles, Buses & Parts 9903.74.*)
    n38_text = _slice_us_note(notes_text, 38, (39, 40))
    if n38_text:
        # 5A: Medium/heavy-duty vehicles (Note 38(b) -> 9903.74.01 +25%)
        m38b = re.search(r"(?m)^\s*(?:\(b\)\s+)+The\s+rate\s+of\s+duty\s+set\s+forth\s+in\s+heading\s+9903\.74\.01", n38_text)
        m38c = re.search(r"(?m)^\s*(?:\(c\)\s+)+Heading\s+9903\.74\.02", n38_text)
        m38d = re.search(r"(?m)^\s*\(d\)\s+Heading\s+9903\.74\.03", n38_text)
        if m38b and m38c and m38c.start() > m38b.start() and "9903.74.01" in headings and headings["9903.74.01"]["has_surcharge"]:
            for code in _extract_non99_hts_codes(n38_text[m38b.start() : m38c.start()], allow_4_and_6=False):
                _add_map_entry(exact_hts8_rules, code[:8], {"htsno": "9903.74.01", "note_ref": "U.S. Note 38(b)"})
        # 5B: Buses (Note 38(c) -> 9903.74.02 +10%)
        if m38c and m38d and m38d.start() > m38c.start() and "9903.74.02" in headings and headings["9903.74.02"]["has_surcharge"]:
            for code in _extract_non99_hts_codes(n38_text[m38c.start() : m38d.start()], allow_4_and_6=False):
                _add_map_entry(exact_hts8_rules, code[:8], {"htsno": "9903.74.02", "note_ref": "U.S. Note 38(c)"})
        # 5C: Medium/heavy-duty vehicle parts (Note 38(i) -> 9903.74.08, conditional end-use)
        m38i = re.search(r"(?m)^\s*\(i\)\s+Subject\s+to", n38_text)
        m38j = re.search(r"(?m)^\s*\(j\)\s+Heading\s+9903\.74\.09", n38_text)
        if m38i and m38j and m38j.start() > m38i.start() and "9903.74.08" in headings and headings["9903.74.08"]["has_surcharge"]:
            sec_i = n38_text[m38i.start() : m38j.start()]
            has_38_usmca = "9903.74.10" in n38_text
            for code in _extract_non99_hts_codes(sec_i, allow_4_and_6=True):
                # Note 38(l) / 9903.74.11 exempts parts not for medium/heavy-duty vehicles; passenger-vehicle parts are
                # governed by Note 33(g) (9903.94.05) rather than 9903.74.08.
                rule = {
                    "htsno": "9903.74.08",
                    "note_ref": "U.S. Note 38(i)",
                    "conditional_end_use": True,
                    "conditional_note": (
                        "U.S. Note 38(i)/(l): 9903.74.08 (+25% Sec. 232 medium/heavy truck parts; USMCA exempt via 9903.74.10) "
                        "applies ONLY to medium/heavy-duty vehicle parts; non-truck goods exempt under 9903.74.11."
                    ),
                }
                if has_38_usmca:
                    rule["exempt_countries"] = ["MX", "CA"]
                _add_map_entry(prefix_rules, code, rule)

    # Step 6: Parse U.S. Note 39 (Advanced AI Semiconductors Section 232 — 9903.79.01, conditional technical params)
    n39_text = _slice_us_note(notes_text, 39, (40, 41))
    if n39_text and "9903.79.01" in headings and headings["9903.79.01"]["has_surcharge"]:
        m39b = re.search(r"(?m)^\s*\(b\)\s+", n39_text)
        m39c = re.search(r"(?m)^\s*\(c\)\s+Heading\s+9903\.79\.02", n39_text)
        if m39b and m39c and m39c.start() > m39b.start():
            sec_b = n39_text[m39b.start() : m39c.start()]
            for code in _extract_non99_hts_codes(sec_b, allow_4_and_6=True):
                _add_map_entry(
                    prefix_rules,
                    code,
                    {
                        "htsno": "9903.79.01",
                        "note_ref": "U.S. Note 39(b)",
                        "conditional_end_use": True,
                        "conditional_note": (
                            "U.S. Note 39(b)-(d): 9903.79.01 (+25% Sec. 232 semiconductor tariff) applies ONLY to advanced AI logic ICs "
                            "meeting TPP/DRAM bandwidth thresholds; standard servers & qualified U.S. data-center/R&D/public-sector entries exempt under 9903.79.02-09."
                        ),
                    },
                )

    # Step 7: Parse U.S. Note 37 (Softwood Timber, Upholstered Wooden Furniture & Kitchen Cabinets Sec. 232 — 9903.76.*)
    n37_text = _slice_us_note(notes_text, 37, (38, 39))
    if n37_text:
        m37b = re.search(r"(?m)^\s*\(b\)\s+The\s+rates\s+of\s+duty\s+set\s+forth\s+in\s+heading\s+9903\.76\.01", n37_text)
        m37c = re.search(r"(?m)^\s*\(c\)\s+Heading\s+9903\.76\.02", n37_text)
        if m37b and m37c and m37c.start() > m37b.start() and "9903.76.01" in headings:
            for code in _extract_non99_hts_codes(n37_text[m37b.start() : m37c.start()], allow_4_and_6=False):
                _add_map_entry(exact_hts8_rules, code[:8], {"htsno": "9903.76.01", "note_ref": "U.S. Note 37(b)"})
        # Country-specific wood furniture/cabinet caps (9903.76.20 UK +10%, 9903.76.21-24 JP/EU/KR/TW 15% cap)
        n37_partner_caps = [
            h
            for h in ("9903.76.20", "9903.76.21", "9903.76.22", "9903.76.23", "9903.76.24")
            if h in headings and headings[h]["has_surcharge"] and headings[h]["status"] == "active"
        ]
        m37d = re.search(r"(?m)^\s*(?:\(d\)\s+)+The\s+rates\s+of\s+duty\s+set\s+forth\s+in\s+headings\s+9903\.76\.02", n37_text)
        m37e = re.search(r"(?m)^\s*\(e\)\s+Except\s+for\s+as\s+provided", n37_text)
        if m37d and m37e and m37e.start() > m37d.start() and "9903.76.02" in headings and headings["9903.76.02"]["has_surcharge"]:
            for code in _extract_non99_hts_codes(n37_text[m37d.start() : m37e.start()], allow_4_and_6=False):
                for h_code in ["9903.76.02", *n37_partner_caps]:
                    _add_map_entry(exact_hts8_rules, code[:8], {"htsno": h_code, "note_ref": "U.S. Note 37(d)"})
        m37f = re.search(r"(?m)^\s*(?:\(f\)\s+)+Except\s+for\s+as\s+provided", n37_text)
        m37g = re.search(r"(?m)^\s*\(g\)\s+Heading\s+9903\.76\.04", n37_text)
        if m37f and m37g and m37g.start() > m37f.start() and "9903.76.03" in headings and headings["9903.76.03"]["has_surcharge"]:
            for code in _extract_non99_hts_codes(n37_text[m37f.start() : m37g.start()], allow_4_and_6=False):
                for h_code in ["9903.76.03", *n37_partner_caps]:
                    _add_map_entry(exact_hts8_rules, code[:8], {"htsno": h_code, "note_ref": "U.S. Note 37(f)"})

    # Step 8: Parse U.S. Note 16 (Steel/Aluminum/Copper Section 232 — 9903.82.02 + UK Al/Steel 9903.82.04)
    n16_text = _slice_us_note(notes_text, 16, (17, 18, 20))
    if n16_text and "9903.82.02" in headings and headings["9903.82.02"]["has_surcharge"]:
        m16c = re.search(r"(?m)^\s*\(c\)\s+Headings\s+9903\.82\.02", n16_text)
        m16d = re.search(r"(?m)^\s*\(d\)\s+Headings\s+9903\.82\.04", n16_text)
        if m16c and m16d and m16d.start() > m16c.start():
            sec_c = n16_text[m16c.start() : m16d.start()]
            # Slice starting at "(i) Articles of aluminum:" so prose numbers aren't misread
            m16i = re.search(r"(?m)^\s*\(i\)\s+Articles\s+of\s+aluminum", sec_c)
            body_c = sec_c[m16i.start() :] if m16i else sec_c
            for code in _extract_non99_hts_codes(body_c, allow_4_and_6=True):
                is_primary_metal = code.startswith(("72", "73", "74", "76"))
                # Note 16(d) / 9903.82.04 UK 25% tariff covers ONLY aluminum and steel (72/73/76), NOT copper (74)
                is_uk_al_steel = code.startswith(("72", "73", "76"))
                target_map = prefix_rules if len(code) < 8 else exact_hts8_rules
                key = code if len(code) < 8 else code[:8]
                if is_primary_metal:
                    _add_map_entry(target_map, key, {"htsno": "9903.82.02", "note_ref": "U.S. Note 16(c)"})
                    if is_uk_al_steel and "9903.82.04" in headings and headings["9903.82.04"]["has_surcharge"]:
                        _add_map_entry(target_map, key, {"htsno": "9903.82.04", "note_ref": "U.S. Note 16(d)"})
                else:
                    _add_map_entry(
                        target_map,
                        key,
                        {
                            "htsno": "9903.82.02",
                            "note_ref": "U.S. Note 16(c)",
                            "conditional_end_use": True,
                            "conditional_note": (
                                "U.S. Note 16(c) / 9903.82.03: Derivative steel/aluminum/copper Sec. 232 duty (+50%) applies ONLY "
                                "if applicable metal content is >=15% by weight (and not exempt under Note 33 auto-parts non-stacking)."
                            ),
                        },
                    )

    # Step 9: Parse U.S. Note 30 (Russia Column 2 — 9903.90.08)
    n30_text = _slice_us_note(notes_text, 30, (31, 32))
    if n30_text and "9903.90.08" in headings:
        m30b = re.search(r"(?m)^\s*\(b\)\s+Heading\s+9903\.90\.08", n30_text)
        if m30b:
            for code in _extract_non99_hts_codes(n30_text[m30b.start() :], allow_4_and_6=False):
                _add_map_entry(exact_hts8_rules, code[:8], {"htsno": "9903.90.08", "note_ref": "U.S. Note 30(b)"})

    # Step 10: Parse U.S. Note 52 (Active 2026 Section 301 Multi-Economy Forced-Labor Tariffs 9903.05.20-84)
    note52_index: dict[str, Any] = {
        "active": False,
        "country_headings": [],
        "exempt_hts8": [],
        "particular_exempt_hts8": [],
        "civil_aircraft_exempt_hts8": [],
        "pharma_exempt_hts8": [],
        "country_exempt_hts8": {},
        "usmca_ca_exempt": False,
        "usmca_mx_exempt": False,
        "usmca_ca_heading": "9903.05.29",
        "usmca_mx_heading": "9903.05.55",
    }
    n52_text = _slice_us_note(notes_text, 52, (53, 54, 55))
    n52_country_list = [
        h
        for h, meta in headings.items()
        if h.startswith("9903.05.")
        and len(meta["hts_digits"]) >= 8
        and 20 <= int(meta["hts_digits"][6:8]) <= 84
        and meta["has_surcharge"]
        and meta["status"] == "active"
    ]
    if n52_text and n52_country_list:
        note52_index["active"] = True
        note52_index["country_headings"] = sorted(n52_country_list)
        m52b = re.search(r"(?m)^\s*\(b\)\s+As\s+provided\s+in\s+heading\s+9903\.05\.86", n52_text)
        m52c = re.search(r"(?m)^\s*\(c\)\s+As\s+provided\s+in\s+heading\s+9903\.05\.87", n52_text)
        m52d = re.search(r"(?m)^\s*\(d\)\s+As\s+provided\s+in\s+heading\s+9903\.05\.88", n52_text)
        m52e = re.search(r"(?m)^\s*\(e\)\s+As\s+provided\s+in\s+heading\s+9903\.05\.89", n52_text)
        m52f = re.search(r"(?m)^\s*\(f\)\s+As\s+provided\s+in\s+heading\s+9903\.05\.90", n52_text)
        m52g = re.search(r"(?m)^\s*\(g\)\s+As\s+provided\s+in\s+heading\s+9903\.05\.93", n52_text)
        m52h = re.search(r"(?m)^\s*\(h\)\s+As\s+provided\s+in\s+heading\s+9903\.05\.94", n52_text)
        m52j = re.search(r"(?m)^\s*\(j\)\s*", n52_text)
        m52k = re.search(r"(?m)^\s*\(k\)\s+As\s+provided", n52_text)
        if m52b and m52c and m52c.start() > m52b.start():
            note52_index["exempt_hts8"] = sorted({c[:8] for c in _extract_non99_hts_codes(n52_text[m52b.start() : m52c.start()])})
        if m52c and m52d and m52d.start() > m52c.start():
            note52_index["particular_exempt_hts8"] = sorted({c[:8] for c in _extract_non99_hts_codes(n52_text[m52c.start() : m52d.start()])})
        if m52d and m52e and m52e.start() > m52d.start():
            note52_index["civil_aircraft_exempt_hts8"] = sorted({c[:8] for c in _extract_non99_hts_codes(n52_text[m52d.start() : m52e.start()])})
        if m52e and m52f and m52f.start() > m52e.start():
            note52_index["pharma_exempt_hts8"] = sorted({c[:8] for c in _extract_non99_hts_codes(n52_text[m52e.start() : m52f.start()])})
        if m52g:
            g_win = n52_text[m52g.start() : m52g.start() + 360]
            note52_index["usmca_ca_exempt"] = "United States-Mexico-Canada Agreement" in g_win
            m_ca_h = re.search(r"imposed\s+by\s+heading\s+(9903\.05\.\d{2})", g_win, re.IGNORECASE)
            if m_ca_h:
                note52_index["usmca_ca_heading"] = m_ca_h.group(1)
        else:
            note52_index["usmca_ca_exempt"] = "9903.05.93" in n52_text and "United States-Mexico-Canada Agreement" in n52_text
        if m52h:
            h_win = n52_text[m52h.start() : m52h.start() + 360]
            note52_index["usmca_mx_exempt"] = "United States-Mexico-Canada Agreement" in h_win
            m_mx_h = re.search(r"imposed\s+by\s+heading\s+(9903\.05\.\d{2})", h_win, re.IGNORECASE)
            if m_mx_h:
                note52_index["usmca_mx_heading"] = m_mx_h.group(1)
        else:
            note52_index["usmca_mx_exempt"] = "9903.05.94" in n52_text and "United States-Mexico-Canada Agreement" in n52_text

        # Note 52(j): country-specific HTS exemption tables (e.g. 9903.05.96 UK, 9903.05.97 EU, 9903.05.98 CH, 9903.05.99 MY)
        if m52j:
            sec_j = n52_text[m52j.start() : m52k.start() if (m52k and m52k.start() > m52j.start()) else len(n52_text)]
            j_hdr_re = re.compile(
                r"As\s+provided\s+in\s+heading\s+(9903\.0[56]\.\d{2}),\s+the\s+dut(?:y|ies)\s+imposed\s+by\s+"
                r"headings?\s+(9903\.05\.\d{2}(?:\s*[±–-]\s*(?:9903\.05\.)?\d{2})?)\s+shall\s+not\s+apply\s+to\s+articles",
                re.IGNORECASE,
            )
            j_marks = list(j_hdr_re.finditer(sec_j))
            ctry_ex_map: dict[str, set[str]] = {}
            for ji, jm in enumerate(j_marks):
                jst = jm.end()
                jen = j_marks[ji + 1].start() if (ji + 1 < len(j_marks)) else len(sec_j)
                j_body = sec_j[jst:jen]
                # Skip FTA-conditional lists (e.g. CAFTA-DR textile claim required) or narrow descriptive items
                if "for which entry is claimed under" in j_body[:260].lower():
                    continue
                target_hs = _expand_9903_heading_refs(jm.group(2))
                codes_j = {c[:8] for c in _extract_non99_hts_codes(j_body, allow_4_and_6=False)}
                if codes_j:
                    for th in target_hs:
                        ctry_ex_map.setdefault(th, set()).update(codes_j)
            note52_index["country_exempt_hts8"] = {k: sorted(v) for k, v in sorted(ctry_ex_map.items())}

    # Step 10B: Parse U.S. Note 50 (Active 2026 Section 301 Brazil +25% — 9903.05.01 with 9903.05.03 exemptions)
    note50_index: dict[str, Any] = {"active": False, "heading": "9903.05.01", "exempt_hts8": []}
    n50_text = _slice_us_note(notes_text, 50, (51, 52))
    if n50_text and "9903.05.01" in headings and headings["9903.05.01"]["has_surcharge"] and headings["9903.05.01"]["status"] == "active":
        note50_index["active"] = True
        m50_ii = re.search(r"As\s+provided\s+in\s+heading\s+9903\.05\.03", n50_text, re.IGNORECASE)
        m50_iii = re.search(r"As\s+provided\s+in\s+heading\s+9903\.05\.04", n50_text, re.IGNORECASE)
        if m50_ii and m50_iii and m50_iii.start() > m50_ii.start():
            note50_index["exempt_hts8"] = sorted({c[:8] for c in _extract_non99_hts_codes(n50_text[m50_ii.start() : m50_iii.start()])})

    return {
        "schema_version": INDEX_SCHEMA_VERSION,
        "release_name": release_name,
        "release_date": release_date,
        "built_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "as_of_date": today.isoformat(),
        "exportlist_sha256": exportlist_sha256,
        "pdf_sha256": pdf_sha256,
        "headings": headings,
        "exact_hts8_rules": exact_hts8_rules,
        "prefix_rules": prefix_rules,
        "active_exclusions": active_exclusions,
        "partial_subheading_caveats": partial_subheading_caveats,
        "future_notices": future_notices,
        "note50": note50_index,
        "note52": note52_index,
        "stats": {
            "total_9903_headings": len(headings),
            "indexed_exact_hts8": len(exact_hts8_rules),
            "indexed_prefix_rules": len(prefix_rules),
            "indexed_active_exclusion_hts8": len(active_exclusions),
            "indexed_partial_caveat_hts8": len(partial_subheading_caveats),
            "note52_country_headings": len(note52_index["country_headings"]),
            "note52_exempt_hts8": len(note52_index["exempt_hts8"]),
            "note52_country_exempt_headings": len(note52_index["country_exempt_hts8"]),
        },
    }


def _resolve_cache_dir() -> Path:
    env_dir = os.environ.get("TARIFF_FLEET_CACHE_DIR", "").strip()
    candidates = [
        Path(env_dir).expanduser() if env_dir else None,
        Path.home() / ".cache" / "sovereign-tariff-fleet",
        Path(tempfile.gettempdir()) / "sovereign-tariff-fleet-cache",
    ]
    for cand in candidates:
        if cand is None:
            continue
        try:
            cand.mkdir(parents=True, exist_ok=True)
            return cand
        except OSError:
            continue
    return Path(tempfile.gettempdir())


def _safe_release_slug(release_name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", release_name or "currentRelease").strip("_")
    return slug[:64] or "currentRelease"


def get_live_ch99_notes_index(
    *,
    http_get_text: Callable[[str, float], dict[str, Any]],
    http_get_bytes: Callable[[str, float], dict[str, Any]],
    cache_dir: Path | None = None,
    timeout: float = 45.0,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Load release-versioned USITC Chapter 99 U.S. Notes index (RAM cache -> disk cache -> live USITC build)."""
    today = as_of or datetime.now(timezone.utc).date()

    # Step 1: Resolve authoritative current release identifier from live releaseList
    rel_name = "currentRelease"
    rel_date = ""
    rel_res = http_get_text(USITC_RELEASE_LIST_URL, min(timeout, 15.0))
    if rel_res.get("ok"):
        try:
            releases = json.loads(rel_res["text"])
            if isinstance(releases, list):
                cur = next((r for r in releases if isinstance(r, dict) and r.get("status") == "current"), None)
                if cur is None and releases and isinstance(releases[0], dict):
                    cur = releases[0]
                if isinstance(cur, dict):
                    rel_name = str(cur.get("name") or rel_name).strip()
                    rel_date = str(cur.get("date") or cur.get("releaseStartDate") or "").strip()
        except Exception:
            pass

    mem_key = f"{rel_name}:{today.isoformat()}"
    if mem_key in _MEM_INDEX_CACHE:
        return {"ok": True, "cache_hit": "memory", "index": _MEM_INDEX_CACHE[mem_key]}

    cdir = cache_dir if cache_dir is not None else _resolve_cache_dir()
    cache_file = cdir / f"usitc_ch99_notes_{_safe_release_slug(rel_name)}_v1.json"
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("schema_version") == INDEX_SCHEMA_VERSION
                and cached.get("release_name") == rel_name
                and cached.get("as_of_date") == today.isoformat()
                and isinstance(cached.get("headings"), dict)
            ):
                _MEM_INDEX_CACHE[mem_key] = cached
                return {"ok": True, "cache_hit": "disk", "cache_path": str(cache_file), "index": cached}
        except (OSError, ValueError):
            pass

    # Cold build from live official USITC exportList + Chapter 99 PDF
    exp_res = http_get_text(USITC_CH99_EXPORT_URL, min(timeout, 30.0))
    if not exp_res.get("ok"):
        return {"ok": False, "error": f"exportList_failed:{exp_res.get('error', 'unknown')}"}
    try:
        export_items = json.loads(exp_res["text"])
    except Exception as exc:
        return {"ok": False, "error": f"exportList_bad_json:{exc}"}

    pdf_res = http_get_bytes(USITC_CH99_PDF_URL, timeout)
    if not pdf_res.get("ok"):
        return {"ok": False, "error": f"ch99_pdf_failed:{pdf_res.get('error', 'unknown')}"}

    notes_text = extract_subchapter_iii_us_notes_text(pdf_res["bytes"])
    if len(notes_text) < 1000:
        return {"ok": False, "error": "ch99_pdf_notes_extraction_empty"}

    index = build_ch99_notes_index(
        export_items,
        notes_text,
        release_name=rel_name,
        release_date=rel_date,
        exportlist_sha256=str(exp_res.get("raw_http_sha256") or ""),
        pdf_sha256=str(pdf_res.get("raw_http_sha256") or hashlib.sha256(pdf_res["bytes"]).hexdigest()),
        as_of=today,
    )

    _MEM_INDEX_CACHE[mem_key] = index
    try:
        cdir.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(cache_file)
    except OSError:
        pass

    return {"ok": True, "cache_hit": "cold_live_usitc", "cache_path": str(cache_file), "index": index}


def lookup_ch99_from_index(
    index: Mapping[str, Any],
    primary_hts8: str,
    *,
    candidate_hubs: Sequence[str] = _DEFAULT_HUBS_FOR_NOTE52,
) -> dict[str, Any]:
    """Resolve all active Chapter 99 surcharges, exclusions, and conditional caveats for an 8-digit HTS code."""
    p8 = normalize_hts(primary_hts8)[:8]
    if len(p8) < 6:
        return {"ch99_rows": [], "exclusion_notices": [], "conditional_notices": []}

    headings: Mapping[str, Any] = index.get("headings") or {}
    exact_map: Mapping[str, Any] = index.get("exact_hts8_rules") or {}
    prefix_map: Mapping[str, Any] = index.get("prefix_rules") or {}

    matched_rules: list[dict[str, Any]] = []
    # 1) Exact 8-digit hits
    for rule in exact_map.get(p8) or ():
        matched_rules.append(dict(rule))
    # 2) Prefix hits (4-digit, 6-digit, 8-digit, or 10-digit stat under p8)
    for pref in (p8[:4], p8[:6], p8):
        for rule in prefix_map.get(pref) or ():
            matched_rules.append(dict(rule))
    for k, rules in prefix_map.items():
        if len(k) == 10 and k.startswith(p8):
            for rule in rules:
                matched_rules.append(dict(rule))

    ch99_rows: list[dict[str, Any]] = []
    seen_row_keys: set[tuple[str, bool]] = set()
    conditional_notices: list[str] = []
    exclusion_notices: list[str] = []

    has_active_sec232_or_note42 = False

    for rule in matched_rules:
        h_code = str(rule.get("htsno") or "")
        meta = headings.get(h_code)
        if not isinstance(meta, Mapping):
            continue
        cond = bool(rule.get("conditional_end_use", False))
        rk = (h_code, cond)
        if rk in seen_row_keys:
            continue
        seen_row_keys.add(rk)

        classified = classify_ch99_entry(
            h_code,
            str(meta.get("description") or ""),
            meta.get("general"),
            meta.get("special") or "",
            primary_hts8=p8,
            exempt_countries=rule.get("exempt_countries") or (),
            note_ref=str(rule.get("note_ref") or ""),
            effective_status=str(meta.get("status") or "active"),
            conditional_end_use=cond,
            conditional_note=str(rule.get("conditional_note") or ""),
            matches_primary_override=True,
        )
        ch99_rows.append(classified)
        if cond and classified.get("conditional_note"):
            conditional_notices.append(classified["conditional_note"])
        if (
            not cond
            and classified.get("is_surcharge")
            and classified.get("stacking_group") == "SECTION_232"
            and classified.get("country_scope") == "GLOBAL"
        ):
            has_active_sec232_or_note42 = True

    want_hubs = {str(x).strip().upper() for x in candidate_hubs if str(x).strip()} | {"CN"}

    # 3) U.S. Note 52 (Active 2026 Section 301 Multi-Economy Forced-Labor Tariffs 9903.05.20-84)
    n52 = index.get("note52") or {}
    if n52.get("active"):
        exempt_set = set(n52.get("exempt_hts8") or ())
        if p8 in exempt_set:
            exclusion_notices.append(
                f"9903.05.86 (U.S. Note 52(b)): Subheading {p8} is explicitly exempt from Note 52 country tariffs (9903.05.20-84)."
            )
        elif has_active_sec232_or_note42:
            exclusion_notices.append(
                "9903.05.90 (U.S. Note 52(f)): Product subject to Sec. 232 tariff is exempt from stacking Note 52 country tariffs."
            )
        else:
            ca_hdg = str(n52.get("usmca_ca_heading") or "9903.05.29")
            mx_hdg = str(n52.get("usmca_mx_heading") or "9903.05.55")
            ctry_ex_by_hdg: Mapping[str, Any] = n52.get("country_exempt_hts8") or {}
            for h_code in n52.get("country_headings") or ():
                meta = headings.get(h_code)
                if not isinstance(meta, Mapping):
                    continue
                exempt_ctrys: list[str] = []
                if h_code == ca_hdg and n52.get("usmca_ca_exempt"):
                    exempt_ctrys = ["CA"]
                elif h_code == mx_hdg and n52.get("usmca_mx_exempt"):
                    exempt_ctrys = ["MX"]
                classified = classify_ch99_entry(
                    h_code,
                    str(meta.get("description") or ""),
                    meta.get("general"),
                    meta.get("special") or "",
                    primary_hts8=p8,
                    exempt_countries=exempt_ctrys,
                    note_ref="U.S. Note 52",
                    effective_status=str(meta.get("status") or "active"),
                    matches_primary_override=True,
                )
                scoped = set(classified.get("scoped_countries") or ())
                # Keep Note 52 entries relevant to requested hubs (avoid bloating payload with 65 minor jurisdictions)
                if not (scoped & want_hubs) and not (want_hubs & EU27_ISO2 and scoped & EU27_ISO2):
                    continue
                if p8 in set(ctry_ex_by_hdg.get(h_code) or ()):
                    exclusion_notices.append(
                        f"U.S. Note 52(j): Subheading {p8} is exempt from {h_code} country tariff."
                    )
                    continue
                if (h_code, False) not in seen_row_keys:
                    seen_row_keys.add((h_code, False))
                    ch99_rows.append(classified)
            if n52.get("usmca_mx_exempt") or n52.get("usmca_ca_exempt"):
                conditional_notices.append(
                    "U.S. Note 52(g)-(h) (9903.05.93 / 9903.05.94): USMCA-originating Canada/Mexico goods are exempt from Note 52 (+10% applies only if non-USMCA)."
                )
            if p8 in set(n52.get("particular_exempt_hts8") or ()):
                conditional_notices.append(
                    f"9903.05.87 (U.S. Note 52(c)): Narrow product-specific exemptions exist under {p8} (e.g. specified religious/agricultural items)."
                )
            if p8 in set(n52.get("civil_aircraft_exempt_hts8") or ()):
                conditional_notices.append(
                    f"9903.05.88 (U.S. Note 52(d)): Civil aircraft end-use imports under {p8} are exempt from Note 52 country tariffs."
                )
            if p8 in set(n52.get("pharma_exempt_hts8") or ()):
                conditional_notices.append(
                    f"9903.05.89 (U.S. Note 52(e)): Pharmaceutical-application imports under {p8} are exempt from Note 52 country tariffs."
                )

    # 3B) U.S. Note 50 (Active 2026 Section 301 Brazil +25% — 9903.05.01) when BR is requested
    n50 = index.get("note50") or {}
    if n50.get("active") and "BR" in want_hubs and not has_active_sec232_or_note42:
        br_h = str(n50.get("heading") or "9903.05.01")
        if p8 in set(n50.get("exempt_hts8") or ()):
            exclusion_notices.append(
                f"9903.05.03 (U.S. Note 50(a)(ii)): Subheading {p8} is exempt from Brazil Section 301 tariff ({br_h})."
            )
        else:
            meta_br = headings.get(br_h)
            if isinstance(meta_br, Mapping) and (br_h, False) not in seen_row_keys:
                seen_row_keys.add((br_h, False))
                ch99_rows.append(
                    classify_ch99_entry(
                        br_h,
                        str(meta_br.get("description") or ""),
                        meta_br.get("general"),
                        meta_br.get("special") or "",
                        primary_hts8=p8,
                        note_ref="U.S. Note 50(a)",
                        effective_status=str(meta_br.get("status") or "active"),
                        matches_primary_override=True,
                    )
                )

    # 4) Active USTR Section 301 Exclusions (Note 20(vvv)/(www) -> 9903.88.69 / 9903.88.70)
    for ex in (index.get("active_exclusions") or {}).get(p8) or ():
        ex_snip = str(ex.get("excerpt") or "").strip()
        tail = f" — {ex_snip[:90]}" if ex_snip else ""
        exclusion_notices.append(
            f"{ex['htsno']} ({ex['note_ref']}, through {ex['effective_until']}): narrow product exclusion for stat {ex['stat10']}{tail}"
        )

    # 4B) Partial-subheading carve-outs (e.g. U.S. Note 20(g) / 9903.88.04 statistical exclusions like 8517.62.0090)
    for pc in (index.get("partial_subheading_caveats") or {}).get(p8) or ():
        stats_str = ", ".join(pc.get("excluded_stat10") or ())
        conditional_notices.append(
            f"{pc['htsno']} ({pc['note_ref']}): partial-subheading scope — statistical reporting number(s) {stats_str} excluded from {pc['htsno']}."
        )

    # 5) Upcoming Future-Effective Statutory Notices (e.g. Jan 10, 2027 Note 31 headings)
    for fn in (index.get("future_notices") or {}).get(p8) or ():
        conditional_notices.append(
            f"{fn['htsno']} ({fn['note_ref']}, future effective {fn.get('effective_from')}): {fn.get('general')}"
        )

    # Sort unconditional surcharges ahead of conditional notices for clean visibility
    ch99_rows.sort(
        key=lambda r: (
            bool(r.get("conditional_end_use", False)),
            not bool(r.get("is_surcharge", False)),
            -(float(r.get("incremental_rate_pct") or 0.0)),
            str(r.get("htsno") or ""),
        )
    )

    return {
        "ch99_rows": ch99_rows,
        "exclusion_notices": sorted(set(exclusion_notices)),
        "conditional_notices": sorted(set(conditional_notices)),
    }
