"""Live US/EU Official Customs, Statutory, SEC EDGAR XBRL, USASpending & Procurement API Clients (Pure Stdlib)."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
from statistics import median
import sys
from typing import Any, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

from .models import (
    GovConOpportunity,
    USITCRateSchedule,
    classify_ch99_entry,
    compute_ch99_rate_for_hub,
    compute_drawback_eligible_ch99_rate,
    normalize_hts,
    parse_optional_fraction,
    parse_usitc_rate_fraction,
    parse_usitc_special_fta_iso2,
)
from .usitc_ch99_notes import (
    get_live_ch99_notes_index,
    lookup_ch99_from_index,
)

USER_AGENT_SEC = "SovereignTariffFleet/2.0 (ops@fastmesh.dev)"
USER_AGENT_WEB = "Mozilla/5.0 (compatible; SovereignTariffFleet/2.0; +https://bazaar.fastmesh.dev)"

ALLOWLIST_HOSTS: frozenset[str] = frozenset(
    {
        "hts.usitc.gov",
        "www.ecfr.gov",
        "ecfr.gov",
        "www.federalregister.gov",
        "federalregister.gov",
        "efts.sec.gov",
        "data.sec.gov",
        "sam.gov",
        "api.ted.europa.eu",
        "api.usaspending.gov",
        "bazaar.fastmesh.dev",
        "api.resend.com",
    }
)

CHALLENGE_PAGE_RES = (
    re.compile(r"just\s+a\s+moment\.\.\.", re.I),
    re.compile(r"cf-turnstile|__cf_chl_", re.I),
    re.compile(r"enable\s+javascript\s+and\s+cookies", re.I),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _validate_url(url: str) -> None:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Only HTTPS allowed, got {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWLIST_HOSTS:
        raise ValueError(f"Host {host!r} not in official allowlist")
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


def _http_fetch(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    _validate_url(url)
    hdrs = {"User-Agent": USER_AGENT_WEB, "Accept": "application/json, text/plain, */*"}
    if headers:
        hdrs.update(headers)
    req = Request(url, data=body, headers=hdrs, method=method)
    try:
        with closing(urlopen(req, timeout=timeout)) as resp:
            raw = resp.read()
            st = int(resp.status)
    except HTTPError as exc:
        with closing(exc):
            raw_err = exc.read().decode("utf-8", "replace")[:400]
            code = int(exc.code)
        return {"ok": False, "http_status": code, "url": url, "error": raw_err}
    except (URLError, OSError) as exc:
        return {"ok": False, "http_status": 0, "url": url, "error": str(exc)[:240]}

    txt = raw.decode("utf-8", errors="replace")
    for pat in CHALLENGE_PAGE_RES:
        if pat.search(txt[:4096]):
            return {"ok": False, "http_status": st, "url": url, "error": f"challenge_interstitial:{pat.pattern}"}

    return {
        "ok": 200 <= st < 300,
        "http_status": st,
        "url": url,
        "raw_http_sha256": hashlib.sha256(raw).hexdigest(),
        "fetched_at_utc": _utc_now(),
        "text": txt,
    }


def _http_fetch_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 45.0,
) -> dict[str, Any]:
    """Fetch binary payloads (e.g. official USITC Chapter 99 PDF) with strict allowlist & SSRF checks."""
    _validate_url(url)
    hdrs = {"User-Agent": USER_AGENT_WEB, "Accept": "application/pdf, application/octet-stream, */*"}
    if headers:
        hdrs.update(headers)
    req = Request(url, headers=hdrs, method="GET")
    try:
        with closing(urlopen(req, timeout=timeout)) as resp:
            raw = resp.read()
            st = int(resp.status)
    except HTTPError as exc:
        with closing(exc):
            raw_err = exc.read().decode("utf-8", "replace")[:400]
            code = int(exc.code)
        return {"ok": False, "http_status": code, "url": url, "error": raw_err}
    except (URLError, OSError) as exc:
        return {"ok": False, "http_status": 0, "url": url, "error": str(exc)[:240]}

    return {
        "ok": 200 <= st < 300,
        "http_status": st,
        "url": url,
        "raw_http_sha256": hashlib.sha256(raw).hexdigest(),
        "fetched_at_utc": _utc_now(),
        "bytes": raw,
    }


def _parse_rate_pct(raw_rate: Any) -> float | None:
    frac = parse_usitc_rate_fraction(raw_rate)
    return float(round(frac * 100, 4)) if frac is not None else None


def fetch_usitc_hts(
    keyword_or_hts: str,
    *,
    limit: int = 15,
    timeout: float = 15.0,
    include_ch99_notes: bool = True,
    candidate_hubs: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Query live USITC HTS REST API + official Chapter 99 Subchapter III U.S. Notes & exportList."""
    q = (keyword_or_hts or "").strip()
    if not q:
        return {"ok": False, "error": "empty_query"}
    url = f"https://hts.usitc.gov/reststop/search?{urlencode({'keyword': q})}"
    res = _http_fetch(url, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "source": "hts.usitc.gov", "error": res.get("error", "http_failed"), "url": url}
    try:
        items = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "hts.usitc.gov", "error": f"bad_json:{exc}", "url": url}
    if not isinstance(items, list) or not items:
        return {"ok": False, "source": "hts.usitc.gov", "error": "no_hts_matches", "url": url}

    q_digits = normalize_hts(q)
    rows: list[dict[str, Any]] = []
    raw_ch99_items: list[tuple[str, str, Any, str]] = []
    primary_row: dict[str, Any] | None = None

    for row in items:
        if not isinstance(row, dict):
            continue
        htsno = str(row.get("htsno") or "").strip()
        digits = normalize_hts(htsno)
        add_duties = row.get("additionalDuties")
        footnotes = row.get("footnotes") or []
        fn_str = " ".join(str(fn.get("value") or "") for fn in footnotes if isinstance(fn, dict))
        gen_raw = row.get("general")
        spec_raw = str(row.get("special") or "").strip()
        other_raw = row.get("other")
        mfn_frac = parse_usitc_rate_fraction(gen_raw)
        col2_frac = parse_usitc_rate_fraction(other_raw)
        fta_iso2 = sorted(parse_usitc_special_fta_iso2(spec_raw))
        has_sec301 = (
            ("9903.88" in fn_str)
            or ("9903.91" in fn_str)
            or ("301" in fn_str)
            or ("9903.88" in str(add_duties or ""))
            or ("9903.91" in str(add_duties or ""))
        )
        clean_desc = re.sub(r"<[^>]+>", " ", str(row.get("description") or "")).strip()

        parsed_row = {
            "htsno": htsno,
            "hts_digits": digits,
            "description": clean_desc,
            "general_mfn_rate": gen_raw,
            "general_mfn_pct": float(round(mfn_frac * 100, 4)) if mfn_frac is not None else None,
            "special_rate": spec_raw,
            "special_fta_iso2": fta_iso2,
            "other_rate": other_raw,
            "column2_other_pct": float(round(col2_frac * 100, 4)) if col2_frac is not None else None,
            "additional_duties": add_duties,
            "sec301_footnote_detected": has_sec301,
            "footnotes_preview": fn_str[:240],
        }

        if digits.startswith("99"):
            raw_ch99_items.append((htsno, clean_desc, gen_raw, spec_raw))
        else:
            if len(rows) < max(1, min(limit, 50)):
                rows.append(parsed_row)
            if primary_row is None and len(digits) >= 8 and mfn_frac is not None:
                if not q_digits or digits.startswith(q_digits[: min(len(q_digits), 6)]):
                    primary_row = parsed_row

    # Fallback to first rated non-Ch99 8+ digit row if prefix didn't match (e.g. keyword query)
    if primary_row is None:
        for r in rows:
            if len(r["hts_digits"]) >= 8 and r["general_mfn_pct"] is not None:
                primary_row = r
                break

    primary_hts8 = primary_row["hts_digits"][:8] if primary_row is not None else ""

    # Enrich with official live USITC Chapter 99 Subchapter III U.S. Notes + exportList (release-cached)
    notes_ch99_rows: list[dict[str, Any]] = []
    exclusion_notices: list[str] = []
    conditional_notices: list[str] = []
    ch99_release_name = ""
    ch99_release_date = ""
    ch99_notes_meta: dict[str, Any] = {"ok": False, "status": "skipped"}
    idx_headings: Mapping[str, Any] = {}

    if include_ch99_notes and primary_hts8:
        idx_res = get_live_ch99_notes_index(
            http_get_text=lambda u, t: _http_fetch(u, timeout=t),
            http_get_bytes=lambda u, t: _http_fetch_bytes(u, timeout=t),
            timeout=max(timeout, 45.0),
        )
        if idx_res.get("ok") and isinstance(idx_res.get("index"), dict):
            idx_obj = idx_res["index"]
            idx_headings = idx_obj.get("headings") or {}
            ch99_release_name = str(idx_obj.get("release_name") or "")
            ch99_release_date = str(idx_obj.get("release_date") or "")
            if candidate_hubs is not None:
                looked = lookup_ch99_from_index(idx_obj, primary_hts8, candidate_hubs=candidate_hubs)
            else:
                looked = lookup_ch99_from_index(idx_obj, primary_hts8)
            notes_ch99_rows = looked.get("ch99_rows") or []
            exclusion_notices = looked.get("exclusion_notices") or []
            conditional_notices = looked.get("conditional_notices") or []
            ch99_notes_meta = {
                "ok": True,
                "release_name": ch99_release_name,
                "release_date": ch99_release_date,
                "cache_hit": idx_res.get("cache_hit"),
                "matched_note_rows": len(notes_ch99_rows),
            }
        else:
            ch99_notes_meta = {"ok": False, "error": idx_res.get("error", "ch99_notes_unavailable")}

    # Classify direct search Ch.99 hits while respecting suspended/expired status & superior descriptions from live Notes index
    search_ch99_rows: list[dict[str, Any]] = []
    for htsno, desc, gen_raw, spec_raw in raw_ch99_items:
        meta = idx_headings.get(htsno) if isinstance(idx_headings, Mapping) else None
        eff_status = str(meta.get("status") or "active") if isinstance(meta, Mapping) else "active"
        if eff_status in ("suspended", "expired"):
            continue
        eff_desc = str(meta.get("description") or desc) if isinstance(meta, Mapping) else desc
        search_ch99_rows.append(
            classify_ch99_entry(
                htsno,
                eff_desc,
                gen_raw,
                spec_raw,
                primary_hts8=primary_hts8,
                effective_status=eff_status,
            )
        )

    # Merge Note-backed Chapter 99 entries (authoritative) + active direct search hits without duplication
    ch99_rows: list[dict[str, Any]] = []
    seen_ch99: set[tuple[str, bool]] = set()
    for c in notes_ch99_rows:
        rk = (str(c.get("hts_digits") or ""), bool(c.get("conditional_end_use", False)))
        if rk not in seen_ch99:
            seen_ch99.add(rk)
            ch99_rows.append(c)
    for c in search_ch99_rows:
        rk = (str(c.get("hts_digits") or ""), bool(c.get("conditional_end_use", False)))
        if rk not in seen_ch99:
            seen_ch99.add(rk)
            ch99_rows.append(c)

    schedule: USITCRateSchedule | None = None
    if primary_row is not None:
        mfn_base = parse_usitc_rate_fraction(primary_row["general_mfn_rate"])
        mfn_for_calc = mfn_base or Fraction(0)
        cn_ch99_rate, _ = compute_ch99_rate_for_hub(ch99_rows, mfn_for_calc, "CN")
        drawback_ch99 = compute_drawback_eligible_ch99_rate(ch99_rows, mfn_for_calc)
        specific_notes: list[str] = []
        for c in ch99_rows:
            if not c["is_surcharge"] or not c["matches_primary_hts"] or c.get("conditional_end_use", False):
                continue
            if c.get("specific_duty_text"):
                note_s = f"{c['htsno']}: {c['specific_duty_text']}"
                if note_s not in specific_notes:
                    specific_notes.append(note_s)
        sec301_detected = bool(
            primary_row["sec301_footnote_detected"]
            or any(
                (c.get("is_sec301_9903_88") or c.get("is_sec301_9903_91"))
                and c.get("is_surcharge")
                and not c.get("conditional_end_use", False)
                and c.get("matches_primary_hts", True)
                for c in ch99_rows
            )
        )
        schedule = USITCRateSchedule(
            hts_code=primary_hts8,
            description=primary_row["description"],
            general_mfn_rate=mfn_base,
            column2_other_rate=parse_usitc_rate_fraction(primary_row["other_rate"]),
            special_raw=primary_row["special_rate"],
            special_fta_iso2=frozenset(primary_row["special_fta_iso2"]),
            ch99_surcharges=tuple(ch99_rows[:48]),
            max_observed_ch99_add_rate=cn_ch99_rate,
            cn_applicable_ch99_rate=cn_ch99_rate,
            drawback_eligible_ch99_rate=drawback_ch99,
            ch99_specific_duty_notes=tuple(specific_notes[:8]),
            ch99_exclusion_notices=tuple(exclusion_notices[:8]),
            ch99_conditional_notices=tuple(conditional_notices[:8]),
            ch99_release_name=ch99_release_name,
            ch99_release_date=ch99_release_date,
            sec301_footnote_detected=sec301_detected,
            raw_http_sha256=res["raw_http_sha256"],
            source_url=url,
        )

    return {
        "ok": True,
        "source": "hts.usitc.gov",
        "query": q,
        "match_count": len(items),
        "resolved_hts8": schedule.hts8 if schedule else None,
        "schedule": schedule,
        "rows": rows,
        "ch99_rows": ch99_rows[:48],
        "ch99_notes_status": ch99_notes_meta,
        "raw_http_sha256": res["raw_http_sha256"],
        "fetched_at_utc": res["fetched_at_utc"],
        "url": url,
    }


def fetch_ecfr_section(title: int, part: str, section: str, *, ecfr_date: str = "2026-12-03", timeout: float = 15.0) -> dict[str, Any]:
    """Fetch verbatim statutory CFR text from official eCFR renderer API."""
    url = f"https://www.ecfr.gov/api/renderer/v1/content/enhanced/{ecfr_date}/title-{int(title)}?part={quote(part)}&section={quote(section)}"
    res = _http_fetch(url, headers={"Accept": "*/*"}, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "source": "ecfr.gov", "error": res.get("error", "ecfr_failed"), "url": url}
    clean = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", res["text"])).strip()
    if len(clean) < 40:
        return {"ok": False, "source": "ecfr.gov", "error": "empty_ecfr_section", "url": url}
    return {
        "ok": True,
        "source": "ecfr.gov",
        "citation": f"{title} CFR § {section}",
        "text_excerpt": clean[:2500],
        "full_chars": len(clean),
        "raw_http_sha256": res["raw_http_sha256"],
        "fetched_at_utc": res["fetched_at_utc"],
        "url": url,
    }


def fetch_federal_register(term: str, *, agency: str | None = None, per_page: int = 8, timeout: float = 15.0) -> dict[str, Any]:
    """Query live Federal Register API with full statutory & procedural metadata fields."""
    fields = [
        "document_number",
        "publication_date",
        "type",
        "title",
        "html_url",
        "agencies",
        "action",
        "cfr_references",
        "docket_ids",
        "effective_on",
        "comments_close_on",
        "page_length",
        "significant",
        "abstract",
    ]
    params: list[tuple[str, str]] = [
        ("per_page", str(max(1, min(per_page, 25)))),
        ("conditions[term]", term),
    ]
    if agency:
        params.append(("conditions[agencies][]", agency))
    for fld in fields:
        params.append(("fields[]", fld))
    url = f"https://www.federalregister.gov/api/v1/documents.json?{urlencode(params)}"
    res = _http_fetch(url, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "source": "federalregister.gov", "error": res.get("error", "fedreg_failed"), "url": url}
    try:
        data = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "federalregister.gov", "error": f"bad_json:{exc}", "url": url}
    if not isinstance(data, dict):
        return {"ok": False, "source": "federalregister.gov", "error": "unexpected_payload_type", "url": url}
    results = [
        {
            "document_number": d.get("document_number"),
            "publication_date": d.get("publication_date"),
            "type": d.get("type"),
            "title": d.get("title"),
            "html_url": d.get("html_url"),
            "action": d.get("action"),
            "cfr_references": d.get("cfr_references") or [],
            "docket_ids": d.get("docket_ids") or [],
            "effective_on": d.get("effective_on"),
            "comments_close_on": d.get("comments_close_on"),
            "page_length": d.get("page_length"),
            "significant": d.get("significant"),
            "abstract": str(d.get("abstract") or "")[:400],
            "agencies": [a.get("slug") for a in (d.get("agencies") or []) if isinstance(a, dict) and a.get("slug")],
        }
        for d in (data.get("results") or [])
    ]
    return {
        "ok": True,
        "source": "federalregister.gov",
        "total_count": int(data.get("count") or len(results)),
        "results": results,
        "raw_http_sha256": res["raw_http_sha256"],
        "fetched_at_utc": res["fetched_at_utc"],
        "url": url,
    }


def _xbrl_is_full_year_or_instant(row: Mapping[str, Any]) -> bool:
    """Reject 3-month Q4 duration facts inside 10-K filings while preserving FY (12-month) & instant balance-sheet facts."""
    start_s = str(row.get("start") or "").strip()[:10]
    end_s = str(row.get("end") or "").strip()[:10]
    if not start_s:
        # Instantaneous balance-sheet fact (e.g. InventoryNet)
        return True
    if not end_s:
        return False
    try:
        dur_days = (date.fromisoformat(end_s) - date.fromisoformat(start_s)).days
    except ValueError:
        return False
    return dur_days >= 300


def _extract_latest_xbrl_usd(usgaap: Mapping[str, Any], tag_candidates: tuple[str, ...]) -> dict[str, Any] | None:
    """Pick the latest audited full-year 10-K/20-F USD fact across all candidate tags (never picking Q4 over FY)."""
    candidates: list[tuple[tuple[str, int, str, int], dict[str, Any]]] = []
    for tag_rank, tag in enumerate(tag_candidates):
        node = usgaap.get(tag)
        if not isinstance(node, dict):
            continue
        usd_rows = (node.get("units") or {}).get("USD") or []
        for r in usd_rows:
            if (
                isinstance(r, dict)
                and r.get("form") in ("10-K", "20-F", "10-K/A")
                and isinstance(r.get("val"), (int, float))
                and not isinstance(r.get("val"), bool)
                and _xbrl_is_full_year_or_instant(r)
            ):
                fp_bonus = 1 if str(r.get("fp") or "").upper() == "FY" else 0
                sort_key = (
                    str(r.get("end") or ""),
                    fp_bonus,
                    str(r.get("filed") or ""),
                    -tag_rank,
                )
                candidates.append(
                    (
                        sort_key,
                        {
                            "xbrl_tag": tag,
                            "val_usd": float(r["val"]),
                            "fy": r.get("fy"),
                            "end": r.get("end"),
                            "filed": r.get("filed"),
                            "accn": r.get("accn"),
                        },
                    )
                )
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[-1][1]


def fetch_sec_xbrl_companyfacts(cik: str, *, timeout: float = 15.0) -> dict[str, Any]:
    """Fetch audited annual COGS, Revenue & Inventory directly from SEC EDGAR XBRL companyfacts."""
    cik10 = re.sub(r"\D", "", str(cik or "")).zfill(10)
    if not cik10 or cik10 == "0000000000":
        return {"ok": False, "error": "invalid_cik"}
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json"
    res = _http_fetch(url, headers={"User-Agent": USER_AGENT_SEC}, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "source": "data.sec.gov", "error": res.get("error", "xbrl_failed"), "url": url}
    try:
        data = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "data.sec.gov", "error": f"bad_json:{exc}", "url": url}

    usgaap = (data.get("facts") or {}).get("us-gaap") or {}
    cogs = _extract_latest_xbrl_usd(
        usgaap,
        (
            "CostOfGoodsAndServicesSold",
            "CostOfRevenue",
            "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",
            "CostOfGoodsSold",
        ),
    )
    rev = _extract_latest_xbrl_usd(
        usgaap,
        (
            "Revenues",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "SalesRevenueNet",
        ),
    )
    inv = _extract_latest_xbrl_usd(usgaap, ("InventoryNet", "InventoryFinishedGoodsNetOfReserves"))
    return {
        "ok": True,
        "source": "data.sec.gov/api/xbrl/companyfacts",
        "cik": cik10,
        "entity_name": data.get("entityName") or "",
        "xbrl_annual_cogs_usd": cogs["val_usd"] if cogs else None,
        "xbrl_cogs_tag": cogs["xbrl_tag"] if cogs else None,
        "xbrl_cogs_fy": cogs["fy"] if cogs else None,
        "xbrl_annual_revenue_usd": rev["val_usd"] if rev else None,
        "xbrl_inventory_net_usd": inv["val_usd"] if inv else None,
        "raw_http_sha256": res["raw_http_sha256"],
        "url": url,
    }


def fetch_sec_edgar_tariff_filers(
    query: str = '"Section 301" "tariff" "China"',
    *,
    forms: str = "10-K,10-Q",
    start_dt: str = "2025-01-01",
    end_dt: str = "",
    limit: int = 8,
    enrich_xbrl: bool = True,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Query live SEC EDGAR Full-Text Search & enrich top filers with submissions + XBRL audited financials."""
    eff_end = end_dt.strip() or datetime.now(timezone.utc).date().isoformat()
    url = (
        "https://efts.sec.gov/LATEST/search-index?"
        + urlencode({"q": query, "forms": forms, "dateRange": "custom", "startdt": start_dt, "enddt": eff_end})
    )
    res = _http_fetch(url, headers={"User-Agent": USER_AGENT_SEC}, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "source": "efts.sec.gov", "error": res.get("error", "sec_failed"), "url": url}
    try:
        data = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "efts.sec.gov", "error": f"bad_json:{exc}", "url": url}
    if not isinstance(data, dict):
        return {"ok": False, "source": "efts.sec.gov", "error": "unexpected_payload_type", "url": url}
    hits = (data.get("hits") or {}).get("hits") or []
    seen_ciks: set[str] = set()
    filers: list[dict[str, Any]] = []
    for h in hits:
        src = h.get("_source") or {}
        ciks = src.get("ciks") or []
        cik = str(ciks[0]).zfill(10) if ciks else ""
        if not cik or cik in seen_ciks:
            continue
        seen_ciks.add(cik)
        names = src.get("display_names") or []
        filers.append({
            "cik": cik,
            "display_name": str(names[0]) if names else "",
            "form": src.get("form"),
            "file_date": src.get("file_date"),
            "adsh": src.get("adsh"),
            "sec_submissions_url": f"https://data.sec.gov/submissions/CIK{cik}.json",
            "xbrl_annual_cogs_usd": None,
            "xbrl_annual_revenue_usd": None,
            "xbrl_inventory_net_usd": None,
            "imported_cogs_share_status": "requires_client_cbp_itrac_or_7501",
        })
        if len(filers) >= limit:
            break

    # Polite bounded enrichment (top 3 filers): submissions metadata + XBRL audited financials
    for f in filers[:3]:
        sub = _http_fetch(f["sec_submissions_url"], headers={"User-Agent": USER_AGENT_SEC}, timeout=timeout)
        if sub.get("ok"):
            try:
                sj = json.loads(sub["text"])
                f["sic"] = sj.get("sic")
                f["sic_description"] = sj.get("sicDescription")
                f["tickers"] = sj.get("tickers") or []
                f["website"] = sj.get("website") or ""
                f["state_of_incorp"] = sj.get("stateOfIncorporation") or ""
                f["submissions_sha256"] = sub["raw_http_sha256"]
            except Exception:
                pass
        if enrich_xbrl:
            cf = fetch_sec_xbrl_companyfacts(f["cik"], timeout=timeout)
            if cf.get("ok"):
                f["xbrl_annual_cogs_usd"] = cf.get("xbrl_annual_cogs_usd")
                f["xbrl_cogs_tag"] = cf.get("xbrl_cogs_tag")
                f["xbrl_cogs_fy"] = cf.get("xbrl_cogs_fy")
                f["xbrl_annual_revenue_usd"] = cf.get("xbrl_annual_revenue_usd")
                f["xbrl_inventory_net_usd"] = cf.get("xbrl_inventory_net_usd")
                f["xbrl_sha256"] = cf.get("raw_http_sha256")

    return {
        "ok": True,
        "source": "efts.sec.gov",
        "query": query,
        "total_hits": int(((data.get("hits") or {}).get("total") or {}).get("value") or len(hits)),
        "filers": filers,
        "raw_http_sha256": res["raw_http_sha256"],
        "fetched_at_utc": res["fetched_at_utc"],
        "url": url,
    }


def fetch_sam_opportunity_detail(notice_id: str, *, timeout: float = 12.0) -> dict[str, Any]:
    """Fetch full SAM.gov v2 opportunity detail (real NAICS, PSC, POC email, solicitation#, award)."""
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
    d2 = raw.get("data2") if isinstance(raw.get("data2"), dict) else raw
    naics_code = ""
    naics_list = d2.get("naics") or []
    if isinstance(naics_list, list) and naics_list:
        first = naics_list[0]
        if isinstance(first, dict):
            codes = first.get("code")
            if isinstance(codes, list) and codes:
                naics_code = str(codes[0])
            elif codes:
                naics_code = str(codes)
        else:
            naics_code = str(first)
    psc_code = str(d2.get("classificationCode") or "").strip()
    sol_num = str(d2.get("solicitationNumber") or "").strip()
    sol_obj = d2.get("solicitation") if isinstance(d2.get("solicitation"), dict) else {}
    set_aside = str(sol_obj.get("setAside") or "").strip()
    pocs = d2.get("pointOfContact") or []
    poc_email = ""
    poc_name = ""
    if isinstance(pocs, list) and pocs and isinstance(pocs[0], dict):
        poc_email = str(pocs[0].get("email") or "").strip()
        poc_name = str(pocs[0].get("fullName") or "").strip()
    award = d2.get("award") if isinstance(d2.get("award"), dict) else {}
    award_amt = parse_optional_fraction(award.get("amount"))
    return {
        "ok": True,
        "notice_id": nid,
        "naics_code": naics_code,
        "psc_code": psc_code,
        "solicitation_number": sol_num,
        "set_aside": set_aside,
        "point_of_contact_email": poc_email,
        "point_of_contact_name": poc_name,
        "published_award_amount_usd": award_amt,
        "raw_http_sha256": res["raw_http_sha256"],
        "url": url,
    }


def fetch_usaspending_benchmarks(
    *,
    naics_code: str = "",
    psc_code: str = "",
    keyword: str = "",
    limit: int = 6,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Query live US Treasury USASpending API v2 for real historical contract awards & incumbent recipients."""
    today_iso = datetime.now(timezone.utc).date().isoformat()
    filters: dict[str, Any] = {
        "time_period": [{"start_date": "2024-01-01", "end_date": today_iso}],
        "award_type_codes": ["A", "B", "C", "D"],
    }
    naics_clean = re.sub(r"\D", "", str(naics_code or ""))
    psc_clean = re.sub(r"[^A-Za-z0-9]", "", str(psc_code or "")).upper()
    if naics_clean:
        filters["naics_codes"] = [naics_clean]
    if psc_clean:
        filters["psc_codes"] = [psc_clean]
    if not naics_clean and not psc_clean:
        kw = str(keyword or "").strip()
        if not kw:
            return {"ok": False, "error": "missing_filter"}
        filters["keywords"] = [kw]

    url = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
    body = json.dumps({
        "fields": ["Award ID", "Recipient Name", "Award Amount", "Awarding Agency", "Start Date", "Description"],
        "filters": filters,
        "limit": max(1, min(limit, 20)),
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
        return {"ok": False, "source": "api.usaspending.gov", "error": res.get("error", "usaspending_failed"), "url": url}
    try:
        data = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "api.usaspending.gov", "error": f"bad_json:{exc}", "url": url}

    results = data.get("results") or []
    amounts = [
        float(r["Award Amount"])
        for r in results
        if isinstance(r, dict)
        and isinstance(r.get("Award Amount"), (int, float))
        and not isinstance(r.get("Award Amount"), bool)
        and float(r["Award Amount"]) > 0
    ]
    top_incumbents = [
        {
            "award_id": r.get("Award ID"),
            "recipient_name": r.get("Recipient Name"),
            "award_amount_usd": float(r["Award Amount"]) if isinstance(r.get("Award Amount"), (int, float)) else None,
            "agency": r.get("Awarding Agency"),
            "start_date": r.get("Start Date"),
        }
        for r in results[:3]
        if isinstance(r, dict)
    ]
    return {
        "ok": True,
        "source": "api.usaspending.gov",
        "filter_naics": naics_clean or None,
        "filter_psc": psc_clean or None,
        "award_count": len(amounts),
        "median_award_usd": round(float(median(amounts)), 2) if amounts else None,
        "min_award_usd": round(min(amounts), 2) if amounts else None,
        "max_award_usd": round(max(amounts), 2) if amounts else None,
        "top_incumbents": top_incumbents,
        "raw_http_sha256": res["raw_http_sha256"],
        "url": url,
    }


def fetch_sam_gov_rfi_opportunities(
    query: str = "sensor OR router OR battery OR inverter OR hardware",
    *,
    notice_types: str = "r,p,o",
    size: int = 8,
    enrich_details: bool = True,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch live active SAM.gov opportunities enriched with real NAICS/PSC/POC & USASpending history (ZERO synthetic prices)."""
    url = (
        "https://sam.gov/api/prod/sgs/v1/search/?"
        + urlencode(
            {
                "index": "opp",
                "page": "0",
                "size": str(max(1, min(size, 25))),
                "mode": "search",
                "is_active": "true",
                "notice_type": notice_types,
                "q": query,
            }
        )
    )
    res = _http_fetch(url, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "source": "sam.gov", "error": res.get("error", "sam_failed"), "url": url}
    try:
        data = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "sam.gov", "error": f"bad_json:{exc}", "url": url}
    if not isinstance(data, dict):
        return {"ok": False, "source": "sam.gov", "error": "unexpected_payload_type", "url": url}
    raw_results = (data.get("_embedded") or {}).get("results") or []
    opps: list[GovConOpportunity] = []
    usaspending_cache: dict[tuple[str, str], dict[str, Any]] = {}

    for idx, r in enumerate(raw_results):
        if not isinstance(r, dict):
            continue
        oid = str(r.get("_id") or "")
        raw_type = r.get("type")
        ntype = str(raw_type.get("value") or "") if isinstance(raw_type, dict) else str(raw_type or "")
        org = ""
        hier = r.get("organizationHierarchy") or []
        if isinstance(hier, list) and hier and isinstance(hier[0], dict):
            org = str(hier[0].get("name") or "")
        naics_val = ""
        naics = r.get("naics")
        if isinstance(naics, list) and naics:
            first_n = naics[0]
            if isinstance(first_n, dict):
                codes = first_n.get("code")
                naics_val = str(codes[0]) if isinstance(codes, list) and codes else str(codes or "")
            else:
                naics_val = str(first_n)
        elif naics:
            naics_val = str(naics)

        psc_val = str(r.get("psc") or "").strip()
        sol_num = str(r.get("solicitationNumber") or "").strip()
        set_aside = str(r.get("setAside") or "").strip()
        poc_email = ""
        poc_name = ""
        award_obj = r.get("award") if isinstance(r.get("award"), dict) else {}
        published_award_usd = parse_optional_fraction(award_obj.get("amount"))

        # Enrich top 4 notices with full SAM.gov v2 detail (real NAICS/PSC/POC/award)
        if enrich_details and oid and idx < 4:
            det = fetch_sam_opportunity_detail(oid, timeout=min(timeout, 12.0))
            if det.get("ok"):
                naics_val = det.get("naics_code") or naics_val
                psc_val = det.get("psc_code") or psc_val
                sol_num = det.get("solicitation_number") or sol_num
                set_aside = det.get("set_aside") or set_aside
                poc_email = det.get("point_of_contact_email") or ""
                poc_name = det.get("point_of_contact_name") or ""
                if det.get("published_award_amount_usd") is not None:
                    published_award_usd = det["published_award_amount_usd"]

        usa_bench: dict[str, Any] = {}
        if enrich_details and (naics_val or psc_val) and idx < 4:
            cache_key = (naics_val, psc_val)
            if cache_key not in usaspending_cache:
                bench_res = fetch_usaspending_benchmarks(
                    naics_code=naics_val,
                    psc_code=psc_val,
                    limit=5,
                    timeout=min(timeout, 12.0),
                )
                # If joint NAICS+PSC returned 0 awards, retry on NAICS alone for broader Treasury history
                if bench_res.get("ok") and bench_res.get("award_count") == 0 and naics_val and psc_val:
                    bench_res = fetch_usaspending_benchmarks(naics_code=naics_val, limit=5, timeout=min(timeout, 12.0))
                usaspending_cache[cache_key] = bench_res if bench_res.get("ok") else {}
            usa_bench = usaspending_cache[cache_key]

        opps.append(
            GovConOpportunity(
                notice_id=oid,
                source="SAM_GOV",
                notice_type=ntype,
                title=str(r.get("title") or "").strip(),
                agency=org or "US Federal Agency",
                naics_or_cpv=naics_val,
                estimated_value_usd=published_award_usd,
                deadline=str(r.get("responseDate") or ""),
                taa_required=True,
                incumbent_benchmark_unit_usd=None,
                our_landed_taa_unit_usd=None,
                url=f"https://sam.gov/opp/{oid}/view" if oid else "https://sam.gov",
                published_value_native=published_award_usd,
                published_currency="USD" if published_award_usd is not None else "",
                solicitation_number=sol_num,
                psc_code=psc_val,
                set_aside=set_aside,
                point_of_contact_email=poc_email,
                point_of_contact_name=poc_name,
                usaspending_benchmark=usa_bench,
            )
        )
    return {
        "ok": True,
        "source": "sam.gov",
        "count": len(opps),
        "opportunities": opps,
        "raw_http_sha256": res["raw_http_sha256"],
        "fetched_at_utc": res["fetched_at_utc"],
        "url": url,
    }


def _first_localized_str(val: Any) -> str:
    if isinstance(val, dict):
        return str(val.get("eng") or next(iter(val.values()), ""))
    if isinstance(val, list) and val:
        return _first_localized_str(val[0])
    return str(val or "")


def fetch_eu_ted_tenders(
    *,
    query: str = "",
    limit: int = 5,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch live EU TED v3 tenders with real published procedure values & currencies (ZERO synthetic fallbacks)."""
    eff_query = query.strip()
    if not eff_query:
        since_yyyymmdd = (datetime.now(timezone.utc).date() - timedelta(days=45)).strftime("%Y%m%d")
        eff_query = f"publication-date >= {since_yyyymmdd} AND estimated-value-proc > 0"
    url = "https://api.ted.europa.eu/v3/notices/search"
    fields = [
        "ND",
        "CY",
        "PD",
        "notice-title",
        "classification-cpv",
        "estimated-value-proc",
        "estimated-value-cur-proc",
        "buyer-name",
        "deadline-receipt-tender-date-lot",
        "notice-type",
    ]
    payload = json.dumps({"query": eff_query, "fields": fields, "limit": max(1, min(limit, 20))}).encode()
    res = _http_fetch(
        url,
        method="POST",
        body=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=timeout,
    )
    if not res.get("ok"):
        return {"ok": False, "source": "api.ted.europa.eu", "error": res.get("error", "ted_failed"), "url": url}
    try:
        data = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "api.ted.europa.eu", "error": f"bad_json:{exc}", "url": url}
    if not isinstance(data, dict):
        return {"ok": False, "source": "api.ted.europa.eu", "error": "unexpected_payload_type", "url": url}
    notices = data.get("notices") or []
    opps: list[GovConOpportunity] = []
    for n in notices:
        if not isinstance(n, dict):
            continue
        title = _first_localized_str(n.get("notice-title"))
        buyer = _first_localized_str(n.get("buyer-name"))
        nd = str(n.get("ND") or n.get("publication-number") or "")
        cpv_raw = n.get("classification-cpv")
        cpv = str(cpv_raw[0]) if isinstance(cpv_raw, list) and cpv_raw else str(cpv_raw or "")
        cur_raw = n.get("estimated-value-cur-proc")
        currency = str(cur_raw[0] if isinstance(cur_raw, list) and cur_raw else (cur_raw or "")).strip().upper()
        val_raw = n.get("estimated-value-proc")
        if isinstance(val_raw, list) and val_raw:
            val_raw = val_raw[0]
        if isinstance(val_raw, dict):
            val_raw = val_raw.get("value")
        published_val = parse_optional_fraction(val_raw)
        est_usd = published_val if (published_val is not None and currency == "USD") else None
        dl_raw = n.get("deadline-receipt-tender-date-lot")
        deadline = str(dl_raw[0] if isinstance(dl_raw, list) and dl_raw else (dl_raw or n.get("PD") or ""))
        ntype = str(n.get("notice-type") or "EU Contract Notice")

        opps.append(
            GovConOpportunity(
                notice_id=nd,
                source="EU_TED",
                notice_type=ntype,
                title=title[:220] or f"EU TED Notice {nd}",
                agency=buyer[:140] or "EU Public Contracting Authority",
                naics_or_cpv=cpv,
                estimated_value_usd=est_usd,
                deadline=deadline,
                taa_required=True,
                incumbent_benchmark_unit_usd=None,
                our_landed_taa_unit_usd=None,
                assembly_origin_iso2="PL",
                url=f"https://ted.europa.eu/en/notice/-/detail/{nd}" if nd else "https://ted.europa.eu",
                published_value_native=published_val,
                published_currency=currency,
                raw_metadata={"country_codes": (n.get("CY") or [])[:3] if isinstance(n.get("CY"), list) else n.get("CY")},
            )
        )
    return {
        "ok": True,
        "source": "api.ted.europa.eu",
        "count": len(opps),
        "opportunities": opps,
        "raw_http_sha256": res["raw_http_sha256"],
        "fetched_at_utc": res["fetched_at_utc"],
        "url": url,
    }


def dispatch_verified_dossier_via_resend(
    *,
    to_email: str,
    subject: str,
    markdown_body: str,
    idempotency_key: str,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Send an audited SEC EDGAR drawback/tariff dossier via Resend API once G-38 custom DNS domain is unlocked."""
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    from_email = os.environ.get("RESEND_FROM_EMAIL", "").strip()
    if not api_key or not from_email or from_email.lower().endswith("@resend.dev"):
        return {
            "ok": False,
            "blocked_by_hard_gate": "G-38",
            "reason": "requires_verified_custom_resend_domain_and_licensed_broker_19cfr111",
        }
    recipient = str(to_email or "").strip()
    if "@" not in recipient:
        return {"ok": False, "error": "invalid_recipient_email"}
    url = "https://api.resend.com/emails"
    payload = json.dumps({
        "from": from_email,
        "to": [recipient],
        "subject": subject[:180],
        "text": markdown_body,
    }).encode("utf-8")
    res = _http_fetch(
        url,
        method="POST",
        body=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
        },
        timeout=timeout,
    )
    if not res.get("ok"):
        return {"ok": False, "source": "api.resend.com", "http_status": res.get("http_status"), "error": res.get("error")}
    try:
        resp_obj = json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "source": "api.resend.com", "error": f"bad_json:{exc}"}
    return {"ok": True, "source": "api.resend.com", "response": resp_obj}


def load_bazaar_key() -> str:
    """Resolve Causal Bazaar buyer key safely from env or 0600 file without hardcoding."""
    for env_name in ("BAZAAR_BUYER_KEY", "CAUSAL_STORE_KEY"):
        v = os.environ.get(env_name, "").strip()
        if v:
            return v
    for path in (
        Path.home() / ".causal-store-v2" / "buyer_key",
        Path("/root/ainaive-work/sovereign-paid-hands/.hypergraph_buyer_key"),
    ):
        if path.is_file():
            try:
                return path.read_text(encoding="utf-8").strip()
            except OSError:
                pass
    return ""


def invoke_bazaar_card(
    card_id: str,
    inputs: Mapping[str, Any],
    *,
    idem_key: str,
    max_price_micros: int = 250000,
    timeout: float = 30.0,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Invoke a sibling Causal Bazaar capability over HTTPS with idempotency & price guard."""
    key = (api_key or load_bazaar_key()).strip()
    if not key:
        return {"ok": False, "error": "missing_bazaar_key", "card_id": card_id}
    url = f"https://bazaar.fastmesh.dev/use/{quote(card_id, safe='')}"
    body = json.dumps({
        "inputs": dict(inputs),
        "idem_key": idem_key,
        "max_price_micros": int(max_price_micros),
        "max_cost_micros": int(max_price_micros),
    }).encode("utf-8")
    res = _http_fetch(
        url,
        method="POST",
        body=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Idempotency-Key": idem_key,
        },
        timeout=timeout,
    )
    if not res.get("ok"):
        return {"ok": False, "card_id": card_id, "error": res.get("error", "bazaar_call_failed")}
    try:
        return json.loads(res["text"])
    except Exception as exc:
        return {"ok": False, "card_id": card_id, "error": f"bad_json:{exc}"}
