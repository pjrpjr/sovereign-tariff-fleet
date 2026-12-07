"""Commercial Clearinghouse, Opportunity Dossier Synthesis & Creem/x402 Checkout Layer."""

from __future__ import annotations

from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
from pathlib import Path
from typing import Any

from .live_feeds import (
    fetch_eu_ted_tenders,
    fetch_federal_register,
    fetch_sam_gov_rfi_opportunities,
    fetch_sec_edgar_tariff_filers,
    fetch_usitc_hts,
    invoke_bazaar_card,
)
from .models import (
    BOMComponent,
    DrawbackExportLot,
    DrawbackImportLot,
    OriginSplitScenario,
)
from .z3_core import (
    evaluate_loper_bright_and_corridor,
    invert_tariff_tree,
    prove_drawback_match_and_optimize,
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
        "rail": "25% Contingency Split on Settled US Treasury Refund ($0 Upfront)",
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
    hts_or_keyword: str = "8504.40",
    sec_query: str = '"Section 301" "tariff" "China"',
    sam_query: str = "inverter OR converter OR sensor OR router",
    compose_bazaar: bool = False,
) -> dict[str, Any]:
    """Execute end-to-end live 4-stage X-Ray across official US/EU feeds and Z3 solver."""
    hts_res = fetch_usitc_hts(hts_or_keyword, limit=8)
    sec_301 = fetch_sec_edgar_tariff_filers(sec_query, limit=6)
    sec_drawback = fetch_sec_edgar_tariff_filers('"duty drawback" "customs"', forms="10-K", limit=5)
    sam_res = fetch_sam_gov_rfi_opportunities(sam_query, notice_types="r,p,o", size=6)
    ted_res = fetch_eu_ted_tenders(limit=4)
    fedreg_301 = fetch_federal_register('"Section 301" tariff', per_page=5)

    # Synthesize sample Z3 verification over live-observed HTS rate
    live_mfn_pct = 0.0
    resolved_hts = "85044095"
    for row in hts_res.get("rows", []):
        if row.get("hts_digits") and len(row["hts_digits"]) >= 8:
            resolved_hts = row["hts_digits"][:8]
            if row.get("general_mfn_pct") is not None:
                live_mfn_pct = float(row["general_mfn_pct"])
                break

    mfn_frac = Fraction(str(round(live_mfn_pct, 4))) / 100
    scenario = OriginSplitScenario(
        sku_id=f"LIVE-HTS-{resolved_hts}",
        product_name=f"Edge AIoT Power Module ({hts_or_keyword})",
        destination_iso2="US",
        finished_hts_code=resolved_hts,
        finished_mfn_rate=mfn_frac,
        finished_sec301_rate_if_cn=Fraction(25, 100),
        total_retail_or_b2b_price_usd=Fraction(400),
        components=(
            BOMComponent(
                part_id="CN-PCBA-CORE",
                description="Bare power PCB & magnetics module",
                origin_iso2="CN",
                hts_code="85049096",
                unit_cost_usd=Fraction(65),
                base_mfn_rate=Fraction(0),
                sec301_rate=Fraction(25, 100),
                undergoes_tariff_shift=True,
            ),
            BOMComponent(
                part_id="MX-CHASSIS-CAL",
                description="Thermal chassis + final calibration + firmware harness",
                origin_iso2="MX",
                hts_code="85044095",
                unit_cost_usd=Fraction(95),
                base_mfn_rate=Fraction(0),
                sec301_rate=Fraction(0),
                undergoes_tariff_shift=True,
            ),
        ),
        local_assembly_value_add_usd=Fraction(40),
        local_substance_kwh_monthly=8500,
        local_substance_ftes=14,
        hardware_standalone_base_utility=True,
        post_import_ai_optional=True,
        software_not_condition_of_sale=True,
        post_import_intelligence_value_usd=Fraction(180),
        rvc_threshold_pct=Fraction(35, 100),
    )
    stage2_res = invert_tariff_tree(scenario)

    # Stage 1 sample verification anchored on live HTS8
    imp_lot = DrawbackImportLot(
        lot_id=f"IMP-{resolved_hts}-01",
        importer_name=(sec_301.get("filers") or [{}])[0].get("display_name", "US Importer A"),
        hts_code=resolved_hts,
        import_date="2025-02-15",
        qty_units=10000,
        unit_value_usd=Fraction(120),
        mfn_duty_paid_usd=Fraction(1200000) * mfn_frac,
        sec301_duty_paid_usd=Fraction(300000),
        origin_iso2="CN",
    )
    exp_lot = DrawbackExportLot(
        lot_id=f"EXP-{resolved_hts}-01",
        exporter_name=(sec_drawback.get("filers") or [{}])[0].get("display_name", "US Exporter B"),
        hts_code=resolved_hts,
        export_date="2026-09-01",
        qty_units=6500,
        hypothetical_import_duty_per_unit_usd=Fraction(30),
        unused_in_us=True,
        same_party_as_importer=False,
        documented_possession_transfer_chain=True,
        waiver_19cfr_190_82_signed=True,
        destination_iso2="CA",
    )
    stage1_res = prove_drawback_match_and_optimize([imp_lot], [exp_lot])

    all_opps = list(sam_res.get("opportunities") or []) + list(ted_res.get("opportunities") or [])
    stage3_res = solve_taa_rfi_arbitrage(all_opps, proposed_origin_iso2="MX")
    stage4_res = evaluate_loper_bright_and_corridor(
        fedreg_notices=fedreg_301.get("results") or [],
        sec_tariff_filers=(sec_301.get("filers") or []) + (sec_drawback.get("filers") or []),
    )

    bazaar_composed: dict[str, Any] = {}
    if compose_bazaar:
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
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "query": hts_or_keyword,
        "resolved_hts8": resolved_hts,
        "live_sources_status": {
            "usitc_hts": hts_res.get("ok"),
            "sec_edgar_301": sec_301.get("ok"),
            "sec_edgar_drawback": sec_drawback.get("ok"),
            "sam_gov_rfi": sam_res.get("ok"),
            "eu_ted_v3": ted_res.get("ok"),
            "federal_register": fedreg_301.get("ok"),
        },
        "usitc_hts_sample": (hts_res.get("rows") or [])[:4],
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


def write_prospect_dossier_md(packet: dict[str, Any], out_path: Path) -> Path:
    """Render an actionable contingent tariff-recovery & TAA-GovCon dossier in Markdown."""
    s1 = packet.get("stage1_drawback", {})
    s2 = packet.get("stage2_origin_inversion", {})
    s3 = packet.get("stage3_rfi_taa_arbitrage", {})
    s4 = packet.get("stage4_loper_bright_corridor", {})
    lines = [
        f"# Sovereign Tariff, Drawback & TAA GovCon Recovery Dossier (`{packet.get('resolved_hts8')}`)",
        "",
        f"- **Generated (UTC)**: `{packet.get('generated_at_utc')}`",
        f"- **Packet SHA-256**: `{packet.get('packet_sha256')}`",
        f"- **Live Upstream Verification**: `{json.dumps(packet.get('live_sources_status'))}`",
        "",
        "## 1. Stage 1 — 19 U.S.C. § 1313(j)(2) Drawback Eligibility & Recovery",
        f"- **Recoverable Duty Pool (Sample Lot)**: `${s1.get('total_recoverable_refund_usd', 0):,.2f}`",
        f"- **Contingency Fee (25%)**: `${s1.get('clearing_fee_usd', 0):,.2f}` | **Client Net**: `${s1.get('client_net_recovery_usd', 0):,.2f}`",
        f"- **Solver Backend**: `{s1.get('solver_backend')}` | **Proof SHA-256**: `{s1.get('proof_sha256')}`",
        "",
        "## 2. Stage 2 — Z3 Origin-Split, FTZ & Value-Decoupling Inversion",
        f"- **Direct CN Baseline Duty / Unit**: `${s2.get('baseline_cn_direct_duty_usd', 0):,.2f}`",
        f"- **Best Lawful Route**: `{json.dumps(s2.get('best_lawful_route'))}`",
        f"- **WTO Art. 8(1)(c) Software Decoupling Lawful**: `{s2.get('software_decoupling_legal')}`",
        "",
        "## 3. Stage 3 — Live SAM.gov RFI & EU TED TAA Arbitrage Targets",
        f"- **Active Opportunities Analyzed**: `{s3.get('opportunities_analyzed', 0)}` (`RFI Spec-Capture`: `{s3.get('rfi_spec_capture_count', 0)}`)",
    ]
    for opp in (s3.get("ranked_opportunities") or [])[:5]:
        lines.append(
            f"- `[{opp.get('source')} | {opp.get('notice_type')}]` **{opp.get('title')}** (`{opp.get('deadline')}`) -> {opp.get('url')}"
        )
    lines.extend([
        "",
        "## 4. Stage 4 — Live SEC EDGAR Section 301 & Drawback Filers",
    ])
    for filer in (s4.get("sec_edgar_top_targets") or [])[:8]:
        lines.append(
            f"- **{filer.get('display_name')}** (`CIK {filer.get('cik')}`, `{filer.get('form')}` {filer.get('file_date')}, website=`{filer.get('website', '')}`)"
        )
    lines.extend([
        "",
        "## 5. Instant Clearing & Settlement",
        f"- **Bazaar Z3 Tariff Inverter (`$0.25` x402 Base USDC)**: {BAZAAR_Z3_INVERTER_URL}",
        f"- **Bazaar RFI TAA Arbitrage (`$0.50` x402 Base USDC)**: {BAZAAR_RFI_ARBITRAGE_URL}",
        f"- **Enterprise Corridor Turnkey Checkout (Creem)**: {CLEARING_OFFERS['corridor_enterprise_retainer']['creem_checkout_url']}",
    ])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path
