"""Commercial Clearinghouse, Live Uncastrated 4-Stage X-Ray & Creem/x402/Resend Layer (v2.0)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
from pathlib import Path
from typing import Any, Sequence

from .live_feeds import (
    dispatch_verified_dossier_via_resend,
    fetch_eu_ted_tenders,
    fetch_federal_register,
    fetch_sam_gov_rfi_opportunities,
    fetch_sec_edgar_tariff_filers,
    fetch_usitc_hts,
    invoke_bazaar_card,
)
from .models import (
    DrawbackExportLot,
    DrawbackImportLot,
    GovConOpportunity,
    OriginSplitScenario,
    USITCRateSchedule,
)
from .z3_core import (
    evaluate_loper_bright_and_corridor,
    invert_tariff_tree,
    prove_drawback_match_and_optimize,
    solve_hts_drawback_statutory_frontier,
    solve_hts_rate_inversion_frontier,
    solve_taa_rfi_arbitrage,
)

BASE_USDC_PAY_TO = "0x3A12566500467fa34987BB54791E450680Aa4d7B"
BASE_USDC_CONTRACT = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
BAZAAR_Z3_INVERTER_URL = "https://bazaar.fastmesh.dev/card/z3_hts_tariff_drawback_inverter_live"
BAZAAR_RFI_ARBITRAGE_URL = "https://bazaar.fastmesh.dev/card/crossborder_rfi_taa_arbitrage_fleet_live"

# Commercial contingent & subscription settlement rails
CLEARING_OFFERS: dict[str, dict[str, Any]] = {
    "tariff_xray_x402": {
        "name": "Z3 Tariff-Tree & Drawback Inverter (Per-SKU / Entry Proof)",
        "rail": "Base Mainnet USDC (eip155:8453) x402",
        "price_usd": 0.25,
        "pay_to": BASE_USDC_PAY_TO,
        "url": BAZAAR_Z3_INVERTER_URL,
    },
    "taa_rfi_arbitrage_x402": {
        "name": "TAA Pre-Solicitation RFI Spec-Capture & Bid Cliff Compiler",
        "rail": "Base Mainnet USDC (eip155:8453) x402",
        "price_usd": 0.50,
        "pay_to": BASE_USDC_PAY_TO,
        "url": BAZAAR_RFI_ARBITRAGE_URL,
    },
    "contingent_drawback_split": {
        "name": "19 U.S.C. 1313(j)(2) Drawback Recovery Contingency Clearing",
        "rail": "25% Contingency Split on Settled US Treasury Refund ($0 Upfront; via Licensed Broker G-38)",
        "contingency_bps": 2500,
    },
    "corridor_enterprise_retainer": {
        "name": "Sovereign FTZ / USMCA / TAA Corridor Turnkey Structuring",
        "rail": "Creem Merchant-of-Record / Enterprise Invoice",
        "creem_checkout_url": "https://www.creem.io/product/prod_Tg3mwBcmtAL6Rh5WNZVlA",
    },
}


def run_live_tariff_xray(
    *,
    hts_or_keyword: str = "8507.60",
    sec_query: str = '"Section 301" "tariff" "China"',
    sam_query: str = "inverter OR converter OR sensor OR router",
    proposed_origin_iso2: str = "MX",
    import_lots: Sequence[DrawbackImportLot] | None = None,
    export_lots: Sequence[DrawbackExportLot] | None = None,
    origin_scenario: OriginSplitScenario | None = None,
    incumbent_unit_benchmark_usd: Fraction | None = None,
    landed_unit_cost_usd: Fraction | None = None,
    annual_imported_cogs_usd: Fraction | None = None,
    compose_bazaar: bool = False,
) -> dict[str, Any]:
    """Execute uncastrated live 4-stage X-Ray across official US/EU feeds & real Z3 solver (ZERO synthetic fallbacks)."""
    hubs_for_lookup = tuple(dict.fromkeys([proposed_origin_iso2.strip().upper() or "MX", "CN", "MX", "CA", "SG", "KR", "PL", "VN", "GB", "JP", "TW"]))
    hts_res = fetch_usitc_hts(hts_or_keyword, limit=12, candidate_hubs=hubs_for_lookup)
    sec_301 = fetch_sec_edgar_tariff_filers(sec_query, limit=6, enrich_xbrl=True)
    sec_drawback = fetch_sec_edgar_tariff_filers('"duty drawback" "customs"', forms="10-K", limit=5, enrich_xbrl=True)
    sam_res = fetch_sam_gov_rfi_opportunities(sam_query, notice_types="r,p,o", size=6, enrich_details=True)
    ted_res = fetch_eu_ted_tenders(limit=4)
    fedreg_301 = fetch_federal_register('"Section 301" tariff', per_page=6)

    schedule: USITCRateSchedule | None = hts_res.get("schedule") if isinstance(hts_res.get("schedule"), USITCRateSchedule) else None
    resolved_hts: str | None = schedule.hts8 if schedule is not None else None

    # Stage 1: Real lot optimization when CBP 7501 lots supplied; else real Z3 USITC statutory frontier (None USD)
    partial_lots_supplied = bool(import_lots) != bool(export_lots)
    if import_lots and export_lots:
        stage1_res = prove_drawback_match_and_optimize(import_lots, export_lots)
    elif schedule is not None:
        stage1_res = solve_hts_drawback_statutory_frontier(schedule)
    else:
        stage1_res = {
            "ok": False,
            "mode": "usitc_hts_unresolved",
            "error": hts_res.get("error", "no_matching_hts8_schedule"),
            "total_recoverable_refund_usd": None,
            "clearing_fee_usd": None,
            "client_net_recovery_usd": None,
        }
    if partial_lots_supplied:
        stage1_res["partial_drawback_lots_warning"] = (
            "Both import_lots and export_lots are required for 19 U.S.C. 1313(j)(2) lot matching; "
            "fell back to USITC statutory frontier."
        )

    # Stage 2: Real Z3 BOM inversion when OriginSplitScenario supplied; else real Z3 USITC rate frontier (None USD)
    if origin_scenario is not None:
        stage2_res = invert_tariff_tree(
            origin_scenario,
            usitc_special_fta_iso2=schedule.special_fta_iso2 if schedule is not None else None,
        )
    elif schedule is not None:
        stage2_res = solve_hts_rate_inversion_frontier(schedule)
    else:
        stage2_res = {
            "ok": False,
            "mode": "usitc_hts_unresolved",
            "error": hts_res.get("error", "no_matching_hts8_schedule"),
            "baseline_cn_direct_duty_usd": None,
            "best_lawful_route": {},
            "all_routes": [],
        }

    # Stage 3: Live SAM.gov (with Detail + USASpending) & EU TED v3 tenders (ZERO fabricated unit quotes)
    raw_opps: list[GovConOpportunity] = list(sam_res.get("opportunities") or []) + list(ted_res.get("opportunities") or [])
    if incumbent_unit_benchmark_usd is not None or landed_unit_cost_usd is not None:
        all_opps = [
            replace(
                o,
                incumbent_benchmark_unit_usd=(
                    o.incumbent_benchmark_unit_usd
                    if o.incumbent_benchmark_unit_usd is not None
                    else incumbent_unit_benchmark_usd
                ),
                our_landed_taa_unit_usd=(
                    o.our_landed_taa_unit_usd
                    if o.our_landed_taa_unit_usd is not None
                    else landed_unit_cost_usd
                ),
            )
            for o in raw_opps
        ]
    else:
        all_opps = raw_opps

    stage3_res = solve_taa_rfi_arbitrage(all_opps, proposed_origin_iso2=proposed_origin_iso2)

    # Stage 4: Structured Federal Register statutory classifier + Live USITC/Z3 Corridor Syndicate
    stage4_res = evaluate_loper_bright_and_corridor(
        fedreg_notices=fedreg_301.get("results") or [],
        sec_tariff_filers=(sec_301.get("filers") or []) + (sec_drawback.get("filers") or []),
        usitc_schedule=schedule,
        origin_inversion_result=stage2_res if origin_scenario is not None else None,
        annual_imported_cogs_usd=annual_imported_cogs_usd,
        current_effective_tariff_pct=(
            (schedule.general_mfn_rate or Fraction(0)) + schedule.effective_cn_ch99_rate
            if schedule is not None
            else None
        ),
    )

    bazaar_composed: dict[str, Any] = {}
    if compose_bazaar and resolved_hts:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        bazaar_composed["comtrade"] = invoke_bazaar_card(
            "sg_un_comtrade_wits_hs_tariff_trade_flow",
            {"hs_code": resolved_hts[:6], "reporter": "USA", "partner": "CHN", "flow": "BOTH", "year": 2024},
            idem_key=f"xray_comtrade_{resolved_hts[:6]}_{ts}",
            max_price_micros=5000,
        )
        bazaar_composed["govcon"] = invoke_bazaar_card(
            "us_govcon_renewal_cliff_and_pricing_intel",
            {"mode": "live", "award_tier": "mid_market", "codes": ["541511", "7A21"], "max_cliffs": 5},
            idem_key=f"xray_govcon_{ts}",
            max_price_micros=6000,
        )

    packet = {
        "ok": True,
        "schema_version": "sovereign-tariff-xray/2.0",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "query": hts_or_keyword,
        "resolved_hts8": resolved_hts,
        "live_sources_status": {
            "usitc_hts": hts_res.get("ok"),
            "usitc_ch99_notes": (hts_res.get("ch99_notes_status") or {}).get("ok"),
            "sec_edgar_301": sec_301.get("ok"),
            "sec_edgar_drawback": sec_drawback.get("ok"),
            "sam_gov_rfi": sam_res.get("ok"),
            "eu_ted_v3": ted_res.get("ok"),
            "federal_register": fedreg_301.get("ok"),
        },
        "usitc_ch99_notes_status": hts_res.get("ch99_notes_status"),
        "usitc_hts_sample": (hts_res.get("rows") or [])[:4],
        "usitc_ch99_sample": (hts_res.get("ch99_rows") or [])[:8],
        "stage1_drawback": stage1_res,
        "stage2_origin_inversion": stage2_res,
        "stage3_rfi_taa_arbitrage": stage3_res,
        "stage4_loper_bright_corridor": stage4_res,
        "bazaar_composed": bazaar_composed,
        "clearing_offers": CLEARING_OFFERS,
    }
    packet["packet_sha256"] = hashlib.sha256(
        json.dumps(packet, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    return packet


def _fmt_opt_usd(val: Any) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"${val:,.2f}"
    return "N/A (requires client CBP 7501 / BOM input)"


def write_prospect_dossier_md(packet: dict[str, Any], out_path: Path) -> Path:
    """Render an honest, zero-fabrication statutory tariff-recovery & TAA-GovCon dossier in Markdown."""
    s1 = packet.get("stage1_drawback", {})
    s2 = packet.get("stage2_origin_inversion", {})
    s3 = packet.get("stage3_rfi_taa_arbitrage", {})
    s4 = packet.get("stage4_loper_bright_corridor", {})
    lines = [
        f"# Sovereign Tariff, Drawback & TAA GovCon Recovery Dossier (`{packet.get('resolved_hts8') or packet.get('query')}`)",
        "",
        f"- **Schema / Generated (UTC)**: `{packet.get('schema_version', '2.0')}` · `{packet.get('generated_at_utc')}`",
        f"- **Packet SHA-256**: `{packet.get('packet_sha256')}`",
        f"- **Live Upstream Verification**: `{json.dumps(packet.get('live_sources_status'))}`",
        "",
        "## 1. Stage 1 — 19 U.S.C. § 1313(j)(2) Drawback Statutory Frontier / Lot Verification",
        f"- **Mode**: `{s1.get('mode')}` | **Solver Backend**: `{s1.get('solver_backend')}`",
        f"- **Live USITC MFN Rate**: `{s1.get('live_general_mfn_rate_pct')}%` | **Observed Ch.99 Max Add**: `{s1.get('live_observed_ch99_max_add_pct')}%`",
        f"- **Recoverable Duty Pool**: `{_fmt_opt_usd(s1.get('total_recoverable_refund_usd'))}`",
        f"- **Proof SHA-256**: `{s1.get('proof_sha256')}`",
        "",
        "## 2. Stage 2 — Z3 Origin-Split, USITC FTA & FTZ Rate Inversion",
        f"- **Mode**: `{s2.get('mode')}` | **Solver Backend**: `{s2.get('solver_backend')}`",
        f"- **Direct CN Baseline Duty / Unit**: `{_fmt_opt_usd(s2.get('baseline_cn_direct_duty_usd'))}`",
        f"- **Best Lawful Route**: `{json.dumps(s2.get('best_lawful_route'))}`",
        "",
        "## 3. Stage 3 — Live SAM.gov (Detail + USASpending) & EU TED v3 Opportunities",
        f"- **Active Opportunities Analyzed**: `{s3.get('opportunities_analyzed', 0)}` (`RFI Spec-Capture`: `{s3.get('rfi_spec_capture_count', 0)}`)",
    ]
    for opp in (s3.get("ranked_opportunities") or [])[:5]:
        val_str = (
            f"{opp.get('published_currency') or 'USD'} {opp.get('published_value_native'):,.2f}"
            if isinstance(opp.get("published_value_native"), (int, float))
            else (
                f"USASpending NAICS median ${opp.get('usaspending_historical_median_award_usd'):,.2f}"
                if isinstance(opp.get("usaspending_historical_median_award_usd"), (int, float))
                else "IGCE not published"
            )
        )
        lines.append(
            f"- `[{opp.get('source')} | {opp.get('notice_type')} | {val_str}]` **{opp.get('title')}** (`{opp.get('deadline')}`) -> {opp.get('url')}"
        )
    lines.extend([
        "",
        "## 4. Stage 4 — Live SEC EDGAR XBRL Filers & Federal Register Statutory Notices",
    ])
    for filer in (s4.get("sec_edgar_top_targets") or [])[:8]:
        cogs_str = (
            f"XBRL COGS=${filer['xbrl_annual_cogs_usd']:,.0f} (FY{filer.get('xbrl_cogs_fy')})"
            if isinstance(filer.get("xbrl_annual_cogs_usd"), (int, float))
            else "XBRL COGS=N/A"
        )
        lines.append(
            f"- **{filer.get('display_name')}** (`CIK {filer.get('cik')}`, `{filer.get('form')}` {filer.get('file_date')}, {cogs_str}, website=`{filer.get('website', '')}`)"
        )
    lines.extend([
        "",
        "## 5. Instant Clearing, Hard Gates & Settlement",
        f"- **Bazaar Z3 Tariff Inverter (`$0.25` x402 Base USDC)**: {BAZAAR_Z3_INVERTER_URL}",
        f"- **Bazaar RFI TAA Arbitrage (`$0.50` x402 Base USDC)**: {BAZAAR_RFI_ARBITRAGE_URL}",
        f"- **Enterprise Corridor Turnkey Checkout (Creem)**: {CLEARING_OFFERS['corridor_enterprise_retainer']['creem_checkout_url']}",
        "- **Physical/License Hard Gates**: `G-38` (Licensed US Customs Broker 19 CFR 111 + Custom Resend DNS) · `G-39` (SAM.gov UEI/CAGE + TAA Mfg Teaming) · `G-42` (Client CBP 7501 Lots, Factory BOMs & US CIT Counsel)",
    ])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


__all__ = [
    "BASE_USDC_CONTRACT",
    "BASE_USDC_PAY_TO",
    "BAZAAR_RFI_ARBITRAGE_URL",
    "BAZAAR_Z3_INVERTER_URL",
    "CLEARING_OFFERS",
    "dispatch_verified_dossier_via_resend",
    "run_live_tariff_xray",
    "write_prospect_dossier_md",
]
