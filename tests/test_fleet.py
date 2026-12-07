"""Adversarial Z3 SMT statutory, anti-castration metamorphic & MCP conformance tests for Sovereign Tariff Fleet v2.0."""

from __future__ import annotations

from datetime import date, timedelta
from fractions import Fraction
import io
import json
import os
import sys
import unittest
from unittest.mock import patch

from sovereign_tariff_fleet.live_feeds import dispatch_verified_dossier_via_resend
from sovereign_tariff_fleet.models import (
    BOMComponent,
    DrawbackExportLot,
    DrawbackImportLot,
    FTZScenario,
    GovConOpportunity,
    OriginSplitScenario,
    USITCRateSchedule,
    parse_ch99_incremental_rate,
    parse_usitc_rate_fraction,
    parse_usitc_special_fta_iso2,
)
from sovereign_tariff_fleet.z3_core import (
    HAS_Z3,
    evaluate_ftz_inverted_tariff,
    evaluate_loper_bright_and_corridor,
    invert_tariff_tree,
    prove_drawback_match_and_optimize,
    solve_hts_drawback_statutory_frontier,
    solve_hts_rate_inversion_frontier,
    solve_taa_rfi_arbitrage,
)
from sovereign_tariff_fleet.mcp_and_cli import handle_tool_call, serve_stdio_mcp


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
        self.assertEqual(lines[0]["result"]["serverInfo"]["version"], "2.0.0")
        self.assertEqual(len(lines[1]["result"]["tools"]), 4)
        tool_out = json.loads(lines[2]["result"]["content"][0]["text"])
        self.assertTrue(tool_out["ok"])
        self.assertTrue(HAS_Z3 or tool_out["solver_backend"] == "exact_fraction")

    @unittest.skipUnless(os.environ.get("LIVE_TARIFF_TESTS") == "1", "Set LIVE_TARIFF_TESTS=1 for live .gov API tests")
    def test_live_official_gov_xray(self) -> None:
        out_a = handle_tool_call("tariff_xray", {"hts_or_keyword": "8507.60"})
        out_b = handle_tool_call("tariff_xray", {"hts_or_keyword": "8541.43"})
        self.assertTrue(out_a["ok"] and out_b["ok"])
        self.assertTrue(out_a["live_sources_status"]["usitc_hts"])
        self.assertTrue(out_a["live_sources_status"]["sam_gov_rfi"])
        self.assertNotEqual(out_a["resolved_hts8"], out_b["resolved_hts8"])
        self.assertIsNone(out_a["stage1_drawback"]["total_recoverable_refund_usd"])
        self.assertNotEqual(
            out_a["stage1_drawback"]["statutory_combined_drawback_recovery_bps_of_value"],
            out_b["stage1_drawback"]["statutory_combined_drawback_recovery_bps_of_value"],
        )


if __name__ == "__main__":
    unittest.main()
