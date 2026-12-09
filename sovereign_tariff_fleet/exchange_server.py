"""Unified Public-HTTPS 4-Blade Exchange HTTP + Streamable MCP Server (v3.0.0).

Binds on `0.0.0.0` (configurable via `TARIFF_FLEET_HOST` / `--host`, never trapped in loopback
isolation), registers `https://tariff.fastmesh.dev` via FastMesh Wildcard Gateway without editing
Caddy/sing-box, and exposes JSON + CORS + Streamable HTTP MCP routes across all 4 blades:
  - Blade 0: `GET /health`, `GET /radar`, `GET|POST /api/xray`, `POST /mcp`
  - Blade 1: `GET /api/exchange/orderbook`, `POST /api/exchange/lots`, `POST /api/exchange/match`,
             `GET /api/exchange/liquidity?hts=...`, `GET /api/leaderboard/sec-refunds`,
             `GET /api/exchange/brokers`
  - Blade 2: `GET /api/govcon/rfi-packets?q=...`, `POST /api/govcon/rfi-draft`
  - Blade 3: `GET /api/cross-cit/catalysts?hts=...`
  - Blade 4: `GET /api/ftz/zones`, `POST /api/ftz/inverted-tariff`,
             `GET|POST /api/ftz/auctions`, `POST /api/ftz/bids`
  - Clearing: `GET /api/clearing/catalog`, `POST /api/clearing/intake`
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .dossier_and_clearing import run_live_tariff_xray
from .drawback_exchange import (
    DrawbackExchange,
    fetch_cbp_licensed_brokers,
    fetch_hts_bilateral_liquidity,
    scan_sec_drawback_leaderboard,
)
from .ftz_syndicate import (
    CorridorReverseAuctionLedger,
    create_syndicate_rfp,
    discover_live_ftz_inverted_tariff,
    fetch_us_ftz_grantee_directory,
    list_syndicate_auctions,
    submit_corridor_bid,
)
from .govcon_spec_capture import (
    draft_co_rfi_response,
    run_govcon_rfi_capture_pipeline,
)
from .loper_bright_alpha import get_cross_cit_catalysts
from .mcp_and_cli import (
    MCP_INSTRUCTIONS,
    SERVER_VERSION,
    TOOLS,
    _parse_export_lots,
    _parse_import_lots,
    _parse_origin_scenario,
    handle_tool_call,
)
from .models import parse_optional_fraction
from .outreach_and_clearing import (
    ClearingIntakeLedger,
    PUBLIC_EXCHANGE_DEFAULT_URL,
    get_clearing_catalog,
    probe_clearing_rails_status,
    process_clearing_intake,
    register_public_exchange_route,
)
from .z3_core import HAS_Z3

DEFAULT_STATE_DIR = Path.home() / ".sovereign-tariff-fleet"
DEFAULT_BIND_HOST = "0.0.0.0"
DEFAULT_BIND_PORT = 18896
MAX_BODY_BYTES = 1_048_576
DEFAULT_FRESH_TTL_SEC = 1200.0
DEFAULT_STALE_TTL_SEC = 86400.0
UPSTREAM_HTTP_TIMEOUT_SEC = 8.0


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _TTLCache:
    """Thread-safe bounded stale-while-revalidate cache protecting .gov feeds & public HTTPS latency."""

    def __init__(self, max_entries: int = 128) -> None:
        self._max_entries = max(8, int(max_entries))
        self._lock = threading.Lock()
        # key -> (fresh_until_mono, stale_until_mono, value)
        self._store: dict[str, tuple[float, float, Any]] = {}
        self._refreshing: set[str] = set()

    def _put(self, key: str, val: Any, fresh_ttl_sec: float, stale_ttl_sec: float) -> None:
        should_cache = not (isinstance(val, dict) and val.get("ok") is False)
        if not should_cache or fresh_ttl_sec <= 0:
            return
        now = time.monotonic()
        stale_span = max(fresh_ttl_sec, float(stale_ttl_sec))
        with self._lock:
            if len(self._store) >= self._max_entries and key not in self._store:
                oldest_key = min(self._store.items(), key=lambda kv: kv[1][0])[0]
                self._store.pop(oldest_key, None)
            self._store[key] = (now + fresh_ttl_sec, now + stale_span, val)

    def _spawn_refresh(
        self,
        key: str,
        fresh_ttl_sec: float,
        stale_ttl_sec: float,
        fn: Callable[[], Any],
    ) -> None:
        with self._lock:
            if key in self._refreshing:
                return
            self._refreshing.add(key)

        def _worker() -> None:
            try:
                val = fn()
                self._put(key, val, fresh_ttl_sec, stale_ttl_sec)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._refreshing.discard(key)

        threading.Thread(target=_worker, daemon=True).start()

    def get_or_compute(
        self,
        key: str,
        ttl_sec: float,
        fn: Callable[[], Any],
        *,
        bypass: bool = False,
        stale_ttl_sec: float = DEFAULT_STALE_TTL_SEC,
    ) -> Any:
        now = time.monotonic()
        if not bypass and ttl_sec > 0:
            with self._lock:
                entry = self._store.get(key)
            if entry is not None:
                fresh_until, stale_until, cached_val = entry
                if now < fresh_until:
                    return cached_val
                if now < stale_until:
                    self._spawn_refresh(key, ttl_sec, stale_ttl_sec, fn)
                    return cached_val
        val = fn()
        self._put(key, val, ttl_sec, stale_ttl_sec)
        return val

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._refreshing.clear()


def _parse_bool_flag(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        if raw in (0, 1):
            return bool(raw)
        raise ValueError(f"invalid boolean integer: {raw!r}")
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off", ""):
        return False
    raise ValueError(f"invalid boolean value: {raw!r}")


def _parse_int_bounded(raw: Any, default: int, lo: int, hi: int) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if isinstance(raw, bool):
        raise ValueError("boolean is not a valid integer parameter")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid integer parameter: {raw!r}") from exc
    return max(lo, min(hi, val))


def _parse_strict_int(
    raw: Any,
    field_name: str,
    *,
    default: int | None = None,
    lo: int | None = None,
    hi: int | None = None,
) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must not be boolean")
    if isinstance(raw, float) and not raw.is_integer():
        raise ValueError(f"{field_name} must be an integer")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer") from exc
    if lo is not None and val < lo:
        raise ValueError(f"{field_name} must be >= {lo}, got {val}")
    if hi is not None and val > hi:
        raise ValueError(f"{field_name} must be <= {hi}, got {val}")
    return val


def _normalize_lot_payload(body: dict[str, Any]) -> dict[str, Any]:
    out = dict(body)
    if "qty_units" in out and "available_qty" not in out and "qty" not in out:
        out["available_qty"] = out["qty_units"]
        out["qty"] = out["qty_units"]
    return out


def _normalize_clearing_payload(body: dict[str, Any]) -> dict[str, Any]:
    out = dict(body)
    if "track" in out and not out.get("intake_type"):
        track_raw = str(out["track"]).strip().lower()
        track_aliases = {
            "drawback_broker_referral": "broker_drawback_referral",
            "loper_bright_counsel": "loper_bright_counsel_intake",
            "ftz_syndicate_operator": "ftz_corridor_rfp_intake",
        }
        out["intake_type"] = track_aliases.get(track_raw, track_raw)
    if "organization" in out and not out.get("counterparty_name"):
        out["counterparty_name"] = out["organization"]
    if "contact_email" in out and not out.get("counterparty_email"):
        out["counterparty_email"] = out["contact_email"]
    if "reference_code" in out and not out.get("solicitation_or_ref"):
        out["solicitation_or_ref"] = out["reference_code"]
    return out


def warm_exchange_cache(cache: _TTLCache, state_dir: Path) -> None:
    """Background warmer pre-populating hot 4-blade GET routes so public HTTPS stays fast without 504s."""
    sdir = Path(state_dir).expanduser().resolve()
    sdir.mkdir(parents=True, exist_ok=True)
    jobs: list[tuple[str, float, Callable[[], Any]]] = [
        (
            "ftz_zones:::265",
            1800.0,
            lambda: fetch_us_ftz_grantee_directory(limit=265, cache_dir=sdir / "ftz_cache", timeout=15.0),
        ),
        (
            "ftz_zones:TX::265",
            1800.0,
            lambda: fetch_us_ftz_grantee_directory(state="TX", limit=265, cache_dir=sdir / "ftz_cache", timeout=15.0),
        ),
        (
            "xray:8507.60:MX:inverter OR converter OR sensor OR router",
            DEFAULT_FRESH_TTL_SEC,
            lambda: run_live_tariff_xray(
                hts_or_keyword="8507.60",
                sam_query="inverter OR converter OR sensor OR router",
                proposed_origin_iso2="MX",
                timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
            ),
        ),
        (
            "xray:8541.43:MX:inverter OR converter OR sensor OR router",
            DEFAULT_FRESH_TTL_SEC,
            lambda: run_live_tariff_xray(
                hts_or_keyword="8541.43",
                sam_query="inverter OR converter OR sensor OR router",
                proposed_origin_iso2="MX",
                timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
            ),
        ),
        (
            "liq:8507.60:",
            DEFAULT_FRESH_TTL_SEC,
            lambda: fetch_hts_bilateral_liquidity("8507.60", include_usitc=True, timeout=12.0),
        ),
        (
            "liq:8541.43:",
            DEFAULT_FRESH_TTL_SEC,
            lambda: fetch_hts_bilateral_liquidity("8541.43", include_usitc=True, timeout=12.0),
        ),
        (
            "sec_lb:30:25:6",
            1800.0,
            lambda: scan_sec_drawback_leaderboard(limit=30, enrich_xbrl_count=25, fetch_excerpts_count=6, timeout=12.0),
        ),
        (
            "govcon:inverter OR battery OR sensor:MX:3:False",
            DEFAULT_FRESH_TTL_SEC,
            lambda: run_govcon_rfi_capture_pipeline(
                query="inverter OR battery OR sensor",
                max_packets=3,
                proposed_origin_iso2="MX",
                download_attachments=False,
                timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
            ),
        ),
        (
            "govcon:inverter:MX:2:False",
            DEFAULT_FRESH_TTL_SEC,
            lambda: run_govcon_rfi_capture_pipeline(
                query="inverter",
                max_packets=2,
                proposed_origin_iso2="MX",
                download_attachments=False,
                timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
            ),
        ),
        (
            "cross_cit:8507.60::1:3",
            DEFAULT_FRESH_TTL_SEC,
            lambda: get_cross_cit_catalysts(
                "8507.60",
                query="",
                is_public=1,
                max_bulletins=3,
                cache_dir=sdir / "cross_cit_cache",
                timeout=12.0,
            ),
        ),
    ]
    for key, ttl, fn in jobs:
        try:
            cache.get_or_compute(key, ttl, fn)
        except Exception:
            continue


_REPO_ROOT = Path(__file__).resolve().parent.parent
_PORTAL_DOC_CANDIDATES: tuple[Path, ...] = (
    _REPO_ROOT / "docs" / "index.html",
    Path.cwd() / "docs" / "index.html",
)

_PORTAL_FALLBACK_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sovereign Tariff Fleet — USITC Ch.99, 1313(j)(2) Drawback &amp; Trade Intelligence API</title>
<style>
:root{--bg:#0b1120;--panel:#111a2e;--border:#1f2e4d;--text:#e5ecf6;--muted:#93a4be;--accent:#38bdf8;--ok:#34d399;--warn:#f59e0b}
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);line-height:1.55}
.wrap{max-width:1080px;margin:0 auto;padding:28px 20px 64px}
header{border-bottom:1px solid var(--border);padding-bottom:20px;margin-bottom:24px}
h1{margin:0 0 8px;font-size:1.75rem;letter-spacing:-0.02em}
.sub{color:var(--muted);margin:0 0 14px;font-size:0.98rem}
.badges{display:flex;flex-wrap:wrap;gap:8px}
.badge{background:#16233d;border:1px solid var(--border);color:var(--accent);padding:4px 10px;border-radius:999px;font-size:0.78rem;font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px;margin:18px 0 26px}
.card{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:16px}
.card h2{margin:0 0 6px;font-size:1.02rem;color:#fff}
.card p{margin:0;font-size:0.88rem;color:var(--muted)}
.box{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:18px;margin-bottom:18px}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
input,select,button{font:inherit;border-radius:7px;border:1px solid var(--border);padding:9px 12px;background:#0d1527;color:var(--text)}
button{background:var(--accent);color:#061224;font-weight:700;border:none;cursor:pointer}
button:hover{opacity:0.92}
pre{background:#070c17;border:1px solid var(--border);border-radius:8px;padding:12px;overflow:auto;font-size:0.82rem;max-height:360px;color:#cde3ff}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.meta{font-size:0.83rem;color:var(--muted);margin-top:10px}
code{background:#16233d;padding:2px 6px;border-radius:4px;font-size:0.85em}
</style>
</head>
<body>
<div class="wrap">
<header>
  <h1>Sovereign Tariff Fleet &mdash; US Customs, Drawback &amp; Trade Compliance Engine</h1>
  <p class="sub">Deterministic Z3 SMT/Optimize statutory verification over live USITC HTSUS Chapter 99 Notes, US Census bilateral trade flows, SEC EDGAR XBRL filings, SAM.gov &amp; EU TED procurement notices, CBP Customs Bulletins, US CIT opinions, and the US FTZ Board directory. Zero fabricated estimates.</p>
  <div class="badges">
    <span class="badge">Live API v3.0.0</span>
    <span class="badge">Z3 SMT / Optimize</span>
    <span class="badge">2026HTSRev24 Ch.99 Notes</span>
    <span class="badge">19 U.S.C. &sect; 1313(j)(2)</span>
    <span class="badge">Streamable HTTP MCP (/mcp)</span>
  </div>
</header>

<section class="grid">
  <div class="card"><h2>1. 1313(j)(2) Drawback Exchange</h2><p>Cross-entity 8-digit HTS substitution matching (99% lesser-of-two cap, USMCA 1313(j)(4) &amp; Sec.232 bars) paired with live US Census bilateral liquidity and CBP licensed brokers.</p></div>
  <div class="card"><h2>2. GovCon TAA &amp; RFI Intelligence</h2><p>Live SAM.gov Sources Sought / Presolicitation SOW parsing, USASpending incumbent benchmarks, and active SDVOSB/HUBZone prime teaming discovery.</p></div>
  <div class="card"><h2>3. CBP Bulletin &amp; US CIT Catalysts</h2><p>Live 19 U.S.C. &sect; 1625(c) 60-day revocation tracking, 28 U.S.C. &sect; 1581(i) US CIT slip opinions, Federal Register rules, and SEC EDGAR tariff disclosures.</p></div>
  <div class="card"><h2>4. US FTZ &amp; Trade-Corridor Z3</h2><p>Live ITA OFIS directory (261 active US FTZs), 19 CFR &sect; 146.65 NPF vs PF inverted-tariff verification, and multi-jurisdiction corridor comparison.</p></div>
</section>

<section class="box">
  <h2 style="margin-top:0">Live USITC Ch.99 &amp; Drawback X-Ray</h2>
  <div class="row">
    <label for="hts">HTS Code:</label>
    <input id="hts" value="8507.60" aria-label="HTS Code">
    <label for="hub">Target Hub:</label>
    <select id="hub" aria-label="Target Hub">
      <option value="MX">MX (USMCA)</option>
      <option value="CA">CA (USMCA)</option>
      <option value="KR">KR (KORUS)</option>
      <option value="SG">SG (USSFTA)</option>
      <option value="PL">PL (EU)</option>
    </select>
    <button id="runBtn" type="button">Run Live Z3 X-Ray</button>
    <button id="liqBtn" type="button" style="background:#1e293b;color:#e5ecf6;border:1px solid #334155">Census Bilateral Pool</button>
    <button id="secBtn" type="button" style="background:#1e293b;color:#e5ecf6;border:1px solid #334155">SEC Tariff Leaderboard</button>
  </div>
  <pre id="out">Select an HTS code (e.g. 8507.60, 8541.43, 8708.29, 8471.50) and click "Run Live Z3 X-Ray" to query live official .gov APIs.</pre>
  <p class="meta">All calculations strictly omit fabricated dollar totals when client CBP Form 7501 entry lots or factory BOM quotes are not supplied.</p>
</section>

<section class="box">
  <h2 style="margin-top:0">API &amp; Model Context Protocol (MCP) Endpoints</h2>
  <ul>
    <li><strong>JSON API Index</strong>: <a href="/api"><code>GET /api</code></a> &middot; <a href="/health"><code>GET /health</code></a></li>
    <li><strong>Live X-Ray &amp; Liquidity</strong>: <a href="/api/xray?hts=8507.60"><code>GET /api/xray?hts=8507.60</code></a> &middot; <a href="/api/exchange/liquidity?hts=8507.60"><code>GET /api/exchange/liquidity?hts=8507.60</code></a></li>
    <li><strong>SEC, GovCon, CIT &amp; FTZ</strong>: <a href="/api/leaderboard/sec-refunds"><code>/api/leaderboard/sec-refunds</code></a> &middot; <a href="/api/govcon/rfi-packets?q=inverter"><code>/api/govcon/rfi-packets</code></a> &middot; <a href="/api/cross-cit/catalysts?hts=8507.60"><code>/api/cross-cit/catalysts</code></a> &middot; <a href="/api/ftz/zones?state=TX"><code>/api/ftz/zones</code></a></li>
    <li><strong>Streamable HTTP MCP</strong>: <code>POST https://tariff.fastmesh.dev/mcp</code> (11 annotated tools, Official MCP Registry <code>io.github.pjrpjr/sovereign-tariff-fleet</code>)</li>
  </ul>
  <p class="meta">Open-source MIT codebase: <a href="https://github.com/pjrpjr/sovereign-tariff-fleet">github.com/pjrpjr/sovereign-tariff-fleet</a> &middot; Trade compliance desk: <a href="mailto:tariff@desk.fastmesh.dev">tariff@desk.fastmesh.dev</a></p>
</section>
</div>
<script>
const out = document.getElementById("out");
async function query(url){
  out.textContent = "Querying live official endpoints: " + url + " ...";
  try{
    const r = await fetch(url, {headers:{"Accept":"application/json"}});
    const d = await r.json();
    out.textContent = JSON.stringify(d, null, 2).slice(0, 12000);
  }catch(e){ out.textContent = "Request failed: " + e; }
}
document.getElementById("runBtn").onclick = () => {
  const hts = encodeURIComponent(document.getElementById("hts").value.trim() || "8507.60");
  const hub = encodeURIComponent(document.getElementById("hub").value);
  query("/api/xray?hts=" + hts + "&hub=" + hub);
};
document.getElementById("liqBtn").onclick = () => {
  const hts = encodeURIComponent(document.getElementById("hts").value.trim() || "8507.60");
  query("/api/exchange/liquidity?hts=" + hts);
};
document.getElementById("secBtn").onclick = () => query("/api/leaderboard/sec-refunds?limit=15");
</script>
</body>
</html>
"""


def _contains_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _load_english_portal_html() -> str:
    """Serve repo docs/index.html when cleanly English; otherwise serve built-in English portal."""
    for candidate in _PORTAL_DOC_CANDIDATES:
        if candidate.is_file():
            try:
                raw = candidate.read_text(encoding="utf-8")
            except OSError:
                continue
            head_slice = raw[:600].lower()
            if 'lang="zh' in head_slice or "lang='zh" in head_slice or _contains_cjk(raw):
                continue
            if "<html" in raw.lower() and "</html>" in raw.lower():
                return raw
    return _PORTAL_FALLBACK_HTML


class ExchangeHTTPHandler(BaseHTTPRequestHandler):
    """Unified 4-Blade REST + CORS + Streamable HTTP MCP request handler."""

    state_dir: Path = DEFAULT_STATE_DIR
    cache: _TTLCache = _TTLCache(max_entries=128)
    public_url: str = os.environ.get("TARIFF_FLEET_PUBLIC_URL", PUBLIC_EXCHANGE_DEFAULT_URL)
    started_at_utc: str = _utc_now()

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _state_dir(self) -> Path:
        sdir = Path(self.state_dir).expanduser().resolve()
        sdir.mkdir(parents=True, exist_ok=True)
        return sdir

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-Requested-With, Accept, Mcp-Session-Id",
        )
        self.send_header("Access-Control-Max-Age", "86400")

    def _send_json(self, code: int, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        try:
            self.send_response(code)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Sovereign-Fleet-Version", SERVER_VERSION)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _send_html(self, code: int, html_text: str) -> None:
        body = html_text.encode("utf-8")
        try:
            self.send_response(code)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            self.send_header("X-Sovereign-Fleet-Version", SERVER_VERSION)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _root_discovery_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "crossborder-tariff-sovereignty-fleet",
            "version": SERVER_VERSION,
            "public_url": self.public_url,
            "portal_url": "https://pjrpjr.github.io/sovereign-tariff-fleet/",
            "mcp_endpoint": f"{self.public_url}/mcp",
            "routes": [
                "GET /",
                "GET /api",
                "GET /health",
                "GET /radar",
                "GET|POST /api/xray",
                "GET /api/exchange/orderbook",
                "POST /api/exchange/lots",
                "POST /api/exchange/match",
                "GET /api/exchange/liquidity?hts=8507.60",
                "GET /api/leaderboard/sec-refunds",
                "GET /api/exchange/brokers",
                "GET /api/govcon/rfi-packets?q=inverter",
                "POST /api/govcon/rfi-draft",
                "GET /api/cross-cit/catalysts?hts=8507.60",
                "GET /api/ftz/zones",
                "POST /api/ftz/inverted-tariff",
                "GET|POST /api/ftz/auctions",
                "POST /api/ftz/bids",
                "GET /api/clearing/catalog",
                "POST /api/clearing/intake",
                "POST /mcp",
            ],
        }

    def _read_json_body(self) -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
        raw_cl = self.headers.get("Content-Length")
        try:
            ln = int(raw_cl) if raw_cl is not None else 0
        except ValueError:
            return None, (400, {"ok": False, "error": "invalid_content_length"})
        if ln < 0 or ln > MAX_BODY_BYTES:
            return None, (413, {"ok": False, "error": "payload_too_large"})
        raw = self.rfile.read(ln) if ln > 0 else b"{}"
        if not raw.strip():
            return {}, None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, (400, {"ok": False, "error": f"parse_error:{exc}"})
        if not isinstance(parsed, dict):
            return None, (400, {"ok": False, "error": "json_object_required"})
        return parsed, None

    def _build_health_payload(self) -> dict[str, Any]:
        sdir = self._state_dir()
        daemon_state: dict[str, Any] = {}
        daemon_fp = sdir / "daemon_status.json"
        if daemon_fp.is_file():
            try:
                daemon_state = json.loads(daemon_fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                daemon_state = {}

        ex = DrawbackExchange(sdir / "drawback_exchange.sqlite3")
        ob = ex.get_orderbook()
        au_ledger = CorridorReverseAuctionLedger(sdir / "ftz_auctions.sqlite3")
        rfps = au_ledger.list_rfps(limit=50)
        clr_ledger = ClearingIntakeLedger(sdir / "clearing_intakes.sqlite3")
        clr_stats = clr_ledger.summary_stats()
        rails = probe_clearing_rails_status()

        return {
            "ok": True,
            "service": "crossborder-tariff-sovereignty-fleet",
            "version": SERVER_VERSION,
            "schema_version": "sovereign-tariff-exchange/3.0",
            "public_url": self.public_url,
            "portal_url": "https://pjrpjr.github.io/sovereign-tariff-fleet/",
            "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
            "started_at_utc": self.started_at_utc,
            "checked_at_utc": _utc_now(),
            "updated_at_utc": daemon_state.get("updated_at_utc") or _utc_now(),
            "active_hts_target": daemon_state.get("active_hts_target"),
            "live_sources_status": daemon_state.get("live_sources_status") or {},
            "blades": {
                "blade1_drawback_exchange": {
                    "status": "online",
                    "open_import_lots": ob.get("open_import_lots_count", 0),
                    "open_export_lots": ob.get("open_export_lots_count", 0),
                    "settled_matches": ob.get("settled_matches_count", 0),
                    "hts8_books": len(ob.get("hts8_depth") or []),
                },
                "blade2_govcon_rfi": {
                    "status": "online",
                    "endpoints": ["/api/govcon/rfi-packets", "/api/govcon/rfi-draft"],
                },
                "blade3_loper_bright_cit": {
                    "status": "online",
                    "endpoints": ["/api/cross-cit/catalysts"],
                },
                "blade4_ftz_syndicate": {
                    "status": "online",
                    "rfps_count": len(rfps),
                    "endpoints": ["/api/ftz/zones", "/api/ftz/inverted-tariff", "/api/ftz/auctions", "/api/ftz/bids"],
                },
            },
            "clearing": {
                "intakes_recorded": clr_stats.get("total_intakes", 0),
                "emails_dispatched": clr_stats.get("emails_dispatched", 0),
                "rails": rails,
            },
            "mcp_tools_count": len(TOOLS),
        }

    def do_OPTIONS(self) -> None:
        try:
            self.send_response(204)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=False).items() if v}
        sdir = self._state_dir()

        try:
            fresh = _parse_bool_flag(qs.get("fresh"), False)

            if path in ("/api", "/api/info"):
                self._send_json(200, self._root_discovery_payload())
                return

            if path == "/":
                accept = str(self.headers.get("Accept") or "").lower()
                wants_json = (
                    qs.get("format", "").lower() == "json"
                    or ("application/json" in accept and "text/html" not in accept)
                )
                if wants_json:
                    self._send_json(200, self._root_discovery_payload())
                else:
                    self._send_html(200, _load_english_portal_html())
                return

            if path == "/health":
                self._send_json(200, self._build_health_payload())
                return

            if path == "/radar":
                fp = sdir / "latest_radar_packet.json"
                if fp.is_file():
                    self._send_json(200, json.loads(fp.read_text(encoding="utf-8")))
                else:
                    self._send_json(200, {"ok": False, "status": "initializing"})
                return

            if path == "/api/xray":
                hts = qs.get("hts") or qs.get("hts_or_keyword") or "8507.60"
                hub = qs.get("hub") or qs.get("proposed_origin_iso2") or "MX"
                sam_q = qs.get("sam_query") or "inverter OR converter OR sensor OR router"
                res = self.cache.get_or_compute(
                    f"xray:{hts}:{hub}:{sam_q}",
                    DEFAULT_FRESH_TTL_SEC,
                    lambda: run_live_tariff_xray(
                        hts_or_keyword=hts,
                        sam_query=sam_q,
                        proposed_origin_iso2=hub,
                        timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
                    ),
                    bypass=fresh,
                )
                self._send_json(200, res)
                return

            if path == "/api/exchange/orderbook":
                ex = DrawbackExchange(sdir / "drawback_exchange.sqlite3")
                hts8 = qs.get("hts") or qs.get("hts8")
                inc_closed = _parse_bool_flag(qs.get("include_closed"), False)
                self._send_json(200, ex.get_orderbook(hts8=hts8, include_closed=inc_closed))
                return

            if path == "/api/exchange/liquidity":
                hts = qs.get("hts") or qs.get("hts_code") or "8507.60"
                period = qs.get("period")
                res = self.cache.get_or_compute(
                    f"liq:{hts}:{period or ''}",
                    DEFAULT_FRESH_TTL_SEC,
                    lambda: fetch_hts_bilateral_liquidity(
                        hts,
                        period=period,
                        include_usitc=True,
                        timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
                    ),
                    bypass=fresh,
                )
                self._send_json(200, res)
                return

            if path == "/api/leaderboard/sec-refunds":
                limit = _parse_int_bounded(qs.get("limit"), 30, 5, 60)
                enrich_n = _parse_int_bounded(qs.get("enrich_xbrl_count"), 25, 1, 40)
                excerpts_n = _parse_int_bounded(qs.get("fetch_excerpts_count"), 6, 0, 15)
                res = self.cache.get_or_compute(
                    f"sec_lb:{limit}:{enrich_n}:{excerpts_n}",
                    1800.0,
                    lambda: scan_sec_drawback_leaderboard(
                        limit=limit,
                        enrich_xbrl_count=enrich_n,
                        fetch_excerpts_count=excerpts_n,
                        timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
                    ),
                    bypass=fresh,
                )
                self._send_json(200, res)
                return

            if path == "/api/exchange/brokers":
                state = qs.get("state") or None
                city = qs.get("city") or None
                q = qs.get("q") or None
                limit = _parse_int_bounded(qs.get("limit"), 30, 1, 100)
                res = self.cache.get_or_compute(
                    f"brokers:{state}:{city}:{q}:{limit}",
                    1800.0,
                    lambda: fetch_cbp_licensed_brokers(
                        state=state,
                        city=city,
                        query=q,
                        limit=limit,
                        timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
                    ),
                    bypass=fresh,
                )
                self._send_json(200, res)
                return

            if path == "/api/govcon/rfi-packets":
                q = qs.get("q") or qs.get("query") or "inverter OR battery OR sensor"
                hub = qs.get("hub") or qs.get("proposed_origin_iso2") or "MX"
                max_p = _parse_int_bounded(qs.get("max_packets"), 3, 1, 8)
                dl_att = _parse_bool_flag(qs.get("download_attachments"), False)
                res = self.cache.get_or_compute(
                    f"govcon:{q}:{hub}:{max_p}:{dl_att}",
                    DEFAULT_FRESH_TTL_SEC,
                    lambda: run_govcon_rfi_capture_pipeline(
                        query=q,
                        max_packets=max_p,
                        proposed_origin_iso2=hub,
                        download_attachments=dl_att,
                        timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
                    ),
                    bypass=fresh,
                )
                self._send_json(200, res)
                return

            if path == "/api/cross-cit/catalysts":
                hts = qs.get("hts") or qs.get("hts_code") or "8507.60"
                q = qs.get("q") or qs.get("query") or ""
                is_pub = _parse_int_bounded(qs.get("is_public"), 1, 0, 1)
                max_b = _parse_int_bounded(qs.get("max_bulletins"), 3, 1, 8)
                res = self.cache.get_or_compute(
                    f"cross_cit:{hts}:{q}:{is_pub}:{max_b}",
                    DEFAULT_FRESH_TTL_SEC,
                    lambda: get_cross_cit_catalysts(
                        hts,
                        query=q,
                        is_public=is_pub,
                        max_bulletins=max_b,
                        cache_dir=sdir / "cross_cit_cache",
                        timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
                    ),
                    bypass=fresh,
                )
                self._send_json(200, res)
                return

            if path == "/api/ftz/zones":
                state = qs.get("state") or ""
                port_q = qs.get("port") or qs.get("port_query") or ""
                q = qs.get("q") or qs.get("query") or ""
                limit = _parse_int_bounded(qs.get("limit"), 265, 1, 350)
                res = self.cache.get_or_compute(
                    f"ftz_zones:{state}:{port_q}:{q}:{limit}",
                    1800.0,
                    lambda: fetch_us_ftz_grantee_directory(
                        state=state,
                        port_query=port_q,
                        query=q,
                        limit=limit,
                        cache_dir=sdir / "ftz_cache",
                        timeout=12.0,
                    ),
                    bypass=fresh,
                )
                self._send_json(200, res)
                return

            if path == "/api/ftz/auctions":
                status_filter = qs.get("status") or ""
                limit = _parse_int_bounded(qs.get("limit"), 50, 1, 200)
                res = list_syndicate_auctions(
                    status=status_filter,
                    limit=limit,
                    include_ranked_bids=True,
                    db_path=sdir / "ftz_auctions.sqlite3",
                )
                self._send_json(200, res)
                return

            if path == "/api/clearing/catalog":
                self._send_json(200, get_clearing_catalog())
                return

            self._send_json(404, {"ok": False, "error": f"not_found:{path}"})
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": f"bad_request:{exc}"})
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": f"internal_error:{exc}"})

    def _handle_mcp_post(self) -> None:
        raw_cl = self.headers.get("Content-Length")
        try:
            ln = int(raw_cl) if raw_cl is not None else 0
        except ValueError:
            self._send_json(
                400,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid_content_length"}},
            )
            return
        if ln < 0 or ln > MAX_BODY_BYTES:
            self._send_json(
                413,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "payload_too_large"}},
            )
            return
        raw = self.rfile.read(ln) if ln > 0 else b"{}"
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(
                400,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse_error:{exc}"}},
            )
            return
        if not isinstance(msg, dict):
            self._send_json(
                400,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid_request"}},
            )
            return

        req_id = msg.get("id")
        method = msg.get("method")
        if method == "notifications/initialized":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}})
            return
        if method == "ping":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}})
            return
        if method == "initialize":
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "sovereign-tariff-fleet", "version": SERVER_VERSION},
                        "instructions": MCP_INSTRUCTIONS,
                    },
                },
            )
            return
        if method == "tools/list":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            return
        if method == "tools/call":
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            tname = str(params.get("name") or "")
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                res = handle_tool_call(tname, targs, state_dir=self._state_dir())
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, default=str)}]
                        },
                    },
                )
            except Exception as exc:
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]},
                    },
                )
            return

        self._send_json(
            404,
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
        )

    def do_POST(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/mcp":
            self._handle_mcp_post()
            return

        body, err = self._read_json_body()
        if err is not None:
            self._send_json(err[0], err[1])
            return
        assert body is not None
        sdir = self._state_dir()

        try:
            if path == "/api/xray":
                imps = _parse_import_lots(body["imports"]) if body.get("imports") else None
                exps = _parse_export_lots(body["exports"]) if body.get("exports") else None
                sc = _parse_origin_scenario(body["origin_scenario"]) if isinstance(body.get("origin_scenario"), dict) else None
                res = run_live_tariff_xray(
                    hts_or_keyword=str(body.get("hts_or_keyword") or body.get("hts") or "8507.60"),
                    sam_query=str(body.get("sam_query") or "inverter OR converter OR sensor OR router"),
                    proposed_origin_iso2=str(body.get("proposed_origin_iso2") or body.get("hub") or "MX"),
                    import_lots=imps,
                    export_lots=exps,
                    origin_scenario=sc,
                    incumbent_unit_benchmark_usd=parse_optional_fraction(body.get("incumbent_unit_benchmark_usd")),
                    landed_unit_cost_usd=parse_optional_fraction(body.get("landed_unit_cost_usd")),
                    annual_imported_cogs_usd=parse_optional_fraction(body.get("annual_imported_cogs_usd")),
                    compose_bazaar=_parse_bool_flag(body.get("compose_bazaar"), False),
                    timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
                )
                self._send_json(200, res)
                return

            if path == "/api/exchange/lots":
                ex = DrawbackExchange(sdir / "drawback_exchange.sqlite3")
                res = ex.submit_lot(_normalize_lot_payload(body))
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/exchange/match":
                ex = DrawbackExchange(sdir / "drawback_exchange.sqlite3")
                hts_arg = body.get("hts8") or body.get("hts_code") or body.get("hts")
                fee_bps = _parse_strict_int(body.get("contingency_fee_bps"), "contingency_fee_bps", default=2000, lo=0, hi=5000)
                imp_bps = _parse_strict_int(body.get("importer_net_split_bps"), "importer_net_split_bps", default=6000, lo=0, hi=10000)
                assert fee_bps is not None and imp_bps is not None
                res = ex.match_orderbook(
                    hts8=str(hts_arg) if hts_arg else None,
                    commit=_parse_bool_flag(body.get("commit"), False),
                    contingency_fee_bps=fee_bps,
                    importer_net_split_bps=imp_bps,
                    include_broker_referrals=_parse_bool_flag(body.get("include_broker_referrals"), False),
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/govcon/rfi-draft":
                est_qty = _parse_strict_int(body.get("estimated_quantity"), "estimated_quantity", default=None, lo=1, hi=100_000_000)
                margin_bps = _parse_strict_int(body.get("target_margin_floor_bps"), "target_margin_floor_bps", default=1800, lo=0, hi=100_000)
                undercut_bps = _parse_strict_int(body.get("undercut_floor_bps"), "undercut_floor_bps", default=1200, lo=0, hi=9999)
                prime_bps = _parse_strict_int(body.get("prime_pass_through_fee_bps"), "prime_pass_through_fee_bps", default=None, lo=0, hi=4999)
                assert margin_bps is not None and undercut_bps is not None
                res = draft_co_rfi_response(
                    notice_id=str(body.get("notice_id") or ""),
                    solicitation_payload=body.get("solicitation_payload") if isinstance(body.get("solicitation_payload"), dict) else None,
                    hts_code=str(body.get("hts_code") or body.get("hts") or ""),
                    proposed_origin_iso2=str(body.get("proposed_origin_iso2") or body.get("hub") or "MX"),
                    incumbent_benchmark_unit_usd=body.get("incumbent_benchmark_unit_usd"),
                    our_landed_taa_unit_usd=body.get("our_landed_taa_unit_usd"),
                    estimated_quantity=est_qty,
                    target_margin_floor_bps=margin_bps,
                    undercut_floor_bps=undercut_bps,
                    prime_pass_through_fee_bps=prime_bps,
                    download_attachments=_parse_bool_flag(body.get("download_attachments"), False),
                    sender_org_name=str(body.get("sender_org_name") or ""),
                    sender_contact_name=str(body.get("sender_contact_name") or ""),
                    sender_contact_email=str(body.get("sender_contact_email") or ""),
                    timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/ftz/inverted-tariff":
                fin_hts = str(body.get("finished_hts") or body.get("finished_hts_code") or "").strip()
                specs = body.get("component_specs")
                if not specs and isinstance(body.get("component_hts_list"), list):
                    specs = [
                        {"hts_code": str(h).strip(), "origin_iso2": str(body.get("default_origin_iso2") or "CN")}
                        for h in body["component_hts_list"]
                        if str(h).strip()
                    ]
                if not fin_hts or not isinstance(specs, list) or not specs:
                    self._send_json(400, {"ok": False, "error": "finished_hts_and_component_specs_required"})
                    return
                reexp = parse_optional_fraction(body.get("reexport_share")) or Fraction(0)
                fixed_cost = parse_optional_fraction(body.get("zone_annual_fixed_cost_usd")) or Fraction(0)
                ann_units = _parse_strict_int(body.get("annual_units"), "annual_units", default=0, lo=0, hi=1_000_000_000)
                assert ann_units is not None
                res = discover_live_ftz_inverted_tariff(
                    finished_hts=fin_hts,
                    component_specs=specs,
                    reexport_share=reexp,
                    annual_units=ann_units,
                    zone_annual_fixed_cost_usd=fixed_cost,
                    zone_id=str(body.get("zone_id") or "US_FTZ_LIVE"),
                    preferred_state=str(body.get("preferred_state") or ""),
                    port_query=str(body.get("port_query") or ""),
                    include_live_zones=_parse_bool_flag(body.get("include_live_zones"), True),
                    timeout=UPSTREAM_HTTP_TIMEOUT_SEC,
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/ftz/auctions":
                agg_units = _parse_strict_int(
                    body.get("aggregated_annual_units"),
                    "aggregated_annual_units",
                    default=None,
                    lo=1,
                    hi=1_000_000_000,
                )
                res = create_syndicate_rfp(
                    cohort_name=str(body.get("cohort_name") or ""),
                    finished_hts=str(body.get("finished_hts") or ""),
                    component_hts_codes=body.get("component_hts_codes") or (),
                    member_cohorts=body.get("member_cohorts") or (),
                    sec_verified_ciks=body.get("sec_verified_ciks") or (),
                    aggregated_annual_import_usd=body.get("aggregated_annual_import_usd"),
                    aggregated_annual_units=agg_units,
                    reexport_share=body.get("reexport_share", 0),
                    target_jurisdictions=body.get("target_jurisdictions") or ("US_FTZ", "MX", "PL", "CA", "KR", "SG"),
                    required_taa_compliant=_parse_bool_flag(body.get("required_taa_compliant"), False),
                    rfp_id=str(body["rfp_id"]) if body.get("rfp_id") else None,
                    db_path=sdir / "ftz_auctions.sqlite3",
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/ftz/bids":
                auction_db = sdir / "ftz_auctions.sqlite3"
                rfp_id = str(body.get("rfp_id") or body.get("auction_id") or "").strip()
                if not rfp_id:
                    existing = list_syndicate_auctions(status="OPEN_FOR_BIDS", limit=10, include_ranked_bids=False, db_path=auction_db)
                    rfps = existing.get("auctions") or existing.get("rfps") or []
                    if body.get("cohort_name") and body.get("finished_hts"):
                        agg_units = _parse_strict_int(
                            body.get("aggregated_annual_units"),
                            "aggregated_annual_units",
                            default=None,
                            lo=1,
                            hi=1_000_000_000,
                        )
                        created = create_syndicate_rfp(
                            cohort_name=str(body["cohort_name"]),
                            finished_hts=str(body["finished_hts"]),
                            component_hts_codes=body.get("component_hts_codes") or (),
                            aggregated_annual_import_usd=body.get("aggregated_annual_import_usd"),
                            aggregated_annual_units=agg_units,
                            db_path=auction_db,
                        )
                        if not created.get("ok"):
                            self._send_json(400, created)
                            return
                        rfp_obj = created.get("rfp") if isinstance(created.get("rfp"), dict) else {}
                        rfp_id = str(rfp_obj.get("rfp_id") or created.get("rfp_id") or "")
                    elif len(rfps) == 1 and rfps[0].get("rfp_id"):
                        rfp_id = str(rfps[0]["rfp_id"])
                    else:
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "error": "rfp_id_required",
                                "open_rfp_ids": [r.get("rfp_id") for r in rfps if r.get("rfp_id")],
                                "hint": "Create an RFP via POST /api/ftz/auctions first or supply rfp_id (or cohort_name + finished_hts).",
                            },
                        )
                        return

                bidder = str(body.get("bidder_name") or body.get("corridor_name") or "").strip()
                jur = str(body.get("jurisdiction_iso2") or "US").strip().upper()
                jur_clean = "US" if jur == "US_FTZ" else jur
                default_ctype = {
                    "US_FTZ": "US_FTZ",
                    "US": "US_FTZ",
                    "MX": "MX_USMCA",
                    "CA": "CA_USMCA",
                    "PL": "EU_PL",
                    "KR": "KR_KORUS",
                    "SG": "SG_USSFTA",
                }.get(jur, "OTHER")
                ctype = str(body.get("corridor_type") or default_ctype).strip().upper()
                turnaround = _parse_strict_int(body.get("turnaround_days"), "turnaround_days", default=14, lo=0, hi=365)
                quota = _parse_strict_int(body.get("committed_quota_units"), "committed_quota_units", default=0, lo=0, hi=1_000_000_000)
                rebate_bps = _parse_strict_int(
                    body.get("corridor_equity_or_rebate_bps"),
                    "corridor_equity_or_rebate_bps",
                    default=0,
                    lo=0,
                    hi=5000,
                )
                assert turnaround is not None and quota is not None and rebate_bps is not None
                raw_taa = body.get("taa_compliant")
                eff_taa = _parse_bool_flag(raw_taa) if raw_taa is not None else None
                res = submit_corridor_bid(
                    rfp_id=rfp_id,
                    bidder_name=bidder,
                    corridor_type=ctype,
                    jurisdiction_iso2=jur_clean,
                    effective_duty_rate_pct=body.get("effective_duty_rate_pct", 0),
                    annual_fixed_fee_usd=body.get("annual_fixed_fee_usd", 0),
                    handling_fee_per_unit_usd=body.get("handling_fee_per_unit_usd", body.get("unit_handling_fee_usd", 0)),
                    turnaround_days=turnaround,
                    committed_quota_units=quota,
                    corridor_equity_or_rebate_bps=rebate_bps,
                    taa_compliant=eff_taa,
                    ftz_zone_number=str(body.get("ftz_zone_number") or ""),
                    contact_email=str(body.get("contact_email") or body.get("operator_contact") or ""),
                    notes=str(body.get("notes") or ""),
                    bid_id=str(body["bid_id"]) if body.get("bid_id") else None,
                    db_path=auction_db,
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/clearing/intake":
                norm = _normalize_clearing_payload(body)
                res = process_clearing_intake(
                    norm,
                    db_path=sdir / "clearing_intakes.sqlite3",
                    dispatch_email=_parse_bool_flag(norm.get("dispatch_email"), False),
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            self._send_json(404, {"ok": False, "error": f"not_found:{path}"})
        except (ValueError, KeyError, TypeError) as exc:
            self._send_json(400, {"ok": False, "error": f"bad_request:{exc}"})
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": f"internal_error:{exc}"})


def create_exchange_server(
    *,
    host: str = DEFAULT_BIND_HOST,
    port: int = DEFAULT_BIND_PORT,
    state_dir: Path = DEFAULT_STATE_DIR,
    public_url: str = PUBLIC_EXCHANGE_DEFAULT_URL,
    warm_cache: bool = False,
) -> ThreadingHTTPServer:
    """Instantiate a configured ThreadingHTTPServer for the unified 4-Blade Exchange + MCP."""
    resolved_dir = Path(state_dir).expanduser().resolve()
    resolved_dir.mkdir(parents=True, exist_ok=True)
    shared_cache = _TTLCache(max_entries=128)

    class _ConfiguredHandler(ExchangeHTTPHandler):
        pass

    _ConfiguredHandler.state_dir = resolved_dir
    _ConfiguredHandler.cache = shared_cache
    _ConfiguredHandler.public_url = public_url
    _ConfiguredHandler.started_at_utc = _utc_now()
    srv = ThreadingHTTPServer((host, int(port)), _ConfiguredHandler)
    if warm_cache:
        threading.Thread(target=warm_exchange_cache, args=(shared_cache, resolved_dir), daemon=True).start()
    return srv


def main() -> int:
    ap = argparse.ArgumentParser(description="Sovereign Tariff Fleet Unified 4-Blade Exchange HTTP + MCP Server v3.0.0")
    ap.add_argument(
        "--host",
        default=os.environ.get("TARIFF_FLEET_HOST", DEFAULT_BIND_HOST),
        help="Bind host (default 0.0.0.0 — never loopback-isolated)",
    )
    ap.add_argument("--port", type=int, default=int(os.environ.get("TARIFF_FLEET_PORT", str(DEFAULT_BIND_PORT))))
    ap.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    ap.add_argument("--public-url", default=os.environ.get("TARIFF_FLEET_PUBLIC_URL", PUBLIC_EXCHANGE_DEFAULT_URL))
    ap.add_argument(
        "--register-public-route",
        action="store_true",
        help="Register https://tariff.fastmesh.dev via FastMesh Gateway /v1/routes/register on startup",
    )
    ap.add_argument(
        "--no-warm-cache",
        action="store_true",
        help="Disable background pre-warming of hot .gov GET routes on startup",
    )
    args = ap.parse_args()

    if args.register_public_route:
        reg = register_public_exchange_route(slug="tariff", upstream_port=args.port)
        print(json.dumps({"route_registration": reg}, ensure_ascii=False))

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    srv = create_exchange_server(
        host=args.host,
        port=args.port,
        state_dir=Path(args.state_dir),
        public_url=args.public_url,
        warm_cache=not args.no_warm_cache,
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    print(
        json.dumps(
            {
                "ok": True,
                "version": SERVER_VERSION,
                "listen": f"http://{args.host}:{srv.server_address[1]}",
                "public_url": args.public_url,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    while not stop.is_set():
        stop.wait(1.0)
    srv.shutdown()
    srv.server_close()
    return 0


__all__ = [
    "DEFAULT_BIND_HOST",
    "DEFAULT_BIND_PORT",
    "DEFAULT_STATE_DIR",
    "ExchangeHTTPHandler",
    "create_exchange_server",
    "main",
    "warm_exchange_cache",
]

if __name__ == "__main__":
    raise SystemExit(main())
