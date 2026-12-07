"""Adversarial Z3 statutory & MCP conformance tests for Sovereign Tariff Fleet."""

from __future__ import annotations

from fractions import Fraction
import io
import json
import os
import sys
import unittest
from unittest.mock import patch

from sovereign_tariff_fleet.models import (
    BOMComponent,
    DrawbackExportLot,
    DrawbackImportLot,
    FTZScenario,
    GovConOpportunity,
    OriginSplitScenario,
)
from sovereign_tariff_fleet.z3_core import (
    HAS_Z3,
    evaluate_ftz_inverted_tariff,
    evaluate_loper_bright_and_corridor,
    invert_tariff_tree,
    prove_drawback_match_and_optimize,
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

    def test_ftz_inverted_tariff_preserves_sec301_pf_rule(self) -> None:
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


class TestTAARFIAndMCP(unittest.TestCase):
    def test_taa_compliance_and_stdio_mcp(self) -> None:
        opp = GovConOpportunity(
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
        res_mx = solve_taa_rfi_arbitrage([opp], proposed_origin_iso2="MX")
        self.assertTrue(res_mx["taa_verified"])
        self.assertEqual(res_mx["rfi_spec_capture_count"], 1)
        self.assertTrue(res_mx["ranked_opportunities"][0]["taa_compliant_under_proposed_origin"])

        res_cn = solve_taa_rfi_arbitrage([opp], proposed_origin_iso2="CN")
        self.assertFalse(res_cn["taa_verified"])
        self.assertIn("FAR_25_4_NON_TAA_DESIGNATED_ORIGIN", res_cn["taa_violations"])

        corr = evaluate_loper_bright_and_corridor(
            fedreg_notices=[{"document_number": "2026-123", "publication_date": "2026-12-01", "title": "Section 301 Modification and Revocation", "html_url": "https://federalregister.gov/d/1"}],
            sec_tariff_filers=[{"cik": "0000751978", "display_name": "VICOR CORP"}],
        )
        self.assertEqual(corr["top_loper_bright_notices"][0]["loper_bright_alpha_score"], 65)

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
        self.assertEqual(len(lines[1]["result"]["tools"]), 4)
        tool_out = json.loads(lines[2]["result"]["content"][0]["text"])
        self.assertTrue(tool_out["ok"])
        self.assertTrue(HAS_Z3 or tool_out["solver_backend"] == "exact_fraction")

    @unittest.skipUnless(os.environ.get("LIVE_TARIFF_TESTS") == "1", "Set LIVE_TARIFF_TESTS=1 for live .gov API tests")
    def test_live_official_gov_xray(self) -> None:
        out = handle_tool_call("tariff_xray", {"hts_or_keyword": "8504.40"})
        self.assertTrue(out["ok"])
        self.assertTrue(out["live_sources_status"]["usitc_hts"])
        self.assertTrue(out["live_sources_status"]["sam_gov_rfi"])


if __name__ == "__main__":
    unittest.main()
