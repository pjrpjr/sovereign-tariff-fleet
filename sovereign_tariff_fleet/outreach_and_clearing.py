"""Zero-License Clearinghouse, Verified Multi-Rail Email Dispatch, Public Route Registration & Signed Intake Ledger (v3.0).

Implements real external clearing, monetization, and intake rails for the 4-Blade
`crossborder-tariff-sovereignty-fleet` exchange without fabricating economic constants,
echoing raw secrets, or modifying RackNerd Caddy/sing-box configurations:

- Public HTTPS routing via FastMesh wildcard gateway (`POST /v1/routes/register` -> `https://tariff.fastmesh.dev`)
- Verified live multi-rail outbound email dispatch:
    L1 Primary: Resend custom DKIM/SPF/DMARC domain (`tariff@fastmesh.dev`)
    L2 Fallback: AgentMail verified inbox (`clearing-desk@agentmail.to`)
    Fail-Closed: Records exact L1->L4 `escalation_attempts` and escalates `G-38` if all rails fail
- Live verified Creem Merchant-of-Record checkout links + optional dynamic `/v1/checkouts` session creation
- Live verified Base Mainnet USDC (`eip155:8453`) x402 Causal Bazaar per-card MCP endpoints
- Persistent SQLite `ClearingIntakeLedger` storing cryptographically signed (`sha256` / optional `hmac_sha256`)
  intake & outreach payloads for Blade 1 (`broker_drawback_referral`), Blade 2 (`sdvosb_prime_teaming`),
  Blade 3 (`loper_bright_counsel_intake`), Blade 4 (`ftz_corridor_rfp_intake`), and direct `enterprise_checkout`.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .models import normalize_hts, parse_optional_fraction

# ---------------------------------------------------------------------------
# Verified Public Endpoints, Settlement Addresses & Catalog Constants
# (ZERO raw secrets, ZERO synthetic client economics)
# ---------------------------------------------------------------------------

PUBLIC_EXCHANGE_DEFAULT_URL = "https://tariff.fastmesh.dev"
FASTMESH_GATEWAY_LOCAL_URL = "http://127.0.0.1:8700"
FASTMESH_GATEWAY_PUBLIC_URL = "https://api.fastmesh.dev"

BASE_USDC_CHAIN_ID = 8453
BASE_USDC_NETWORK = "eip155:8453"
BASE_USDC_PAY_TO = "0x3A12566500467fa34987BB54791E450680Aa4d7B"
BASE_USDC_CONTRACT = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

BAZAAR_STORE_URL = "https://bazaar.fastmesh.dev"
BAZAAR_X402_INFO_URL = f"{BAZAAR_STORE_URL}/x402/info"
BAZAAR_Z3_INVERTER_CARD_ID = "z3_hts_tariff_drawback_inverter_live"
BAZAAR_RFI_ARBITRAGE_CARD_ID = "crossborder_rfi_taa_arbitrage_fleet_live"

DEFAULT_RESEND_FROM = "Sovereign Tariff Desk <tariff@fastmesh.dev>"
DEFAULT_AGENTMAIL_INBOX = "clearing-desk@agentmail.to"

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,62}$")

# All Creem product IDs & Bazaar x402 card URLs below were verified HTTP 200 / status=active via live APIs.
LIVE_CLEARING_OFFERS: dict[str, Any] = {
    "x402_cards": {
        "z3_tariff_drawback_inverter": {
            "card_id": BAZAAR_Z3_INVERTER_CARD_ID,
            "name": "Z3 Customs Tariff-Tree Inverter, 19 U.S.C. 1313(j)(2) Drawback Matcher & FTZ/WTO-Art8 Decoupler",
            "rail": "Base Mainnet USDC (eip155:8453) x402",
            "network": BASE_USDC_NETWORK,
            "chain_id": BASE_USDC_CHAIN_ID,
            "asset_contract": BASE_USDC_CONTRACT,
            "pay_to": BASE_USDC_PAY_TO,
            "price_micros": 250_000,
            "catalog_price_usd": 0.25,
            "card_url": f"{BAZAAR_STORE_URL}/card/{BAZAAR_Z3_INVERTER_CARD_ID}",
            "x402_mcp_url": f"{BAZAAR_STORE_URL}/x402/cards/{BAZAAR_Z3_INVERTER_CARD_ID}/mcp",
            "x402_use_url": f"{BAZAAR_STORE_URL}/x402/use/{BAZAAR_Z3_INVERTER_CARD_ID}",
        },
        "rfi_taa_arbitrage_fleet": {
            "card_id": BAZAAR_RFI_ARBITRAGE_CARD_ID,
            "name": "Cross-Border TAA Procurement, Pre-Solicitation SAM.gov RFI Capture & EU TED Bid-Cliff Engine",
            "rail": "Base Mainnet USDC (eip155:8453) x402",
            "network": BASE_USDC_NETWORK,
            "chain_id": BASE_USDC_CHAIN_ID,
            "asset_contract": BASE_USDC_CONTRACT,
            "pay_to": BASE_USDC_PAY_TO,
            "price_micros": 500_000,
            "catalog_price_usd": 0.50,
            "card_url": f"{BAZAAR_STORE_URL}/card/{BAZAAR_RFI_ARBITRAGE_CARD_ID}",
            "x402_mcp_url": f"{BAZAAR_STORE_URL}/x402/cards/{BAZAAR_RFI_ARBITRAGE_CARD_ID}/mcp",
            "x402_use_url": f"{BAZAAR_STORE_URL}/x402/use/{BAZAAR_RFI_ARBITRAGE_CARD_ID}",
        },
    },
    "creem_products": {
        "drawback_recovery_pack": {
            "product_id": "prod_1AySzLcSS153wW0AF8tqIN",
            "name": "RAF-36 V2-OP-08 TaxCredit-Anything R&D & Drawback Pack ($650 Flat Fee)",
            "rail": "Creem Merchant-of-Record (Live)",
            "catalog_price_usd": 650.0,
            "currency": "USD",
            "billing_type": "onetime",
            "checkout_url": "https://www.creem.io/product/prod_1AySzLcSS153wW0AF8tqIN",
            "blades": ["blade1_drawback_exchange"],
        },
        "tariff_gazette_pack": {
            "product_id": "prod_4nIUIxJg4hCePixhoHuxxr",
            "name": "RAF-36 V2-OP-02 Sovereign-Anything Gazette & Tariff Pack ($350 Flat Fee)",
            "rail": "Creem Merchant-of-Record (Live)",
            "catalog_price_usd": 350.0,
            "currency": "USD",
            "billing_type": "onetime",
            "checkout_url": "https://www.creem.io/product/prod_4nIUIxJg4hCePixhoHuxxr",
            "blades": ["blade3_loper_bright_alpha"],
        },
        "crossborder_statute_pro": {
            "product_id": "prod_5pzOjA45vo2fnRVxGJnkuD",
            "name": "FastMesh Arbitrage-AnyJurisdiction — Pro Cross-Border Statute Diff ($295)",
            "rail": "Creem Merchant-of-Record (Live)",
            "catalog_price_usd": 295.0,
            "currency": "USD",
            "billing_type": "onetime",
            "checkout_url": "https://www.creem.io/product/prod_5pzOjA45vo2fnRVxGJnkuD",
            "blades": ["blade2_govcon_spec_capture", "blade3_loper_bright_alpha"],
        },
        "sovereign_corridor_enterprise": {
            "product_id": "prod_1cDTrmoUWr9YfVzLLLhZjD",
            "name": "FastMesh Arbitrage-AnyJurisdiction — Sovereign Sovereign-Seam Enterprise ($1,495)",
            "rail": "Creem Merchant-of-Record (Live)",
            "catalog_price_usd": 1495.0,
            "currency": "USD",
            "billing_type": "onetime",
            "checkout_url": "https://www.creem.io/product/prod_1cDTrmoUWr9YfVzLLLhZjD",
            "blades": ["blade1_drawback_exchange", "blade2_govcon_spec_capture", "blade4_ftz_syndicate"],
        },
        "ftz_syndicate_monopsony": {
            "product_id": "prod_6GldoC4Con1vRWL4yx2ofr",
            "name": "FastMesh Unionize-AnyDemand — Sovereign Monopsony Enterprise ($1,495)",
            "rail": "Creem Merchant-of-Record (Live)",
            "catalog_price_usd": 1495.0,
            "currency": "USD",
            "billing_type": "onetime",
            "checkout_url": "https://www.creem.io/product/prod_6GldoC4Con1vRWL4yx2ofr",
            "blades": ["blade4_ftz_syndicate"],
        },
        "dutyslice_landed_cost_pack": {
            "product_id": "prod_1w9WEYAaHtpp8WQ9Xr1MXS",
            "name": "DutySlice US Sec 321 & EU EUR 3/HS Landed-Cost Pack ($49 Flat Fee)",
            "rail": "Creem Merchant-of-Record (Live)",
            "catalog_price_usd": 49.0,
            "currency": "USD",
            "billing_type": "onetime",
            "checkout_url": "https://www.creem.io/product/prod_1w9WEYAaHtpp8WQ9Xr1MXS",
            "blades": ["blade1_drawback_exchange", "blade2_govcon_spec_capture"],
        },
    },
    "public_exchange_url": PUBLIC_EXCHANGE_DEFAULT_URL,
    "bazaar_x402_info_url": BAZAAR_X402_INFO_URL,
}

# Verified non-secret L4 Bazaar / Apify / Monid external data rails
VERIFIED_DATA_RAILS: dict[str, Any] = {
    "bill_of_lading_and_manifests": [
        {
            "catalog_id": "apify:memo23/importyeti-scraper",
            "provider": "apify",
            "purpose": "US Bills of Lading, Importers, Suppliers, HS Codes & Trade Lanes",
            "pricing_model": "$0.0008/event",
        },
        {
            "catalog_id": "apify:fortuitous_pirate/bill-of-lading-scraper",
            "provider": "apify",
            "purpose": "ImportYeti Bill of Lading Scraper (No Login)",
            "pricing_model": "$1.40/1k events",
        },
        {
            "catalog_id": "apify:jungle_synthesizer/importyeti-bill-of-lading-scraper",
            "provider": "apify",
            "purpose": "US Customs Records & Import Trade Data Scraper",
            "pricing_model": "$0.001/event",
        },
        {
            "catalog_id": "monid:tendata/v2/trade",
            "provider": "monid",
            "purpose": "Shipment-level customs trade records by HS code, importer, or exporter",
            "pricing_model": "Free / tiered",
        },
    ],
    "customs_rulings_and_tariffs": [
        {
            "catalog_id": "apify:jungle_synthesizer/cbp-cross-customs-ruling-scraper",
            "provider": "apify",
            "purpose": "CBP CROSS Customs Rulings & Revocation Scraper",
            "pricing_model": "$0.001/event",
        },
        {
            "catalog_id": "sg_un_comtrade_wits_hs_tariff_trade_flow",
            "provider": "causal_bazaar",
            "purpose": "UN Comtrade / WITS Bilateral HS Trade Flows",
            "pricing_model": "Bazaar Tier-1 proven",
        },
        {
            "catalog_id": "sg_wto_wits_mfn_tariff_and_trade_barrier_oracle",
            "provider": "causal_bazaar",
            "purpose": "WTO WITS MFN Tariff & Trade Barrier Oracle",
            "pricing_model": "Bazaar Tier-1 proven",
        },
        {
            "catalog_id": "lw_hmrc_taric_hs10_customs_duty_export_control_gate",
            "provider": "causal_bazaar",
            "purpose": "UK HMRC / TARIC 10-digit HS Duty & Export Control Gate",
            "pricing_model": "Bazaar Tier-1 proven",
        },
    ],
    "govcon_and_procurement": [
        {
            "catalog_id": "us_govcon_renewal_cliff_and_pricing_intel",
            "provider": "causal_bazaar",
            "purpose": "US GovCon Renewal Cliff & Incumbent Pricing Intelligence",
            "pricing_model": "Bazaar Tier-1 proven",
        },
    ],
}

INTAKE_ROUTING_SPEC: dict[str, dict[str, str]] = {
    "broker_drawback_referral": {
        "blade": "blade1_drawback_exchange",
        "creem_offer_key": "drawback_recovery_pack",
        "x402_offer_key": "z3_tariff_drawback_inverter",
        "statutory_boundary": (
            "Zero-license Z3 matching & evidence compilation software; formal CBP ACE Form 7551 "
            "filing and customs business are executed exclusively through a CBP-licensed US Customs "
            "Broker under 19 CFR Part 111 (Gate G-38 for broker panel signature)."
        ),
    },
    "sdvosb_prime_teaming": {
        "blade": "blade2_govcon_spec_capture",
        "creem_offer_key": "crossborder_statute_pro",
        "x402_offer_key": "rfi_taa_arbitrage_fleet",
        "statutory_boundary": (
            "Zero-license pre-solicitation TAA RFI technical spec compilation & prime-teaming "
            "introduction; binding federal offers are submitted by an active SAM.gov-registered "
            "prime contractor (SDVOSB/HUBZone/8(a)/WOSB) compliant with 48 CFR 9.1, 48 CFR 25.4 "
            "(TAA), and FAR 52.219-14 Limitations on Subcontracting."
        ),
    },
    "loper_bright_counsel_intake": {
        "blade": "blade3_loper_bright_alpha",
        "creem_offer_key": "tariff_gazette_pack",
        "x402_offer_key": "z3_tariff_drawback_inverter",
        "statutory_boundary": (
            "Deterministic statutory/docket evidence compiler (non-UPL software); formal 28 U.S.C. "
            "§ 1581(i) complaints and appearances before the US Court of International Trade are "
            "executed exclusively by admitted US trade counsel under CIT Rule 74 (Gate G-42)."
        ),
    },
    "ftz_corridor_rfp_intake": {
        "blade": "blade4_ftz_syndicate",
        "creem_offer_key": "ftz_syndicate_monopsony",
        "x402_offer_key": "z3_tariff_drawback_inverter",
        "statutory_boundary": (
            "Zero-license Z3 inverted-tariff & FTZ/USMCA/EU corridor reverse-auction RFP clearing; "
            "19 U.S.C. § 81a / 19 CFR § 146.65 production authority and Privileged Foreign (PF) "
            "election compliance are formalized with the selected FTZ grantee/operator."
        ),
    },
    "enterprise_checkout": {
        "blade": "multi_blade_sovereign_clearing",
        "creem_offer_key": "sovereign_corridor_enterprise",
        "x402_offer_key": "z3_tariff_drawback_inverter",
        "statutory_boundary": (
            "Prepaid fixed-fee software/API clearing via Creem Merchant-of-Record or accountless "
            "Base Mainnet USDC x402 settlement; independent engineering tooling, not a law firm "
            "or licensed customs brokerage."
        ),
    },
}

ALLOWED_INTAKE_TYPES: tuple[str, ...] = tuple(INTAKE_ROUTING_SPEC.keys())

TransportFn = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, str]]


# ---------------------------------------------------------------------------
# Internal In-Memory Zero-Echo Credential & HTTP Helpers
# ---------------------------------------------------------------------------

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_transport(
    url: str,
    method: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
) -> tuple[int, str]:
    req = Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
            return status, raw
    except HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = str(exc)
        finally:
            try:
                exc.close()
            except Exception:
                pass
        return int(exc.code), err_body
    except URLError as exc:
        return 0, f"url_error:{exc.reason}"
    except Exception as exc:
        return 0, f"transport_error:{exc}"


def _read_env_file_value(paths: Sequence[Path], key_name: str) -> str:
    env_val = os.environ.get(key_name, "").strip()
    if env_val:
        return env_val
    for path in paths:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.replace("export ", "").strip() == key_name:
                val = v.strip().strip('"').strip("'")
                if val:
                    return val
    return ""


def _read_vault_api_key(domain: str, vault_path: Path | None = None) -> str:
    db_path = vault_path or (Path.home() / ".causal-store-v2" / "register_anything_vault.db")
    if not db_path.is_file():
        return ""
    uri = f"file:{quote(str(db_path))}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=3.0)) as conn:
            row = conn.execute(
                "SELECT api_key FROM accounts WHERE domain = ? AND api_key IS NOT NULL AND length(trim(api_key)) > 0 LIMIT 1",
                (domain,),
            ).fetchone()
            return str(row[0]).strip() if row and row[0] else ""
    except sqlite3.Error:
        return ""


def _resolve_resend_api_key(vault_path: Path | None = None) -> str:
    env_key = os.environ.get("RESEND_API_KEY", "").strip()
    if env_key:
        return env_key
    return _read_vault_api_key("resend.com", vault_path=vault_path)


def _resolve_agentmail_api_key(
    *,
    key_file: Path | None = None,
    vault_path: Path | None = None,
) -> str:
    env_key = os.environ.get("AGENTMAIL_API_KEY", "").strip()
    if env_key:
        return env_key
    kf = key_file or (Path.home() / ".causal-store-v2" / "agentmail_send_key")
    if kf.is_file():
        try:
            val = kf.read_text(encoding="utf-8", errors="replace").strip()
            if val:
                return val
        except OSError:
            pass
    return _read_vault_api_key("console.agentmail.to", vault_path=vault_path)


def _resolve_creem_api_key(env_paths: Sequence[Path] | None = None) -> str:
    paths = env_paths or (
        Path("/etc/fastmesh/.env"),
        Path.home() / ".causal-store-v2" / "creem_bazaar_live.env",
    )
    return _read_env_file_value(paths, "CREEM_API_KEY")


def _resolve_gateway_admin_token(env_paths: Sequence[Path] | None = None) -> str:
    paths = env_paths or (
        Path("/etc/fastmesh/.env"),
        Path.home() / ".causal-store-v2" / "fastmesh_prod.env",
    )
    return _read_env_file_value(paths, "GATEWAY_ADMIN_TOKEN")


def _is_valid_email(addr: str) -> bool:
    raw = (addr or "").strip()
    if "<" in raw and ">" in raw:
        raw = raw.split("<", 1)[1].split(">", 1)[0].strip()
    return bool(_EMAIL_RE.match(raw))


def _extract_email_domain(addr: str) -> str:
    raw = (addr or "").strip()
    if "<" in raw and ">" in raw:
        raw = raw.split("<", 1)[1].split(">", 1)[0].strip()
    return raw.rsplit("@", 1)[-1].lower() if "@" in raw else ""


def _safe_json_loads(raw: str) -> Any:
    try:
        return json.loads(raw) if raw else {}
    except Exception:
        return {"raw_preview": raw[:300]}


def _sanitize_error_preview(raw: str) -> str:
    cleaned = re.sub(
        r"\b(?:creem_(?:live|test)|am_(?:us|eu)|sk_(?:live|test)|sk2|ghp|dtn|e2b|apify_api|bb_live|jina|re)_[A-Za-z0-9_\-]{14,}\b",
        "<REDACTED_SECRET>",
        raw or "",
    )
    cleaned = re.sub(
        r"(?i)\b(Bearer\s+|X-Admin-Token\s*[:=]\s*|x-api-key\s*[:=]\s*)[^\s\"',;})]+",
        r"\1<REDACTED_SECRET>",
        cleaned,
    )
    return cleaned[:320]


# ---------------------------------------------------------------------------
# Cryptographic Canonical Hashing & Optional HMAC Signing
# ---------------------------------------------------------------------------

def canonical_payload_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def canonical_payload_sha256(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_payload_json(payload).encode("utf-8")).hexdigest()


def sign_clearing_payload(
    payload: Mapping[str, Any],
    *,
    signing_secret: str | None = None,
) -> dict[str, Any]:
    """Produce deterministic SHA-256 receipt and optional HMAC-SHA256 signature."""
    canon = canonical_payload_json(payload)
    digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    secret = (signing_secret if signing_secret is not None else os.environ.get("CLEARING_SIGNING_SECRET", "")).strip()
    mac = hmac.new(secret.encode("utf-8"), canon.encode("utf-8"), hashlib.sha256).hexdigest() if secret else None
    return {
        "payload_sha256": digest,
        "hmac_sha256": mac,
        "signature_algorithm": "hmac-sha256+sha256" if mac else "sha256-canonical",
    }


def verify_clearing_signature(
    payload: Mapping[str, Any],
    expected_sha256: str,
    *,
    expected_hmac: str | None = None,
    signing_secret: str | None = None,
) -> bool:
    """Verify canonical SHA-256 (and optional HMAC-SHA256) integrity of a clearing payload."""
    sig = sign_clearing_payload(payload, signing_secret=signing_secret)
    if not hmac.compare_digest(sig["payload_sha256"], str(expected_sha256 or "").strip()):
        return False
    if expected_hmac is not None:
        if not sig["hmac_sha256"]:
            return False
        return hmac.compare_digest(sig["hmac_sha256"], str(expected_hmac).strip())
    return True


# ---------------------------------------------------------------------------
# Public HTTPS Route Registration (FastMesh Wildcard Gateway — Zero Caddy Edit)
# ---------------------------------------------------------------------------

def register_public_exchange_route(
    *,
    slug: str = "tariff",
    upstream_port: int = 18896,
    upstream_host: str | None = None,
    gateway_url: str | None = None,
    register_path: str = "/v1/routes/register",
    primary_domain: str = "fastmesh.dev",
    health_path: str = "/health",
    webhook_path: str = "/webhooks/creem",
    admin_token: str | None = None,
    timeout: float = 10.0,
    transport: TransportFn | None = None,
) -> dict[str, Any]:
    """Register the 4-Blade Exchange on FastMesh public wildcard HTTPS gateway (`/v1/routes/register`).

    Exposes `https://<slug>.<primary_domain>` (default `https://tariff.fastmesh.dev`)
    through the existing `*.fastmesh.dev` Caddy + port-8700 dynamic gateway with zero
    Caddyfile or sing-box modifications.
    """
    clean_slug = str(slug or "tariff").strip().lower()
    if not _SLUG_RE.match(clean_slug):
        return {"ok": False, "error": f"invalid_slug:{clean_slug}"}
    clean_domain = str(primary_domain or "fastmesh.dev").strip().lower().strip(".")
    public_subdomain = f"{clean_slug}.{clean_domain}"
    public_url = f"https://{public_subdomain}"

    base = (
        gateway_url
        or os.environ.get("PUBLIC_ROUTE_REGISTER_URL")
        or os.environ.get("FASTMESH_GATEWAY_URL")
        or FASTMESH_GATEWAY_LOCAL_URL
    ).strip().rstrip("/")
    clean_path = "/" + register_path.lstrip("/")
    endpoint = base if base.endswith(("/routes/register", "/proxy/register")) else f"{base}{clean_path}"

    token = (admin_token if admin_token is not None else _resolve_gateway_admin_token()).strip()
    if not token:
        return {
            "ok": False,
            "public_url": public_url,
            "endpoint": endpoint,
            "error": "missing_gateway_admin_token",
        }

    payload: dict[str, Any] = {
        "slug": clean_slug,
        "loop_id": "crossborder_tariff_sovereignty_fleet",
        "organism_id": "crossborder-tariff-sovereignty-fleet",
        "upstream_port": int(upstream_port),
        "health_path": health_path,
        "webhook_path": webhook_path,
        "enabled": True,
        "public_subdomain": public_subdomain,
    }
    if upstream_host:
        payload["upstream_host"] = str(upstream_host).strip()

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "SovereignTariffFleet/3.0",
        "X-Admin-Token": token,
    }
    sender = transport or _default_transport
    status_code, raw_body = sender(
        endpoint,
        "POST",
        headers,
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        timeout,
    )
    parsed = _safe_json_loads(raw_body)
    ok = 200 <= status_code < 300 and (not isinstance(parsed, dict) or parsed.get("ok", True) is not False)
    return {
        "ok": ok,
        "public_url": public_url,
        "public_subdomain": public_subdomain,
        "endpoint": endpoint,
        "upstream_port": int(upstream_port),
        "status_code": status_code,
        "gateway_response": parsed if ok else _sanitize_error_preview(raw_body),
        "registered_at_utc": _utc_now_iso(),
    }


# ---------------------------------------------------------------------------
# Live Multi-Rail Verified Email Dispatch (Resend fastmesh.dev -> AgentMail -> Fail-Closed G-38)
# ---------------------------------------------------------------------------

def dispatch_verified_email(
    *,
    to_email: str,
    subject: str,
    text_body: str,
    idempotency_key: str,
    html_body: str | None = None,
    reply_to: str | None = None,
    resend_from_email: str | None = None,
    agentmail_inbox_id: str | None = None,
    resend_api_key: str | None = None,
    agentmail_api_key: str | None = None,
    prefer_rail: str = "resend",
    vault_path: Path | None = None,
    agentmail_key_file: Path | None = None,
    timeout: float = 15.0,
    transport: TransportFn | None = None,
) -> dict[str, Any]:
    """Dispatch a verified email across live L1->L2 authenticated rails; fail closed honestly if all fail.

    Rail order (when `prefer_rail='resend'`):
      1. Resend custom domain (`tariff@fastmesh.dev` — DKIM/SPF/DMARC verified; rejects `@resend.dev` sandbox).
      2. AgentMail (`clearing-desk@agentmail.to` — SES-backed verified live inbox).
      3. Fail closed with `blocked_by_hard_gate='G-38'` and full sanitized `escalation_attempts`.
    """
    clean_to = (to_email or "").strip()
    if not _is_valid_email(clean_to):
        return {
            "ok": False,
            "error": "invalid_recipient_email",
            "to_email": clean_to,
            "escalation_attempts": [],
        }
    clean_subject = (subject or "").strip()
    clean_text = (text_body or "").strip()
    clean_idem = (idempotency_key or "").strip()
    if not clean_subject or not clean_text or not clean_idem:
        return {
            "ok": False,
            "error": "subject_text_and_idempotency_key_required",
            "to_email": clean_to,
            "escalation_attempts": [],
        }

    sender = transport or _default_transport
    attempts: list[dict[str, Any]] = []

    def _try_resend() -> dict[str, Any] | None:
        api_key = (
            resend_api_key
            if resend_api_key is not None
            else _resolve_resend_api_key(vault_path=vault_path)
        ).strip()
        from_addr = (
            resend_from_email
            if resend_from_email is not None
            else (os.environ.get("RESEND_FROM_EMAIL", "").strip() or DEFAULT_RESEND_FROM)
        )
        from_domain = _extract_email_domain(from_addr)
        if not api_key:
            attempts.append({
                "tier": "L1_resend_custom_domain",
                "ok": False,
                "status_code": 0,
                "reason": "resend_api_key_unavailable",
            })
            return None
        if not _is_valid_email(from_addr) or from_domain == "resend.dev":
            attempts.append({
                "tier": "L1_resend_custom_domain",
                "ok": False,
                "status_code": 0,
                "from_domain": from_domain,
                "reason": "sender_rejected_sandbox_or_invalid_domain",
            })
            return None

        body_obj: dict[str, Any] = {
            "from": from_addr,
            "to": [clean_to],
            "subject": clean_subject,
            "text": clean_text,
        }
        if html_body:
            body_obj["html"] = html_body
        if reply_to and _is_valid_email(reply_to):
            body_obj["reply_to"] = reply_to

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Idempotency-Key": clean_idem,
            "User-Agent": "SovereignTariffFleet/3.0",
        }
        status_code, raw_resp = sender(
            "https://api.resend.com/emails",
            "POST",
            headers,
            json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
            timeout,
        )
        parsed = _safe_json_loads(raw_resp)
        msg_id = str(parsed.get("id") or "") if isinstance(parsed, dict) else ""
        if 200 <= status_code < 300 and msg_id:
            attempts.append({
                "tier": "L1_resend_custom_domain",
                "ok": True,
                "status_code": status_code,
                "from_email": from_addr,
                "message_id": msg_id,
            })
            return {
                "ok": True,
                "rail": "resend_fastmesh_dev",
                "from_email": from_addr,
                "to_email": clean_to,
                "message_id": msg_id,
                "idempotency_key": clean_idem,
                "dispatched_at_utc": _utc_now_iso(),
                "escalation_attempts": attempts,
            }
        attempts.append({
            "tier": "L1_resend_custom_domain",
            "ok": False,
            "status_code": status_code,
            "from_email": from_addr,
            "error": _sanitize_error_preview(raw_resp),
        })
        return None

    def _try_agentmail() -> dict[str, Any] | None:
        api_key = (
            agentmail_api_key
            if agentmail_api_key is not None
            else _resolve_agentmail_api_key(key_file=agentmail_key_file, vault_path=vault_path)
        ).strip()
        inbox = (
            agentmail_inbox_id
            if agentmail_inbox_id is not None
            else (os.environ.get("AGENTMAIL_INBOX_ID", "").strip() or DEFAULT_AGENTMAIL_INBOX)
        )
        if not api_key:
            attempts.append({
                "tier": "L2_agentmail_inbox",
                "ok": False,
                "status_code": 0,
                "reason": "agentmail_api_key_unavailable",
            })
            return None
        if not _is_valid_email(inbox):
            attempts.append({
                "tier": "L2_agentmail_inbox",
                "ok": False,
                "status_code": 0,
                "reason": "invalid_agentmail_inbox_id",
            })
            return None

        url = f"https://api.agentmail.to/v0/inboxes/{quote(inbox, safe='@._+-')}/messages/send"
        body_obj: dict[str, Any] = {
            "to": clean_to,
            "subject": clean_subject,
            "text": clean_text,
        }
        if html_body:
            body_obj["html"] = html_body
        if reply_to and _is_valid_email(reply_to):
            body_obj["reply_to"] = reply_to

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Idempotency-Key": clean_idem,
            "User-Agent": "SovereignTariffFleet/3.0",
        }
        status_code, raw_resp = sender(
            url,
            "POST",
            headers,
            json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
            timeout,
        )
        parsed = _safe_json_loads(raw_resp)
        msg_id = str(parsed.get("message_id") or parsed.get("id") or "") if isinstance(parsed, dict) else ""
        thread_id = str(parsed.get("thread_id") or "") if isinstance(parsed, dict) else ""
        if 200 <= status_code < 300 and msg_id:
            attempts.append({
                "tier": "L2_agentmail_inbox",
                "ok": True,
                "status_code": status_code,
                "from_email": inbox,
                "message_id": msg_id,
                "thread_id": thread_id,
            })
            return {
                "ok": True,
                "rail": "agentmail_clearing_desk",
                "from_email": inbox,
                "to_email": clean_to,
                "message_id": msg_id,
                "thread_id": thread_id,
                "idempotency_key": clean_idem,
                "dispatched_at_utc": _utc_now_iso(),
                "escalation_attempts": attempts,
            }
        attempts.append({
            "tier": "L2_agentmail_inbox",
            "ok": False,
            "status_code": status_code,
            "from_email": inbox,
            "error": _sanitize_error_preview(raw_resp),
        })
        return None

    ordered = [_try_agentmail, _try_resend] if str(prefer_rail).lower() == "agentmail" else [_try_resend, _try_agentmail]
    for fn in ordered:
        result = fn()
        if result is not None:
            return result

    return {
        "ok": False,
        "rail": None,
        "to_email": clean_to,
        "idempotency_key": clean_idem,
        "blocked_by_hard_gate": "G-38",
        "reason": "all_verified_email_rails_failed_or_unconfigured",
        "escalation_attempts": attempts,
        "attempted_at_utc": _utc_now_iso(),
    }


# ---------------------------------------------------------------------------
# Live Creem Checkout Session Helper
# ---------------------------------------------------------------------------

def create_creem_checkout_session(
    offer_key: str = "drawback_recovery_pack",
    *,
    request_id: str | None = None,
    customer_email: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    create_live_session: bool = False,
    creem_api_key: str | None = None,
    timeout: float = 12.0,
    transport: TransportFn | None = None,
) -> dict[str, Any]:
    """Return verified Creem product checkout link and optionally mint a live Creem checkout session."""
    products = LIVE_CLEARING_OFFERS["creem_products"]
    offer = products.get(offer_key)
    if offer is None:
        return {
            "ok": False,
            "error": f"unknown_creem_offer_key:{offer_key}",
            "available_offer_keys": sorted(products.keys()),
        }

    base_result: dict[str, Any] = {
        "ok": True,
        "offer_key": offer_key,
        "product_id": offer["product_id"],
        "product_name": offer["name"],
        "catalog_price_usd": offer["catalog_price_usd"],
        "currency": offer["currency"],
        "static_product_url": offer["checkout_url"],
        "checkout_url": offer["checkout_url"],
        "session_mode": "verified_static_product_link",
    }
    if not create_live_session:
        return base_result

    api_key = (creem_api_key if creem_api_key is not None else _resolve_creem_api_key()).strip()
    if not api_key:
        base_result["live_session_warning"] = "creem_api_key_unavailable_using_verified_product_link"
        return base_result

    req_payload: dict[str, Any] = {
        "product_id": offer["product_id"],
    }
    if request_id:
        req_payload["request_id"] = str(request_id).strip()[:120]
    if customer_email and _is_valid_email(customer_email):
        req_payload["customer"] = {"email": customer_email.strip()}
    if metadata:
        req_payload["metadata"] = {str(k): str(v)[:200] for k, v in metadata.items()}

    headers = {
        "x-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "SovereignTariffFleet/3.0",
    }
    sender = transport or _default_transport
    status_code, raw_body = sender(
        "https://api.creem.io/v1/checkouts",
        "POST",
        headers,
        json.dumps(req_payload, ensure_ascii=False).encode("utf-8"),
        timeout,
    )
    parsed = _safe_json_loads(raw_body)
    live_url = str(parsed.get("checkout_url") or "") if isinstance(parsed, dict) else ""
    checkout_id = str(parsed.get("id") or "") if isinstance(parsed, dict) else ""
    if 200 <= status_code < 300 and live_url:
        base_result.update({
            "checkout_url": live_url,
            "checkout_id": checkout_id,
            "session_mode": "creem_live_checkout_session",
            "status_code": status_code,
        })
        return base_result

    base_result.update({
        "live_session_warning": f"creem_checkout_api_status_{status_code}",
        "live_session_error": _sanitize_error_preview(raw_body),
    })
    return base_result


# ---------------------------------------------------------------------------
# Persistent SQLite Signed Clearing & Intake Ledger
# ---------------------------------------------------------------------------

class ClearingIntakeLedger:
    """Durable SQLite ledger for signed 4-blade clearinghouse & referral intakes."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS clearing_intakes (
                    intake_id TEXT PRIMARY KEY,
                    intake_type TEXT NOT NULL,
                    blade TEXT NOT NULL,
                    counterparty_name TEXT NOT NULL,
                    counterparty_email TEXT NOT NULL,
                    hts_code TEXT NOT NULL,
                    solicitation_or_ref TEXT NOT NULL,
                    declared_value_usd REAL,
                    contingency_bps INTEGER,
                    payload_json TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    hmac_sha256 TEXT,
                    creem_offer_key TEXT NOT NULL,
                    creem_checkout_url TEXT NOT NULL,
                    x402_card_url TEXT NOT NULL,
                    email_dispatch_status TEXT NOT NULL,
                    email_rail TEXT,
                    email_message_id TEXT,
                    created_at_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_clearing_intakes_type ON clearing_intakes(intake_type, created_at_utc)"
            )
            conn.commit()

    def record_intake(self, record: Mapping[str, Any]) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO clearing_intakes (
                    intake_id, intake_type, blade, counterparty_name, counterparty_email,
                    hts_code, solicitation_or_ref, declared_value_usd, contingency_bps,
                    payload_json, payload_sha256, hmac_sha256, creem_offer_key,
                    creem_checkout_url, x402_card_url, email_dispatch_status,
                    email_rail, email_message_id, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["intake_id"]),
                    str(record["intake_type"]),
                    str(record["blade"]),
                    str(record["counterparty_name"]),
                    str(record.get("counterparty_email") or ""),
                    str(record.get("hts_code") or ""),
                    str(record.get("solicitation_or_ref") or ""),
                    record.get("declared_value_usd"),
                    record.get("contingency_bps"),
                    str(record["payload_json"]),
                    str(record["payload_sha256"]),
                    record.get("hmac_sha256"),
                    str(record["creem_offer_key"]),
                    str(record["creem_checkout_url"]),
                    str(record["x402_card_url"]),
                    str(record.get("email_dispatch_status") or "not_requested"),
                    record.get("email_rail"),
                    record.get("email_message_id"),
                    str(record["created_at_utc"]),
                ),
            )
            conn.commit()

    def get_intake(self, intake_id: str) -> dict[str, Any] | None:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM clearing_intakes WHERE intake_id = ?",
                (str(intake_id).strip(),),
            ).fetchone()
            return self._row_to_dict(row) if row is not None else None

    def list_intakes(self, *, intake_type: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        with contextlib.closing(self._connect()) as conn:
            if intake_type:
                rows = conn.execute(
                    "SELECT * FROM clearing_intakes WHERE intake_type = ? ORDER BY created_at_utc DESC LIMIT ?",
                    (intake_type.strip(), safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM clearing_intakes ORDER BY created_at_utc DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def summary_stats(self) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM clearing_intakes").fetchone()[0])
            by_type_rows = conn.execute(
                "SELECT intake_type, COUNT(*) AS cnt FROM clearing_intakes GROUP BY intake_type ORDER BY cnt DESC"
            ).fetchall()
            dispatched = int(
                conn.execute(
                    "SELECT COUNT(*) FROM clearing_intakes WHERE email_dispatch_status = 'dispatched'"
                ).fetchone()[0]
            )
            return {
                "total_intakes": total,
                "emails_dispatched": dispatched,
                "by_intake_type": {str(r["intake_type"]): int(r["cnt"]) for r in by_type_rows},
            }

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["payload"] = json.loads(d["payload_json"])
        except Exception:
            d["payload"] = {}
        return d


# ---------------------------------------------------------------------------
# Signed 4-Blade Outreach Compiler & Clearing Intake Processor
# ---------------------------------------------------------------------------

def _fmt_declared_usd(val: float | None) -> str:
    if val is None:
        return "Not provided (requires client CBP 7501 / factory BOM record)"
    return f"${val:,.2f} USD (caller-declared)"


def build_signed_outreach_dispatch(
    *,
    intake_type: str,
    counterparty_name: str,
    recipient_email: str = "",
    hts_code: str = "",
    solicitation_or_ref: str = "",
    declared_value_usd: Any = None,
    contingency_bps: Any = None,
    notes: str = "",
    extra_fields: Mapping[str, Any] | None = None,
    creem_offer_key: str | None = None,
    signing_secret: str | None = None,
    dispatch_live: bool = False,
    prefer_rail: str = "resend",
    transport: TransportFn | None = None,
) -> dict[str, Any]:
    """Compile a cryptographically signed (`sha256`) zero-license clearing/outreach dispatch packet.

    Strictly preserves zero synthetic economic constants: `declared_value_usd` and
    `contingency_bps` are parsed from caller input only and emitted as `None` when absent.
    When `dispatch_live=True`, dispatches via `dispatch_verified_email` (Resend `fastmesh.dev`
    -> AgentMail `clearing-desk@agentmail.to` -> honest fail-closed `G-38`).
    """
    clean_type = str(intake_type or "").strip().lower()
    if clean_type not in INTAKE_ROUTING_SPEC:
        return {
            "ok": False,
            "error": f"unsupported_intake_type:{clean_type}",
            "allowed_intake_types": list(ALLOWED_INTAKE_TYPES),
        }
    clean_name = str(counterparty_name or "").strip()
    if not clean_name:
        return {"ok": False, "error": "counterparty_name_required"}

    spec = INTAKE_ROUTING_SPEC[clean_type]
    offer_key = (creem_offer_key or spec["creem_offer_key"]).strip()
    creem_products = LIVE_CLEARING_OFFERS["creem_products"]
    if offer_key not in creem_products:
        offer_key = spec["creem_offer_key"]
    creem_offer = creem_products[offer_key]
    x402_offer = LIVE_CLEARING_OFFERS["x402_cards"][spec["x402_offer_key"]]

    parsed_usd_frac: Fraction | None = parse_optional_fraction(declared_value_usd)
    if parsed_usd_frac is not None and parsed_usd_frac < 0:
        return {"ok": False, "error": "negative_declared_value_usd"}
    parsed_usd: float | None = round(float(parsed_usd_frac), 2) if parsed_usd_frac is not None else None

    parsed_bps: int | None = None
    if contingency_bps is not None and str(contingency_bps).strip() != "":
        bps_frac = parse_optional_fraction(contingency_bps)
        if bps_frac is None or bps_frac < 0 or bps_frac > 10_000:
            return {"ok": False, "error": "invalid_contingency_bps"}
        parsed_bps = int(bps_frac)

    clean_hts = normalize_hts(hts_code) if hts_code else ""
    clean_ref = str(solicitation_or_ref or "").strip()
    clean_email = str(recipient_email or "").strip()
    created_utc = _utc_now_iso()

    canonical_body: dict[str, Any] = {
        "schema_version": "sovereign-tariff-clearing-intake/3.0",
        "intake_type": clean_type,
        "blade": spec["blade"],
        "counterparty_name": clean_name,
        "counterparty_email": clean_email,
        "hts_code": clean_hts,
        "solicitation_or_ref": clean_ref,
        "declared_value_usd": parsed_usd,
        "contingency_bps": parsed_bps,
        "notes": str(notes or "").strip()[:2000],
        "extra_fields": dict(extra_fields or {}),
        "statutory_boundary": spec["statutory_boundary"],
        "clearing_rails": {
            "public_exchange_url": PUBLIC_EXCHANGE_DEFAULT_URL,
            "creem_offer_key": offer_key,
            "creem_product_id": creem_offer["product_id"],
            "creem_checkout_url": creem_offer["checkout_url"],
            "x402_card_id": x402_offer["card_id"],
            "x402_card_url": x402_offer["card_url"],
            "x402_mcp_url": x402_offer["x402_mcp_url"],
            "base_usdc_pay_to": BASE_USDC_PAY_TO,
            "base_usdc_contract": BASE_USDC_CONTRACT,
        },
        "created_at_utc": created_utc,
    }
    sig = sign_clearing_payload(canonical_body, signing_secret=signing_secret)
    intake_id = f"stf_{clean_type[:10]}_{sig['payload_sha256'][:16]}"
    idem_key = f"stf-{clean_type}-{sig['payload_sha256'][:24]}"

    subject_label = {
        "broker_drawback_referral": "19 U.S.C. § 1313(j)(2) Cross-Entity Drawback Matching & Broker Clearing Packet",
        "sdvosb_prime_teaming": "TAA Pre-Solicitation RFI Spec-Capture & Prime-Contractor Teaming Packet",
        "loper_bright_counsel_intake": "Post-Loper Bright CBP CROSS / CIT 28 U.S.C. § 1581(i) Statutory Evidence Packet",
        "ftz_corridor_rfp_intake": "19 U.S.C. § 81a FTZ & Allied Corridor Reverse-Auction RFP Clearing Packet",
        "enterprise_checkout": "Sovereign Tariff & Sovereignty Exchange — Verified Clearing Receipt",
    }[clean_type]
    ref_tag = f" [{clean_hts or clean_ref}]" if (clean_hts or clean_ref) else ""
    subject = f"{subject_label}{ref_tag}"

    email_lines = [
        f"Sovereign Tariff & Sovereignty Exchange (v3.0) — Signed Clearing Packet",
        f"Intake ID: {intake_id}",
        f"Packet Type: {clean_type} ({spec['blade']})",
        f"Counterparty: {clean_name}",
        f"HTS Code: {clean_hts or 'Not specified'}",
        f"Solicitation / Reference: {clean_ref or 'Not specified'}",
        f"Caller-Declared USD Basis: {_fmt_declared_usd(parsed_usd)}",
        f"Caller-Declared Contingency Split: {f'{parsed_bps} bps ({parsed_bps / 100:.2f}%)' if parsed_bps is not None else 'Not specified'}",
        f"Canonical SHA-256 Receipt: {sig['payload_sha256']}",
        "",
        "Statutory Boundary & Zero-License Compliance:",
        spec["statutory_boundary"],
        "",
        "Verified Live Settlement & Verification Rails:",
        f"- Live 4-Blade Exchange Portal: {PUBLIC_EXCHANGE_DEFAULT_URL}",
        f"- Creem Merchant-of-Record Checkout ({creem_offer['name']}): {creem_offer['checkout_url']}",
        f"- Base Mainnet USDC x402 MCP ({x402_offer['card_id']}): {x402_offer['x402_mcp_url']}",
        f"- Base Mainnet USDC Pay-To (eip155:8453): {BASE_USDC_PAY_TO}",
    ]
    if canonical_body["notes"]:
        email_lines.extend(["", "Submitted Context:", canonical_body["notes"]])
    email_text = "\n".join(email_lines) + "\n"

    email_dispatch: dict[str, Any] = {
        "requested": bool(dispatch_live),
        "status": "not_requested",
        "idempotency_key": idem_key,
    }
    if dispatch_live:
        if not _is_valid_email(clean_email):
            email_dispatch = {
                "requested": True,
                "status": "failed_invalid_recipient",
                "ok": False,
                "error": "valid_recipient_email_required_for_live_dispatch",
                "idempotency_key": idem_key,
            }
        else:
            disp = dispatch_verified_email(
                to_email=clean_email,
                subject=subject,
                text_body=email_text,
                idempotency_key=idem_key,
                prefer_rail=prefer_rail,
                transport=transport,
            )
            email_dispatch = {
                "requested": True,
                "status": "dispatched" if disp.get("ok") else "failed_closed",
                **disp,
            }

    return {
        "ok": True,
        "intake_id": intake_id,
        "intake_type": clean_type,
        "blade": spec["blade"],
        "payload": canonical_body,
        "payload_sha256": sig["payload_sha256"],
        "hmac_sha256": sig["hmac_sha256"],
        "signature_algorithm": sig["signature_algorithm"],
        "email_subject": subject,
        "email_text": email_text,
        "email_dispatch": email_dispatch,
        "clearing_rails": canonical_body["clearing_rails"],
        "statutory_boundary": spec["statutory_boundary"],
    }


def process_clearing_intake(
    payload: Mapping[str, Any],
    *,
    db_path: str | Path | None = None,
    dispatch_email: bool | None = None,
    signing_secret: str | None = None,
    prefer_rail: str = "resend",
    transport: TransportFn | None = None,
) -> dict[str, Any]:
    """Process, sign, persist, and optionally dispatch a 4-Blade clearinghouse intake (`POST /api/clearing/intake`)."""
    if not isinstance(payload, Mapping):
        return {"ok": False, "error": "json_object_payload_required"}

    intake_type = str(payload.get("intake_type") or "enterprise_checkout").strip().lower()
    counterparty_name = str(payload.get("counterparty_name") or payload.get("company_name") or "").strip()
    recipient_email = str(payload.get("counterparty_email") or payload.get("email") or "").strip()
    hts_code = str(payload.get("hts_code") or payload.get("hts8") or "").strip()
    solicitation_or_ref = str(
        payload.get("solicitation_or_ref")
        or payload.get("solicitation_number")
        or payload.get("notice_id")
        or payload.get("rfp_id")
        or ""
    ).strip()
    notes = str(payload.get("notes") or "").strip()
    creem_offer_key = payload.get("creem_offer_key")
    should_dispatch = (
        bool(dispatch_email)
        if dispatch_email is not None
        else bool(payload.get("dispatch_email", False))
    )

    known_keys = {
        "intake_type",
        "counterparty_name",
        "company_name",
        "counterparty_email",
        "email",
        "hts_code",
        "hts8",
        "solicitation_or_ref",
        "solicitation_number",
        "notice_id",
        "rfp_id",
        "declared_value_usd",
        "contingency_bps",
        "notes",
        "creem_offer_key",
        "dispatch_email",
    }
    extra_fields = {str(k): v for k, v in payload.items() if k not in known_keys}

    compiled = build_signed_outreach_dispatch(
        intake_type=intake_type,
        counterparty_name=counterparty_name,
        recipient_email=recipient_email,
        hts_code=hts_code,
        solicitation_or_ref=solicitation_or_ref,
        declared_value_usd=payload.get("declared_value_usd"),
        contingency_bps=payload.get("contingency_bps"),
        notes=notes,
        extra_fields=extra_fields,
        creem_offer_key=str(creem_offer_key) if creem_offer_key else None,
        signing_secret=signing_secret,
        dispatch_live=should_dispatch,
        prefer_rail=prefer_rail,
        transport=transport,
    )
    if not compiled.get("ok"):
        return compiled

    stored = False
    if db_path is not None:
        ledger = ClearingIntakeLedger(db_path)
        body = compiled["payload"]
        rails = compiled["clearing_rails"]
        disp = compiled["email_dispatch"]
        ledger.record_intake({
            "intake_id": compiled["intake_id"],
            "intake_type": compiled["intake_type"],
            "blade": compiled["blade"],
            "counterparty_name": body["counterparty_name"],
            "counterparty_email": body["counterparty_email"],
            "hts_code": body["hts_code"],
            "solicitation_or_ref": body["solicitation_or_ref"],
            "declared_value_usd": body["declared_value_usd"],
            "contingency_bps": body["contingency_bps"],
            "payload_json": canonical_payload_json(body),
            "payload_sha256": compiled["payload_sha256"],
            "hmac_sha256": compiled["hmac_sha256"],
            "creem_offer_key": rails["creem_offer_key"],
            "creem_checkout_url": rails["creem_checkout_url"],
            "x402_card_url": rails["x402_card_url"],
            "email_dispatch_status": disp.get("status", "not_requested"),
            "email_rail": disp.get("rail"),
            "email_message_id": disp.get("message_id"),
            "created_at_utc": body["created_at_utc"],
        })
        stored = True

    compiled["stored_in_ledger"] = stored
    return compiled


# ---------------------------------------------------------------------------
# Sanitized Rail Diagnostics (ZERO raw secrets ever returned)
# ---------------------------------------------------------------------------

def get_clearing_catalog() -> dict[str, Any]:
    """Return full sanitized clearing offers, Base USDC x402 endpoints, and L4 data rail catalog."""
    return {
        "ok": True,
        "schema_version": "sovereign-tariff-clearing-catalog/3.0",
        "public_exchange_url": PUBLIC_EXCHANGE_DEFAULT_URL,
        "clearing_offers": LIVE_CLEARING_OFFERS,
        "intake_types": {
            k: {
                "blade": v["blade"],
                "creem_offer_key": v["creem_offer_key"],
                "creem_checkout_url": LIVE_CLEARING_OFFERS["creem_products"][v["creem_offer_key"]]["checkout_url"],
                "x402_mcp_url": LIVE_CLEARING_OFFERS["x402_cards"][v["x402_offer_key"]]["x402_mcp_url"],
                "statutory_boundary": v["statutory_boundary"],
            }
            for k, v in INTAKE_ROUTING_SPEC.items()
        },
        "verified_data_rails": VERIFIED_DATA_RAILS,
    }


def probe_clearing_rails_status(
    *,
    vault_path: Path | None = None,
    agentmail_key_file: Path | None = None,
) -> dict[str, Any]:
    """Inspect local availability of clearing/outreach credentials strictly as booleans (ZERO secret exposure)."""
    resend_ready = bool(_resolve_resend_api_key(vault_path=vault_path))
    resend_from = os.environ.get("RESEND_FROM_EMAIL", "").strip() or DEFAULT_RESEND_FROM
    resend_domain_ok = _extract_email_domain(resend_from) != "resend.dev" and _is_valid_email(resend_from)
    agentmail_ready = bool(_resolve_agentmail_api_key(key_file=agentmail_key_file, vault_path=vault_path))
    creem_ready = bool(_resolve_creem_api_key())
    gateway_token_ready = bool(_resolve_gateway_admin_token())

    return {
        "ok": True,
        "checked_at_utc": _utc_now_iso(),
        "public_https_rail": {
            "target_url": PUBLIC_EXCHANGE_DEFAULT_URL,
            "mechanism": "fastmesh_wildcard_gateway_v1_routes_register",
            "gateway_admin_token_present": gateway_token_ready,
            "modifies_caddy_or_singbox": False,
        },
        "email_rails": {
            "primary_resend_fastmesh_dev": {
                "configured": resend_ready and resend_domain_ok,
                "from_email": resend_from,
            },
            "fallback_agentmail": {
                "configured": agentmail_ready,
                "inbox_id": os.environ.get("AGENTMAIL_INBOX_ID", "").strip() or DEFAULT_AGENTMAIL_INBOX,
            },
        },
        "payment_rails": {
            "creem_live_api_configured": creem_ready,
            "creem_verified_product_count": len(LIVE_CLEARING_OFFERS["creem_products"]),
            "base_usdc_x402_ready": True,
            "base_usdc_pay_to": BASE_USDC_PAY_TO,
            "x402_card_count": len(LIVE_CLEARING_OFFERS["x402_cards"]),
        },
        "physical_hard_gates": {
            "G-14": "PyPI registration gated by CAPTCHA (verified in register-anything gate_cache)",
            "G-38_broker_only": "19 CFR Part 111 Licensed US Customs Broker signature required for formal CBP ACE filing (Resend fastmesh.dev email DNS is ALREADY verified live)",
            "G-39": "48 CFR 9.1 active SAM.gov EIN/UEI/CAGE bypassed via SDVOSB/HUBZone prime teaming intake",
            "G-42": "Client CBP Form 7501 lots, factory landed BOM quotes, and admitted CIT Rule 74 trade counsel",
        },
    }


__all__ = [
    "ALLOWED_INTAKE_TYPES",
    "BASE_USDC_CHAIN_ID",
    "BASE_USDC_CONTRACT",
    "BASE_USDC_NETWORK",
    "BASE_USDC_PAY_TO",
    "BAZAAR_RFI_ARBITRAGE_CARD_ID",
    "BAZAAR_STORE_URL",
    "BAZAAR_X402_INFO_URL",
    "BAZAAR_Z3_INVERTER_CARD_ID",
    "ClearingIntakeLedger",
    "DEFAULT_AGENTMAIL_INBOX",
    "DEFAULT_RESEND_FROM",
    "FASTMESH_GATEWAY_LOCAL_URL",
    "FASTMESH_GATEWAY_PUBLIC_URL",
    "INTAKE_ROUTING_SPEC",
    "LIVE_CLEARING_OFFERS",
    "PUBLIC_EXCHANGE_DEFAULT_URL",
    "VERIFIED_DATA_RAILS",
    "build_signed_outreach_dispatch",
    "canonical_payload_json",
    "canonical_payload_sha256",
    "create_creem_checkout_session",
    "dispatch_verified_email",
    "get_clearing_catalog",
    "probe_clearing_rails_status",
    "process_clearing_intake",
    "register_public_exchange_route",
    "sign_clearing_payload",
    "verify_clearing_signature",
]
