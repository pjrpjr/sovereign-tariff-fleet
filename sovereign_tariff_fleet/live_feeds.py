"""Live US/EU Official Customs, Statutory, SEC EDGAR & Procurement API Clients (Pure Stdlib)."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

from .models import GovConOpportunity, normalize_hts

USER_AGENT_SEC = "SovereignTariffFleet/1.0 (ops@fastmesh.dev)"
USER_AGENT_WEB = "Mozilla/5.0 (compatible; SovereignTariffFleet/1.0; +https://bazaar.fastmesh.dev)"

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
    }
)

FAKE_200_RES = (
    re.compile(r"just\s+a\s+moment\.\.\.", re.I),
    re.compile(r"cf-turnstile|__cf_chl_", re.I),
    re.compile(r"enable\s+javascript\s+and\s+cookies", re.I),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
    for info in infos:
        addr = ipaddress.ip_address(info[4][0].split("%", 1)[0])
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
        raw_err = exc.read().decode("utf-8", "replace")[:400]
        return {"ok": False, "http_status": int(exc.code), "url": url, "error": raw_err}
    except (URLError, OSError) as exc:
        return {"ok": False, "http_status": 0, "url": url, "error": str(exc)[:240]}

    txt = raw.decode("utf-8", errors="replace")
    for pat in FAKE_200_RES:
        if pat.search(txt[:4096]):
            return {"ok": False, "http_status": st, "url": url, "error": f"fake_200_challenge:{pat.pattern}"}

    return {
        "ok": 200 <= st < 300,
        "http_status": st,
        "url": url,
        "raw_http_sha256": hashlib.sha256(raw).hexdigest(),
        "fetched_at_utc": _utc_now(),
        "text": txt,
    }


def _parse_rate_pct(raw_rate: Any) -> float | None:
    if raw_rate is None:
        return None
    s = str(raw_rate).strip()
    if not s:
        return None
    if s.lower() == "free":
        return 0.0
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", s)
    return float(m.group(1)) if m else None


def fetch_usitc_hts(keyword_or_hts: str, *, limit: int = 12, timeout: float = 15.0) -> dict[str, Any]:
    """Query live USITC HTS REST API for rates, special FTA flags, and Ch.99 footnotes."""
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

    rows: list[dict[str, Any]] = []
    for row in items[: max(1, min(limit, 50))]:
        htsno = str(row.get("htsno") or "").strip()
        add_duties = row.get("additionalDuties")
        footnotes = row.get("footnotes") or []
        fn_str = " ".join(str(fn.get("value") or "") for fn in footnotes if isinstance(fn, dict))
        has_sec301 = ("9903.88" in fn_str) or ("301" in fn_str) or ("9903.88" in str(add_duties or ""))
        rows.append({
            "htsno": htsno,
            "hts_digits": normalize_hts(htsno),
            "description": str(row.get("description") or "").strip(),
            "general_mfn_rate": row.get("general"),
            "general_mfn_pct": _parse_rate_pct(row.get("general")),
            "special_rate": row.get("special"),
            "other_rate": row.get("other"),
            "additional_duties": add_duties,
            "sec301_footnote_detected": has_sec301,
            "footnotes_preview": fn_str[:240],
        })

    return {
        "ok": True,
        "source": "hts.usitc.gov",
        "query": q,
        "match_count": len(items),
        "rows": rows,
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
    """Query live Federal Register API for Section 301, CBP revocations, or Drawback notices."""
    params: list[tuple[str, str]] = [("per_page", str(max(1, min(per_page, 25)))), ("conditions[term]", term)]
    if agency:
        params.append(("conditions[agencies][]", agency))
    url = f"https://www.federalregister.gov/api/v1/documents.json?{urlencode(params)}"
    res = _http_fetch(url, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "source": "federalregister.gov", "error": res.get("error", "fedreg_failed"), "url": url}
    data = json.loads(res["text"])
    results = [
        {
            "document_number": d.get("document_number"),
            "publication_date": d.get("publication_date"),
            "type": d.get("type"),
            "title": d.get("title"),
            "html_url": d.get("html_url"),
            "agencies": [a.get("slug") for a in (d.get("agencies") or []) if isinstance(a, dict)],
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


def fetch_sec_edgar_tariff_filers(
    query: str = '"Section 301" "tariff" "China"',
    *,
    forms: str = "10-K,10-Q",
    start_dt: str = "2025-01-01",
    end_dt: str = "2026-12-31",
    limit: int = 8,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Query live SEC EDGAR Full-Text Search for US public filers disclosing tariffs or drawback."""
    url = (
        "https://efts.sec.gov/LATEST/search-index?"
        + urlencode({"q": query, "forms": forms, "dateRange": "custom", "startdt": start_dt, "enddt": end_dt})
    )
    res = _http_fetch(url, headers={"User-Agent": USER_AGENT_SEC}, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "source": "efts.sec.gov", "error": res.get("error", "sec_failed"), "url": url}
    data = json.loads(res["text"])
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
        })
        if len(filers) >= limit:
            break

    # Enrich top filers with official website/SIC/state from data.sec.gov (polite bounded 3 calls)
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


def fetch_sam_gov_rfi_opportunities(
    query: str = "sensor OR router OR battery OR inverter OR hardware",
    *,
    notice_types: str = "r,p,o",
    size: int = 8,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch live active SAM.gov Sources Sought / Presolicitations / Solicitations."""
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
    data = json.loads(res["text"])
    raw_results = (data.get("_embedded") or {}).get("results") or []
    opps: list[GovConOpportunity] = []
    for r in raw_results:
        oid = str(r.get("_id") or "")
        ntype = str((r.get("type") or {}).get("value") or r.get("type") or "")
        org = ""
        hier = r.get("organizationHierarchy") or []
        if isinstance(hier, list) and hier:
            org = str(hier[0].get("name") or "")
        naics_val = ""
        naics = r.get("naics")
        if isinstance(naics, list) and naics:
            naics_val = str(naics[0].get("code") if isinstance(naics[0], dict) else naics[0])
        elif naics:
            naics_val = str(naics)
        opps.append(
            GovConOpportunity(
                notice_id=oid,
                source="SAM_GOV",
                notice_type=ntype,
                title=str(r.get("title") or "").strip(),
                agency=org or "US Federal Agency",
                naics_or_cpv=naics_val,
                estimated_value_usd=Fraction(500000),  # Floor estimate when SAM hides IGCE
                deadline=str(r.get("responseDate") or ""),
                taa_required=True,
                incumbent_benchmark_unit_usd=Fraction(1000),
                our_landed_taa_unit_usd=Fraction(520),
                url=f"https://sam.gov/opp/{oid}/view" if oid else "https://sam.gov",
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


def fetch_eu_ted_tenders(
    *,
    query: str = "publication-date >= 20261101",
    limit: int = 5,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch live active EU TED v3 public procurement tenders."""
    url = "https://api.ted.europa.eu/v3/notices/search"
    payload = json.dumps({"query": query, "fields": ["ND", "TI", "CY", "PD"], "limit": max(1, min(limit, 20))}).encode()
    res = _http_fetch(
        url,
        method="POST",
        body=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=timeout,
    )
    if not res.get("ok"):
        return {"ok": False, "source": "api.ted.europa.eu", "error": res.get("error", "ted_failed"), "url": url}
    data = json.loads(res["text"])
    notices = data.get("notices") or []
    opps: list[GovConOpportunity] = []
    for n in notices:
        ti = n.get("TI") or {}
        if isinstance(ti, dict):
            title = str(ti.get("eng") or next(iter(ti.values()), ""))
        else:
            title = str(ti)
        nd = str(n.get("ND") or "")
        opps.append(
            GovConOpportunity(
                notice_id=nd,
                source="EU_TED",
                notice_type="EU Contract Notice",
                title=title[:220],
                agency="EU Public Contracting Authority",
                naics_or_cpv=str(n.get("CY") or ""),
                estimated_value_usd=Fraction(750000),
                deadline=str(n.get("PD") or ""),
                taa_required=True,
                incumbent_benchmark_unit_usd=Fraction(1000),
                our_landed_taa_unit_usd=Fraction(540),
                assembly_origin_iso2="PL",
                url=f"https://ted.europa.eu/en/notice/-/detail/{nd}" if nd else "https://ted.europa.eu",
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
    body = json.dumps({"inputs": dict(inputs), "max_price_micros": int(max_price_micros)}).encode("utf-8")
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
    return json.loads(res["text"])
