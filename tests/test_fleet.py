"""Adversarial Z3 SMT statutory, anti-castration metamorphic & MCP conformance tests for Sovereign Tariff Fleet v2.0."""

from __future__ import annotations

from datetime import date, timedelta
from fractions import Fraction
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from sovereign_tariff_fleet.hunter_daemon import _FleetHTTPHandler
from sovereign_tariff_fleet.live_feeds import (
    _extract_latest_xbrl_usd,
    dispatch_verified_dossier_via_resend,
    fetch_sam_gov_rfi_opportunities,
)
from sovereign_tariff_fleet.models import (
    BOMComponent,
    DrawbackExportLot,
    DrawbackImportLot,
    FTZScenario,
    GovConOpportunity,
    OriginSplitScenario,
    USITCRateSchedule,
    classify_ch99_entry,
    compute_ch99_rate_for_hub,
    compute_drawback_eligible_ch99_rate,
    parse_ch99_incremental_rate,
    parse_usitc_rate_fraction,
    parse_usitc_special_fta_iso2,
)
import sovereign_tariff_fleet.z3_core as z3_core_mod
from sovereign_tariff_fleet.z3_core import (
    HAS_Z3,
    evaluate_ftz_inverted_tariff,
    evaluate_loper_bright_and_corridor,
    invert_tariff_tree,
    prove_drawback_match_and_optimize,
    solve_hts_drawback_statutory_frontier,
    solve_hts_rate_inversion_frontier,
    solve_taa_rfi_arbitrage,
    verify_drawback_pair,
)
from sovereign_tariff_fleet.mcp_and_cli import _parse_origin_scenario, handle_tool_call, serve_stdio_mcp
import sovereign_tariff_fleet.usitc_ch99_notes as ch99_notes_mod
from sovereign_tariff_fleet.usitc_ch99_notes import (
    build_ch99_notes_index,
    evaluate_ch99_temporal_status,
    extract_subchapter_iii_us_notes_text,
    get_live_ch99_notes_index,
    lookup_ch99_from_index,
)
import zlib


class TestDrawbackStatutoryZ3(unittest.TestCase):
    def test_valid_substitution_99pct_lesser_of_two_and_sec232_exclusion(self) -> None:
        imp = DrawbackImportLot(
            lot_id="IMP-1",
            importer_name="Acme Power Inc",
            hts_code="8504.40.95",
            import_date="2024-01-15",
            qty_units=100,
            unit_value_usd=Fraction(100),
            mfn_duty_paid_usd=Fraction(200),
            sec301_duty_paid_usd=Fraction(2500),  # 25/unit + 2/unit = 27/unit eligible
            ad_cvd_paid_usd=Fraction(1000),       # 19 CFR 190.3(b) ineligible!
            sec232_paid_usd=Fraction(500),        # Sec 232 ineligible!
        )
        exp = DrawbackExportLot(
            lot_id="EXP-1",
            exporter_name="Global Export LLC",
            hts_code="8504.40.95.10",
            export_date="2026-06-01",
            qty_units=60,
            hypothetical_import_duty_per_unit_usd=Fraction(25),  # lesser than 27
            unused_in_us=True,
            same_party_as_importer=False,
            documented_possession_transfer_chain=True,
            waiver_19cfr_190_82_signed=True,
        )
        res = prove_drawback_match_and_optimize([imp], [exp], contingency_fee_bps=2500)
        self.assertEqual(res["eligible_pairs_count"], 1)
        # 60 * 0.99 * 25 = 1485.00
        self.assertEqual(res["total_recoverable_refund_usd"], 1485.0)
        self.assertEqual(res["clearing_fee_usd"], 371.25)
        self.assertEqual(res["client_net_recovery_usd"], 1113.75)

    def test_reject_sham_no_transfer_expired_and_hts8_mismatch(self) -> None:
        imp = DrawbackImportLot(
            lot_id="IMP-A",
            importer_name="Importer A",
            hts_code="8504.40.95",
            import_date="2020-01-01",
            qty_units=50,
            unit_value_usd=Fraction(100),
            mfn_duty_paid_usd=Fraction(500),
            sec301_duty_paid_usd=Fraction(1250),
        )
        sham_exp = DrawbackExportLot(
            lot_id="EXP-SHAM",
            exporter_name="Unrelated Exporter",
            hts_code="8504.40.95",
            export_date="2026-08-01",  # > 5 years
            qty_units=50,
            hypothetical_import_duty_per_unit_usd=Fraction(25),
            unused_in_us=False,  # used in US!
            same_party_as_importer=False,
            documented_possession_transfer_chain=False,
            waiver_19cfr_190_82_signed=False,
        )
        mismatch_exp = DrawbackExportLot(
            lot_id="EXP-MISMATCH",
            exporter_name="Importer A",
            hts_code="8504.40.60",  # different 8-digit HTS!
            export_date="2022-01-01",
            qty_units=50,
            hypothetical_import_duty_per_unit_usd=Fraction(25),
            unused_in_us=True,
            same_party_as_importer=True,
        )
        res = prove_drawback_match_and_optimize([imp], [sham_exp, mismatch_exp])
        self.assertEqual(res["eligible_pairs_count"], 0)
        self.assertEqual(res["rejected_pairs_count"], 2)
        self.assertEqual(res["total_recoverable_refund_usd"], 0.0)
        v0 = set(res["rejected_audit_log"][0]["violations"])
        self.assertIn("19_CFR_190_32A_5YR_WINDOW_BAR", v0)
        self.assertIn("19_CFR_190_32E_USED_IN_US_BAR", v0)
        self.assertIn("19_CFR_190_33B_NO_POSSESSION_OR_WAIVER", v0)
        v1 = set(res["rejected_audit_log"][1]["violations"])
        self.assertIn("19_CFR_190_2_HTS8_MISMATCH", v1)

    def test_multi_lot_global_bipartite_drawback_optimization(self) -> None:
        # Imp1: 100 units @ $30/u; Imp2: 100 units @ $10/u
        # Exp1: 100 units @ $25/u (2025); Exp2: 100 units @ $30/u (2025)
        imp1 = DrawbackImportLot("I1", "Co1", "8507.60.00", "2024-01-01", 100, Fraction(100), Fraction(500), Fraction(2500))
        imp2 = DrawbackImportLot("I2", "Co2", "8507.60.00", "2024-01-01", 100, Fraction(100), Fraction(1000), Fraction(0))
        exp1 = DrawbackExportLot("E1", "Ex1", "8507.60.00", "2025-06-01", 100, Fraction(25), True, True)
        exp2 = DrawbackExportLot("E2", "Ex2", "8507.60.00", "2025-06-01", 100, Fraction(30), True, True)
        res = prove_drawback_match_and_optimize([imp1, imp2], [exp1, exp2])
        # Optimal global allocation: I1->E2 (100 * 30 * 0.99 = 2970) + I2->E1 (100 * 10 * 0.99 = 990) = 3960.0
        self.assertEqual(res["total_recoverable_refund_usd"], 3960.0)
        self.assertEqual(len(res["optimal_allocations"]), 2)

    def test_live_usitc_drawback_frontier_metamorphic_variance_and_none_usd(self) -> None:
        s_batt = USITCRateSchedule(
            hts_code="85076000",
            description="Lithium-ion batteries",
            general_mfn_rate=Fraction(34, 1000),
            column2_other_rate=Fraction(40, 100),
            special_fta_iso2=frozenset({"MX", "CA", "SG", "KR", "AU"}),
            max_observed_ch99_add_rate=Fraction(0),
        )
        s_solar = USITCRateSchedule(
            hts_code="85414300",
            description="Photovoltaic cells assembled in modules",
            general_mfn_rate=Fraction(0),
            column2_other_rate=Fraction(35, 100),
            special_fta_iso2=frozenset(),
            max_observed_ch99_add_rate=Fraction(15, 100),
        )
        f_batt = solve_hts_drawback_statutory_frontier(s_batt)
        f_solar = solve_hts_drawback_statutory_frontier(s_solar)
        # Never fabricate client dollar totals when no CBP 7501 lots supplied
        self.assertIsNone(f_batt["total_recoverable_refund_usd"])
        self.assertIsNone(f_solar["total_recoverable_refund_usd"])
        # Distinct live schedules yield strictly distinct statutory recovery bps
        self.assertAlmostEqual(f_batt["statutory_mfn_drawback_recovery_bps_of_value"], 336.6, places=1)
        self.assertAlmostEqual(f_solar["statutory_combined_drawback_recovery_bps_of_value"], 1485.0, places=1)
        self.assertNotEqual(
            f_batt["statutory_combined_drawback_recovery_bps_of_value"],
            f_solar["statutory_combined_drawback_recovery_bps_of_value"],
        )


class TestOriginInversionAndFTZ(unittest.TestCase):
    def test_origin_shift_and_wto_art8_decoupling_vs_clawback(self) -> None:
        comps = (
            BOMComponent("C1", "Mainboard", "CN", "85049096", Fraction(50), Fraction(0), Fraction(25, 100)),
            BOMComponent("C2", "Enclosure", "MX", "85044095", Fraction(80), Fraction(0), Fraction(0)),
        )
        lawful = OriginSplitScenario(
            sku_id="AIOT-GOOD",
            product_name="Smart Inverter",
            destination_iso2="US",
            finished_hts_code="85044095",
            finished_mfn_rate=Fraction(0),
            finished_sec301_rate_if_cn=Fraction(25, 100),
            total_retail_or_b2b_price_usd=Fraction(350),
            components=comps,
            local_assembly_value_add_usd=Fraction(30),
            local_substance_kwh_monthly=6000,
            local_substance_ftes=10,
            hardware_standalone_base_utility=True,
            post_import_ai_optional=True,
            software_not_condition_of_sale=True,
            post_import_intelligence_value_usd=Fraction(150),
        )
        r_good = invert_tariff_tree(lawful)
        self.assertTrue(r_good["software_decoupling_legal"])
        self.assertEqual(r_good["best_lawful_route"]["assembly_hub"], "MX")
        self.assertEqual(r_good["best_lawful_route"]["effective_duty_usd"], 0.0)
        self.assertTrue(r_good["best_lawful_route"]["taa_compliant"])

        # Sham paper-warehouse + mandatory software subscription should fail Z3 guards
        sham = OriginSplitScenario(
            sku_id="AIOT-SHAM",
            product_name="Bricked Cloud Device",
            destination_iso2="US",
            finished_hts_code="85044095",
            finished_mfn_rate=Fraction(0),
            finished_sec301_rate_if_cn=Fraction(25, 100),
            total_retail_or_b2b_price_usd=Fraction(350),
            components=comps,
            local_assembly_value_add_usd=Fraction(30),
            local_substance_kwh_monthly=120,  # sham!
            local_substance_ftes=1,           # sham!
            hardware_standalone_base_utility=False,  # brick without cloud!
            post_import_ai_optional=False,
            software_not_condition_of_sale=False,
            post_import_intelligence_value_usd=Fraction(150),
        )
        r_sham = invert_tariff_tree(sham)
        self.assertFalse(r_sham["software_decoupling_legal"])
        self.assertEqual(r_sham["customs_value_used_usd"], 350.0)
        mx_route = next(x for x in r_sham["all_routes"] if x["assembly_hub"] == "MX")
        self.assertFalse(mx_route["compliant"])
        self.assertIn("CBP_AI_SUBSTANCE_SHAM_LOW_KWH_OR_FTES", mx_route["violations"])

    def test_z3_coupled_rvc_and_wto_art8_partial_decoupling(self) -> None:
        # CN non-originating cost = $70, MX parts = $20, assembly = $5 -> hw cost = $95 (arm-length floor = $99.75)
        # Retail = $250, AI software = $150 -> naive full decoupling sets cv = $100 -> RVC = (100-70)/100 = 30% < 35% FAIL!
        # Real Z3 jointly solves optimal partial decoupling cv = 70 / 0.65 = $107.69 so RVC == 35.0% and MX 0% USMCA PASSES!
        comps = (
            BOMComponent("CN-1", "Power stage", "CN", "85079040", Fraction(70), Fraction(0), Fraction(25, 100)),
            BOMComponent("MX-1", "BMS harness", "MX", "85076000", Fraction(20), Fraction(0), Fraction(0)),
        )
        sc = OriginSplitScenario(
            sku_id="COUPLED-RVC-01",
            product_name="Coupled Battery Pack",
            destination_iso2="US",
            finished_hts_code="85076000",
            finished_mfn_rate=Fraction(34, 1000),
            finished_sec301_rate_if_cn=Fraction(25, 100),
            total_retail_or_b2b_price_usd=Fraction(250),
            components=comps,
            candidate_assembly_hubs=("CN", "MX", "KR"),
            local_assembly_value_add_usd=Fraction(5),
            local_substance_kwh_monthly=5000,
            local_substance_ftes=10,
            hardware_standalone_base_utility=True,
            post_import_ai_optional=True,
            software_not_condition_of_sale=True,
            post_import_intelligence_value_usd=Fraction(150),
            rvc_threshold_pct=Fraction(35, 100),
        )
        # Restrict live USITC Special FTA codes to MX/CA only (exclude KR to verify FTA flag guard!)
        res = invert_tariff_tree(sc, usitc_special_fta_iso2=frozenset({"MX", "CA"}))
        mx = next(r for r in res["all_routes"] if r["assembly_hub"] == "MX")
        kr = next(r for r in res["all_routes"] if r["assembly_hub"] == "KR")
        self.assertTrue(mx["compliant"])
        self.assertTrue(mx["rvc_adjusted_customs_val"])
        self.assertAlmostEqual(mx["customs_value_usd"], 107.69, places=2)
        self.assertGreaterEqual(mx["rvc_pct"], 35.0)
        self.assertEqual(mx["effective_duty_usd"], 0.0)
        # KR not in usitc_special_fta_iso2 must retain MFN 3.4% instead of falsely assuming 0%
        self.assertAlmostEqual(kr["effective_rate_pct"], 3.4, places=2)

    def test_ftz_inverted_tariff_preserves_sec301_pf_rule_and_protects_low_mfn_parts(self) -> None:
        ftz = FTZScenario(
            zone_id="FTZ-26",
            finished_hts_code="85044095",
            finished_mfn_rate=Fraction(0),
            components=(
                BOMComponent("M1", "MFN high-duty part", "DE", "85049000", Fraction(100), Fraction(10, 100), Fraction(0)),
                BOMComponent("C1", "CN Sec301 part", "CN", "85049096", Fraction(100), Fraction(0), Fraction(25, 100)),
            ),
            reexport_share=Fraction(20, 100),
            annual_units=5000,
        )
        res = evaluate_ftz_inverted_tariff(ftz)
        # Direct duty = 10 + 25 = $35/unit; FTZ saves 100% MFN inversion ($10) + 20% of $25 reexport = 0.8 * 25 = $20/unit
        self.assertEqual(res["direct_duty_per_unit_usd"], 35.0)
        self.assertEqual(res["ftz_effective_duty_per_unit_usd"], 20.0)
        self.assertTrue(res["ftz_viable"])
        self.assertTrue(any("PRIVILEGED_FOREIGN" in w for w in res["compliance_warnings"]))

        # Non-inverted component (1% MFN < 5% finished MFN) should be kept PF by Z3 to avoid paying 5%!
        ftz_mixed = FTZScenario(
            zone_id="FTZ-MIX",
            finished_hts_code="85076000",
            finished_mfn_rate=Fraction(5, 100),
            components=(
                BOMComponent("LOW", "Low MFN sensor", "JP", "90318000", Fraction(100), Fraction(1, 100), Fraction(0)),
                BOMComponent("HIGH", "High MFN housing", "DE", "85079000", Fraction(100), Fraction(10, 100), Fraction(0)),
            ),
            reexport_share=Fraction(0),
            annual_units=10000,
        )
        res_mix = evaluate_ftz_inverted_tariff(ftz_mixed)
        # Direct = 1 + 10 = $11; Z3 elects PF on LOW ($1) + NPF on HIGH ($5) = $6 (not $10!)
        self.assertEqual(res_mix["ftz_effective_duty_per_unit_usd"], 6.0)


class TestTAARFIAndMCP(unittest.TestCase):
    def test_taa_compliance_bid_cliff_sat_unsat_and_missing_inputs(self) -> None:
        opp_priced = GovConOpportunity(
            notice_id="RFI-123",
            source="SAM_GOV",
            notice_type="Sources Sought",
            title="Modular Power Converters",
            agency="DoD",
            naics_or_cpv="335999",
            estimated_value_usd=Fraction(2500000),
            deadline="2026-12-20",
            taa_required=True,
            incumbent_benchmark_unit_usd=Fraction(1000),
            our_landed_taa_unit_usd=Fraction(500),
        )
        opp_unpriced = GovConOpportunity(
            notice_id="RFI-UNPRICED",
            source="SAM_GOV",
            notice_type="Presolicitation",
            title="Static Power Inverter",
            agency="DLA",
            naics_or_cpv="336413",
            estimated_value_usd=None,
            deadline="2026-12-25",
            taa_required=True,
            incumbent_benchmark_unit_usd=None,
            our_landed_taa_unit_usd=None,
            usaspending_benchmark={"median_award_usd": 4200000.0, "award_count": 5, "top_incumbents": [{"recipient_name": "ACME DEFENSE"}]},
        )
        opp_unsat = GovConOpportunity(
            notice_id="RFI-UNSAT",
            source="SAM_GOV",
            notice_type="Solicitation",
            title="Tight Margin Hardware",
            agency="USAF",
            naics_or_cpv="334419",
            incumbent_benchmark_unit_usd=Fraction(1000),
            our_landed_taa_unit_usd=Fraction(800),  # 800 * 1.18 = 944 > 880 cap -> UNSAT
        )
        res_mx = solve_taa_rfi_arbitrage([opp_priced, opp_unpriced, opp_unsat], proposed_origin_iso2="MX")
        self.assertTrue(res_mx["taa_verified"])
        self.assertEqual(res_mx["rfi_spec_capture_count"], 2)
        by_id = {o["notice_id"]: o for o in res_mx["ranked_opportunities"]}
        self.assertEqual(by_id["RFI-123"]["optimal_bid_usd"], 880.0)
        self.assertEqual(by_id["RFI-123"]["projected_unit_margin_usd"], 380.0)
        self.assertIsNone(by_id["RFI-UNPRICED"]["optimal_bid_usd"])
        self.assertEqual(by_id["RFI-UNPRICED"]["pricing_status"], "requires_caller_bom_and_incumbent_quote")
        self.assertEqual(by_id["RFI-UNPRICED"]["usaspending_historical_median_award_usd"], 4200000.0)
        self.assertIsNone(by_id["RFI-UNSAT"]["optimal_bid_usd"])
        self.assertEqual(by_id["RFI-UNSAT"]["pricing_status"], "unsat_margin_floor_exceeds_incumbent_cliff")

        res_cn = solve_taa_rfi_arbitrage([opp_priced], proposed_origin_iso2="CN")
        self.assertFalse(res_cn["taa_verified"])
        self.assertIn("FAR_25_4_NON_TAA_DESIGNATED_ORIGIN", res_cn["taa_violations"])

    def test_stage4_structured_loper_bright_and_zero_static_ratio_corridor(self) -> None:
        future_date = (date.today() + timedelta(days=14)).isoformat()
        sched = USITCRateSchedule(
            hts_code="85076000",
            description="Lithium-ion batteries",
            general_mfn_rate=Fraction(34, 1000),
            column2_other_rate=Fraction(40, 100),
            special_fta_iso2=frozenset({"MX", "CA", "SG"}),
            max_observed_ch99_add_rate=Fraction(0),
        )
        corr = evaluate_loper_bright_and_corridor(
            fedreg_notices=[
                {
                    "document_number": "2026-15181",
                    "publication_date": "2026-12-01",
                    "type": "Rule",
                    "title": "Section 301 Modification",
                    "agencies": ["trade-representative-office-of-united-states"],
                    "cfr_references": [{"title": 19, "part": 177}],
                    "docket_ids": ["USTR-2026-0265"],
                    "comments_close_on": future_date,
                    "page_length": 42,
                    "html_url": "https://federalregister.gov/d/1",
                }
            ],
            sec_tariff_filers=[{"cik": "0000751978", "display_name": "VICOR CORP", "xbrl_annual_cogs_usd": 193272000.0}],
            usitc_schedule=sched,
        )
        top_n = corr["top_loper_bright_notices"][0]
        self.assertEqual(top_n["procedural_priority_tier"], "IMMEDIATE_COMMENT_OR_EFFECTIVE_WINDOW")
        self.assertIn("19_USC_2411_USTR_SECTION_301", top_n["statutory_authorities"])
        self.assertIn("19_CFR_CUSTOMS_RULEMAKING", top_n["statutory_authorities"])
        # No fabricated annual COGS baseline or fake static ratio USD alpha
        self.assertIsNone(corr["annual_tariff_bleed_baseline_usd"])
        self.assertEqual(corr["corridor_derivation_basis"], "live_usitc_hts_schedule")
        mx_corr = next(c for c in corr["corridor_syndicate_ranking"] if c["jurisdiction"] == "MX")
        self.assertEqual(mx_corr["effective_rate_pct"], 0.0)
        self.assertAlmostEqual(mx_corr["rate_reduction_bps"], 340.0, places=1)
        self.assertIsNone(mx_corr["estimated_annual_tariff_alpha_usd"])

    def test_usitc_parsers_and_resend_g38_fail_closed(self) -> None:
        self.assertEqual(parse_usitc_rate_fraction("Free"), Fraction(0))
        self.assertEqual(parse_usitc_rate_fraction("2.5% <u></u>"), Fraction(25, 1000))
        self.assertEqual(parse_ch99_incremental_rate("The duty provided in the applicable subheading + 15%"), Fraction(15, 100))
        self.assertEqual(parse_ch99_incremental_rate("No change"), Fraction(0))
        fta_set = parse_usitc_special_fta_iso2("Free (A,AU,B,BH,C,CL,CO,D,E,IL,JO,KR,MA,OM,P,PA,PE,S,SG)")
        self.assertTrue({"MX", "CA", "SG", "KR", "AU", "CR", "DO"}.issubset(fta_set))
        self.assertNotIn("CN", fta_set)

        with patch.dict(os.environ, {"RESEND_API_KEY": "", "RESEND_FROM_EMAIL": ""}, clear=False):
            out = dispatch_verified_dossier_via_resend(
                to_email="invrel@vicorpower.com",
                subject="Audit Brief",
                markdown_body="Body",
                idempotency_key="test-key",
            )
            self.assertFalse(out["ok"])
            self.assertEqual(out["blocked_by_hard_gate"], "G-38")

    def test_stdio_mcp_handshake_and_tool_call(self) -> None:
        req_lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "tariff_tree_invert",
                    "arguments": {
                        "finished_hts_code": "8504.40.95",
                        "total_retail_or_b2b_price_usd": 300,
                        "components": [{"part_id": "P1", "origin_iso2": "CN", "unit_cost_usd": 80, "sec301_rate": "25%"}],
                        "post_import_intelligence_value_usd": 120,
                    },
                },
            }),
        ]) + "\n"
        out_buf = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(req_lines)), patch.object(sys, "stdout", out_buf):
            rc = serve_stdio_mcp()
        self.assertEqual(rc, 0)
        lines = [json.loads(ln) for ln in out_buf.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "sovereign-tariff-fleet")
        self.assertEqual(lines[0]["result"]["serverInfo"]["version"], "3.0.0")
        self.assertGreaterEqual(len(lines[1]["result"]["tools"]), 11)
        tool_out = json.loads(lines[2]["result"]["content"][0]["text"])
        self.assertTrue(tool_out["ok"])
        self.assertTrue(HAS_Z3 or tool_out["solver_backend"] == "exact_fraction")

    @unittest.skipUnless(os.environ.get("LIVE_TARIFF_TESTS") == "1", "Set LIVE_TARIFF_TESTS=1 for live .gov API tests")
    def test_live_official_gov_xray(self) -> None:
        out_a = handle_tool_call("tariff_xray", {"hts_or_keyword": "8507.60"})
        out_b = handle_tool_call("tariff_xray", {"hts_or_keyword": "8541.43"})
        self.assertTrue(out_a["ok"] and out_b["ok"])
        self.assertTrue(out_a["live_sources_status"]["usitc_hts"])
        self.assertTrue(out_a["live_sources_status"]["usitc_ch99_notes"])
        self.assertTrue(out_a["live_sources_status"]["sam_gov_rfi"])
        self.assertNotEqual(out_a["resolved_hts8"], out_b["resolved_hts8"])
        self.assertIsNone(out_a["stage1_drawback"]["total_recoverable_refund_usd"])
        self.assertTrue(out_a["stage1_drawback"]["sec301_footnote_detected"])
        self.assertTrue(out_b["stage1_drawback"]["sec301_footnote_detected"])
        self.assertGreaterEqual(out_a["stage1_drawback"]["live_observed_ch99_max_add_pct"], 25.0)
        self.assertGreaterEqual(out_b["stage1_drawback"]["live_observed_ch99_max_add_pct"], 50.0)
        self.assertGreaterEqual(
            out_b["stage2_origin_inversion"]["best_lawful_route"]["rate_reduction_vs_observed_baseline_bps"],
            4500.0,
        )
        self.assertNotEqual(
            out_a["stage1_drawback"]["statutory_combined_drawback_recovery_bps_of_value"],
            out_b["stage1_drawback"]["statutory_combined_drawback_recovery_bps_of_value"],
        )


class TestStatutoryEdgeCasesAndHardening(unittest.TestCase):
    def test_ch99_scope_sec301_sec232_sec201_and_jp_note5(self) -> None:
        # 1) 8471.50 + 9903.41.20 (1987 Japan semiconductor Note 5) MUST NOT poison CN baseline or drawback!
        c_jp = classify_ch99_entry(
            "9903.41.20",
            "Having a microprocessor-based calculating mechanism (provided for in subheading 8471.49.10 or 8471.50)",
            "100%",
            "",
            primary_hts8="84715001",
        )
        s_jp = USITCRateSchedule(
            hts_code="84715001",
            description="Processing units",
            general_mfn_rate=Fraction(0),
            ch99_surcharges=(c_jp,),
        )
        f1_jp = solve_hts_drawback_statutory_frontier(s_jp)
        f2_jp = solve_hts_rate_inversion_frontier(s_jp)
        self.assertEqual(f1_jp["statutory_combined_drawback_recovery_bps_of_value"], 0.0)
        self.assertEqual(f2_jp["live_observed_ch99_add_rate_pct"], 0.0)
        by_hub_jp = {r["assembly_hub"]: r for r in f2_jp["all_routes"]}
        self.assertEqual(by_hub_jp["CN"]["effective_rate_pct"], 0.0)
        self.assertEqual(by_hub_jp["MX"]["rate_reduction_vs_observed_baseline_bps"], 0.0)

        # 2) 8541.43 + 9903.45.40/.41/.42/.46 (Note 42 Sec.232 Proclamation 11052) applies to KR, PL(EU), MX, US_FTZ domestic & BARS 1313(j)(2) drawback!
        c_40 = classify_ch99_entry(
            "9903.45.40",
            "Photovoltaic modules (provided for in subheading 8541.43.00), U.S. note 42",
            "The duty provided in the applicable subheading + 15%",
            "The duty provided in the applicable subheading + 15%",
            primary_hts8="85414300",
        )
        c_41 = classify_ch99_entry(
            "9903.45.41",
            "Photovoltaic modules (provided for in subheading 8541.43.00), that are the product of South Korea or of a member nation of the European Union, U.S. note 42",
            "15%",
            "15%",
            primary_hts8="85414300",
        )
        c_42 = classify_ch99_entry(
            "9903.45.42",
            "Photovoltaic modules (provided for in subheading 8541.43.00) that are the product of the United Kingdom, U.S. note 42",
            "The duty provided in the applicable subheading + 10%",
            "The duty provided in the applicable subheading + 10%",
            primary_hts8="85414300",
        )
        c_46 = classify_ch99_entry(
            "9903.45.46",
            "Photovoltaic modules provided for in subheading 8541.43.00, U.S. note 42",
            "The duty provided in the applicable subheading + $0.38/watt",
            "The duty provided in the applicable subheading + $0.38/watt",
            primary_hts8="85414300",
        )
        s_solar = USITCRateSchedule(
            hts_code="85414300",
            description="Photovoltaic modules",
            general_mfn_rate=Fraction(0),
            ch99_surcharges=(c_40, c_41, c_42, c_46),
            ch99_specific_duty_notes=("9903.45.46: The duty provided in the applicable subheading + $0.38/watt",),
        )
        f1_sol = solve_hts_drawback_statutory_frontier(s_solar)
        f2_sol = solve_hts_rate_inversion_frontier(s_solar, candidate_hubs=("CN", "KR", "PL", "GB", "MX", "US_FTZ"))
        self.assertEqual(c_40["program_class"], "SECTION_232_NATIONAL_SECURITY")
        self.assertFalse(c_40["drawback_eligible"])
        self.assertEqual(f1_sol["statutory_combined_drawback_recovery_bps_of_value"], 0.0)
        self.assertTrue(any("9903.45.40" in x for x in f1_sol["excluded_non_drawback_ch99_headings"]))
        self.assertEqual(len(f1_sol["ch99_specific_duty_notes"]), 1)
        by_hub_sol = {r["assembly_hub"]: r for r in f2_sol["all_routes"]}
        self.assertEqual(by_hub_sol["CN"]["effective_rate_pct"], 15.0)
        self.assertEqual(by_hub_sol["KR"]["effective_rate_pct"], 15.0)
        self.assertEqual(by_hub_sol["PL"]["effective_rate_pct"], 15.0)
        self.assertEqual(by_hub_sol["GB"]["effective_rate_pct"], 10.0)
        self.assertEqual(by_hub_sol["MX"]["effective_rate_pct"], 15.0)
        self.assertEqual(by_hub_sol["US_FTZ"]["effective_rate_pct"], 15.0)
        self.assertEqual(by_hub_sol["US_FTZ"]["reexport_effective_rate_pct"], 0.0)

        # True Section 201 safeguard (e.g. 9903.45.30 quartz) remains drawback-eligible
        c_201 = classify_ch99_entry("9903.45.30", "Quartz surface products, U.S. note 41", "25%", "25%", primary_hts8="68109900")
        self.assertEqual(c_201["program_class"], "SECTION_201_SAFEGUARD")
        self.assertTrue(c_201["drawback_eligible"])

        # 3) CN-only Section 301 (9903.88.01): MX/SG escape to 0%, PL pays MFN, US_FTZ stays PF-locked on domestic!
        c_301 = classify_ch99_entry(
            "9903.88.01",
            "Articles the product of China (provided for in subheading 8507.60.00)",
            "The duty provided in the applicable subheading + 25%",
            "",
            primary_hts8="85076000",
        )
        s_301 = USITCRateSchedule(
            hts_code="85076000",
            description="Lithium-ion batteries",
            general_mfn_rate=Fraction(34, 1000),
            special_fta_iso2=frozenset({"MX", "CA", "SG"}),
            ch99_surcharges=(c_301,),
        )
        f1_301 = solve_hts_drawback_statutory_frontier(s_301)
        f2_301 = solve_hts_rate_inversion_frontier(s_301)
        self.assertAlmostEqual(f1_301["statutory_combined_drawback_recovery_bps_of_value"], 2811.6, places=1)
        by_hub_301 = {r["assembly_hub"]: r for r in f2_301["all_routes"]}
        self.assertAlmostEqual(by_hub_301["CN"]["effective_rate_pct"], 28.4, places=2)
        self.assertEqual(by_hub_301["MX"]["effective_rate_pct"], 0.0)
        self.assertAlmostEqual(by_hub_301["PL"]["effective_rate_pct"], 3.4, places=2)
        self.assertAlmostEqual(by_hub_301["US_FTZ"]["effective_rate_pct"], 28.4, places=2)
        self.assertEqual(by_hub_301["US_FTZ"]["reexport_effective_rate_pct"], 0.0)

        # 4) Section 232 (9903.80.01): BARRED from drawback (0 bps) under 19 CFR 190.3(b)!
        c_232 = classify_ch99_entry(
            "9903.80.01",
            "Iron or steel products (provided for in subheading 7208.10.15)",
            "The duty provided in the applicable subheading + 25%",
            "The duty provided in the applicable subheading + 25%",
            primary_hts8="72081015",
        )
        s_232 = USITCRateSchedule(
            hts_code="72081015",
            description="Hot-rolled steel coils",
            general_mfn_rate=Fraction(0),
            ch99_surcharges=(c_232,),
        )
        f1_232 = solve_hts_drawback_statutory_frontier(s_232)
        self.assertEqual(f1_232["statutory_combined_drawback_recovery_bps_of_value"], 0.0)
        self.assertTrue(any("9903.80.01" in x for x in f1_232["excluded_non_drawback_ch99_headings"]))

    def test_drawback_leading_zero_hts_leap_year_duplicate_lots_and_min_cost_flow_parity(self) -> None:
        # Chapters 01-09 leading-zero HTS8 must match in BOTH Z3 and pure-stdlib
        imp0 = DrawbackImportLot("I0", "CitrusCo", "0805.10.00", "2024-01-01", 100, Fraction(10), Fraction(100))
        exp0 = DrawbackExportLot("E0", "CitrusCo", "0805.10.00.20", "2025-01-01", 100, Fraction(1), True, True)
        self.assertTrue(verify_drawback_pair(imp0, exp0)["eligible"])
        with patch.object(z3_core_mod, "HAS_Z3", False):
            self.assertTrue(verify_drawback_pair(imp0, exp0)["eligible"])

        # Exact 5-year anniversary across 2 leap years (2020-01-15 -> 2025-01-15 = 1827 days) is VALID; +1 day is BARRED
        imp_lp = DrawbackImportLot("ILP", "Co", "8507.60.00", "2020-01-15", 10, Fraction(10), Fraction(100))
        exp_ok = DrawbackExportLot("EOK", "Co", "8507.60.00", "2025-01-15", 10, Fraction(10), True, True)
        exp_late = DrawbackExportLot("ELATE", "Co", "8507.60.00", "2025-01-16", 10, Fraction(10), True, True)
        self.assertTrue(verify_drawback_pair(imp_lp, exp_ok)["eligible"])
        self.assertFalse(verify_drawback_pair(imp_lp, exp_late)["eligible"])

        # Malformed date & negative duties return clean rejection (no unhandled exception)
        bad_dt = DrawbackImportLot("IB", "C", "8507.60.00", "not-a-date", 10, Fraction(10), Fraction(100))
        r_bad = verify_drawback_pair(bad_dt, exp_ok)
        self.assertFalse(r_bad["eligible"])
        self.assertIn("19_CFR_190_32A_INVALID_DATE", r_bad["violations"])

        # Duplicate lot_ids must not overwrite capacities
        d1 = DrawbackImportLot("DUP", "C", "8507.60.00", "2024-01-01", 100, Fraction(10), Fraction(1000))
        d2 = DrawbackImportLot("DUP", "C", "8507.60.00", "2024-02-01", 50, Fraction(10), Fraction(500))
        ed = DrawbackExportLot("E1", "C", "8507.60.00", "2025-01-01", 150, Fraction(10), True, True)
        self.assertEqual(prove_drawback_match_and_optimize([d1, d2], [ed])["total_recoverable_refund_usd"], 1485.0)

        # Competing-capacity bipartite graph: exact min-cost flow fallback matches Z3 optimal ($1881, not greedy $990!)
        i_new = DrawbackImportLot("I2_NEW", "C", "8507.60.00", "2024-06-01", 100, Fraction(100), Fraction(1000))
        i_old = DrawbackImportLot("I1_OLD", "C", "8507.60.00", "2020-06-01", 100, Fraction(100), Fraction(1000))
        e1 = DrawbackExportLot("E1", "C", "8507.60.00", "2025-01-01", 100, Fraction(10), True, True)
        e2 = DrawbackExportLot("E2", "C", "8507.60.00", "2025-08-01", 100, Fraction(9), True, True)
        res_z3 = prove_drawback_match_and_optimize([i_new, i_old], [e1, e2])
        with patch.object(z3_core_mod, "HAS_Z3", False):
            res_flow = prove_drawback_match_and_optimize([i_new, i_old], [e1, e2])
        self.assertEqual(res_z3["total_recoverable_refund_usd"], 1881.0)
        self.assertEqual(res_flow["total_recoverable_refund_usd"], 1881.0)
        self.assertEqual(res_flow["solver_backend"], "exact_min_cost_flow")

    def test_origin_per_hub_rvc_rvc100_parity_us_ftz_sham_sec232_pf_and_edge_cases(self) -> None:
        # German (DE) parts are non-originating under USMCA ({US, MX, CA}) -> 10% RVC MUST fail 35% threshold
        sc_de = OriginSplitScenario(
            sku_id="DE-IN-MX",
            product_name="Motor Pack",
            destination_iso2="US",
            finished_hts_code="85076000",
            finished_mfn_rate=Fraction(34, 1000),
            finished_sec301_rate_if_cn=Fraction(25, 100),
            total_retail_or_b2b_price_usd=Fraction(100),
            components=(BOMComponent("DE1", "German Motor", "DE", "85011000", Fraction(90), Fraction(3, 100)),),
            candidate_assembly_hubs=("MX",),
            local_substance_kwh_monthly=5000,
            local_substance_ftes=10,
            hardware_standalone_base_utility=True,
            post_import_ai_optional=True,
            software_not_condition_of_sale=True,
            rvc_threshold_pct=Fraction(35, 100),
        )
        r_de = invert_tariff_tree(sc_de)
        self.assertFalse(r_de["all_routes"][0]["compliant"])
        self.assertAlmostEqual(r_de["all_routes"][0]["rvc_pct"], 10.0, places=1)

        # RVC = 100% with non-originating CN parts must FAIL in BOTH Z3 and pure-stdlib
        sc_100 = OriginSplitScenario(
            sku_id="RVC100",
            product_name="X",
            destination_iso2="US",
            finished_hts_code="85076000",
            finished_mfn_rate=Fraction(0),
            finished_sec301_rate_if_cn=Fraction(25, 100),
            total_retail_or_b2b_price_usd=Fraction(200),
            components=(BOMComponent("C1", "CN", "CN", "85079000", Fraction(50), Fraction(0)),),
            candidate_assembly_hubs=("MX",),
            local_substance_kwh_monthly=5000,
            local_substance_ftes=10,
            rvc_threshold_pct=Fraction(1, 1),
        )
        self.assertFalse(invert_tariff_tree(sc_100)["all_routes"][0]["compliant"])
        with patch.object(z3_core_mod, "HAS_Z3", False):
            self.assertFalse(invert_tariff_tree(sc_100)["all_routes"][0]["compliant"])

        # US_FTZ without substantial transformation cannot claim TAA compliance or 100% RVC
        sc_ftz_sham = OriginSplitScenario(
            sku_id="SHAM-FTZ",
            product_name="X",
            destination_iso2="US",
            finished_hts_code="85076000",
            finished_mfn_rate=Fraction(0),
            finished_sec301_rate_if_cn=Fraction(25, 100),
            total_retail_or_b2b_price_usd=Fraction(200),
            components=(
                BOMComponent("C1", "CN", "CN", "85076000", Fraction(100), Fraction(0), Fraction(25, 100), undergoes_tariff_shift=False),
            ),
            candidate_assembly_hubs=("US_FTZ",),
            local_substance_kwh_monthly=0,
            local_substance_ftes=0,
        )
        rt_ftz = invert_tariff_tree(sc_ftz_sham)["all_routes"][0]
        self.assertFalse(rt_ftz["taa_compliant"])
        self.assertFalse(rt_ftz["substance_verified"])
        self.assertAlmostEqual(rt_ftz["rvc_pct"], 50.0, places=1)

        # Negative post_import_intelligence_value_usd does not trigger false WTO standalone violation; empty hubs doesn't crash
        sc_neg = OriginSplitScenario(
            sku_id="NEG",
            product_name="X",
            destination_iso2="US",
            finished_hts_code="85076000",
            finished_mfn_rate=Fraction(0),
            finished_sec301_rate_if_cn=Fraction(25, 100),
            total_retail_or_b2b_price_usd=Fraction(200),
            components=(BOMComponent("C1", "CN", "CN", "85079000", Fraction(50), Fraction(0)),),
            candidate_assembly_hubs=(),
            hardware_standalone_base_utility=True,
            post_import_ai_optional=True,
            software_not_condition_of_sale=True,
            post_import_intelligence_value_usd=Fraction(-50),
        )
        r_neg = invert_tariff_tree(sc_neg)
        self.assertFalse(r_neg["software_decoupling_legal"])
        self.assertEqual(r_neg["decoupling_violations"], ["INVALID_NEGATIVE_POST_IMPORT_VALUE"])

        # FTZ Sec.232 mandates PF status (locks 5% MFN + 25% Sec.232 = $30, not $25!), stdlib populates elections, bad reexport raises
        ftz_232 = FTZScenario(
            zone_id="FTZ-232",
            finished_hts_code="85044095",
            finished_mfn_rate=Fraction(0),
            components=(BOMComponent("ST1", "Steel", "DE", "72081000", Fraction(100), Fraction(5, 100), sec232_rate=Fraction(25, 100)),),
            reexport_share=Fraction(0),
            annual_units=1000,
        )
        r_232_z3 = evaluate_ftz_inverted_tariff(ftz_232)
        with patch.object(z3_core_mod, "HAS_Z3", False):
            r_232_py = evaluate_ftz_inverted_tariff(ftz_232)
        self.assertEqual(r_232_z3["ftz_effective_duty_per_unit_usd"], 30.0)
        self.assertEqual(r_232_py["ftz_effective_duty_per_unit_usd"], 30.0)
        self.assertEqual(r_232_z3["component_elections"][0]["elected_status"], "PF")
        self.assertEqual(r_232_py["component_elections"][0]["elected_status"], "PF")
        self.assertTrue(any("SEC232" in w for w in r_232_z3["compliance_warnings"]))
        with self.assertRaises(ValueError):
            evaluate_ftz_inverted_tariff(FTZScenario("Z", "85044095", Fraction(0), (), reexport_share=Fraction(3, 2)))

    def test_xbrl_fy_vs_q4_parser_hubs_sam_string_type_and_daemon_http_errors(self) -> None:
        # XBRL picks 12-month FY over 3-month Q4 AND picks newer tag over stale older tag
        usgaap = {
            "CostOfGoodsAndServicesSold": {
                "units": {"USD": [{"form": "10-K", "fp": "FY", "fy": 2018, "start": "2018-01-01", "end": "2018-12-31", "filed": "2019-02-20", "val": 90_000_000}]}
            },
            "CostOfRevenue": {
                "units": {
                    "USD": [
                        {"form": "10-K", "fp": "FY", "fy": 2025, "start": "2025-01-01", "end": "2025-12-31", "filed": "2026-02-20", "val": 400_000_000},
                        {"form": "10-K", "fp": "Q4", "fy": 2025, "start": "2025-10-01", "end": "2025-12-31", "filed": "2026-02-20", "val": 100_000_000},
                    ]
                }
            },
        }
        picked = _extract_latest_xbrl_usd(usgaap, ("CostOfGoodsAndServicesSold", "CostOfRevenue"))
        self.assertIsNotNone(picked)
        self.assertEqual(picked["val_usd"], 400_000_000.0)
        self.assertEqual(picked["xbrl_tag"], "CostOfRevenue")

        # _parse_origin_scenario preserves candidate_assembly_hubs and rvc_threshold_pct
        sc = _parse_origin_scenario({
            "finished_hts_code": "8507.60.00",
            "total_retail_or_b2b_price_usd": 300,
            "components": [{"part_id": "P1", "origin_iso2": "CN", "unit_cost_usd": 80}],
            "candidate_assembly_hubs": ["MX", "SG"],
            "rvc_threshold_pct": "62.5%",
        })
        self.assertEqual(sc.candidate_assembly_hubs, ("MX", "SG"))
        self.assertEqual(sc.rvc_threshold_pct, Fraction(5, 8))

        # SAM.gov string `type` and malformed JSON handled cleanly without AttributeError / JSONDecodeError
        with patch(
            "sovereign_tariff_fleet.live_feeds._http_fetch",
            return_value={"ok": True, "text": json.dumps({"_embedded": {"results": [{"_id": "1", "type": "Sources Sought", "title": "Inverter"}]}}), "raw_http_sha256": "abc", "fetched_at_utc": "2026-12-08T00:00:00Z"},
        ):
            sam_ok = fetch_sam_gov_rfi_opportunities(enrich_details=False)
            self.assertTrue(sam_ok["ok"])
            self.assertEqual(sam_ok["opportunities"][0].notice_type, "Sources Sought")
        with patch(
            "sovereign_tariff_fleet.live_feeds._http_fetch",
            return_value={"ok": True, "text": "<html>502 Bad Gateway</html>", "raw_http_sha256": "abc", "fetched_at_utc": "2026-12-08T00:00:00Z"},
        ):
            sam_bad = fetch_sam_gov_rfi_opportunities(enrich_details=False)
            self.assertFalse(sam_bad["ok"])
            self.assertTrue(str(sam_bad["error"]).startswith("bad_json:"))

        # HTTP daemon /mcp handles malformed JSON (-32700) and bad tool calls (isError=True) without dropping connection
        with tempfile.TemporaryDirectory() as td:
            _FleetHTTPHandler.state_dir = Path(td)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), _FleetHTTPHandler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                req_bad = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=b"{bad", method="POST")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_bad, timeout=5)
                try:
                    self.assertEqual(ctx.exception.code, 400)
                    err_body = json.loads(ctx.exception.read().decode())
                    self.assertEqual(err_body["error"]["code"], -32700)
                finally:
                    ctx.exception.close()

                req_unk = urllib.request.Request(
                    f"http://127.0.0.1:{port}/mcp",
                    data=json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "missing", "arguments": {}}}).encode(),
                    method="POST",
                )
                with urllib.request.urlopen(req_unk, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode())
                    self.assertTrue(body["result"]["isError"])
            finally:
                srv.shutdown()
                srv.server_close()


class TestUSITCChapter99NotesIngestion(unittest.TestCase):
    @staticmethod
    def _build_synthetic_ch99_pdf(page_streams: list[bytes]) -> bytes:
        """Build a valid minimal PDF 1.6 with /ObjStm compressed /Pages + /FlateDecode page content streams."""
        # Objects: 1=Catalog, 2=Pages (in ObjStm), 3..N=Page dicts (in ObjStm), 100..=FlateDecode content streams
        objstm_entries: list[tuple[int, bytes]] = []
        kid_refs = b" ".join(f"{3 + i} 0 R".encode() for i in range(len(page_streams)))
        objstm_entries.append((2, b"<< /Type /Pages /Kids [" + kid_refs + b"] /Count " + str(len(page_streams)).encode() + b" >>"))
        for i in range(len(page_streams)):
            objstm_entries.append((3 + i, f"<< /Type /Page /Parent 2 0 R /Contents {100 + i} 0 R >>".encode()))

        hdr_parts: list[bytes] = []
        body_parts: list[bytes] = []
        offset = 0
        for onum, body in objstm_entries:
            hdr_parts.append(f"{onum} {offset} ".encode())
            body_parts.append(body + b"\n")
            offset += len(body) + 1
        hdr_bytes = b"".join(hdr_parts)
        raw_objstm = hdr_bytes + b"".join(body_parts)
        comp_objstm = zlib.compress(raw_objstm)

        chunks = [
            b"%PDF-1.6\n",
            b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
            f"50 0 obj\n<< /Type /ObjStm /N {len(objstm_entries)} /First {len(hdr_bytes)} /Filter /FlateDecode /Length {len(comp_objstm)} >>\nstream\n".encode()
            + comp_objstm
            + b"\nendstream\nendobj\n",
        ]
        for i, stream_data in enumerate(page_streams):
            comp = zlib.compress(stream_data)
            chunks.append(
                f"{100 + i} 0 obj\n<< /Filter /FlateDecode /Length {len(comp)} >>\nstream\n".encode()
                + comp
                + b"\nendstream\nendobj\n"
            )
        chunks.append(b"%%EOF\n")
        return b"".join(chunks)

    def test_pure_stdlib_pdf_objstm_reverse_x_and_tariff_table_cutoff(self) -> None:
        # Page 0: Subchapter II (must be skipped)
        p0 = b"BT 1 0 0 1 50 720 Tm (SUBCHAPTER II 99-II-1)Tj ET"
        # Page 1: Subchapter III U.S. Notes with reverse-x Tm order on HTS line (like real USITC PDFs)
        p1 = (
            b"BT "
            b"1 0 0 1 46 740 Tm (SUBCHAPTER III)Tj "
            b"1 0 0 1 46 725 Tm (99-III-1)Tj "
            b"1 0 0 1 46 710 Tm (U.S. Notes)Tj "
            b"1 0 0 1 46 690 Tm (20. \\(a\\) For the purposes of heading 9903.88.01)Tj "
            b"1 0 0 1 360 670 Tm (8708.29.15)Tj "
            b"1 0 0 1 220 670 Tm (8471.50.01)Tj "
            b"1 0 0 1 120 670 Tm (8504.40.95)Tj "
            b"ET"
        )
        # Page 2: Tariff Table (no "Notes" header -> must stop cleanly here!)
        p2 = b"BT 1 0 0 1 46 720 Tm (99-III-400)Tj 1 0 0 1 46 700 Tm (SHOULD_NOT_APPEAR)Tj ET"
        pdf = self._build_synthetic_ch99_pdf([p0, p1, p2])
        extracted = extract_subchapter_iii_us_notes_text(pdf)
        self.assertNotIn("99-II-1", extracted)
        self.assertNotIn("SHOULD_NOT_APPEAR", extracted)
        # Verify left-to-right column sorting (120 -> 220 -> 360)
        self.assertLess(extracted.index("8504.40.95"), extracted.index("8471.50.01"))
        self.assertLess(extracted.index("8471.50.01"), extracted.index("8708.29.15"))

    def test_temporal_status_parser(self) -> None:
        ref_day = date(2026, 12, 7)
        self.assertEqual(
            evaluate_ch99_temporal_status("Effective on or after January 1, 2026", as_of=ref_day)[0],
            "active",
        )
        self.assertEqual(
            evaluate_ch99_temporal_status("Effective on or after January 1, 2025, and before January 1, 2026", as_of=ref_day)[0],
            "expired",
        )
        self.assertEqual(
            evaluate_ch99_temporal_status("Effective on or after January 10, 2027", as_of=ref_day)[0],
            "future_effective",
        )
        self.assertEqual(
            evaluate_ch99_temporal_status("Articles [Compiler's note: provision suspended.]", as_of=ref_day)[0],
            "suspended",
        )
        self.assertEqual(
            evaluate_ch99_temporal_status("Effective through January 9, 2027", as_of=ref_day),
            ("active", None, "2027-01-09"),
        )

    def test_full_ch99_notes_stacking_drawback_usmca_exclusions_and_disk_cache(self) -> None:
        ref_day = date(2026, 12, 7)
        export_items = [
            {"htsno": "9903.88.01", "general": "The duty provided in the applicable subheading plus 25%", "special": "", "description": "China List 1, U.S. note 20(b)"},
            {"htsno": "9903.88.03", "general": "The duty provided in the applicable subheading + 25%", "special": "", "description": "China List 3, U.S. note 20(f)"},
            {"htsno": "9903.88.16", "general": "The duty provided in the applicable subheading + 15%", "special": "", "description": "China List 4B [Compiler's note: provision suspended.]"},
            {"htsno": "9903.88.69", "general": "The duty provided in the applicable subheading", "special": "", "description": "Effective on or after June 15, 2024 and through January 9, 2027, U.S. note 20(vvv)"},
            {"htsno": "9903.91.02", "general": "The duty provided in the applicable subheading + 50%", "special": "", "description": "Effective on or after September 27, 2024, products of China, subdivision (c) of U.S. note 31"},
            {"htsno": "9903.91.04", "general": "The duty provided in the applicable subheading + 25%", "special": "", "description": "Effective on or after January 1, 2025, and before January 1, 2026, products of China, subdivision (e) of U.S. note 31"},
            {"htsno": "9903.91.06", "general": "The duty provided in the applicable subheading + 25%", "special": "", "description": "Effective on or after January 1, 2026, products of China, subdivision (g) of U.S. note 31"},
            {"htsno": "9903.91.12", "general": "The duty provided in subheadings 8716.39.00 + 100%", "special": "", "description": "Effective on or after January 10, 2027, products of China, subdivision (k)(i) of U.S. note 31"},
            {"htsno": "9903.45.40", "general": "The duty provided in the applicable subheading + 15%", "special": "The duty provided in the applicable subheading + 15%", "description": "Photovoltaic modules (provided for in subheading 8541.43.00)"},
            {"htsno": "9903.45.42", "general": "The duty provided in the applicable subheading + 10%", "special": "The duty provided in the applicable subheading + 10%", "description": "Photovoltaic modules (provided for in subheading 8541.43.00) that are the product of the United Kingdom"},
            {"htsno": "9903.94.05", "general": "The duty provided in the applicable subheading + 25%", "special": "The duty provided in the applicable subheading + 25%", "description": "Automobile parts, as provided for in subdivision (g) of U.S. note 33"},
            {"htsno": "9903.94.53", "general": "15%", "special": "15%", "description": "Parts of passenger vehicles and light trucks that are products of the European Union as specified in subdivision (o) of U.S. note 33"},
            {"htsno": "9903.94.63", "general": "15%", "special": "15%", "description": "Parts of passenger vehicles and light trucks that are products of South Korea as specified in subdivisions (g) and (t) of U.S. note 33"},
            {"htsno": "9903.79.01", "general": "The duty provided in the applicable subheading + 25%", "special": "The duty provided in the applicable subheading + 25%", "description": "Semiconductor articles as provided for in subdivisions (a) and (b) of U.S. note 39"},
            {"htsno": "9903.05.31", "general": "The duty provided in the applicable subheading + 12.5%", "special": "The duty provided in the applicable subheading + 12.5%", "description": "Articles the product of China, as provided for in U.S. note 52"},
            {"htsno": "9903.05.39", "general": "10%", "special": "10%", "description": "Articles the product of a member state of the European Union, as provided for in U.S. note 52"},
            {"htsno": "9903.05.55", "general": "The duty provided in the applicable subheading + 10%", "special": "The duty provided in the applicable subheading + 10%", "description": "Articles the product of Mexico, as provided for in U.S. note 52"},
            {"htsno": "9903.05.68", "general": "The duty provided in the applicable subheading + 12.5%", "special": "The duty provided in the applicable subheading + 12.5%", "description": "Articles the product of Singapore, as provided for in U.S. note 52"},
        ]
        notes_text = """
20. (a) For the purposes of heading 9903.88.01, products of China.
(b) Heading 9903.88.01 applies to all products of China in the following 8-digit subheadings:
8504.40.40
(f) Heading 9903.88.03 applies to all products of China in the following 8-digit subheadings:
8471.50.01  8504.40.95  8708.29.15
(u) Heading 9903.88.16 applies to: [Compiler's note: Subdivisions (t) and (u) and heading 9903.88.16 suspended.]
8471.50.01
(vvv)(i) The U.S. Trade Representative determined that, as provided in heading 9903.88.69, the additional duties shall not apply to:
(1) Power inverter assemblies (described in statistical reporting number 8504.40.9580)
21. (a) For purposes of subheading 9903.19.23
31. (a) As provided in headings 9903.91.01-9903.91.12
(c) Heading 9903.91.02 applies to products of China in the following 8-digit subheadings, effective on or after September 27, 2024:
(1) 8541.42.00 (2) 8541.43.00
(e) Heading 9903.91.04 applies to products of China in 6307.90.9870, effective on or after January 1, 2025, and before January 1, 2026.
(g) Heading 9903.91.06 applies to products of China in the following 8-digit subheadings, effective on or after January 1, 2026:
(1) 8507.60.00
(k) (i) Heading 9903.91.12 applies to intermodal chassis, effective on or after January 10, 2027:
8716.39.00
32. Action Applicable
33. (a) Automobiles.
(g) Subject to Proclamation 10925, the rates of duty set forth in heading 9903.94.05 apply to parts of passenger vehicles:
8471  8507.60  8708.29
(h) Heading 9903.94.06 applies to entries enumerated in subdivision (g) that are eligible under the United States-Mexico-Canada Agreement (USMCA) or not parts of passenger vehicles.
35. [Compiler's note: List]
39. (a) Semiconductor articles.
(b) Semiconductor articles enumerated in this subdivision:
8471.50
(c) Heading 9903.79.02 applies to articles not meeting subdivision (b).
40. (a) Pharmaceuticals.
52. (a) Headings 9903.05.20-9903.05.84 impose additional duties.
(b) As provided in heading 9903.05.86, the duties shall not apply to:
8471.50.01
(c) As provided in heading 9903.05.87, the duties shall not apply to:
(d) As provided in heading 9903.05.88, civil aircraft:
8507.60.00
(e) As provided in heading 9903.05.89, pharma:
(f) As provided in heading 9903.05.90, exempts Sec.232 & Note 42.
(g) As provided in heading 9903.05.93, exempts Canada under United States-Mexico-Canada Agreement.
(h) As provided in heading 9903.05.94, exempts Mexico under United States-Mexico-Canada Agreement.
"""
        idx = build_ch99_notes_index(export_items, notes_text, release_name="2026HTSRev24", release_date="12/03/2026", as_of=ref_day)

        # 1) 8507.60.00: 3.4% MFN + 25% Sec.301 Note 31 + 12.5% Sec.301 Note 52 = 40.9% CN; MX USMCA 0.0%; PL 10.0%; SG 12.5%
        lk_batt = lookup_ch99_from_index(idx, "85076000")
        s_batt = USITCRateSchedule(
            hts_code="85076000",
            description="Lithium-ion batteries",
            general_mfn_rate=Fraction(34, 1000),
            special_fta_iso2=frozenset({"MX", "CA", "SG", "KR"}),
            ch99_surcharges=tuple(lk_batt["ch99_rows"]),
            ch99_conditional_notices=tuple(lk_batt["conditional_notices"]),
            ch99_release_name="2026HTSRev24",
        )
        f1_b = solve_hts_drawback_statutory_frontier(s_batt)
        f2_b = solve_hts_rate_inversion_frontier(s_batt)
        self.assertAlmostEqual(f1_b["live_observed_ch99_max_add_pct"], 37.5, places=2)
        self.assertAlmostEqual(f1_b["statutory_combined_drawback_recovery_bps_of_value"], 4049.1, places=1)
        by_b = {r["assembly_hub"]: r for r in f2_b["all_routes"]}
        self.assertAlmostEqual(by_b["CN"]["effective_rate_pct"], 40.9, places=2)
        self.assertEqual(by_b["MX"]["effective_rate_pct"], 0.0)
        self.assertAlmostEqual(by_b["MX"]["rate_reduction_vs_observed_baseline_bps"], 4090.0, places=1)
        self.assertAlmostEqual(by_b["PL"]["effective_rate_pct"], 10.0, places=2)
        self.assertAlmostEqual(by_b["SG"]["effective_rate_pct"], 12.5, places=2)
        self.assertTrue(any("9903.94.05" in c for c in f1_b["ch99_conditional_notices"]))

        # 2) 8541.43.00: 50% Sec.301 + 15% Note 42 Sec.232 = 65% CN (exempt from Note 52); drawback 4950 bps (Sec.232 barred!); MX 15% (saves 5000 bps); GB 10% (saves 5500 bps)
        lk_sol = lookup_ch99_from_index(idx, "85414300")
        s_sol = USITCRateSchedule(
            hts_code="85414300",
            description="Solar modules",
            general_mfn_rate=Fraction(0),
            ch99_surcharges=tuple(lk_sol["ch99_rows"]),
            ch99_exclusion_notices=tuple(lk_sol["exclusion_notices"]),
        )
        f1_s = solve_hts_drawback_statutory_frontier(s_sol)
        f2_s = solve_hts_rate_inversion_frontier(s_sol, candidate_hubs=("CN", "MX", "GB", "US_FTZ"))
        self.assertAlmostEqual(f1_s["live_observed_ch99_max_add_pct"], 65.0, places=2)
        self.assertAlmostEqual(f1_s["live_drawback_eligible_ch99_pct"], 50.0, places=2)
        self.assertAlmostEqual(f1_s["statutory_combined_drawback_recovery_bps_of_value"], 4950.0, places=1)
        self.assertTrue(any("9903.45.40" in x for x in f1_s["excluded_non_drawback_ch99_headings"]))
        by_s = {r["assembly_hub"]: r for r in f2_s["all_routes"]}
        self.assertAlmostEqual(by_s["CN"]["effective_rate_pct"], 65.0, places=2)
        self.assertAlmostEqual(by_s["MX"]["effective_rate_pct"], 15.0, places=2)
        self.assertAlmostEqual(by_s["MX"]["rate_reduction_vs_observed_baseline_bps"], 5000.0, places=1)
        self.assertAlmostEqual(by_s["GB"]["effective_rate_pct"], 10.0, places=2)

        # 3) 8708.29.15: 2.5% MFN + 25% Sec.301 + 25% Sec.232 = 52.5% CN; MX USMCA 0.0% (5250 bps); PL/KR 15%; drawback 2722.5 bps (Sec.232 barred!)
        lk_auto = lookup_ch99_from_index(idx, "87082915")
        s_auto = USITCRateSchedule(
            hts_code="87082915",
            description="Auto body stampings",
            general_mfn_rate=Fraction(25, 1000),
            special_fta_iso2=frozenset({"MX", "CA", "SG", "KR"}),
            ch99_surcharges=tuple(lk_auto["ch99_rows"]),
        )
        f1_a = solve_hts_drawback_statutory_frontier(s_auto)
        f2_a = solve_hts_rate_inversion_frontier(s_auto)
        self.assertAlmostEqual(f1_a["live_observed_ch99_max_add_pct"], 50.0, places=2)
        self.assertAlmostEqual(f1_a["live_drawback_eligible_ch99_pct"], 25.0, places=2)
        self.assertAlmostEqual(f1_a["statutory_combined_drawback_recovery_bps_of_value"], 2722.5, places=1)
        by_a = {r["assembly_hub"]: r for r in f2_a["all_routes"]}
        self.assertAlmostEqual(by_a["CN"]["effective_rate_pct"], 52.5, places=2)
        self.assertEqual(by_a["MX"]["effective_rate_pct"], 0.0)
        self.assertAlmostEqual(by_a["PL"]["effective_rate_pct"], 15.0, places=2)
        self.assertAlmostEqual(by_a["KR"]["effective_rate_pct"], 15.0, places=2)
        self.assertAlmostEqual(by_a["SG"]["effective_rate_pct"], 25.0, places=2)

        # 4) 8471.50.01: 25% Sec.301 only (suspended 9903.88.16 ignored, Note 52 exempt via 9903.05.86, Note 39 conditional)
        lk_srv = lookup_ch99_from_index(idx, "84715001")
        s_srv = USITCRateSchedule(
            hts_code="84715001",
            description="Processing units",
            general_mfn_rate=Fraction(0),
            ch99_surcharges=tuple(lk_srv["ch99_rows"]),
            ch99_exclusion_notices=tuple(lk_srv["exclusion_notices"]),
            ch99_conditional_notices=tuple(lk_srv["conditional_notices"]),
        )
        f1_v = solve_hts_drawback_statutory_frontier(s_srv)
        self.assertAlmostEqual(f1_v["live_observed_ch99_max_add_pct"], 25.0, places=2)
        self.assertTrue(any("9903.05.86" in e for e in f1_v["ch99_exclusion_notices"]))
        self.assertTrue(any("9903.79.01" in c for c in f1_v["ch99_conditional_notices"]))

        # 5) 8504.40.95 surfaces active 9903.88.69 USTR exclusion; expired 9903.91.04 & future 9903.91.12 NOT active!
        lk_inv = lookup_ch99_from_index(idx, "85044095")
        self.assertTrue(any("9903.88.69" in e and "8504409580" in e for e in lk_inv["exclusion_notices"]))
        lk_exp = lookup_ch99_from_index(idx, "63079098")
        self.assertFalse(any(r["htsno"] == "9903.91.04" for r in lk_exp["ch99_rows"]))
        lk_fut = lookup_ch99_from_index(idx, "87163900")
        self.assertFalse(any(r["htsno"] == "9903.91.12" for r in lk_fut["ch99_rows"]))
        self.assertTrue(any("9903.91.12" in c and "2027-01-10" in c for c in lk_fut["conditional_notices"]))

        # 6) Release-versioned disk cache: second lookup after clearing RAM reads from disk without re-fetching PDF!
        def _pdf_esc(line: str) -> str:
            return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

        pdf_stream = b"BT 1 0 0 1 46 740 Tm (SUBCHAPTER III 99-III-1 U.S. Notes)Tj " + b" ".join(
            f"1 0 0 1 46 {700 - i * 10} Tm ({_pdf_esc(ln)})Tj".encode("latin1")
            for i, ln in enumerate(notes_text.strip().splitlines())
            if ln.strip()
        ) + b" ET"
        synth_pdf = self._build_synthetic_ch99_pdf([pdf_stream])
        calls = {"pdf": 0, "export": 0}

        def _fake_text(url: str, _t: float) -> dict:
            if "releaseList" in url:
                return {"ok": True, "text": json.dumps([{"name": "2026HTSRev24", "date": "12/03/2026", "status": "current"}])}
            calls["export"] += 1
            return {"ok": True, "text": json.dumps(export_items), "raw_http_sha256": "exp_sha"}

        def _fake_bytes(_url: str, _t: float) -> dict:
            calls["pdf"] += 1
            return {"ok": True, "bytes": synth_pdf, "raw_http_sha256": "pdf_sha"}

        with tempfile.TemporaryDirectory() as td:
            ch99_notes_mod._MEM_INDEX_CACHE.clear()
            r1 = get_live_ch99_notes_index(http_get_text=_fake_text, http_get_bytes=_fake_bytes, cache_dir=Path(td), as_of=ref_day)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["cache_hit"], "cold_live_usitc")
            self.assertEqual(calls["pdf"], 1)
            ch99_notes_mod._MEM_INDEX_CACHE.clear()
            r2 = get_live_ch99_notes_index(http_get_text=_fake_text, http_get_bytes=_fake_bytes, cache_dir=Path(td), as_of=ref_day)
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["cache_hit"], "disk")
            self.assertEqual(calls["pdf"], 1)  # Did NOT re-download PDF!
            ch99_notes_mod._MEM_INDEX_CACHE.clear()

    def test_ch99_regression_objstm_99038804_suspended_copper_wood_trucks_and_note52_exemptions(self) -> None:
        ref_day = date(2026, 12, 8)
        # 1) Adversarial /ObjStm with unsupported /ASCII85Decode filter & corrupt integers must NOT crash!
        bad_pdf = (
            b"%PDF-1.6\n"
            b"1 0 obj\n<< /Type /ObjStm /N 2 /First 10 /Filter /ASCII85Decode >>\nstream\n"
            b"~garbage_not_ints!~>\nendstream\nendobj\n%%EOF"
        )
        self.assertEqual(extract_subchapter_iii_us_notes_text(bad_pdf), "")
        self.assertEqual(extract_subchapter_iii_us_notes_text(b"%PDF-1.6\ntruncated"), "")

        # 2) Nested /Pages tree (depth 3) must traverse leaves in exact order
        p_leaf = b"BT 1 0 0 1 46 740 Tm (SUBCHAPTER III 99-III-1 U.S. Notes)Tj 1 0 0 1 46 700 Tm (20. \\(a\\) Depth3Test)Tj ET"
        comp_leaf = zlib.compress(p_leaf)
        nested_pdf = (
            b"%PDF-1.6\n"
            b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
            b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
            b"3 0 obj\n<< /Type /Pages /Kids [4 0 R] /Count 1 >>\nendobj\n"
            b"4 0 obj\n<< /Type /Page /Parent 3 0 R /Contents 5 0 R >>\nendobj\n"
            + f"5 0 obj\n<< /Filter /FlateDecode /Length {len(comp_leaf)} >>\nstream\n".encode()
            + comp_leaf
            + b"\nendstream\nendobj\n%%EOF"
        )
        self.assertIn("Depth3Test", extract_subchapter_iii_us_notes_text(nested_pdf))

        # 3) Statutory regression: 9903.88.04 (Note 20(g)), suspended/expired historical rows (Note 5/14/superior/other-than),
        #    Note 16 UK copper exclusion, Note 37(d) wood furniture, Note 38(b) trucks, Note 52(e)/(j) pharma & UK/EU exemptions,
        #    arbitrary origin AU/BR, and hub-scoped Note 52(f) non-stacking!
        export_items = [
            {"htsno": "", "indent": "0", "description": "Blue-mold cheese:"},
            {"htsno": "9903.04.05", "indent": "1", "general": "200%", "special": "No change", "description": "In original loaves (provided for in subheading 0406.40.44)"},
            {"htsno": "", "indent": "0", "description": "Articles the product of Austria, Belgium, Germany, or the United Kingdom:"},
            {"htsno": "9903.08.14", "indent": "1", "general": "100%", "special": "", "description": "Lead-acid batteries, other than for vehicles of subheading 8703.80.00 (provided for in subheading 8507.20.80)"},
            {"htsno": "", "indent": "0", "description": "Articles the product of Ukraine:"},
            {"htsno": "9903.27.01", "indent": "1", "general": "100%", "special": "", "description": "Fuel oils (provided for in subheading 2710.19.06)"},
            {"htsno": "", "indent": "0", "description": "New pneumatic tires, product of China, under U.S. note 14 to this subchapter:"},
            {"htsno": "9903.40.05", "indent": "1", "general": "25%", "special": "", "description": "Radial tires (provided for in subheading 4011.10.10)"},
            {"htsno": "", "indent": "0", "description": "Articles the product of France, Germany, Spain or the UK: [Compiler's note: Duties suspended.]"},
            {"htsno": "9903.89.05", "indent": "1", "general": "The duty provided in the applicable subheading + 15%", "special": "", "description": "New airplanes (described in statistical reporting numbers 8802.40.0040)"},
            {"htsno": "9903.88.04", "indent": "0", "general": "The duty provided in the applicable subheading + 25%", "special": "", "description": "China List 3 partial subheadings, U.S. note 20(g)"},
            {"htsno": "9903.88.15", "indent": "0", "general": "The duty provided in the applicable subheading + 7.5%", "special": "", "description": "China List 4A, U.S. note 20(s)"},
            {"htsno": "9903.82.02", "indent": "0", "general": "The duty provided in the applicable subheading + 50%", "special": "The duty provided in the applicable subheading + 50%", "description": "Articles of aluminum, steel, or copper, U.S. note 16(c)"},
            {"htsno": "9903.82.04", "indent": "0", "general": "The duty provided in the applicable subheading + 25%", "special": "The duty provided in the applicable subheading + 25%", "description": "Articles of aluminum or of steel the product of the United Kingdom, U.S. note 16(d)"},
            {"htsno": "9903.76.02", "indent": "0", "general": "The duty provided in the applicable subheading + 25%", "special": "The duty provided in the applicable subheading + 25%", "description": "Upholstered wooden furniture, subdivision (d) of U.S. note 37"},
            {"htsno": "9903.76.20", "indent": "0", "general": "The duty provided in the applicable subheading + 10%", "special": "The duty provided in the applicable subheading + 10%", "description": "Wood products of the United Kingdom, subdivisions (d) and (f) of U.S. note 37"},
            {"htsno": "9903.74.01", "indent": "0", "general": "The duty provided in the applicable subheading + 25%", "special": "The duty provided in the applicable subheading + 25%", "description": "Medium- and heavy-duty vehicles, subdivision (b) of U.S. note 38"},
            {"htsno": "9903.05.01", "indent": "0", "general": "The duty provided in the applicable subheading + 25%", "special": "The duty provided in the applicable subheading + 25%", "description": "Articles the product of Brazil, U.S. note 50"},
            {"htsno": "9903.05.23", "indent": "0", "general": "The duty provided in the applicable subheading + 12.5%", "special": "The duty provided in the applicable subheading + 12.5%", "description": "Articles the product of Australia, U.S. note 52"},
            {"htsno": "9903.05.27", "indent": "0", "general": "The duty provided in the applicable subheading + 12.5%", "special": "The duty provided in the applicable subheading + 12.5%", "description": "Articles the product of Brazil, U.S. note 52"},
            {"htsno": "9903.05.31", "indent": "0", "general": "The duty provided in the applicable subheading + 12.5%", "special": "The duty provided in the applicable subheading + 12.5%", "description": "Articles the product of China, U.S. note 52"},
            {"htsno": "9903.05.81", "indent": "0", "general": "The duty provided in the applicable subheading + 10%", "special": "The duty provided in the applicable subheading + 10%", "description": "Articles the product of the United Kingdom, U.S. note 52"},
        ]
        notes_text = """
5. The following provisions have been suspended pursuant to executive action: subheadings 9903.04.05 and 9903.04.10.
6. Import quotas for upland cotton.
14.(a) For the purposes of subheadings 9903.40.05 and 9903.40.10. No rate of duty provided for in such subheadings in chapter 99 shall be imposed on any article described in such subheadings after the close of September 25, 2012.
15.(a) Sugar.
16.(a) Aluminum, steel and copper.
(c) Headings 9903.82.02-9903.82.26 apply:
(i) Articles of aluminum: 7601
(iii) Articles of steel: 7208.10.15
(v) Articles of copper: 7408.11.60
(d) Headings 9903.82.04 and 9903.82.05 apply to UK aluminum and steel.
17.(a) [Compiler's note: expired.]
20.(a) China Section 301.
(g) For the purposes of heading 9903.88.04, products of China, shall be subject to 25%. The products of China that are subject to an additional 25 percent ad valorem rate of duty under heading 9903.88.04 are the following products of China:
1. Other non-aromatic organo-inorganic compounds, provided for in 2931.90.90, except for such compounds provided for in statistical reporting number 2931.90.9051;
2. Machines for voice/data, provided for in [subheading] 8517.62.00, except for such machines provided for in statistical reporting number 8517.62.0090;
3. Upholstered seats, provided for in [subheading] 9401.61.40, except for such seats provided for in statistical reporting number 9401.61.4001;
Notwithstanding U.S. note 1 to this subchapter.
(s) Heading 9903.88.15 applies to:
8517.62.00  0406.40.44
21.(a) End.
37.(a) Wood.
(b) The rates of duty set forth in heading 9903.76.01 apply to: 4403.11.00
(c) Heading 9903.76.02 wood furniture.
(d) The rates of duty set forth in headings 9903.76.02, 9903.76.20 apply to:
9401.61.4011
(e) Except for as provided by heading 9903.76.04.
38.(a) Trucks.
(b) The rate of duty set forth in heading 9903.74.01 applies to:
8704.22.51
(c) Heading 9903.74.02 applies to buses:
8702.40.31
(d) Heading 9903.74.03 applies.
39.(a) Chips.
50.(a) Heading 9903.05.01 imposes 25% on Brazil. As provided in heading 9903.05.03: 8517.62.00 As provided in heading 9903.05.04:
51.(a) Canada.
52.(a) Headings 9903.05.20-9903.05.84 impose additional duties.
(b) As provided in heading 9903.05.86: 8517.62.00
(c) As provided in heading 9903.05.87: 0805.90.01
(d) As provided in heading 9903.05.88:
(e) As provided in heading 9903.05.89: 2931.90.90
(f) As provided in heading 9903.05.90: exempts Sec.232.
(j)
(1) As provided in heading 9903.05.96, the duty imposed by heading 9903.05.81 shall not apply to articles the product of the United Kingdom:
9018.11.30
(k) As provided in headings.
"""
        idx = build_ch99_notes_index(export_items, notes_text, release_name="2026HTSRev24", as_of=ref_day)

        # 9903.88.04 restored on 8517.62.00 (+25% List 3, caveat for 8517620090)
        lk_rtr = lookup_ch99_from_index(idx, "85176200")
        cn_rtr, _ = compute_ch99_rate_for_hub(lk_rtr["ch99_rows"], Fraction(0), "CN")
        self.assertEqual(cn_rtr, Fraction(25, 100))
        self.assertTrue(any("8517620090" in c for c in lk_rtr["conditional_notices"]))

        # 2931.90.90: 9903.88.04 (+25%) + Note 52 (+12.5%) = 37.5% CN, AU 12.5%, BR 37.5% (Note 50 + Note 52), pharma Note 52(e) notice surfaced
        lk_org = lookup_ch99_from_index(idx, "29319090", candidate_hubs=("CN", "AU", "BR"))
        self.assertEqual(compute_ch99_rate_for_hub(lk_org["ch99_rows"], Fraction(0), "CN")[0], Fraction(375, 1000))
        self.assertEqual(compute_ch99_rate_for_hub(lk_org["ch99_rows"], Fraction(0), "AU")[0], Fraction(125, 1000))
        self.assertEqual(compute_ch99_rate_for_hub(lk_org["ch99_rows"], Fraction(0), "BR")[0], Fraction(375, 1000))
        self.assertTrue(any("9903.05.89" in c for c in lk_org["conditional_notices"]))

        # 9401.61.40: 9903.88.04 (+25%) + Note 37(d) 9903.76.02 (+25% Sec.232) = 50% CN, GB 10% (9903.76.20), DB 25%
        lk_furn = lookup_ch99_from_index(idx, "94016140")
        self.assertEqual(compute_ch99_rate_for_hub(lk_furn["ch99_rows"], Fraction(0), "CN")[0], Fraction(50, 100))
        self.assertEqual(compute_ch99_rate_for_hub(lk_furn["ch99_rows"], Fraction(0), "GB")[0], Fraction(10, 100))
        self.assertEqual(compute_drawback_eligible_ch99_rate(lk_furn["ch99_rows"], Fraction(0)), Fraction(25, 100))

        # 7408.11.60 copper: GB pays 50% (9903.82.02), NOT 25% UK aluminum/steel heading 9903.82.04!
        lk_cu = lookup_ch99_from_index(idx, "74081160")
        self.assertEqual(compute_ch99_rate_for_hub(lk_cu["ch99_rows"], Fraction(0), "GB")[0], Fraction(50, 100))
        # 7208.10.15 steel: GB pays 25% (9903.82.04)!
        lk_st = lookup_ch99_from_index(idx, "72081015")
        self.assertEqual(compute_ch99_rate_for_hub(lk_st["ch99_rows"], Fraction(0), "GB")[0], Fraction(25, 100))

        # 8704.22.51 medium/heavy truck: Note 38(b) 9903.74.01 (+25% Sec.232)
        lk_trk = lookup_ch99_from_index(idx, "87042251")
        self.assertEqual(compute_ch99_rate_for_hub(lk_trk["ch99_rows"], Fraction(0), "CN")[0], Fraction(25, 100))

        # 9018.11.30: Note 52(j)(1) exempts UK from 9903.05.81 (0% GB, 12.5% CN)
        lk_med = lookup_ch99_from_index(idx, "90181130")
        self.assertEqual(compute_ch99_rate_for_hub(lk_med["ch99_rows"], Fraction(0), "GB")[0], Fraction(0))
        self.assertEqual(compute_ch99_rate_for_hub(lk_med["ch99_rows"], Fraction(0), "CN")[0], Fraction(125, 1000))

        # Suspended / expired / foreign historical rows NEVER leak onto CN or excluded subheadings!
        self.assertEqual(compute_ch99_rate_for_hub(lookup_ch99_from_index(idx, "04064044")["ch99_rows"], Fraction(0), "CN")[0], Fraction(20, 100))
        self.assertEqual(compute_ch99_rate_for_hub(lookup_ch99_from_index(idx, "87038000")["ch99_rows"], Fraction(0), "CN")[0], Fraction(125, 1000))
        self.assertEqual(compute_ch99_rate_for_hub(lookup_ch99_from_index(idx, "27101906")["ch99_rows"], Fraction(0), "CN")[0], Fraction(125, 1000))
        self.assertEqual(compute_ch99_rate_for_hub(lookup_ch99_from_index(idx, "40111010")["ch99_rows"], Fraction(0), "CN")[0], Fraction(125, 1000))
        self.assertEqual(compute_ch99_rate_for_hub(lookup_ch99_from_index(idx, "88024000")["ch99_rows"], Fraction(0), "CN")[0], Fraction(125, 1000))

        # Hub-scoped Note 52(f): Russia-only Sec.232 heading must NOT wipe out Note 52 for CN!
        ru_232 = classify_ch99_entry("9903.85.67", "Aluminum articles that are the product of Russia", "Subheading + 200%", "", "76011060")
        cn_52 = classify_ch99_entry("9903.05.31", "Articles the product of China, U.S. note 52", "Subheading + 12.5%", "Subheading + 12.5%", "76011060")
        self.assertEqual(compute_ch99_rate_for_hub([ru_232, cn_52], Fraction(0), "CN")[0], Fraction(125, 1000))
        self.assertEqual(compute_drawback_eligible_ch99_rate([ru_232, cn_52], Fraction(0)), Fraction(125, 1000))


if __name__ == "__main__":
    unittest.main()
