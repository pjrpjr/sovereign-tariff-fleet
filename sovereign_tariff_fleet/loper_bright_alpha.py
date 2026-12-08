"""Blade 3: Post-Loper Bright CIT Litigation, CBP CROSS/Bulletin 19 U.S.C. § 1625(c) & Event-Driven Tariff Alpha Engine.

Ingests 100% live official US government sources with zero synthetic payouts, zero keyword-adder scoring,
and zero CAPTCHA bypass:
  1. Official CBP CROSS corpus status (`https://rulings.cbp.gov/api/stat/lastupdate` & `/api/health`) —
     honestly reports CBP's reCAPTCHA Enterprise gate on `/api/search` without bypassing it.
  2. Official CBP Customs Bulletin and Decisions (`https://www.cbp.gov/trade/rulings/bulletin-decisions`) —
     the mandatory statutory publication venue for 19 U.S.C. § 1625(c) 60-day proposed/final revocations and
     modifications of HQ/NY rulings, parsed directly from official weekly PDFs in pure stdlib with disk caching.
  3. Official US Court of International Trade (CIT) Slip Opinions (`https://www.cit.uscourts.gov/content/slip-opinions-YYYY`)
     with exact statutory jurisdiction tags (`1581(i)`, `1581(a)`, `1581(c)`, `1581(h)`) + GPO GovInfo USCOURTS CIT RSS
     (`https://www.govinfo.gov/rss/uscourts-cit.xml`).
  4. Official Federal Register API (`federalregister.gov`), USITC HTS/Ch.99 schedules (`hts.usitc.gov`), and
     SEC EDGAR XBRL tariff-exposed filers (`efts.sec.gov` + `data.sec.gov`).
  5. Real symbolic Z3 Optimize (`z3.Real`, `z3.Bool`, `z3.Optimize`) claim-buyout vs contingency-option &
     statutory interest (`19 U.S.C. § 1505(c)` / `28 U.S.C. § 2644`) solver emitting `None` for USD fields
     whenever caller/importer entry values are omitted.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
import hashlib
from html import unescape
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
import zlib

from .live_feeds import (
    fetch_federal_register,
    fetch_sec_edgar_tariff_filers,
    fetch_usitc_hts,
)
from .models import USITCRateSchedule, format_hts, normalize_hts
from .usitc_ch99_notes import _extract_pdf_page_lines
from .z3_core import (
    HAS_Z3,
    _q,
    _z3_rat_to_fraction,
    evaluate_loper_bright_and_corridor,
)

if HAS_Z3:
    import z3  # type: ignore

USER_AGENT_OFFICIAL = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BLADE3_ALLOWLIST_HOSTS: frozenset[str] = frozenset(
    {
        "rulings.cbp.gov",
        "www.cbp.gov",
        "www.cit.uscourts.gov",
        "www.govinfo.gov",
    }
)

_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")

_CHALLENGE_RES = (
    re.compile(r"just\s+a\s+moment\.\.\.", re.I),
    re.compile(r"cf-turnstile|__cf_chl_", re.I),
    re.compile(r"enable\s+javascript\s+and\s+cookies", re.I),
)

CBP_CROSS_LASTUPDATE_URL = "https://rulings.cbp.gov/api/stat/lastupdate"
CBP_CROSS_HEALTH_URL = "https://rulings.cbp.gov/api/health"
CBP_BULLETIN_INDEX_URL = "https://www.cbp.gov/trade/rulings/bulletin-decisions"
CIT_SLIP_OPINIONS_URL_TMPL = "https://www.cit.uscourts.gov/content/slip-opinions-{year}"
GOVINFO_CIT_RSS_URL = "https://www.govinfo.gov/rss/uscourts-cit.xml"

# Declarative statutory jurisdiction mapping from official CIT Slip Opinions table (ZERO keyword score adders)
CIT_JURISDICTION_AUTHORITY: dict[str, dict[str, Any]] = {
    "1581(i)": {
        "statutory_class": "RESIDUAL_TRADE_CHALLENGE_301_IEEPA_232",
        "citation": "28 U.S.C. § 1581(i) (Residual Jurisdiction — Sec. 301 / IEEPA / Sec. 232 / APA Overreach)",
        "loper_bright_de_novo_exposure": True,
        "priority_rank": 0,
    },
    "1581(a)": {
        "statutory_class": "CBP_PROTEST_CLASSIFICATION_ORIGIN_DRAWBACK",
        "citation": "28 U.S.C. § 1581(a) (De Novo Review of Denied CBP Protests — HTS / Origin / Drawback)",
        "loper_bright_de_novo_exposure": True,
        "priority_rank": 1,
    },
    "1581(h)": {
        "statutory_class": "PRE_IMPORTATION_RULING_REVIEW",
        "citation": "28 U.S.C. § 1581(h) (Pre-Importation Review of CBP Ruling / 19 U.S.C. § 1625 Modification)",
        "loper_bright_de_novo_exposure": True,
        "priority_rank": 1,
    },
    "1581(c)": {
        "statutory_class": "COMMERCE_USITC_ADCVD_DETERMINATION",
        "citation": "28 U.S.C. § 1581(c) (Judicial Review of Commerce / USITC Antidumping & Countervailing Determinations)",
        "loper_bright_de_novo_exposure": True,
        "priority_rank": 2,
    },
    "1581(b)": {
        "statutory_class": "DOMESTIC_INTERESTED_PARTY_PETITION",
        "citation": "28 U.S.C. § 1581(b) (19 U.S.C. § 1516 Domestic Classification / Valuation Petition)",
        "loper_bright_de_novo_exposure": True,
        "priority_rank": 3,
    },
    "1581(d)": {
        "statutory_class": "TRADE_ADJUSTMENT_ASSISTANCE",
        "citation": "28 U.S.C. § 1581(d) (Trade Adjustment Assistance Determination)",
        "loper_bright_de_novo_exposure": False,
        "priority_rank": 4,
    },
    "1581(e)": {
        "statutory_class": "COUNTRY_OF_ORIGIN_PROCUREMENT_DETERMINATION",
        "citation": "28 U.S.C. § 1581(e) (19 U.S.C. § 2515(b)(1) TAA Government Procurement Origin Ruling)",
        "loper_bright_de_novo_exposure": True,
        "priority_rank": 1,
    },
    "1581(g)": {
        "statutory_class": "CUSTOMS_BROKER_LICENSE_DISCIPLINE",
        "citation": "28 U.S.C. § 1581(g) (19 U.S.C. § 1641 Customs Broker License Review)",
        "loper_bright_de_novo_exposure": False,
        "priority_rank": 4,
    },
    "1582": {
        "statutory_class": "US_GOVERNMENT_PENALTY_RECOVERY_1592",
        "citation": "28 U.S.C. § 1582 (19 U.S.C. § 1592 Customs Penalty / Recovery Action)",
        "loper_bright_de_novo_exposure": False,
        "priority_rank": 3,
    },
}

_MONTH_MAP: dict[str, int] = {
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

_RULING_ID_RE = re.compile(r"\b(?:HQ\s+[HW]?\d{6}|NY\s+[A-Z]?\d{6}|(?:HQ|NY)\s+\d{6})\b")
_HTS_CODE_RE = re.compile(r"\b\d{4}\.\d{2}(?:\.\d{2}(?:\.\d{2})?)?\b")
_PDF_TOKEN_SIMPLE_RE = re.compile(
    r"\(((?:\\.|[^\\)])*)\)\s*Tj|\[((?:[^\[\]]|\((?:\\.|[^\\)])*\))*)\]\s*TJ"
)
_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{1,3})")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_json(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _default_cache_dir(subdir: str) -> Path:
    root = os.environ.get("TARIFF_FLEET_CACHE_DIR", "").strip()
    base = Path(root) if root else (Path.home() / ".cache" / "sovereign_tariff_fleet")
    return base / subdir


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _validate_blade3_url(url: str) -> None:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Only HTTPS allowed, got {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in BLADE3_ALLOWLIST_HOSTS:
        raise ValueError(f"Host {host!r} not in Blade 3 official allowlist")
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError(f"DNS empty for {host}")
    allow_tun = sys.platform == "darwin" or os.environ.get("ALLOW_TUN_FAKE_IP") == "1"
    for info in infos:
        addr = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if allow_tun and isinstance(addr, ipaddress.IPv4Address) and addr in _TUN_FAKE_IP_NET:
            continue
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast:
            raise ValueError(f"Blocked non-public IP {addr} for {host}")


def _http_get_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    _validate_blade3_url(url)
    hdrs = {
        "User-Agent": USER_AGENT_OFFICIAL,
        "Accept": "application/json, text/html, application/xml, application/pdf, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        hdrs.update(headers)
    req = Request(url, headers=hdrs, method="GET")
    try:
        with closing(urlopen(req, timeout=timeout)) as resp:
            raw = resp.read()
            status = int(resp.status)
            ctype = str(resp.headers.get("Content-Type") or "")
    except HTTPError as exc:
        with closing(exc):
            err_body = exc.read().decode("utf-8", "replace")[:400]
            code = int(exc.code)
        return {"ok": False, "http_status": code, "url": url, "error": err_body}
    except (URLError, OSError) as exc:
        return {"ok": False, "http_status": 0, "url": url, "error": str(exc)[:240]}

    if not raw.startswith(b"%PDF"):
        head_txt = raw[:4096].decode("utf-8", "replace")
        for pat in _CHALLENGE_RES:
            if pat.search(head_txt):
                return {"ok": False, "http_status": status, "url": url, "error": f"challenge_interstitial:{pat.pattern}"}

    return {
        "ok": 200 <= status < 300,
        "http_status": status,
        "content_type": ctype,
        "url": url,
        "bytes": raw,
        "raw_http_sha256": hashlib.sha256(raw).hexdigest(),
        "fetched_at_utc": _utc_now(),
    }


def _unescape_pdf_str(raw: str) -> str:
    """Unescape PDF literal strings cleanly, including WinAnsi/ligature octal codes used in CBP Bulletins."""
    if "\\" not in raw:
        return raw

    def _oct_sub(m: re.Match[str]) -> str:
        val = int(m.group(1), 8)
        if val == 0o036:
            return "fi"
        if val == 0o037:
            return "fl"
        if val in (0o223, 0o224):
            return '"'
        if val in (0o221, 0o222):
            return "'"
        if val in (0o226, 0o227):
            return "-"
        if 32 <= val <= 126:
            return chr(val)
        return " "

    out = raw.replace("\\\r\n", "").replace("\\\n", "").replace("\\\r", "")
    out = out.replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
    out = out.replace("\\n", " ").replace("\\r", " ").replace("\\t", " ")
    out = _OCTAL_ESCAPE_RE.sub(_oct_sub, out)
    return out


def extract_cbp_bulletin_pdf_text(pdf_bytes: bytes) -> str:
    """Pure-stdlib PDF text extractor for official CBP Customs Bulletin & Decisions PDFs."""
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        return ""
    pages: list[str] = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, re.S):
        raw = m.group(1)
        try:
            dec = zlib.decompress(raw)
        except Exception:
            dec = raw
        if b"Tj" not in dec and b"TJ" not in dec:
            continue
        page_txt = _extract_pdf_page_lines(dec)
        if page_txt:
            pages.append(_unescape_pdf_str(page_txt))
        else:
            dec_s = dec.decode("latin1", "ignore")
            chunks: list[str] = []
            for tok in _PDF_TOKEN_SIMPLE_RE.finditer(dec_s):
                if tok.group(1) is not None:
                    chunks.append(_unescape_pdf_str(tok.group(1)))
                elif tok.group(2) is not None:
                    parts = re.findall(r"\(((?:\\.|[^\\)])*)\)", tok.group(2))
                    chunks.append("".join(_unescape_pdf_str(p) for p in parts))
            if chunks:
                pages.append(" ".join(chunks))
    joined = "\n".join(pages)
    # Rejoin soft hyphenated PDF line breaks ("interpre-\ntive" -> "interpretive")
    joined = re.sub(r"([A-Za-z])-\s*\n\s*([a-z])", r"\1\2", joined)
    return joined


def _parse_bulletin_date(title: str) -> str | None:
    m = re.search(r"([A-Za-z]{3,9})\s+(\d{1,2}),\s*(\d{4})", title)
    if not m:
        return None
    mon = _MONTH_MAP.get(m.group(1).lower())
    if not mon:
        return None
    try:
        return date(int(m.group(3)), mon, int(m.group(2))).isoformat()
    except ValueError:
        return None


def parse_cbp_bulletin_1625_notices(
    bulletin_text: str,
    *,
    bulletin_title: str,
    publication_date: str | None,
    pdf_url: str,
    pdf_sha256: str,
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    """Deterministically parse 19 U.S.C. § 1625(c) revocations, modifications & ruling decisions from bulletin text."""
    if not bulletin_text or not bulletin_text.strip():
        return []
    today = as_of or datetime.now(timezone.utc).date()
    norm = re.sub(r"\s+", " ", bulletin_text).strip()

    pub_dt: date | None = None
    if publication_date:
        try:
            pub_dt = date.fromisoformat(publication_date[:10])
        except ValueError:
            pub_dt = None

    comment_close_iso: str | None = (pub_dt + timedelta(days=30)).isoformat() if pub_dt else None
    effective_60d_iso: str | None = (pub_dt + timedelta(days=60)).isoformat() if pub_dt else None
    days_until_effective: int | None = ((pub_dt + timedelta(days=60)) - today).days if pub_dt else None
    window_open = bool(days_until_effective is not None and days_until_effective >= 0)

    # Locate distinct 19 U.S.C. § 1625(c) / revocation / modification segments in the bulletin
    anchor_re = re.compile(
        r"(?:PROPOSED\s+)?(?:REVOCATION|MODIFICATION)\s+OF\s+(?:ONE\s+|TWO\s+|THREE\s+|\w+\s+)?RULING\s+LETTER"
        r"|pursuant\s+to\s+19\s+U\.S\.C\.\s*§?\s*1625\s*\(\s*c\s*\)"
        r"|19\s+U\.S\.C\.\s*§?\s*1625\s*\(\s*c\s*\)",
        re.IGNORECASE,
    )

    matches = list(anchor_re.finditer(norm))
    notices: list[dict[str, Any]] = []
    seen_fingerprints: set[str] = set()

    # Merge nearby matches (within 1,600 chars) belonging to the same 1625(c) ruling notice
    merged_spans: list[tuple[int, int]] = []
    for m in matches:
        s, e = m.start(), m.end()
        if merged_spans and s - merged_spans[-1][1] < 1600:
            merged_spans[-1] = (merged_spans[-1][0], max(merged_spans[-1][1], e))
        else:
            merged_spans.append((s, e))

    for idx, (s, e) in enumerate(merged_spans):
        win_start = max(0, s - 600)
        win_end = min(len(norm), e + 1800)
        segment = norm[win_start:win_end]

        rulings = sorted(set(re.sub(r"\s+", " ", r).strip() for r in _RULING_ID_RE.findall(segment)))
        hts_codes = sorted(set(h for h in _HTS_CODE_RE.findall(segment) if not h.startswith("1900.")))

        seg_low = segment.lower()
        is_proposed = bool(
            re.search(r"\bproposed\s+(?:revocation|modification)\b|\bproposing\s+to\s+(?:revoke|modify)\b", seg_low)
        )
        is_final = bool(
            re.search(r"\bis\s+revoking\b|\bis\s+modifying\b|\bnotice\s+of\s+(?:revocation|modification)\b", seg_low)
        ) and not re.search(r"\bproposed\s+(?:revocation|modification)\b", seg_low)

        if is_proposed and not is_final:
            action_stage = "PROPOSED_1625C_REVOCATION_MODIFICATION"
        elif is_final:
            action_stage = "FINAL_1625C_REVOCATION_MODIFICATION"
        else:
            action_stage = "SECTION_1625C_RULING_NOTICE"

        # Determine structured legal subject from statutory terminology in the notice
        legal_topics: list[str] = []
        if re.search(r"\bcountry\s+of\s+origin\b|\bsubstantial(?:ly)?\s+transform", seg_low):
            legal_topics.append("COUNTRY_OF_ORIGIN_SUBSTANTIAL_TRANSFORMATION")
        if re.search(r"\btariff\s+classification\b|\bheading\s+\d{4}\b|\bsubheading\s+\d{4}\.\d{2}\b", seg_low):
            legal_topics.append("HTSUS_TARIFF_CLASSIFICATION")
        if re.search(r"\bsection\s+301\b|\b9903\.88\b|\b9903\.91\b", seg_low):
            legal_topics.append("SECTION_301_ADDITIONAL_DUTIES")
        if re.search(r"\bdrawback\b|\b1313\b", seg_low):
            legal_topics.append("DUTY_DRAWBACK_1313")
        if not legal_topics:
            legal_topics.append("CUSTOMS_INTERPRETIVE_RULING_1625C")

        fp = hashlib.sha256(
            f"{bulletin_title}|{action_stage}|{','.join(rulings)}|{','.join(hts_codes)}|{idx}".encode("utf-8")
        ).hexdigest()[:16]
        if fp in seen_fingerprints:
            continue
        seen_fingerprints.add(fp)

        notices.append(
            {
                "notice_id": f"CBP-1625C-{fp}",
                "source": "www.cbp.gov/customs-bulletin",
                "bulletin_issue": bulletin_title,
                "publication_date": publication_date,
                "action_stage": action_stage,
                "statutory_authority": "19 U.S.C. § 1625(c)",
                "ruling_numbers": rulings,
                "hts_codes": hts_codes,
                "legal_topics": legal_topics,
                "comment_deadline_30d_iso": comment_close_iso if action_stage.startswith("PROPOSED") else None,
                "effective_date_60d_iso": effective_60d_iso,
                "days_until_60d_effective": days_until_effective,
                "statutory_60d_window_open": window_open,
                "excerpt": segment[:520],
                "pdf_url": pdf_url,
                "pdf_sha256": pdf_sha256,
            }
        )

    # Also capture any standalone HQ/NY rulings cited in the bulletin even when no 1625(c) notice appeared
    if not notices:
        all_rulings = sorted(set(re.sub(r"\s+", " ", r).strip() for r in _RULING_ID_RE.findall(norm)))
        all_hts = sorted(set(_HTS_CODE_RE.findall(norm)))
        if all_rulings:
            notices.append(
                {
                    "notice_id": f"CBP-BULLETIN-{pdf_sha256[:12]}",
                    "source": "www.cbp.gov/customs-bulletin",
                    "bulletin_issue": bulletin_title,
                    "publication_date": publication_date,
                    "action_stage": "CUSTOMS_BULLETIN_RULING_DECISION",
                    "statutory_authority": "19 CFR Part 177",
                    "ruling_numbers": all_rulings[:20],
                    "hts_codes": all_hts[:20],
                    "legal_topics": ["CUSTOMS_BULLETIN_DECISION"],
                    "comment_deadline_30d_iso": None,
                    "effective_date_60d_iso": None,
                    "days_until_60d_effective": None,
                    "statutory_60d_window_open": False,
                    "excerpt": norm[:420],
                    "pdf_url": pdf_url,
                    "pdf_sha256": pdf_sha256,
                }
            )
    return notices


def fetch_cbp_cross_status(
    *,
    timeout: float = 12.0,
    http_get: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch live CBP CROSS corpus telemetry & health without bypassing CBP's reCAPTCHA Enterprise search gate."""
    getter = http_get or _http_get_bytes
    upd = getter(CBP_CROSS_LASTUPDATE_URL, timeout=timeout)
    if not upd.get("ok"):
        return {
            "ok": False,
            "source": "rulings.cbp.gov",
            "error": upd.get("error", "cross_lastupdate_failed"),
            "url": CBP_CROSS_LASTUPDATE_URL,
        }
    try:
        meta = json.loads(upd["bytes"].decode("utf-8", "replace"))
    except Exception as exc:
        return {"ok": False, "source": "rulings.cbp.gov", "error": f"bad_json:{exc}", "url": CBP_CROSS_LASTUPDATE_URL}

    health = getter(CBP_CROSS_HEALTH_URL, timeout=timeout)
    health_status = "unknown"
    if health.get("ok"):
        try:
            hj = json.loads(health["bytes"].decode("utf-8", "replace"))
            health_status = str(hj.get("overallStatus") or "unknown")
        except Exception:
            pass

    return {
        "ok": True,
        "source": "rulings.cbp.gov",
        "overall_health_status": health_status,
        "total_searchable_rulings_count": int(meta.get("totalSearchableRulingsCount") or 0),
        "most_recent_ruling_date": meta.get("mostRecentRulingDate"),
        "last_update_date": meta.get("lastUpdateDate"),
        "number_of_new_rulings_added": int(meta.get("numberOfNewRulingsAdded") or 0),
        "search_api_access_status": "recaptcha_enterprise_gated_by_cbp_no_bypass",
        "sanctioned_live_ruling_feed": CBP_BULLETIN_INDEX_URL,
        "raw_http_sha256": upd.get("raw_http_sha256", ""),
        "fetched_at_utc": upd.get("fetched_at_utc", _utc_now()),
        "url": CBP_CROSS_LASTUPDATE_URL,
    }


def fetch_cbp_bulletin_revocations(
    *,
    hts_or_keyword: str = "",
    max_bulletins: int = 4,
    cache_dir: Path | str | None = None,
    timeout: float = 15.0,
    http_get: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch & parse official CBP weekly Customs Bulletins for live 19 U.S.C. § 1625(c) 60-day revocations."""
    getter = http_get or _http_get_bytes
    cdir = Path(cache_dir) if cache_dir is not None else _default_cache_dir("cbp_bulletins")
    idx_cache_file = cdir / "_bulletin_index_links.json"
    now_ts = datetime.now(timezone.utc).timestamp()
    raw_links: list[tuple[str, str]] = []
    idx_sha = ""
    idx_fetched_at = ""

    if http_get is None and idx_cache_file.is_file():
        try:
            if (now_ts - idx_cache_file.stat().st_mtime) <= 3600:
                loaded_idx = json.loads(idx_cache_file.read_text(encoding="utf-8"))
                if isinstance(loaded_idx, dict) and isinstance(loaded_idx.get("links"), list) and loaded_idx["links"]:
                    raw_links = [(str(x[0]), str(x[1])) for x in loaded_idx["links"] if isinstance(x, list) and len(x) == 2]
                    idx_sha = str(loaded_idx.get("raw_http_sha256") or "")
                    idx_fetched_at = str(loaded_idx.get("fetched_at_utc") or "")
        except (OSError, ValueError):
            raw_links = []

    if not raw_links:
        idx_res = getter(CBP_BULLETIN_INDEX_URL, timeout=timeout)
        if not idx_res.get("ok"):
            return {
                "ok": False,
                "source": "www.cbp.gov",
                "error": idx_res.get("error", "cbp_bulletin_index_failed"),
                "url": CBP_BULLETIN_INDEX_URL,
            }
        idx_html = idx_res["bytes"].decode("utf-8", "replace")
        raw_links = re.findall(
            r'href="(/document/bulletins/customs-bulletin-weekly[^"]+)"[^>]*>([^<]+)<',
            idx_html,
            re.I,
        )
        idx_sha = idx_res["raw_http_sha256"]
        idx_fetched_at = idx_res["fetched_at_utc"]
        if http_get is None and raw_links:
            try:
                _atomic_write_json(
                    idx_cache_file,
                    {
                        "raw_http_sha256": idx_sha,
                        "fetched_at_utc": idx_fetched_at,
                        "links": [[p, t] for p, t in raw_links[:60]],
                    },
                )
            except OSError:
                pass
    if not raw_links:
        return {
            "ok": False,
            "source": "www.cbp.gov",
            "error": "no_bulletin_links_found",
            "url": CBP_BULLETIN_INDEX_URL,
        }

    # Deduplicate preserving newest-first order
    seen_paths: set[str] = set()
    bulletin_links: list[tuple[str, str]] = []
    for path, title in raw_links:
        p_clean = path.strip()
        if p_clean in seen_paths:
            continue
        seen_paths.add(p_clean)
        bulletin_links.append((p_clean, unescape(re.sub(r"\s+", " ", title)).strip()))
        if len(bulletin_links) >= max(1, min(max_bulletins, 12)):
            break

    all_notices: list[dict[str, Any]] = []
    bulletins_scanned: list[dict[str, Any]] = []
    cache_hits = 0

    for path, title in bulletin_links:
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", path.strip("/"))[:120]
        cache_file = cdir / f"{slug}.json"
        cached_obj: dict[str, Any] | None = None
        if cache_file.is_file():
            try:
                loaded = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded.get("schema") == "cbp-bulletin-parsed/1.0":
                    cached_obj = loaded
                    cache_hits += 1
            except (OSError, ValueError):
                cached_obj = None

        if cached_obj is not None:
            bulletins_scanned.append(cached_obj["bulletin_meta"])
            all_notices.extend(cached_obj.get("notices") or [])
            continue

        page_url = f"https://www.cbp.gov{path}"
        page_res = getter(page_url, timeout=timeout)
        if not page_res.get("ok"):
            bulletins_scanned.append({"title": title, "page_url": page_url, "ok": False, "error": page_res.get("error")})
            continue
        page_html = page_res["bytes"].decode("utf-8", "replace")
        pdfs = re.findall(r'href="([^"]+\.pdf)"', page_html, re.I)
        if not pdfs:
            bulletins_scanned.append({"title": title, "page_url": page_url, "ok": False, "error": "no_pdf_link"})
            continue
        pdf_url = pdfs[0] if pdfs[0].startswith("http") else f"https://www.cbp.gov{pdfs[0]}"
        pdf_res = getter(pdf_url, timeout=max(timeout, 20.0))
        if not pdf_res.get("ok"):
            bulletins_scanned.append({"title": title, "pdf_url": pdf_url, "ok": False, "error": pdf_res.get("error")})
            continue

        pub_iso = _parse_bulletin_date(title)
        pdf_txt = extract_cbp_bulletin_pdf_text(pdf_res["bytes"])
        parsed_notices = parse_cbp_bulletin_1625_notices(
            pdf_txt,
            bulletin_title=title,
            publication_date=pub_iso,
            pdf_url=pdf_url,
            pdf_sha256=pdf_res["raw_http_sha256"],
        )
        b_meta = {
            "title": title,
            "publication_date": pub_iso,
            "pdf_url": pdf_url,
            "pdf_bytes": len(pdf_res["bytes"]),
            "pdf_sha256": pdf_res["raw_http_sha256"],
            "notices_extracted": len(parsed_notices),
            "ok": True,
        }
        bulletins_scanned.append(b_meta)
        all_notices.extend(parsed_notices)
        try:
            _atomic_write_json(
                cache_file,
                {
                    "schema": "cbp-bulletin-parsed/1.0",
                    "cached_at_utc": _utc_now(),
                    "bulletin_meta": b_meta,
                    "notices": parsed_notices,
                },
            )
        except OSError:
            pass

    q_clean = (hts_or_keyword or "").strip()
    q_digits = normalize_hts(q_clean)
    q_low = q_clean.lower()
    matched_notices: list[dict[str, Any]] = []
    for n in all_notices:
        matched = False
        if not q_clean:
            matched = True
        else:
            if len(q_digits) >= 4:
                for hc in n.get("hts_codes") or []:
                    hd = normalize_hts(str(hc))
                    if hd.startswith(q_digits[: min(len(q_digits), 6)]) or q_digits.startswith(hd[:4]):
                        matched = True
                        break
            if not matched and q_low:
                hay = " ".join(
                    [
                        str(n.get("bulletin_issue") or ""),
                        str(n.get("excerpt") or ""),
                        " ".join(str(r) for r in (n.get("ruling_numbers") or [])),
                        " ".join(str(t) for t in (n.get("legal_topics") or [])),
                    ]
                ).lower()
                if q_low in hay:
                    matched = True
        item = dict(n)
        item["matches_query"] = matched
        matched_notices.append(item)

    # Sort: query matches first, then open 60-day 1625(c) windows, then newest publication date
    matched_notices.sort(
        key=lambda x: (
            0 if x.get("matches_query") else 1,
            0 if x.get("statutory_60d_window_open") else 1,
            -_date_sort_int(x.get("publication_date")),
        )
    )

    return {
        "ok": True,
        "source": "www.cbp.gov/trade/rulings/bulletin-decisions",
        "query": q_clean,
        "bulletins_available_on_index": len(raw_links),
        "bulletins_scanned_count": len(bulletins_scanned),
        "cache_hits": cache_hits,
        "bulletins_scanned": bulletins_scanned,
        "total_1625c_and_ruling_notices": len(matched_notices),
        "query_matched_count": sum(1 for x in matched_notices if x.get("matches_query")),
        "open_60d_windows_count": sum(1 for x in matched_notices if x.get("statutory_60d_window_open")),
        "notices": matched_notices,
        "raw_http_sha256": idx_sha,
        "fetched_at_utc": idx_fetched_at,
        "url": CBP_BULLETIN_INDEX_URL,
    }


def _date_sort_int(raw: Any) -> int:
    """Convert ISO, MM/DD/YYYY (including '(Amended)' suffixes), or partial date string into a safe YYYYMMDD sort int."""
    s = str(raw or "").strip()
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        return int(f"{m_iso.group(1)}{m_iso.group(2)}{m_iso.group(3)}")
    m_us = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m_us:
        return int(f"{int(m_us.group(3)):04d}{int(m_us.group(1)):02d}{int(m_us.group(2)):02d}")
    digits = re.sub(r"\D", "", s)[:8]
    return int(digits) if digits else 0


def _parse_mmddyyyy_to_iso(raw: str) -> str:
    s = (raw or "").strip()
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})\b", s)
    if not m:
        return s
    try:
        return date(int(m.group(3)), int(m.group(1)), int(m.group(2))).isoformat()
    except ValueError:
        return s


def _classify_cit_jurisdiction(raw_jur: str) -> dict[str, Any]:
    """Map official CIT slip-opinion jurisdiction column to exact 28 U.S.C. statutory authority."""
    norm = re.sub(r"\s+", "", (raw_jur or "").strip()).lower()
    for code, info in CIT_JURISDICTION_AUTHORITY.items():
        if code.lower() in norm:
            return {
                "jurisdiction_code": code,
                **info,
            }
    return {
        "jurisdiction_code": raw_jur.strip() or "OTHER",
        "statutory_class": "OTHER_CIT_JURISDICTION",
        "citation": f"28 U.S.C. § {raw_jur.strip()}" if raw_jur.strip() else "28 U.S.C. Chapter 95 (CIT)",
        "loper_bright_de_novo_exposure": False,
        "priority_rank": 5,
    }


def parse_cit_slip_opinions_html(html: str, *, year: int) -> list[dict[str, Any]]:
    """Parse official US Court of International Trade slip opinions HTML table into structured records."""
    opinions: list[dict[str, Any]] = []
    for rw in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", html, re.I):
        tds = re.findall(r"<td[^>]*>([\s\S]*?)</td>", rw, re.I)
        if len(tds) < 6:
            continue
        m_href = re.search(r'href="([^"]+\.pdf)"', tds[0], re.I)
        cells = [unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", td))).strip() for td in tds[:6]]
        slip_no = cells[0]
        if not slip_no or not re.match(r"^\d{2}-\d+", slip_no):
            continue
        pdf_rel = m_href.group(1) if m_href else ""
        pdf_url = (
            pdf_rel
            if pdf_rel.startswith("http")
            else (f"https://www.cit.uscourts.gov{pdf_rel}" if pdf_rel else "")
        )
        jur_meta = _classify_cit_jurisdiction(cells[5])
        opinions.append(
            {
                "slip_number": slip_no,
                "year": int(year),
                "case_caption": cells[1],
                "decision_date": _parse_mmddyyyy_to_iso(cells[2]),
                "court_docket_no": cells[3],
                "judge": cells[4],
                "jurisdiction_raw": cells[5],
                "jurisdiction_code": jur_meta["jurisdiction_code"],
                "statutory_jurisdiction_class": jur_meta["statutory_class"],
                "statutory_citation": jur_meta["citation"],
                "loper_bright_de_novo_exposure": jur_meta["loper_bright_de_novo_exposure"],
                "priority_rank": jur_meta["priority_rank"],
                "pdf_url": pdf_url,
                "source": "www.cit.uscourts.gov",
            }
        )
    return opinions


def parse_govinfo_cit_rss(xml_text: str) -> list[dict[str, Any]]:
    """Parse official GPO/AOUSC GovInfo USCOURTS CIT RSS XML feed."""
    items: list[dict[str, Any]] = []
    if not xml_text or not xml_text.strip():
        return items
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return items
    for el in root.findall(".//item"):
        guid = (el.findtext("guid") or "").strip()
        title = (el.findtext("title") or "").strip()
        link = (el.findtext("link") or "").strip()
        pub_date = (el.findtext("pubDate") or "").strip()
        if not title and not guid:
            continue
        docket_m = re.match(r"^(\d:\d{2}-cv-\d+)\s*-\s*(.+)$", title)
        items.append(
            {
                "govinfo_package_id": guid,
                "docket_no": docket_m.group(1) if docket_m else "",
                "case_caption": docket_m.group(2).strip() if docket_m else title,
                "pub_date_raw": pub_date,
                "govinfo_url": link,
                "source": "www.govinfo.gov/rss/uscourts-cit.xml",
            }
        )
    return items


def fetch_cit_slip_opinions(
    *,
    years: Sequence[int] = (2026, 2025),
    jurisdiction_filter: str = "",
    query: str = "",
    limit: int = 40,
    include_govinfo_rss: bool = True,
    cache_dir: Path | str | None = None,
    cache_ttl_seconds: int = 3600,
    timeout: float = 15.0,
    http_get: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch live official US Court of International Trade slip opinions + GovInfo USCOURTS CIT RSS."""
    getter = http_get or _http_get_bytes
    cdir = Path(cache_dir) if cache_dir is not None else _default_cache_dir("cit_opinions")
    all_opinions: list[dict[str, Any]] = []
    year_meta: list[dict[str, Any]] = []
    now_ts = datetime.now(timezone.utc).timestamp()

    for yr in years:
        y_int = int(yr)
        url = CIT_SLIP_OPINIONS_URL_TMPL.format(year=y_int)
        cfile = cdir / f"cit_slip_opinions_{y_int}.json"
        used_cache = False
        if cfile.is_file() and http_get is None:
            try:
                age = now_ts - cfile.stat().st_mtime
                if age <= cache_ttl_seconds:
                    loaded = json.loads(cfile.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("opinions"), list):
                        all_opinions.extend(loaded["opinions"])
                        year_meta.append(
                            {
                                "year": y_int,
                                "ok": True,
                                "count": len(loaded["opinions"]),
                                "cache_hit": True,
                                "raw_http_sha256": loaded.get("raw_http_sha256", ""),
                                "url": url,
                            }
                        )
                        used_cache = True
            except (OSError, ValueError):
                pass
        if used_cache:
            continue

        res = getter(url, timeout=timeout)
        if not res.get("ok"):
            year_meta.append({"year": y_int, "ok": False, "error": res.get("error", "cit_fetch_failed"), "url": url})
            continue
        html = res["bytes"].decode("utf-8", "replace")
        parsed = parse_cit_slip_opinions_html(html, year=y_int)
        all_opinions.extend(parsed)
        year_meta.append(
            {
                "year": y_int,
                "ok": True,
                "count": len(parsed),
                "cache_hit": False,
                "raw_http_sha256": res["raw_http_sha256"],
                "url": url,
            }
        )
        if http_get is None:
            try:
                _atomic_write_json(
                    cfile,
                    {
                        "year": y_int,
                        "cached_at_utc": _utc_now(),
                        "raw_http_sha256": res["raw_http_sha256"],
                        "opinions": parsed,
                    },
                )
            except OSError:
                pass

    govinfo_items: list[dict[str, Any]] = []
    govinfo_sha = ""
    govinfo_ok = False
    if include_govinfo_rss:
        gfile = cdir / "govinfo_cit_rss.json"
        g_cached = False
        if gfile.is_file() and http_get is None:
            try:
                if (now_ts - gfile.stat().st_mtime) <= cache_ttl_seconds:
                    gloaded = json.loads(gfile.read_text(encoding="utf-8"))
                    if isinstance(gloaded, dict) and isinstance(gloaded.get("items"), list):
                        govinfo_items = gloaded["items"]
                        govinfo_sha = str(gloaded.get("raw_http_sha256") or "")
                        govinfo_ok = True
                        g_cached = True
            except (OSError, ValueError):
                pass
        if not g_cached:
            gres = getter(GOVINFO_CIT_RSS_URL, timeout=timeout)
            if gres.get("ok"):
                govinfo_ok = True
                govinfo_sha = gres["raw_http_sha256"]
                govinfo_items = parse_govinfo_cit_rss(gres["bytes"].decode("utf-8", "replace"))
                if http_get is None:
                    try:
                        _atomic_write_json(
                            gfile,
                            {
                                "cached_at_utc": _utc_now(),
                                "raw_http_sha256": govinfo_sha,
                                "items": govinfo_items,
                            },
                        )
                    except OSError:
                        pass

    if not all_opinions and not govinfo_items:
        return {
            "ok": False,
            "source": "www.cit.uscourts.gov",
            "error": "all_cit_sources_failed",
            "year_sources": year_meta,
        }

    jur_counts: dict[str, int] = {}
    for op in all_opinions:
        jc = str(op.get("jurisdiction_code") or "OTHER")
        jur_counts[jc] = jur_counts.get(jc, 0) + 1

    jf = jurisdiction_filter.strip().lower()
    q_low = query.strip().lower()
    filtered: list[dict[str, Any]] = []
    for op in all_opinions:
        if jf and jf not in str(op.get("jurisdiction_raw") or "").lower():
            continue
        if q_low:
            hay = f"{op.get('case_caption', '')} {op.get('court_docket_no', '')} {op.get('judge', '')} {op.get('jurisdiction_raw', '')}".lower()
            if q_low not in hay:
                continue
        filtered.append(op)

    # Sort strictly by statutory jurisdiction priority (1581(i) -> 1581(a)/1581(h) -> 1581(c)) then newest decision_date
    filtered.sort(
        key=lambda x: (
            int(x.get("priority_rank", 9)),
            -_date_sort_int(x.get("decision_date")),
            str(x.get("slip_number") or ""),
        )
    )

    lim = max(1, min(limit, 250))
    return {
        "ok": True,
        "source": "www.cit.uscourts.gov + www.govinfo.gov",
        "years_queried": [int(y) for y in years],
        "year_sources": year_meta,
        "total_slip_opinions": len(all_opinions),
        "filtered_count": len(filtered),
        "jurisdiction_breakdown": jur_counts,
        "count_1581i": jur_counts.get("1581(i)", 0),
        "count_1581a": jur_counts.get("1581(a)", 0),
        "count_1581c": jur_counts.get("1581(c)", 0),
        "opinions": filtered[:lim],
        "govinfo_rss_ok": govinfo_ok,
        "govinfo_rss_count": len(govinfo_items),
        "govinfo_recent_sample": govinfo_items[:10],
        "govinfo_raw_http_sha256": govinfo_sha,
        "fetched_at_utc": _utc_now(),
    }


def solve_loper_bright_claim_economics(
    *,
    affected_import_value_usd: Fraction | None = None,
    disputed_ch99_rate: Fraction | None = None,
    buyout_discount_bps: int = 3500,
    contingency_fee_bps: int = 2500,
    statutory_interest_annual_bps: int = 700,
    expected_litigation_months: int = 18,
) -> dict[str, Any]:
    """Real Z3 Optimize solver for post-Loper Bright CIT refund claim buyout vs contingency split & 28 U.S.C. § 2644 interest.

    Emits `None` for all dollar amounts whenever `affected_import_value_usd` or `disputed_ch99_rate` is omitted
    (zero fabricated dollar payouts).
    """
    for pname, pval in (
        ("buyout_discount_bps", buyout_discount_bps),
        ("contingency_fee_bps", contingency_fee_bps),
        ("statutory_interest_annual_bps", statutory_interest_annual_bps),
        ("expected_litigation_months", expected_litigation_months),
    ):
        if isinstance(pval, bool) or not isinstance(pval, int):
            raise ValueError(f"{pname} must be an integer")
    if affected_import_value_usd is not None and affected_import_value_usd < 0:
        raise ValueError("affected_import_value_usd must be >= 0")
    if disputed_ch99_rate is not None and disputed_ch99_rate < 0:
        raise ValueError("disputed_ch99_rate must be >= 0")
    if not (0 <= buyout_discount_bps <= 9500):
        raise ValueError("buyout_discount_bps must be in [0, 9500]")
    if not (0 <= contingency_fee_bps <= 5000):
        raise ValueError("contingency_fee_bps must be in [0, 5000]")
    if statutory_interest_annual_bps < 0 or expected_litigation_months < 0:
        raise ValueError("statutory_interest_annual_bps and expected_litigation_months must be >= 0")

    rate_frac = disputed_ch99_rate if disputed_ch99_rate is not None else Fraction(0)
    disc_frac = Fraction(buyout_discount_bps, 10000)
    fee_frac = Fraction(contingency_fee_bps, 10000)
    int_frac = Fraction(statutory_interest_annual_bps, 10000) * Fraction(expected_litigation_months, 12)
    has_usd_inputs = (
        affected_import_value_usd is not None
        and disputed_ch99_rate is not None
        and affected_import_value_usd > 0
        and disputed_ch99_rate > 0
    )

    if HAS_Z3:
        opt = z3.Optimize()
        rate_sym = z3.Real("disputed_ch99_rate")
        interest_mult_sym = z3.Real("statutory_interest_multiplier")
        gross_bps_sym = z3.Real("gross_recovery_bps_of_value")
        buyout_bps_sym = z3.Real("discounted_buyout_bps_of_value")
        contingency_fee_bps_sym = z3.Real("contingency_fee_bps_of_value")
        client_net_bps_sym = z3.Real("client_net_contingency_bps_of_value")
        claim_viable_sym = z3.Bool("claim_has_positive_disputed_duty")

        opt.add(
            rate_sym == _q(rate_frac),
            interest_mult_sym == _q(Fraction(1) + int_frac),
            gross_bps_sym == rate_sym * interest_mult_sym * 10000,
            buyout_bps_sym == rate_sym * (_q(Fraction(1) - disc_frac)) * 10000,
            contingency_fee_bps_sym == gross_bps_sym * _q(fee_frac),
            client_net_bps_sym == gross_bps_sym - contingency_fee_bps_sym,
            claim_viable_sym == (rate_sym > 0),
        )

        if has_usd_inputs and affected_import_value_usd is not None:
            val_sym = z3.Real("affected_import_value_usd")
            principal_sym = z3.Real("principal_disputed_duty_usd")
            interest_usd_sym = z3.Real("accrued_statutory_interest_usd")
            gross_usd_sym = z3.Real("gross_recovery_with_interest_usd")
            buyout_usd_sym = z3.Real("max_discounted_buyout_offer_usd")
            fee_usd_sym = z3.Real("contingency_fee_usd")
            client_usd_sym = z3.Real("client_net_contingency_usd")
            opt.add(
                val_sym == _q(affected_import_value_usd),
                principal_sym == val_sym * rate_sym,
                interest_usd_sym == principal_sym * _q(int_frac),
                gross_usd_sym == principal_sym + interest_usd_sym,
                buyout_usd_sym <= principal_sym * _q(Fraction(1) - disc_frac),
                buyout_usd_sym >= 0,
                fee_usd_sym == gross_usd_sym * _q(fee_frac),
                client_usd_sym == gross_usd_sym - fee_usd_sym,
            )
            opt.maximize(buyout_usd_sym)
            opt.maximize(gross_usd_sym)
        else:
            opt.maximize(gross_bps_sym)

        if opt.check() == z3.sat:
            m = opt.model()
            gross_bps = _z3_rat_to_fraction(m.eval(gross_bps_sym, model_completion=True))
            buyout_bps = _z3_rat_to_fraction(m.eval(buyout_bps_sym, model_completion=True))
            fee_bps_val = _z3_rat_to_fraction(m.eval(contingency_fee_bps_sym, model_completion=True))
            client_net_bps = _z3_rat_to_fraction(m.eval(client_net_bps_sym, model_completion=True))
            viable = z3.is_true(m.eval(claim_viable_sym, model_completion=True))
            if has_usd_inputs:
                principal_usd: float | None = float(round(_z3_rat_to_fraction(m.eval(principal_sym, model_completion=True)), 2))
                interest_usd: float | None = float(round(_z3_rat_to_fraction(m.eval(interest_usd_sym, model_completion=True)), 2))
                gross_usd: float | None = float(round(_z3_rat_to_fraction(m.eval(gross_usd_sym, model_completion=True)), 2))
                buyout_usd: float | None = float(round(_z3_rat_to_fraction(m.eval(buyout_usd_sym, model_completion=True)), 2))
                fee_usd: float | None = float(round(_z3_rat_to_fraction(m.eval(fee_usd_sym, model_completion=True)), 2))
                client_usd: float | None = float(round(_z3_rat_to_fraction(m.eval(client_usd_sym, model_completion=True)), 2))
            else:
                principal_usd = interest_usd = gross_usd = buyout_usd = fee_usd = client_usd = None
        else:
            gross_bps = buyout_bps = fee_bps_val = client_net_bps = Fraction(0)
            viable = False
            principal_usd = interest_usd = gross_usd = buyout_usd = fee_usd = client_usd = None
    else:
        viable = rate_frac > 0
        gross_bps = rate_frac * (Fraction(1) + int_frac) * 10000
        buyout_bps = rate_frac * (Fraction(1) - disc_frac) * 10000
        fee_bps_val = gross_bps * fee_frac
        client_net_bps = gross_bps - fee_bps_val
        if has_usd_inputs and affected_import_value_usd is not None:
            p_f = affected_import_value_usd * rate_frac
            i_f = p_f * int_frac
            g_f = p_f + i_f
            b_f = p_f * (Fraction(1) - disc_frac)
            f_f = g_f * fee_frac
            c_f = g_f - f_f
            principal_usd = float(round(p_f, 2))
            interest_usd = float(round(i_f, 2))
            gross_usd = float(round(g_f, 2))
            buyout_usd = float(round(b_f, 2))
            fee_usd = float(round(f_f, 2))
            client_usd = float(round(c_f, 2))
        else:
            principal_usd = interest_usd = gross_usd = buyout_usd = fee_usd = client_usd = None

    out = {
        "ok": True,
        "mode": (
            "z3_verified_claim_option_valuation"
            if has_usd_inputs
            else "statutory_rate_frontier_requires_importer_entry_value"
        ),
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        "claim_has_positive_disputed_duty": viable,
        "disputed_ch99_rate_pct": float(round(rate_frac * 100, 4)) if disputed_ch99_rate is not None else None,
        "statutory_interest_annual_bps": statutory_interest_annual_bps,
        "expected_litigation_months": expected_litigation_months,
        "buyout_discount_bps": buyout_discount_bps,
        "contingency_fee_bps": contingency_fee_bps,
        "gross_recovery_with_interest_bps_of_value": float(round(gross_bps, 2)),
        "discounted_buyout_ceiling_bps_of_value": float(round(buyout_bps, 2)),
        "contingency_fee_bps_of_value": float(round(fee_bps_val, 2)),
        "client_net_contingency_bps_of_value": float(round(client_net_bps, 2)),
        "principal_disputed_duty_usd": principal_usd,
        "accrued_statutory_interest_usd": interest_usd,
        "gross_recovery_with_interest_usd": gross_usd,
        "max_discounted_buyout_offer_usd": buyout_usd,
        "contingency_fee_usd": fee_usd,
        "client_net_contingency_usd": client_usd,
        "missing_inputs_for_usd_calculation": (
            [] if has_usd_inputs else ["affected_import_value_usd", "cbp_entry_liquidation_dates"]
        ),
        "citations": [
            "Loper Bright Enterprises v. Raimondo, 603 U.S. 369 (2024)",
            "28 U.S.C. § 1581(a) & § 1581(i) (CIT Jurisdiction)",
            "19 U.S.C. § 1505(c) & 28 U.S.C. § 2644 (Statutory Refund Interest)",
            "19 U.S.C. § 1625(c) (60-Day Effective Window for CBP Ruling Revocations)",
        ],
    }
    out["proof_sha256"] = _sha256_json(out)
    return out


def _extract_ch99_challenge_hooks(schedule: USITCRateSchedule | None) -> list[dict[str, Any]]:
    """Derive deterministic post-Loper Bright statutory challenge hooks strictly from live USITC Ch.99 headings."""
    if schedule is None:
        return []
    hooks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in schedule.ch99_surcharges:
        if not isinstance(c, dict):
            continue
        if not c.get("is_surcharge", False) or not c.get("matches_primary_hts", True):
            continue
        htsno = str(c.get("htsno") or c.get("hts_digits") or "")
        pclass = str(c.get("program_class") or "OTHER_CH99_PROCLAMATION")
        key = f"{htsno}:{pclass}"
        if key in seen:
            continue
        seen.add(key)
        if pclass in ("SECTION_301_CHINA", "SECTION_301_NOTE52_COUNTRY", "SECTION_301_BRAZIL_NOTE50"):
            cause = "19 U.S.C. § 2411 / § 2417 USTR Modification & APA Reasoned-Explanation Review"
            forum = "28 U.S.C. § 1581(i)"
        elif pclass == "IEEPA_OR_RECIPROCAL_PROCLAMATION":
            cause = "50 U.S.C. § 1702 IEEPA Statutory Authority & Non-Delegation / Major Questions Review"
            forum = "28 U.S.C. § 1581(i)"
        elif pclass == "SECTION_232_NATIONAL_SECURITY":
            cause = "19 U.S.C. § 1862 Procedural Timelines & Derivative-Article Scope Challenge"
            forum = "28 U.S.C. § 1581(i)"
        elif pclass == "SECTION_201_SAFEGUARD":
            cause = "19 U.S.C. § 2251 Safeguard Exclusion & Modification Review"
            forum = "28 U.S.C. § 1581(i)"
        else:
            cause = "De Novo HTSUS Chapter 99 Scope & Statutory Interpretation Review (Loper Bright)"
            forum = "28 U.S.C. § 1581(a) / § 1581(i)"
        hooks.append(
            {
                "ch99_heading": htsno,
                "program_class": pclass,
                "incremental_rate_pct": c.get("incremental_rate_pct"),
                "country_scope": c.get("country_scope"),
                "scoped_countries": c.get("scoped_countries") or [],
                "statutory_challenge_basis": cause,
                "cit_forum": forum,
                "note_ref": c.get("note_ref") or "",
            }
        )
    return hooks


def build_loper_bright_catalyst_dossier(
    *,
    hts_or_keyword: str = "8507.60",
    sec_query: str = '"Section 301" "tariff"',
    fedreg_term: str = '"Section 301" tariff',
    cit_years: Sequence[int] = (2026, 2025),
    max_bulletins: int = 4,
    affected_import_value_usd: Fraction | None = None,
    buyout_discount_bps: int = 3500,
    contingency_fee_bps: int = 2500,
    is_public: int = 0,
    extra_cross_rulings: Sequence[Mapping[str, Any]] | None = None,
    cache_dir: Path | str | None = None,
    timeout: float = 15.0,
    usitc_override: dict[str, Any] | None = None,
    cross_status_override: dict[str, Any] | None = None,
    bulletin_override: dict[str, Any] | None = None,
    cit_override: dict[str, Any] | None = None,
    fedreg_override: dict[str, Any] | None = None,
    sec_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile Blade 3 post-Loper Bright litigation, 19 U.S.C. § 1625(c) CBP revocation & event-driven alpha dossier."""
    q = (hts_or_keyword or "8507.60").strip()
    tasks: dict[str, Callable[[], dict[str, Any]]] = {}
    if usitc_override is None:
        tasks["usitc"] = lambda: fetch_usitc_hts(q, limit=10, timeout=timeout)
    if cross_status_override is None:
        tasks["cross"] = lambda: fetch_cbp_cross_status(timeout=timeout)
    if bulletin_override is None:
        tasks["bulletin"] = lambda: fetch_cbp_bulletin_revocations(
            hts_or_keyword=q,
            max_bulletins=max_bulletins,
            cache_dir=Path(cache_dir) / "cbp_bulletins" if cache_dir else None,
            timeout=timeout,
        )
    if cit_override is None:
        tasks["cit"] = lambda: fetch_cit_slip_opinions(
            years=cit_years,
            limit=40,
            include_govinfo_rss=True,
            cache_dir=Path(cache_dir) / "cit_opinions" if cache_dir else None,
            timeout=timeout,
        )
    if fedreg_override is None:
        tasks["fedreg"] = lambda: fetch_federal_register(fedreg_term, per_page=8, timeout=timeout)
    if sec_override is None:
        tasks["sec"] = lambda: fetch_sec_edgar_tariff_filers(
            sec_query, forms="10-K,10-Q,8-K", limit=6, enrich_xbrl=True, timeout=timeout
        )

    fetched: dict[str, dict[str, Any]] = {}
    if tasks:
        with ThreadPoolExecutor(max_workers=min(6, len(tasks))) as pool:
            futs = {k: pool.submit(fn) for k, fn in tasks.items()}
            for k, fut in futs.items():
                try:
                    fetched[k] = fut.result()
                except Exception as exc:
                    fetched[k] = {"ok": False, "error": str(exc)[:240]}

    usitc_res = usitc_override if usitc_override is not None else fetched["usitc"]
    cross_res = cross_status_override if cross_status_override is not None else fetched["cross"]
    bulletin_res = bulletin_override if bulletin_override is not None else fetched["bulletin"]
    cit_res = cit_override if cit_override is not None else fetched["cit"]
    fedreg_res = fedreg_override if fedreg_override is not None else fetched["fedreg"]
    sec_res = sec_override if sec_override is not None else fetched["sec"]

    schedule: USITCRateSchedule | None = (
        usitc_res.get("schedule") if isinstance(usitc_res.get("schedule"), USITCRateSchedule) else None
    )
    resolved_hts8 = schedule.hts8 if schedule is not None else (normalize_hts(q)[:8] or None)
    disputed_ch99_rate: Fraction | None = schedule.effective_cn_ch99_rate if schedule is not None else None
    ch99_hooks = _extract_ch99_challenge_hooks(schedule)

    stage4_base = evaluate_loper_bright_and_corridor(
        fedreg_notices=fedreg_res.get("results") or [],
        sec_tariff_filers=sec_res.get("filers") or [],
        usitc_schedule=schedule,
    )

    claim_econ = solve_loper_bright_claim_economics(
        affected_import_value_usd=affected_import_value_usd,
        disputed_ch99_rate=disputed_ch99_rate,
        buyout_discount_bps=buyout_discount_bps,
        contingency_fee_bps=contingency_fee_bps,
    )

    # Merge any caller-supplied CBP CROSS ruling exports alongside live Customs Bulletin 1625(c) notices
    bulletin_notices = list(bulletin_res.get("notices") or [])
    caller_cross = [dict(r) for r in (extra_cross_rulings or []) if isinstance(r, Mapping)]

    cit_opinions = list(cit_res.get("opinions") or [])
    cit_1581i_cases = [c for c in cit_opinions if c.get("jurisdiction_code") == "1581(i)"]
    cit_1581a_cases = [c for c in cit_opinions if c.get("jurisdiction_code") == "1581(a)"]
    fedreg_classified = list(stage4_base.get("top_loper_bright_notices") or [])
    sec_filers = list(sec_res.get("filers") or [])

    public_summary = {
        "query": q,
        "resolved_hts8": resolved_hts8,
        "resolved_hts_formatted": format_hts(resolved_hts8) if resolved_hts8 else None,
        "hts_description": schedule.description if schedule is not None else None,
        "live_general_mfn_rate_pct": (
            float(round(schedule.general_mfn_rate * 100, 4))
            if schedule is not None and schedule.general_mfn_rate is not None
            else None
        ),
        "live_disputed_ch99_rate_pct": (
            float(round(disputed_ch99_rate * 100, 4)) if disputed_ch99_rate is not None else None
        ),
        "ch99_challenge_hooks_count": len(ch99_hooks),
        "ch99_challenge_hooks": ch99_hooks,
        "cbp_cross_total_searchable_rulings": cross_res.get("total_searchable_rulings_count"),
        "cbp_cross_most_recent_ruling_date": cross_res.get("most_recent_ruling_date"),
        "cbp_cross_search_api_status": cross_res.get("search_api_access_status"),
        "cbp_bulletin_1625c_notices_count": len(bulletin_notices),
        "cbp_bulletin_open_60d_windows": bulletin_res.get("open_60d_windows_count", 0),
        "cit_total_slip_opinions": cit_res.get("total_slip_opinions", 0),
        "cit_1581i_count": cit_res.get("count_1581i", 0),
        "cit_1581a_count": cit_res.get("count_1581a", 0),
        "cit_1581c_count": cit_res.get("count_1581c", 0),
        "govinfo_cit_rss_count": cit_res.get("govinfo_rss_count", 0),
        "fedreg_catalyst_count": len(fedreg_classified),
        "sec_edgar_exposed_filers_count": len(sec_filers),
        "claim_economics": claim_econ,
        "top_cit_1581i_preview": cit_1581i_cases[:5],
        "top_cbp_1625c_preview": bulletin_notices[:5],
        "top_fedreg_preview": fedreg_classified[:5],
        "hard_gate_required_for_cit_filing": "G-42",
        "non_upl_boundary": (
            "Analytical statutory & economic dossier only; filing 28 U.S.C. § 1581 complaints or buying/prosecuting "
            "claims before CIT requires admitted US trade counsel under CIT Rule 74 (G-42)."
        ),
    }

    packet: dict[str, Any] = {
        "ok": True,
        "schema_version": "blade3-loper-bright-alpha/3.0",
        "engine": "Blade3_LoperBrightAndCrossCitAlpha",
        "is_public": int(bool(is_public)),
        "generated_at_utc": _utc_now(),
        "query": q,
        "resolved_hts8": resolved_hts8,
        "live_sources_status": {
            "usitc_hts": bool(usitc_res.get("ok")),
            "cbp_cross_status": bool(cross_res.get("ok")),
            "cbp_customs_bulletin": bool(bulletin_res.get("ok")),
            "cit_slip_opinions": bool(cit_res.get("ok")),
            "govinfo_cit_rss": bool(cit_res.get("govinfo_rss_ok")),
            "federal_register": bool(fedreg_res.get("ok")),
            "sec_edgar": bool(sec_res.get("ok")),
        },
        "public_summary": public_summary,
    }

    if not bool(is_public):
        packet["private_alpha_packet"] = {
            "classification": "PRIVATE_CO_COUNSEL_AND_CLAIM_ORIGINATION_PACKET",
            "is_public": 0,
            "ch99_statutory_challenge_hooks": ch99_hooks,
            "cbp_cross_telemetry": cross_res,
            "cbp_bulletin_1625c_notices": bulletin_notices,
            "caller_supplied_cross_rulings": caller_cross,
            "cit_1581i_dockets": cit_1581i_cases,
            "cit_1581a_dockets": cit_1581a_cases,
            "cit_all_filtered_opinions": cit_opinions[:25],
            "govinfo_cit_rss_recent": cit_res.get("govinfo_recent_sample") or [],
            "federal_register_catalysts": fedreg_classified,
            "sec_edgar_claim_origination_targets": sec_filers,
            "claim_economics_z3": claim_econ,
        }

    packet["packet_sha256"] = _sha256_json(packet)
    return packet


def get_cross_cit_catalysts(
    hts: str = "8507.60",
    *,
    query: str = "",
    is_public: int = 1,
    max_bulletins: int = 3,
    cit_years: Sequence[int] = (2026, 2025),
    affected_import_value_usd: Fraction | None = None,
    cache_dir: Path | str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """HTTP/MCP convenience entry point for `GET /api/cross-cit/catalysts?hts=...`."""
    target = (hts or query or "8507.60").strip()
    return build_loper_bright_catalyst_dossier(
        hts_or_keyword=target,
        max_bulletins=max_bulletins,
        cit_years=cit_years,
        affected_import_value_usd=affected_import_value_usd,
        is_public=is_public,
        cache_dir=cache_dir,
        timeout=timeout,
    )
