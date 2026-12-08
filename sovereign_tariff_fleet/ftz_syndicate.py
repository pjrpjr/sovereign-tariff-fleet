"""Blade 4: Live US FTZ Board Grantee Directory, Z3 Inverted-Tariff Discovery & Global Tariff-Bleed Syndicate Reverse-Auction RFP Engine.

Built on 100% live official US government sources, real Z3 Optimize/SMT solvers, and SQLite persistence:
  1. Live Official US Foreign-Trade Zones Board Grantee Directory (`https://ofis.trade.gov/Zones?handler=LoadZones`
     + on-demand grantee contact/acreage enrichment from `https://ofis.trade.gov/Zones/Details/{Id}` +
     Federal Register `foreign-trade-zones-board` production notifications), with atomic disk caching.
  2. Live USITC HTS + Ch.99 Z3 Inverted-Tariff Pair Discovery (`19 U.S.C. § 81a` / `19 CFR § 146.65`):
     enforces mandatory Privileged Foreign (PF) status on Section 301, Section 232, and AD/CVD components,
     claiming Non-Privileged Foreign (NPF) inverted-tariff relief ONLY on lawful ordinary MFN spreads plus
     lawful 0% zone-to-zone / re-export duty elimination, paired with real USITC allied corridor frontiers
     (`MX` USMCA, `CA`, `PL` EU, `KR` KORUS, `SG` USSFTA) — zero static ratio tables.
  3. Global Tariff-Bleed Syndicate Reverse-Auction RFP Engine (`CorridorReverseAuctionLedger`):
     SQLite-backed reverse-auction ledger aggregating opted-in / SEC-verified tariff-bleed demand cohorts into
     signed Corridor Reverse-Auction RFPs, accepting competing FTZ/Mexico/EU/Asia operator bids, and solving
     Pareto-optimal corridor selection via real Z3 Optimize (`z3.Bool`, `z3.Real`, `z3.Optimize`).
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
from html import unescape
import http.cookiejar
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
import tempfile
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener
import uuid

from .live_feeds import fetch_federal_register, fetch_usitc_hts
from .models import (
    BOMComponent,
    FTZScenario,
    TAA_DESIGNATED_ISO2,
    USITCRateSchedule,
    compute_ch99_rate_for_hub,
    format_hts,
    normalize_hts,
    parse_optional_fraction,
    to_fraction,
)
from .z3_core import (
    HAS_Z3,
    _q,
    _z3_rat_to_fraction,
    evaluate_ftz_inverted_tariff,
    solve_hts_rate_inversion_frontier,
)

if HAS_Z3:
    import z3  # type: ignore

USER_AGENT_OFFICIAL = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BLADE4_ALLOWLIST_HOSTS: frozenset[str] = frozenset(
    {
        "ofis.trade.gov",
        "enforcement.trade.gov",
    }
)

_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")

OFIS_ZONES_PAGE_URL = "https://ofis.trade.gov/Zones"
OFIS_LOAD_ZONES_URL = "https://ofis.trade.gov/Zones?handler=LoadZones"
OFIS_ZONE_DETAIL_URL_TMPL = "https://ofis.trade.gov/Zones/Details/{ofis_id}"

VALID_CORRIDOR_TYPES: frozenset[str] = frozenset(
    {"US_FTZ", "MX_USMCA", "CA_USMCA", "EU_PL", "EU_OTHER", "KR_KORUS", "SG_USSFTA", "OTHER"}
)

_MEM_FTZ_CACHE: dict[str, dict[str, Any]] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_json(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _default_cache_dir(subdir: str) -> Path:
    root = os.environ.get("TARIFF_FLEET_CACHE_DIR", "").strip()
    base = Path(root) if root else (Path.home() / ".cache" / "sovereign_tariff_fleet")
    return base / subdir


def _default_syndicate_db_path() -> Path:
    env_p = os.environ.get("TARIFF_SYNDICATE_DB_PATH", "").strip()
    if env_p:
        return Path(env_p)
    return _default_cache_dir("state") / "ftz_syndicate_auctions.sqlite3"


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


def _validate_blade4_url(url: str) -> None:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Only HTTPS allowed, got {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in BLADE4_ALLOWLIST_HOSTS:
        raise ValueError(f"Host {host!r} not in Blade 4 official allowlist")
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


def _fetch_ofis_zones_live(*, timeout: float = 20.0) -> dict[str, Any]:
    """Perform official two-step CSRF handshake against ITA FTZ Board OFIS (`ofis.trade.gov/Zones?handler=LoadZones`)."""
    _validate_blade4_url(OFIS_ZONES_PAGE_URL)
    _validate_blade4_url(OFIS_LOAD_ZONES_URL)
    cj = http.cookiejar.CookieJar()
    opener = build_opener(HTTPCookieProcessor(cj))

    try:
        req1 = Request(
            OFIS_ZONES_PAGE_URL,
            headers={"User-Agent": USER_AGENT_OFFICIAL, "Accept": "text/html,application/xhtml+xml,*/*"},
            method="GET",
        )
        with closing(opener.open(req1, timeout=timeout)) as r1:
            html = r1.read().decode("utf-8", "replace")
    except HTTPError as exc:
        with closing(exc):
            return {"ok": False, "http_status": int(exc.code), "error": exc.read().decode("utf-8", "replace")[:300]}
    except (URLError, OSError) as exc:
        return {"ok": False, "http_status": 0, "error": str(exc)[:240]}

    tok_m = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', html)
    if not tok_m:
        return {"ok": False, "http_status": 200, "error": "ofis_missing_antiforgery_token"}
    token = tok_m.group(1)

    try:
        req2 = Request(
            OFIS_LOAD_ZONES_URL,
            data=b"{}",
            headers={
                "User-Agent": USER_AGENT_OFFICIAL,
                "Content-Type": "application/json",
                "Accept": "application/json, */*",
                "RequestVerificationToken": token,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": OFIS_ZONES_PAGE_URL,
            },
            method="POST",
        )
        with closing(opener.open(req2, timeout=timeout)) as r2:
            raw = r2.read()
            status = int(r2.status)
    except HTTPError as exc:
        with closing(exc):
            return {"ok": False, "http_status": int(exc.code), "error": exc.read().decode("utf-8", "replace")[:300]}
    except (URLError, OSError) as exc:
        return {"ok": False, "http_status": 0, "error": str(exc)[:240]}

    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except Exception as exc:
        return {"ok": False, "http_status": status, "error": f"ofis_bad_json:{exc}"}

    rows = parsed.get("data", parsed) if isinstance(parsed, dict) else parsed
    if not isinstance(rows, list):
        return {"ok": False, "http_status": status, "error": "ofis_unexpected_payload"}

    return {
        "ok": True,
        "http_status": status,
        "raw_rows": rows,
        "raw_http_sha256": hashlib.sha256(raw).hexdigest(),
        "fetched_at_utc": _utc_now(),
        "url": OFIS_LOAD_ZONES_URL,
    }


def _normalize_ofis_zone_row(row: Mapping[str, Any]) -> dict[str, Any]:
    ofis_id = row.get("Id") if row.get("Id") is not None else row.get("ofis_id")
    zone_no = str(row.get("ZoneNumber") or row.get("zone_number") or "").strip()
    state = str(row.get("State") or row.get("state") or "").strip().upper()
    grantee = str(row.get("Grantee") or row.get("grantee") or "").strip()
    location = str(row.get("Location") or row.get("location") or "").strip()
    service_area = str(row.get("ServiceArea") or row.get("service_area") or "").strip()
    port_of_entry = str(row.get("PortOfEntry") or row.get("port_of_entry") or "").strip()
    return {
        "ofis_id": int(ofis_id) if str(ofis_id or "").isdigit() else ofis_id,
        "zone_number": zone_no,
        "zone_code": f"FTZ-{zone_no}" if zone_no else "",
        "grantee": grantee,
        "location": location,
        "state": state,
        "service_area": service_area,
        "port_of_entry": port_of_entry,
        "details_url": OFIS_ZONE_DETAIL_URL_TMPL.format(ofis_id=ofis_id) if ofis_id is not None else OFIS_ZONES_PAGE_URL,
    }


def parse_ofis_zone_detail_html(html: str, *, ofis_id: int) -> dict[str, Any]:
    """Parse official OFIS `/Zones/Details/{Id}` HTML into structured Grantee contact & acreage metadata."""
    main_m = re.search(r"<main[\s\S]*?</main>", html, re.I)
    body = main_m.group(0) if main_m else html
    # Extract label/value token sequence cleanly from Bootstrap rows/cards
    tokens = [
        unescape(re.sub(r"\s+", " ", tok)).strip()
        for tok in re.split(r"<[^>]+>", body)
        if unescape(re.sub(r"\s+", " ", tok)).strip()
    ]

    known_labels = {
        "Zone Number": "zone_number",
        "Approved on Date": "approved_on",
        "Grantee": "grantee",
        "Location": "location",
        "Status": "status",
        "Service Area": "service_area",
        "Port of Entry": "port_of_entry",
        "Contact Name": "contact_name",
        "Title": "contact_title",
        "Email Address": "email",
        "Phone Number": "phone",
        "Street Address": "street_address",
        "City": "city",
        "State": "state",
        "Zip Code": "zip_code",
        "Website": "website",
        "Activation Limit": "activation_limit_acres",
        "Total Activated Acres": "activated_acres",
    }
    label_set = set(known_labels.keys()) | {"Service Area Maps", "Zone Schedule", "Site", "Subzone", "Staff Cases", "FR Notices"}

    extracted: dict[str, Any] = {
        "ofis_id": int(ofis_id),
        "details_url": OFIS_ZONE_DETAIL_URL_TMPL.format(ofis_id=ofis_id),
    }
    for i, tok in enumerate(tokens):
        if tok in known_labels and i + 1 < len(tokens):
            nxt = tokens[i + 1]
            key = known_labels[tok]
            if nxt not in label_set and key not in extracted:
                extracted[key] = nxt

    lim_f = parse_optional_fraction(extracted.get("activation_limit_acres"))
    act_f = parse_optional_fraction(extracted.get("activated_acres"))
    extracted["activation_limit_acres"] = float(round(lim_f, 2)) if lim_f is not None else None
    extracted["activated_acres"] = float(round(act_f, 2)) if act_f is not None else None
    extracted["available_acres"] = (
        float(round(max(Fraction(0), lim_f - act_f), 2)) if (lim_f is not None and act_f is not None) else None
    )

    # Count listed active sites/subzones in the Sites table
    active_sites = len(re.findall(r">\s*Active\s*</td>", body, re.I))
    extracted["active_sites_listed"] = active_sites
    return extracted


def fetch_us_ftz_zone_detail(
    ofis_id: int,
    *,
    timeout: float = 15.0,
    html_override: str | None = None,
) -> dict[str, Any]:
    """Fetch Grantee contact email, phone, website, and activated/available acreage for one official US FTZ."""
    url = OFIS_ZONE_DETAIL_URL_TMPL.format(ofis_id=int(ofis_id))
    if html_override is not None:
        detail = parse_ofis_zone_detail_html(html_override, ofis_id=int(ofis_id))
        return {"ok": True, "source": "ofis.trade.gov", "detail": detail, "url": url}

    _validate_blade4_url(url)
    opener = build_opener()
    req = Request(url, headers={"User-Agent": USER_AGENT_OFFICIAL, "Accept": "text/html,*/*"}, method="GET")
    try:
        with closing(opener.open(req, timeout=timeout)) as resp:
            raw = resp.read()
            status = int(resp.status)
    except HTTPError as exc:
        with closing(exc):
            return {"ok": False, "source": "ofis.trade.gov", "http_status": int(exc.code), "url": url}
    except (URLError, OSError) as exc:
        return {"ok": False, "source": "ofis.trade.gov", "http_status": 0, "error": str(exc)[:200], "url": url}

    if not (200 <= status < 300):
        return {"ok": False, "source": "ofis.trade.gov", "http_status": status, "url": url}

    detail = parse_ofis_zone_detail_html(raw.decode("utf-8", "replace"), ofis_id=int(ofis_id))
    return {
        "ok": True,
        "source": "ofis.trade.gov",
        "detail": detail,
        "raw_http_sha256": hashlib.sha256(raw).hexdigest(),
        "fetched_at_utc": _utc_now(),
        "url": url,
    }


def fetch_us_ftz_grantee_directory(
    *,
    state: str = "",
    port_query: str = "",
    query: str = "",
    limit: int = 265,
    enrich_detail_ids: Sequence[int] = (),
    cache_dir: Path | str | None = None,
    cache_ttl_hours: int = 24,
    timeout: float = 20.0,
    live_fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch & filter live official US FTZ Board Grantee Directory (260+ active US Foreign-Trade Zones)."""
    cdir = Path(cache_dir) if cache_dir is not None else _default_cache_dir("ofis_ftz")
    cfile = cdir / "ofis_ftz_zones_v1.json"
    now_ts = datetime.now(timezone.utc).timestamp()
    ttl_sec = max(60, int(cache_ttl_hours) * 3600)

    zones: list[dict[str, Any]] = []
    raw_sha = ""
    fetched_at = ""
    cache_hit = False

    if live_fetcher is None:
        mem_key = str(cfile)
        mem = _MEM_FTZ_CACHE.get(mem_key)
        if mem and (now_ts - float(mem.get("_ts", 0))) <= ttl_sec:
            zones = list(mem["zones"])
            raw_sha = str(mem.get("raw_http_sha256") or "")
            fetched_at = str(mem.get("fetched_at_utc") or "")
            cache_hit = True
        elif cfile.is_file():
            try:
                if (now_ts - cfile.stat().st_mtime) <= ttl_sec:
                    loaded = json.loads(cfile.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("zones"), list) and loaded["zones"]:
                        zones = list(loaded["zones"])
                        raw_sha = str(loaded.get("raw_http_sha256") or "")
                        fetched_at = str(loaded.get("fetched_at_utc") or "")
                        cache_hit = True
                        _MEM_FTZ_CACHE[mem_key] = {
                            "_ts": now_ts,
                            "zones": zones,
                            "raw_http_sha256": raw_sha,
                            "fetched_at_utc": fetched_at,
                        }
            except (OSError, ValueError):
                zones = []

    if not zones:
        fetcher = live_fetcher or _fetch_ofis_zones_live
        live_res = fetcher(timeout=timeout)
        if not live_res.get("ok"):
            return {
                "ok": False,
                "source": "ofis.trade.gov",
                "error": live_res.get("error", "ofis_fetch_failed"),
                "url": OFIS_LOAD_ZONES_URL,
            }
        zones = [_normalize_ofis_zone_row(r) for r in (live_res.get("raw_rows") or []) if isinstance(r, Mapping)]
        # Deterministic numeric sort by FTZ zone number
        zones.sort(
            key=lambda z: (
                int(re.sub(r"\D", "", str(z.get("zone_number") or "0")) or "0"),
                str(z.get("zone_number") or ""),
            )
        )
        raw_sha = str(live_res.get("raw_http_sha256") or "")
        fetched_at = str(live_res.get("fetched_at_utc") or _utc_now())
        if live_fetcher is None and zones:
            payload_cache = {
                "schema": "ofis-ftz-directory/1.0",
                "fetched_at_utc": fetched_at,
                "raw_http_sha256": raw_sha,
                "zones": zones,
            }
            try:
                _atomic_write_json(cfile, payload_cache)
            except OSError:
                pass
            _MEM_FTZ_CACHE[str(cfile)] = {
                "_ts": now_ts,
                "zones": zones,
                "raw_http_sha256": raw_sha,
                "fetched_at_utc": fetched_at,
            }

    st_f = state.strip().upper()
    port_f = port_query.strip().lower()
    q_f = query.strip().lower()

    filtered: list[dict[str, Any]] = []
    for z in zones:
        if st_f and str(z.get("state") or "").upper() != st_f:
            continue
        if port_f and port_f not in str(z.get("port_of_entry") or "").lower():
            continue
        if q_f:
            hay = (
                f"{z.get('zone_number', '')} {z.get('grantee', '')} "
                f"{z.get('location', '')} {z.get('state', '')} "
                f"{z.get('service_area', '')} {z.get('port_of_entry', '')}"
            ).lower()
            if q_f not in hay:
                continue
        filtered.append(dict(z))

    enrich_set = {int(i) for i in enrich_detail_ids if str(i).isdigit()}
    if enrich_set:
        for z in filtered:
            oid = z.get("ofis_id")
            if isinstance(oid, int) and oid in enrich_set:
                dres = fetch_us_ftz_zone_detail(oid, timeout=min(timeout, 15.0))
                if dres.get("ok") and isinstance(dres.get("detail"), dict):
                    z["grantee_detail"] = dres["detail"]

    states_covered = sorted({str(z.get("state") or "") for z in zones if z.get("state")})
    lim = max(1, min(int(limit), 300))
    return {
        "ok": True,
        "source": "ofis.trade.gov",
        "total_active_zones": len(zones),
        "states_covered_count": len(states_covered),
        "states_covered": states_covered,
        "filtered_count": len(filtered),
        "cache_hit": cache_hit,
        "zones": filtered[:lim],
        "raw_http_sha256": raw_sha,
        "fetched_at_utc": fetched_at,
        "url": OFIS_LOAD_ZONES_URL,
    }


def fetch_ftz_board_production_notices(
    *,
    term: str = "production",
    per_page: int = 8,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch live Federal Register notices from the US Foreign-Trade Zones Board (`19 U.S.C. § 81a` / `19 CFR Part 400`)."""
    return fetch_federal_register(
        term,
        agency="foreign-trade-zones-board",
        per_page=per_page,
        timeout=timeout,
    )


def _split_ch99_surcharges_for_component(
    schedule: USITCRateSchedule,
    origin_iso2: str,
) -> dict[str, Any]:
    """Separate live USITC Ch.99 surcharges into Sec.301, Sec.232, and other PF-mandatory duties for a component origin."""
    mfn = schedule.general_mfn_rate or Fraction(0)
    origin = origin_iso2.strip().upper() or "CN"
    sec301_rows = [
        c for c in schedule.ch99_surcharges
        if isinstance(c, dict) and str(c.get("stacking_group") or "").startswith("SECTION_301")
    ]
    sec232_rows = [
        c for c in schedule.ch99_surcharges
        if isinstance(c, dict) and str(c.get("stacking_group") or "") == "SECTION_232"
    ]
    other_rows = [
        c for c in schedule.ch99_surcharges
        if isinstance(c, dict)
        and not str(c.get("stacking_group") or "").startswith("SECTION_301")
        and str(c.get("stacking_group") or "") != "SECTION_232"
        and c.get("ftz_pf_mandatory", True)
    ]

    sec232_rate, sec232_tags = compute_ch99_rate_for_hub(sec232_rows, mfn, origin)
    # Honor U.S. Note 52(f): if Sec. 232 applies, exclude Note 52/Note 50 from Sec. 301 stack
    eff_sec301_rows = [
        c for c in sec301_rows
        if not (sec232_rate > 0 and str(c.get("stacking_group") or "") in ("SECTION_301_NOTE52", "SECTION_301_COUNTRY"))
    ]
    sec301_rate, sec301_tags = compute_ch99_rate_for_hub(eff_sec301_rows, mfn, origin)
    other_pf_rate, other_tags = compute_ch99_rate_for_hub(other_rows, mfn, origin)

    return {
        "sec301_rate": sec301_rate,
        "sec232_rate": sec232_rate,
        "other_pf_rate": other_pf_rate,
        "applied_tags": sorted(set(sec301_tags + sec232_tags + other_tags)),
    }


def _solve_component_rate_inversion_z3(
    *,
    component_mfn: Fraction,
    finished_mfn: Fraction,
    pf_locked_surcharge: Fraction,
    reexport_share: Fraction,
) -> dict[str, Any]:
    """Real symbolic Z3 Optimize solver proving lawful 19 CFR § 146.65 NPF/PF rate spread for one component HTS."""
    pf_mandatory = pf_locked_surcharge > 0
    domestic_share = Fraction(1) - reexport_share
    direct_total_rate = component_mfn + pf_locked_surcharge

    if HAS_Z3:
        opt = z3.Optimize()
        use_npf = z3.Bool("elect_npf_status")
        dom_rate = z3.Real("ftz_domestic_effective_rate")
        eff_blended_rate = z3.Real("ftz_blended_effective_rate")
        npf_mfn_spread = z3.Real("lawful_npf_mfn_inversion_rate")
        reexport_elim = z3.Real("reexport_duty_eliminated_rate")

        if pf_mandatory:
            opt.add(z3.Not(use_npf))
        mfn_used = z3.If(use_npf, _q(finished_mfn), _q(component_mfn))
        opt.add(
            dom_rate == mfn_used + _q(pf_locked_surcharge),
            eff_blended_rate == _q(domestic_share) * dom_rate,
            npf_mfn_spread == z3.If(use_npf, _q(component_mfn) - _q(finished_mfn), _q(Fraction(0))),
            reexport_elim == _q(reexport_share) * dom_rate,
        )
        opt.minimize(eff_blended_rate)
        if opt.check() == z3.sat:
            m = opt.model()
            elected_npf = z3.is_true(m.eval(use_npf, model_completion=True))
            blended_f = _z3_rat_to_fraction(m.eval(eff_blended_rate, model_completion=True))
            npf_spread_f = _z3_rat_to_fraction(m.eval(npf_mfn_spread, model_completion=True))
            reexp_elim_f = _z3_rat_to_fraction(m.eval(reexport_elim, model_completion=True))
        else:
            elected_npf = False
            blended_f = domestic_share * direct_total_rate
            npf_spread_f = Fraction(0)
            reexp_elim_f = reexport_share * direct_total_rate
    else:
        elected_npf = (not pf_mandatory) and (finished_mfn < component_mfn)
        dom_f = (finished_mfn if elected_npf else component_mfn) + pf_locked_surcharge
        blended_f = domestic_share * dom_f
        npf_spread_f = (component_mfn - finished_mfn) if elected_npf else Fraction(0)
        reexp_elim_f = reexport_share * dom_f

    total_reduction_f = direct_total_rate - blended_f
    return {
        "elected_status": "NPF" if elected_npf else "PF",
        "pf_mandatory_surcharge_lock": pf_mandatory,
        "direct_total_rate_pct": float(round(direct_total_rate * 100, 4)),
        "ftz_blended_effective_rate_pct": float(round(blended_f * 100, 4)),
        "lawful_npf_mfn_inversion_bps": float(round(max(Fraction(0), npf_spread_f) * 10000, 2)),
        "reexport_duty_eliminated_bps": float(round(reexp_elim_f * 10000, 2)),
        "total_rate_reduction_bps": float(round(total_reduction_f * 10000, 2)),
        "inverted_tariff_exists": bool(elected_npf and npf_spread_f > 0),
    }


def discover_live_ftz_inverted_tariff(
    *,
    finished_hts: str,
    component_specs: Sequence[Mapping[str, Any]],
    reexport_share: Fraction = Fraction(0),
    annual_units: int = 0,
    zone_annual_fixed_cost_usd: Fraction = Fraction(0),
    zone_id: str = "US_FTZ_LIVE",
    preferred_state: str = "",
    port_query: str = "",
    candidate_allied_hubs: Sequence[str] = ("MX", "CA", "PL", "KR", "SG"),
    include_live_zones: bool = True,
    schedule_fetcher: Callable[..., dict[str, Any]] | None = None,
    zones_fetcher: Callable[..., dict[str, Any]] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Discover real 19 U.S.C. § 81a / 19 CFR § 146.65 inverted-tariff spreads from live USITC HTS+Ch.99 schedules & Z3.

    Enforces PF status strictly on Sec.301 / Sec.232 / AD-CVD components; never claims NPF inverted-tariff reduction
    where barred by statute; computes allied corridor alternatives strictly from live USITC rates (zero static ratios).
    """
    if reexport_share < 0 or reexport_share > 1:
        raise ValueError(f"reexport_share must be within [0, 1], got {reexport_share}")
    if isinstance(annual_units, bool) or not isinstance(annual_units, int) or annual_units < 0:
        raise ValueError(f"annual_units must be a non-negative integer, got {annual_units!r}")
    if zone_annual_fixed_cost_usd < 0:
        raise ValueError(f"zone_annual_fixed_cost_usd must be >= 0, got {zone_annual_fixed_cost_usd}")
    if not component_specs:
        return {"ok": False, "error": "component_specs_required"}

    sfetch = schedule_fetcher or fetch_usitc_hts
    fin_res = sfetch(finished_hts, limit=8, timeout=timeout)
    fin_sched: USITCRateSchedule | None = (
        fin_res.get("schedule") if isinstance(fin_res.get("schedule"), USITCRateSchedule) else None
    )
    if fin_sched is None:
        return {
            "ok": False,
            "error": fin_res.get("error", "finished_hts_not_found"),
            "finished_hts": finished_hts,
        }

    fin_mfn = fin_sched.general_mfn_rate if fin_sched.general_mfn_rate is not None else Fraction(0)
    component_analyses: list[dict[str, Any]] = []
    bom_components: list[BOMComponent] = []
    all_have_unit_cost = True

    for idx, spec in enumerate(component_specs):
        c_hts = str(spec.get("hts_code") or spec.get("hts") or "").strip()
        if not c_hts:
            return {"ok": False, "error": f"component_{idx}_missing_hts_code"}
        origin = str(spec.get("origin_iso2") or "CN").strip().upper()
        part_id = str(spec.get("part_id") or f"COMP-{idx + 1}").strip()
        ad_cvd_rate = parse_optional_fraction(spec.get("ad_cvd_rate")) or Fraction(0)
        if ad_cvd_rate < 0:
            raise ValueError(f"component_{idx} ad_cvd_rate must be >= 0")
        unit_cost = parse_optional_fraction(spec.get("unit_cost_usd"))
        if unit_cost is not None and unit_cost < 0:
            raise ValueError(f"component_{idx} unit_cost_usd must be >= 0")
        if unit_cost is None or unit_cost <= 0:
            all_have_unit_cost = False

        cres = sfetch(c_hts, limit=8, timeout=timeout)
        csched: USITCRateSchedule | None = (
            cres.get("schedule") if isinstance(cres.get("schedule"), USITCRateSchedule) else None
        )
        if csched is None:
            return {
                "ok": False,
                "error": cres.get("error", f"component_hts_not_found:{c_hts}"),
                "component_hts": c_hts,
            }

        c_mfn = csched.general_mfn_rate if csched.general_mfn_rate is not None else Fraction(0)
        ch99_split = _split_ch99_surcharges_for_component(csched, origin)
        pf_locked = ch99_split["sec301_rate"] + ch99_split["sec232_rate"] + ch99_split["other_pf_rate"] + ad_cvd_rate

        rate_proof = _solve_component_rate_inversion_z3(
            component_mfn=c_mfn,
            finished_mfn=fin_mfn,
            pf_locked_surcharge=pf_locked,
            reexport_share=reexport_share,
        )

        component_analyses.append(
            {
                "part_id": part_id,
                "hts8": csched.hts8,
                "hts_formatted": format_hts(csched.hts8),
                "description": str(spec.get("description") or csched.description)[:180],
                "origin_iso2": origin,
                "unit_cost_usd": float(round(unit_cost, 2)) if unit_cost is not None else None,
                "component_mfn_rate_pct": float(round(c_mfn * 100, 4)),
                "finished_mfn_rate_pct": float(round(fin_mfn * 100, 4)),
                "sec301_rate_pct": float(round(ch99_split["sec301_rate"] * 100, 4)),
                "sec232_rate_pct": float(round(ch99_split["sec232_rate"] * 100, 4)),
                "other_pf_ch99_rate_pct": float(round(ch99_split["other_pf_rate"] * 100, 4)),
                "ad_cvd_rate_pct": float(round(ad_cvd_rate * 100, 4)),
                "applied_ch99_headings": ch99_split["applied_tags"],
                **rate_proof,
            }
        )

        if unit_cost is not None and unit_cost > 0:
            bom_components.append(
                BOMComponent(
                    part_id=part_id,
                    description=str(spec.get("description") or csched.description)[:140],
                    origin_iso2=origin,
                    hts_code=csched.hts8,
                    unit_cost_usd=unit_cost,
                    base_mfn_rate=c_mfn,
                    sec301_rate=ch99_split["sec301_rate"] + ch99_split["other_pf_rate"],
                    ad_cvd_rate=ad_cvd_rate,
                    sec232_rate=ch99_split["sec232_rate"],
                )
            )

    # Full Z3 dollar-level FTZ evaluation ONLY when real component unit costs are provided by caller
    ftz_bom_eval: dict[str, Any] | None = None
    if all_have_unit_cost and len(bom_components) == len(component_specs):
        ftz_bom_eval = evaluate_ftz_inverted_tariff(
            FTZScenario(
                zone_id=zone_id,
                finished_hts_code=fin_sched.hts8,
                finished_mfn_rate=fin_mfn,
                components=tuple(bom_components),
                reexport_share=reexport_share,
                elects_non_privileged_foreign=True,
                zone_annual_fixed_cost_usd=zone_annual_fixed_cost_usd,
                annual_units=annual_units,
            )
        )
        if annual_units <= 0:
            ftz_bom_eval = dict(ftz_bom_eval)
            ftz_bom_eval["gross_annual_savings_usd"] = None
            ftz_bom_eval["net_annual_savings_usd"] = None
            ftz_bom_eval["ftz_viable"] = None

    # Real USITC + Z3 allied corridor comparison (MX USMCA, CA, PL EU, KR KORUS, SG USSFTA, CN, US_FTZ)
    hubs_tuple = tuple(dict.fromkeys(["CN", "US_FTZ", *[h.strip().upper() for h in candidate_allied_hubs if h.strip()]]))
    allied_frontier = solve_hts_rate_inversion_frontier(fin_sched, candidate_hubs=hubs_tuple)

    matched_us_zones: list[dict[str, Any]] = []
    ftz_dir_meta: dict[str, Any] = {"ok": False, "status": "skipped"}
    if include_live_zones:
        zfetch = zones_fetcher or fetch_us_ftz_grantee_directory
        zres = zfetch(state=preferred_state, port_query=port_query, limit=12, timeout=timeout)
        if zres.get("ok"):
            matched_us_zones = list(zres.get("zones") or [])[:12]
            ftz_dir_meta = {
                "ok": True,
                "total_active_zones": zres.get("total_active_zones"),
                "filtered_count": zres.get("filtered_count"),
                "cache_hit": zres.get("cache_hit"),
            }
        else:
            ftz_dir_meta = {"ok": False, "error": zres.get("error", "ftz_dir_unavailable")}

    has_any_npf_inversion = any(c["inverted_tariff_exists"] for c in component_analyses)
    has_any_reexport_elim = any(c["reexport_duty_eliminated_bps"] > 0 for c in component_analyses)
    has_pf_surcharge_lock = any(c["pf_mandatory_surcharge_lock"] for c in component_analyses)

    missing_inputs: list[str] = []
    if not all_have_unit_cost:
        missing_inputs.append("component_unit_cost_usd")
    if annual_units <= 0:
        missing_inputs.append("annual_units")

    out: dict[str, Any] = {
        "ok": True,
        "engine": "Blade4_LiveUSFTZInvertedTariffDiscovery",
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        "mode": (
            "z3_bom_verified_ftz_inversion"
            if (ftz_bom_eval is not None and annual_units > 0)
            else (
                "z3_bom_per_unit_ftz_inversion_requires_annual_units"
                if ftz_bom_eval is not None
                else "z3_live_usitc_rate_spread_requires_bom_costs_for_usd"
            )
        ),
        "finished_hts8": fin_sched.hts8,
        "finished_hts_formatted": format_hts(fin_sched.hts8),
        "finished_description": fin_sched.description,
        "finished_mfn_rate_pct": float(round(fin_mfn * 100, 4)),
        "finished_cn_ch99_rate_pct": float(round(fin_sched.effective_cn_ch99_rate * 100, 4)),
        "reexport_share": float(reexport_share),
        "lawful_npf_mfn_inversion_discovered": has_any_npf_inversion,
        "reexport_zero_duty_elimination_active": has_any_reexport_elim,
        "pf_mandatory_surcharge_guard_triggered": has_pf_surcharge_lock,
        "component_analyses": component_analyses,
        "ftz_bom_z3_evaluation": ftz_bom_eval,
        "net_annual_savings_usd": (
            ftz_bom_eval["net_annual_savings_usd"] if (ftz_bom_eval is not None and annual_units > 0) else None
        ),
        "savings_per_unit_usd": ftz_bom_eval["savings_per_unit_usd"] if ftz_bom_eval is not None else None,
        "allied_corridors_frontier": allied_frontier["all_routes"],
        "candidate_us_ftz_zones": matched_us_zones,
        "us_ftz_directory_status": ftz_dir_meta,
        "missing_inputs_for_usd_calculation": missing_inputs,
        "hard_gate_required_for_ftz_activation": "G-38, G-42",
        "citations": [
            "19 U.S.C. § 81a-81u (Foreign-Trade Zones Act)",
            "19 CFR § 146.41 & § 146.65(a)-(b) (PF vs NPF Inverted-Tariff Election & Re-Export 0% Duty)",
            "USITC Official HTS & Chapter 99 Schedules (hts.usitc.gov)",
            "US FTZ Board OFIS Official Directory (ofis.trade.gov)",
        ],
    }
    out["proof_sha256"] = _sha256_json(out)
    return out


class CorridorReverseAuctionLedger:
    """SQLite-backed Global Tariff-Bleed Syndicate Reverse-Auction RFP & Z3 Pareto Corridor Bidding Engine."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else _default_syndicate_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS syndicate_rfps (
                    rfp_id TEXT PRIMARY KEY,
                    created_at_utc TEXT NOT NULL,
                    cohort_name TEXT NOT NULL,
                    finished_hts TEXT NOT NULL,
                    component_hts_json TEXT NOT NULL,
                    aggregated_annual_import_usd REAL,
                    aggregated_annual_units INTEGER,
                    member_count INTEGER NOT NULL,
                    sec_verified_ciks_json TEXT NOT NULL,
                    reexport_share REAL NOT NULL,
                    target_jurisdictions_json TEXT NOT NULL,
                    required_taa_compliant INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    rfp_packet_json TEXT NOT NULL,
                    rfp_sha256 TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS corridor_bids (
                    bid_id TEXT PRIMARY KEY,
                    rfp_id TEXT NOT NULL,
                    submitted_at_utc TEXT NOT NULL,
                    bidder_name TEXT NOT NULL,
                    corridor_type TEXT NOT NULL,
                    jurisdiction_iso2 TEXT NOT NULL,
                    ftz_zone_number TEXT,
                    effective_duty_rate_pct REAL NOT NULL,
                    annual_fixed_fee_usd REAL NOT NULL,
                    handling_fee_per_unit_usd REAL NOT NULL,
                    turnaround_days INTEGER NOT NULL,
                    committed_quota_units INTEGER NOT NULL,
                    corridor_equity_or_rebate_bps INTEGER NOT NULL,
                    taa_compliant INTEGER NOT NULL,
                    contact_email TEXT,
                    notes TEXT,
                    bid_sha256 TEXT NOT NULL,
                    FOREIGN KEY (rfp_id) REFERENCES syndicate_rfps(rfp_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_corridor_bids_rfp ON corridor_bids(rfp_id);
                """
            )
            conn.commit()

    def create_rfp(
        self,
        *,
        cohort_name: str,
        finished_hts: str,
        component_hts_codes: Sequence[str] = (),
        member_cohorts: Sequence[Mapping[str, Any]] = (),
        sec_verified_ciks: Sequence[str] = (),
        aggregated_annual_import_usd: Fraction | None = None,
        aggregated_annual_units: int | None = None,
        reexport_share: Fraction = Fraction(0),
        target_jurisdictions: Sequence[str] = ("US_FTZ", "MX", "PL", "CA", "KR", "SG"),
        required_taa_compliant: bool = False,
        rfp_id: str | None = None,
    ) -> dict[str, Any]:
        """Create & sign a Corridor Reverse-Auction RFP from real opted-in or SEC-verified tariff-bleed demand."""
        cname = (cohort_name or "").strip()
        if not cname:
            raise ValueError("cohort_name is required")
        f_hts = normalize_hts(finished_hts)
        if len(f_hts) < 4:
            raise ValueError(f"finished_hts must have at least 4 digits, got {finished_hts!r}")
        if reexport_share < 0 or reexport_share > 1:
            raise ValueError("reexport_share must be within [0, 1]")
        if aggregated_annual_import_usd is not None and aggregated_annual_import_usd < 0:
            raise ValueError("aggregated_annual_import_usd must be >= 0")
        if aggregated_annual_units is not None and (
            isinstance(aggregated_annual_units, bool) or not isinstance(aggregated_annual_units, int) or aggregated_annual_units < 0
        ):
            raise ValueError("aggregated_annual_units must be a non-negative integer")

        # Aggregate member-reported demand strictly from explicit inputs (never invent volume!)
        sum_usd: Fraction | None = aggregated_annual_import_usd
        sum_units: int | None = aggregated_annual_units
        member_list = [dict(m) for m in member_cohorts if isinstance(m, Mapping)]
        if member_list:
            m_usd_vals: list[Fraction] = []
            m_unit_vals: list[int] = []
            for m in member_list:
                raw_imp = m.get("annual_import_usd")
                if isinstance(raw_imp, bool):
                    raise ValueError("member annual_import_usd must not be bool")
                mu = parse_optional_fraction(raw_imp)
                if mu is not None:
                    if mu < 0:
                        raise ValueError("member annual_import_usd must be >= 0")
                    if mu > 0:
                        m_usd_vals.append(mu)
                raw_u = m.get("annual_units")
                if isinstance(raw_u, bool):
                    raise ValueError("member annual_units must not be bool")
                if raw_u is not None and str(raw_u).strip() != "":
                    ui = int(raw_u)
                    if ui < 0:
                        raise ValueError("member annual_units must be >= 0")
                    m_unit_vals.append(ui)
            if sum_usd is None and m_usd_vals:
                sum_usd = sum(m_usd_vals, Fraction(0))
            if sum_units is None and m_unit_vals:
                sum_units = sum(m_unit_vals)

        ciks = sorted({re.sub(r"\D", "", str(c)).zfill(10) for c in sec_verified_ciks if re.sub(r"\D", "", str(c))})
        for m in member_list:
            mc = re.sub(r"\D", "", str(m.get("cik") or ""))
            if mc:
                ciks = sorted(set(ciks) | {mc.zfill(10)})

        member_count = max(len(member_list), len(ciks))
        comp_codes = [format_hts(c) for c in component_hts_codes if len(normalize_hts(c)) >= 4]
        targets = [str(t).strip().upper() for t in target_jurisdictions if str(t).strip()]
        rid = (rfp_id or f"RFP-{f_hts[:6]}-{uuid.uuid4().hex[:8]}").strip()
        now_utc = _utc_now()

        rfp_packet: dict[str, Any] = {
            "rfp_id": rid,
            "created_at_utc": now_utc,
            "cohort_name": cname,
            "finished_hts8": f_hts[:8],
            "finished_hts_formatted": format_hts(f_hts),
            "component_hts_codes": comp_codes,
            "member_count": member_count,
            "member_cohorts": member_list,
            "sec_verified_ciks": ciks,
            "aggregated_annual_import_usd": float(round(sum_usd, 2)) if sum_usd is not None else None,
            "aggregated_annual_units": int(sum_units) if sum_units is not None else None,
            "reexport_share": float(reexport_share),
            "target_jurisdictions": targets,
            "required_taa_compliant": bool(required_taa_compliant),
            "status": "OPEN_FOR_BIDS",
            "bid_evaluation_protocol": (
                "Z3 SMT/Optimize Pareto frontier ranking across effective landed duty, operator fixed+unit fees, "
                "corridor equity/rebate bps, turnaround days, quota coverage, and FAR 25.4 TAA compliance."
            ),
        }
        rfp_sha = _sha256_json(rfp_packet)
        rfp_packet["rfp_sha256"] = rfp_sha

        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO syndicate_rfps (
                    rfp_id, created_at_utc, cohort_name, finished_hts, component_hts_json,
                    aggregated_annual_import_usd, aggregated_annual_units, member_count,
                    sec_verified_ciks_json, reexport_share, target_jurisdictions_json,
                    required_taa_compliant, status, rfp_packet_json, rfp_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid,
                    now_utc,
                    cname,
                    f_hts[:8],
                    json.dumps(comp_codes),
                    rfp_packet["aggregated_annual_import_usd"],
                    rfp_packet["aggregated_annual_units"],
                    member_count,
                    json.dumps(ciks),
                    float(reexport_share),
                    json.dumps(targets),
                    1 if required_taa_compliant else 0,
                    "OPEN_FOR_BIDS",
                    json.dumps(rfp_packet, sort_keys=True),
                    rfp_sha,
                ),
            )
            conn.commit()
        return {"ok": True, "rfp": rfp_packet}

    def get_rfp(self, rfp_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM syndicate_rfps WHERE rfp_id = ?", (rfp_id.strip(),)).fetchone()
            if row is None:
                return None
            return json.loads(row["rfp_packet_json"])

    def list_rfps(self, *, status: str = "", limit: int = 50, include_ranked_bids: bool = True) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if status.strip():
                rows = conn.execute(
                    "SELECT rfp_id, rfp_packet_json FROM syndicate_rfps WHERE status = ? ORDER BY created_at_utc DESC LIMIT ?",
                    (status.strip(), max(1, min(limit, 200))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT rfp_id, rfp_packet_json FROM syndicate_rfps ORDER BY created_at_utc DESC LIMIT ?",
                    (max(1, min(limit, 200)),),
                ).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            pkt = json.loads(r["rfp_packet_json"])
            if include_ranked_bids:
                ranking = self.rank_bids_z3(r["rfp_id"])
                pkt["bids_count"] = ranking.get("bids_count", 0)
                pkt["pareto_optimal_count"] = ranking.get("pareto_optimal_count", 0)
                pkt["z3_winning_bid"] = ranking.get("z3_winning_bid")
                pkt["ranked_bids"] = ranking.get("ranked_bids", [])
            out.append(pkt)
        return out

    def submit_bid(
        self,
        *,
        rfp_id: str,
        bidder_name: str,
        corridor_type: str,
        jurisdiction_iso2: str,
        effective_duty_rate_pct: Fraction,
        annual_fixed_fee_usd: Fraction = Fraction(0),
        handling_fee_per_unit_usd: Fraction = Fraction(0),
        turnaround_days: int = 14,
        committed_quota_units: int = 0,
        corridor_equity_or_rebate_bps: int = 0,
        taa_compliant: bool | None = None,
        ftz_zone_number: str = "",
        contact_email: str = "",
        notes: str = "",
        bid_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit a competing US FTZ / Mexico / Eastern Europe / allied corridor bid against an open RFP."""
        rfp = self.get_rfp(rfp_id)
        if rfp is None:
            return {"ok": False, "error": f"rfp_not_found:{rfp_id}"}

        bname = (bidder_name or "").strip()
        if not bname:
            raise ValueError("bidder_name is required")
        ctype = (corridor_type or "OTHER").strip().upper()
        if ctype not in VALID_CORRIDOR_TYPES:
            raise ValueError(f"corridor_type must be one of {sorted(VALID_CORRIDOR_TYPES)}, got {ctype!r}")
        iso2 = (jurisdiction_iso2 or "US").strip().upper()
        if effective_duty_rate_pct < 0 or annual_fixed_fee_usd < 0 or handling_fee_per_unit_usd < 0:
            raise ValueError("duty rate and fees must be non-negative")
        for pname, pval in (
            ("turnaround_days", turnaround_days),
            ("committed_quota_units", committed_quota_units),
            ("corridor_equity_or_rebate_bps", corridor_equity_or_rebate_bps),
        ):
            if isinstance(pval, bool) or not isinstance(pval, int):
                raise ValueError(f"{pname} must be an integer")
        if turnaround_days < 0 or committed_quota_units < 0:
            raise ValueError("turnaround_days and committed_quota_units must be >= 0")
        if not (0 <= corridor_equity_or_rebate_bps <= 5000):
            raise ValueError("corridor_equity_or_rebate_bps must be in [0, 5000]")

        eff_taa = bool(taa_compliant) if taa_compliant is not None else (iso2 in TAA_DESIGNATED_ISO2)
        bid_key = (bid_id or f"BID-{uuid.uuid4().hex[:10]}").strip()
        now_utc = _utc_now()

        bid_doc = {
            "bid_id": bid_key,
            "rfp_id": rfp_id.strip(),
            "submitted_at_utc": now_utc,
            "bidder_name": bname,
            "corridor_type": ctype,
            "jurisdiction_iso2": iso2,
            "ftz_zone_number": ftz_zone_number.strip() or None,
            "effective_duty_rate_pct": float(round(effective_duty_rate_pct, 4)),
            "annual_fixed_fee_usd": float(round(annual_fixed_fee_usd, 2)),
            "handling_fee_per_unit_usd": float(round(handling_fee_per_unit_usd, 4)),
            "turnaround_days": int(turnaround_days),
            "committed_quota_units": int(committed_quota_units),
            "corridor_equity_or_rebate_bps": int(corridor_equity_or_rebate_bps),
            "taa_compliant": eff_taa,
            "contact_email": contact_email.strip() or None,
            "notes": notes.strip()[:500],
        }
        bid_sha = _sha256_json(bid_doc)
        bid_doc["bid_sha256"] = bid_sha

        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO corridor_bids (
                    bid_id, rfp_id, submitted_at_utc, bidder_name, corridor_type,
                    jurisdiction_iso2, ftz_zone_number, effective_duty_rate_pct,
                    annual_fixed_fee_usd, handling_fee_per_unit_usd, turnaround_days,
                    committed_quota_units, corridor_equity_or_rebate_bps, taa_compliant,
                    contact_email, notes, bid_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bid_key,
                    bid_doc["rfp_id"],
                    now_utc,
                    bname,
                    ctype,
                    iso2,
                    bid_doc["ftz_zone_number"],
                    bid_doc["effective_duty_rate_pct"],
                    bid_doc["annual_fixed_fee_usd"],
                    bid_doc["handling_fee_per_unit_usd"],
                    int(turnaround_days),
                    int(committed_quota_units),
                    int(corridor_equity_or_rebate_bps),
                    1 if eff_taa else 0,
                    bid_doc["contact_email"],
                    bid_doc["notes"],
                    bid_sha,
                ),
            )
            conn.commit()

        ranking = self.rank_bids_z3(bid_doc["rfp_id"])
        return {
            "ok": True,
            "bid": bid_doc,
            "ranking": ranking,
        }

    def list_bids(self, rfp_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM corridor_bids WHERE rfp_id = ? ORDER BY submitted_at_utc ASC",
                (rfp_id.strip(),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "bid_id": r["bid_id"],
                    "rfp_id": r["rfp_id"],
                    "submitted_at_utc": r["submitted_at_utc"],
                    "bidder_name": r["bidder_name"],
                    "corridor_type": r["corridor_type"],
                    "jurisdiction_iso2": r["jurisdiction_iso2"],
                    "ftz_zone_number": r["ftz_zone_number"],
                    "effective_duty_rate_pct": float(r["effective_duty_rate_pct"]),
                    "annual_fixed_fee_usd": float(r["annual_fixed_fee_usd"]),
                    "handling_fee_per_unit_usd": float(r["handling_fee_per_unit_usd"]),
                    "turnaround_days": int(r["turnaround_days"]),
                    "committed_quota_units": int(r["committed_quota_units"]),
                    "corridor_equity_or_rebate_bps": int(r["corridor_equity_or_rebate_bps"]),
                    "taa_compliant": bool(r["taa_compliant"]),
                    "contact_email": r["contact_email"],
                    "notes": r["notes"],
                    "bid_sha256": r["bid_sha256"],
                }
            )
        return out

    def rank_bids_z3(
        self,
        rfp_id: str,
        *,
        annual_volume_usd_override: Fraction | None = None,
        annual_units_override: int | None = None,
    ) -> dict[str, Any]:
        """Rank competing FTZ / Mexico / Eastern Europe corridor bids via real Z3 Optimize & Pareto dominance."""
        if annual_volume_usd_override is not None:
            if isinstance(annual_volume_usd_override, bool) or annual_volume_usd_override < 0:
                raise ValueError("annual_volume_usd_override must be a non-negative rational value")
        if annual_units_override is not None:
            if (
                isinstance(annual_units_override, bool)
                or not isinstance(annual_units_override, int)
                or annual_units_override < 0
            ):
                raise ValueError("annual_units_override must be a non-negative integer")

        rfp = self.get_rfp(rfp_id)
        if rfp is None:
            return {"ok": False, "error": f"rfp_not_found:{rfp_id}"}

        bids = self.list_bids(rfp_id)
        vol_usd = (
            annual_volume_usd_override
            if annual_volume_usd_override is not None
            else parse_optional_fraction(rfp.get("aggregated_annual_import_usd"))
        )
        req_units_raw = annual_units_override if annual_units_override is not None else rfp.get("aggregated_annual_units")
        req_units = int(req_units_raw) if isinstance(req_units_raw, int) and req_units_raw > 0 else 0
        require_taa = bool(rfp.get("required_taa_compliant", False))
        has_volume = vol_usd is not None and vol_usd > 0

        if not bids:
            out_empty = {
                "ok": True,
                "rfp_id": rfp_id,
                "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
                "evaluation_basis": "total_annual_landed_cost_usd" if has_volume else "net_effective_rate_bps",
                "bids_count": 0,
                "eligible_bids_count": 0,
                "pareto_optimal_count": 0,
                "z3_winning_bid": None,
                "ranked_bids": [],
            }
            out_empty["proof_sha256"] = _sha256_json(out_empty)
            return out_empty

        # Compute exact rational cost/rate metrics per bid (using Z3 symbolic arithmetic when available)
        evaluated: list[dict[str, Any]] = []
        cost_fracs: list[Fraction] = []
        eligible_flags: list[bool] = []

        for idx, b in enumerate(bids):
            duty_rate_f = Fraction(str(b["effective_duty_rate_pct"])) / 100
            fixed_fee_f = Fraction(str(b["annual_fixed_fee_usd"]))
            unit_fee_f = Fraction(str(b["handling_fee_per_unit_usd"]))
            rebate_f = Fraction(int(b["corridor_equity_or_rebate_bps"]), 10000)

            violations: list[str] = []
            if require_taa and not b["taa_compliant"]:
                violations.append("FAR_25_4_TAA_REQUIRED_BY_RFP")
            if req_units > 0 and b["committed_quota_units"] < req_units:
                violations.append("COMMITTED_QUOTA_BELOW_SYNDICATE_DEMAND")

            is_elig = len(violations) == 0
            eligible_flags.append(is_elig)

            if has_volume and vol_usd is not None:
                duty_usd_f = vol_usd * duty_rate_f
                fees_usd_f = fixed_fee_f + (unit_fee_f * req_units)
                rebate_usd_f = vol_usd * rebate_f
                net_cost_f = duty_usd_f + fees_usd_f - rebate_usd_f
                metric_f = net_cost_f
                duty_usd_out: float | None = float(round(duty_usd_f, 2))
                fees_usd_out: float | None = float(round(fees_usd_f, 2))
                rebate_usd_out: float | None = float(round(rebate_usd_f, 2))
                net_cost_out: float | None = float(round(net_cost_f, 2))
            else:
                metric_f = (duty_rate_f - rebate_f) * 10000
                duty_usd_out = fees_usd_out = rebate_usd_out = net_cost_out = None

            cost_fracs.append(metric_f)
            evaluated.append(
                {
                    **b,
                    "eligible": is_elig,
                    "eligibility_violations": violations,
                    "net_effective_rate_bps": float(round((duty_rate_f - rebate_f) * 10000, 2)),
                    "projected_annual_duty_usd": duty_usd_out,
                    "projected_annual_fees_usd": fees_usd_out,
                    "projected_annual_equity_rebate_usd": rebate_usd_out,
                    "projected_net_annual_landed_cost_usd": net_cost_out,
                    "is_pareto_optimal": False,
                    "z3_selected_winner": False,
                    "_metric_exact": metric_f,
                }
            )

        # Pareto dominance across (cost_metric minimize, turnaround_days minimize, committed_quota maximize)
        for i, bi in enumerate(evaluated):
            if not eligible_flags[i]:
                bi["is_pareto_optimal"] = False
                continue
            dominated = False
            for j, bj in enumerate(evaluated):
                if i == j or not eligible_flags[j]:
                    continue
                if HAS_Z3:
                    s = z3.Solver()
                    ci, cj = z3.Real(f"c_{i}"), z3.Real(f"c_{j}")
                    di, dj = z3.Int(f"d_{i}"), z3.Int(f"d_{j}")
                    qi, qj = z3.Int(f"q_{i}"), z3.Int(f"q_{j}")
                    s.add(
                        ci == _q(cost_fracs[i]),
                        cj == _q(cost_fracs[j]),
                        di == int(bi["turnaround_days"]),
                        dj == int(bj["turnaround_days"]),
                        qi == int(bi["committed_quota_units"]),
                        qj == int(bj["committed_quota_units"]),
                        cj <= ci,
                        dj <= di,
                        qj >= qi,
                        z3.Or(cj < ci, dj < di, qj > qi),
                    )
                    if s.check() == z3.sat:
                        dominated = True
                        break
                else:
                    if (
                        cost_fracs[j] <= cost_fracs[i]
                        and bj["turnaround_days"] <= bi["turnaround_days"]
                        and bj["committed_quota_units"] >= bi["committed_quota_units"]
                        and (
                            cost_fracs[j] < cost_fracs[i]
                            or bj["turnaround_days"] < bi["turnaround_days"]
                            or bj["committed_quota_units"] > bi["committed_quota_units"]
                        )
                    ):
                        dominated = True
                        break
            bi["is_pareto_optimal"] = not dominated

        # Real Z3 Optimize selection over symbolic one-hot bid selector variables
        eligible_indices = [i for i, ok in enumerate(eligible_flags) if ok]
        winner_idx: int | None = None
        if eligible_indices:
            if HAS_Z3:
                opt = z3.Optimize()
                sel_vars = [z3.Bool(f"select_corridor_bid_{i}") for i in eligible_indices]
                total_cost_sym = z3.Real("winner_cost_metric")
                total_days_sym = z3.Int("winner_turnaround_days")
                total_quota_sym = z3.Int("winner_committed_quota")

                opt.add(z3.Sum([z3.If(sv, 1, 0) for sv in sel_vars]) == 1)
                opt.add(
                    total_cost_sym
                    == z3.Sum([z3.If(sv, _q(cost_fracs[i]), _q(Fraction(0))) for sv, i in zip(sel_vars, eligible_indices)])
                )
                opt.add(
                    total_days_sym
                    == z3.Sum([z3.If(sv, int(evaluated[i]["turnaround_days"]), 0) for sv, i in zip(sel_vars, eligible_indices)])
                )
                opt.add(
                    total_quota_sym
                    == z3.Sum([z3.If(sv, int(evaluated[i]["committed_quota_units"]), 0) for sv, i in zip(sel_vars, eligible_indices)])
                )
                opt.minimize(total_cost_sym)
                opt.minimize(total_days_sym)
                opt.maximize(total_quota_sym)
                if opt.check() == z3.sat:
                    m = opt.model()
                    for sv, i in zip(sel_vars, eligible_indices):
                        if z3.is_true(m.eval(sv, model_completion=True)):
                            winner_idx = i
                            break
            else:
                winner_idx = min(
                    eligible_indices,
                    key=lambda i: (
                        cost_fracs[i],
                        evaluated[i]["turnaround_days"],
                        -evaluated[i]["committed_quota_units"],
                    ),
                )

        if winner_idx is not None:
            evaluated[winner_idx]["z3_selected_winner"] = True

        evaluated.sort(
            key=lambda x: (
                not x["eligible"],
                not x["z3_selected_winner"],
                not x["is_pareto_optimal"],
                x["_metric_exact"],
                x["turnaround_days"],
                -x["committed_quota_units"],
            )
        )
        for item in evaluated:
            item.pop("_metric_exact", None)

        winner_obj = next((x for x in evaluated if x["z3_selected_winner"]), None)
        out = {
            "ok": True,
            "rfp_id": rfp_id,
            "cohort_name": rfp.get("cohort_name"),
            "finished_hts": rfp.get("finished_hts_formatted"),
            "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
            "evaluation_basis": "total_annual_landed_cost_usd" if has_volume else "net_effective_rate_bps",
            "aggregated_annual_import_usd": float(round(vol_usd, 2)) if has_volume and vol_usd is not None else None,
            "aggregated_annual_units": req_units or None,
            "bids_count": len(evaluated),
            "eligible_bids_count": len(eligible_indices),
            "pareto_optimal_count": sum(1 for x in evaluated if x["is_pareto_optimal"]),
            "z3_winning_bid": winner_obj,
            "ranked_bids": evaluated,
        }
        out["proof_sha256"] = _sha256_json(out)
        return out


# Convenience module-level wrappers for HTTP / MCP server wiring (exchange_server.py & mcp_and_cli.py)


def create_syndicate_rfp(
    *,
    cohort_name: str,
    finished_hts: str,
    component_hts_codes: Sequence[str] = (),
    member_cohorts: Sequence[Mapping[str, Any]] = (),
    sec_verified_ciks: Sequence[str] = (),
    aggregated_annual_import_usd: Any = None,
    aggregated_annual_units: int | None = None,
    reexport_share: Any = 0,
    target_jurisdictions: Sequence[str] = ("US_FTZ", "MX", "PL", "CA", "KR", "SG"),
    required_taa_compliant: bool = False,
    rfp_id: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Create a persistent Corridor Reverse-Auction RFP in SQLite."""
    ledger = CorridorReverseAuctionLedger(db_path=db_path)
    return ledger.create_rfp(
        cohort_name=cohort_name,
        finished_hts=finished_hts,
        component_hts_codes=component_hts_codes,
        member_cohorts=member_cohorts,
        sec_verified_ciks=sec_verified_ciks,
        aggregated_annual_import_usd=parse_optional_fraction(aggregated_annual_import_usd),
        aggregated_annual_units=aggregated_annual_units,
        reexport_share=to_fraction(reexport_share),
        target_jurisdictions=target_jurisdictions,
        required_taa_compliant=required_taa_compliant,
        rfp_id=rfp_id,
    )


def submit_corridor_bid(
    *,
    rfp_id: str,
    bidder_name: str,
    corridor_type: str,
    jurisdiction_iso2: str,
    effective_duty_rate_pct: Any,
    annual_fixed_fee_usd: Any = 0,
    handling_fee_per_unit_usd: Any = 0,
    turnaround_days: int = 14,
    committed_quota_units: int = 0,
    corridor_equity_or_rebate_bps: int = 0,
    taa_compliant: bool | None = None,
    ftz_zone_number: str = "",
    contact_email: str = "",
    notes: str = "",
    bid_id: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Submit a competing FTZ/Mexico/EU/allied corridor bid & immediately recompute Z3 Pareto ranking."""
    for pname, pval in (
        ("turnaround_days", turnaround_days),
        ("committed_quota_units", committed_quota_units),
        ("corridor_equity_or_rebate_bps", corridor_equity_or_rebate_bps),
    ):
        if isinstance(pval, bool):
            raise ValueError(f"{pname} must not be bool")
    ledger = CorridorReverseAuctionLedger(db_path=db_path)
    return ledger.submit_bid(
        rfp_id=rfp_id,
        bidder_name=bidder_name,
        corridor_type=corridor_type,
        jurisdiction_iso2=jurisdiction_iso2,
        effective_duty_rate_pct=to_fraction(effective_duty_rate_pct),
        annual_fixed_fee_usd=to_fraction(annual_fixed_fee_usd),
        handling_fee_per_unit_usd=to_fraction(handling_fee_per_unit_usd),
        turnaround_days=int(turnaround_days),
        committed_quota_units=int(committed_quota_units),
        corridor_equity_or_rebate_bps=int(corridor_equity_or_rebate_bps),
        taa_compliant=taa_compliant,
        ftz_zone_number=ftz_zone_number,
        contact_email=contact_email,
        notes=notes,
        bid_id=bid_id,
    )


def list_syndicate_auctions(
    *,
    status: str = "",
    limit: int = 50,
    include_ranked_bids: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """List open/all Global Tariff-Bleed Syndicate Reverse-Auction RFPs with Z3-ranked corridor bids."""
    ledger = CorridorReverseAuctionLedger(db_path=db_path)
    rfps = ledger.list_rfps(status=status, limit=limit, include_ranked_bids=include_ranked_bids)
    return {
        "ok": True,
        "engine": "Blade4_CorridorReverseAuctionSyndicate",
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        "auctions_count": len(rfps),
        "auctions": rfps,
        "db_path": str(ledger.db_path),
    }


def rank_corridor_bids_z3(
    rfp_id: str,
    *,
    annual_volume_usd_override: Any = None,
    annual_units_override: int | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run real Z3 Optimize & Pareto dominance ranking across all bids for an RFP."""
    if isinstance(annual_volume_usd_override, bool):
        raise ValueError("annual_volume_usd_override must not be bool")
    if annual_units_override is not None and (
        isinstance(annual_units_override, bool) or not isinstance(annual_units_override, int) or annual_units_override < 0
    ):
        raise ValueError("annual_units_override must be a non-negative integer")
    parsed_vol = to_fraction(annual_volume_usd_override) if annual_volume_usd_override is not None else None
    ledger = CorridorReverseAuctionLedger(db_path=db_path)
    return ledger.rank_bids_z3(
        rfp_id,
        annual_volume_usd_override=parsed_vol,
        annual_units_override=annual_units_override,
    )
