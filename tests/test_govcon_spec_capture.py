"""Deterministic & Live .gov/EU Tests for Blade 2: GovCon Pre-Solicitation RFI Spec-Capture & Prime Teaming."""

from __future__ import annotations

from fractions import Fraction
import io
import json
import os
import unittest
from unittest.mock import patch
import zipfile
import zlib

from sovereign_tariff_fleet.govcon_spec_capture import (
    CALLER_BOM_QUOTE_REQUIRED,
    HARDWARE_DOMAINS,
    compile_taa_rfi_spec_packet,
    draft_co_rfi_response,
    extract_attachment_text,
    fetch_sam_notice_deep,
    fetch_sam_notice_resources,
    fetch_usaspending_prime_teaming_candidates,
    harvest_govcon_rfi_opportunities,
    normalize_set_aside,
    parse_solicitation_technical_spec,
    resolve_hts8_anchor,
    run_govcon_rfi_capture_pipeline,
    solve_prime_teaming_split_z3,
)
from sovereign_tariff_fleet.models import USITCRateSchedule, classify_ch99_entry


def _make_sample_docx_bytes(paragraphs: list[str]) -> bytes:
    buf = io.BytesIO()
    body_xml = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_xml}</w:body></w:document>"
    ).encode("utf-8")
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def _make_sample_pdf_bytes(text_line: str) -> bytes:
    stream_src = f"BT /F1 12 Tf 1 0 0 1 72 720 Tm ({text_line}) Tj ET".encode("latin1")
    comp = zlib.compress(stream_src)
    return (
        b"%PDF-1.4\n1 0 obj\n<< /Length "
        + str(len(comp)).encode("ascii")
        + b" /Filter /FlateDecode >>\nstream\n"
        + comp
        + b"\nendstream\nendobj\n%%EOF"
    )


class TestGovConSpecCaptureOffline(unittest.TestCase):
    def test_extract_attachment_text_docx_pdf_html_plain(self) -> None:
        docx_bytes = _make_sample_docx_bytes([
            "Statement of Work: 250 kW Grid-Tie Power Inverter",
            "Must comply with FAR 52.225-5 Trade Agreements and UL 1741.",
        ])
        out_docx = extract_attachment_text(docx_bytes, filename="SOW_Inverter_RFI.docx")
        self.assertTrue(out_docx["ok"])
        self.assertEqual(out_docx["format"], "docx")
        self.assertIn("FAR 52.225-5", out_docx["text"])
        self.assertIn("UL 1741", out_docx["text"])

        pdf_bytes = _make_sample_pdf_bytes("NSN 6130-01-456-7890 QTY 40 EA DFARS 252.225-7021")
        out_pdf = extract_attachment_text(pdf_bytes, filename="Draft_PWS.pdf")
        self.assertTrue(out_pdf["ok"])
        self.assertEqual(out_pdf["format"], "pdf")
        self.assertIn("6130-01-456-7890", out_pdf["text"])
        self.assertIn("252.225-7021", out_pdf["text"])

        out_html = extract_attachment_text(b"<p>FAR 52.204-25 Section 889 clean</p>", filename="desc.html")
        self.assertTrue(out_html["ok"])
        self.assertIn("FAR 52.204-25", out_html["text"])

        out_empty = extract_attachment_text(b"", filename="empty.txt")
        self.assertFalse(out_empty["ok"])

    def test_fetch_sam_notice_resources_downloads_extensionless_filename_using_mime(self) -> None:
        pdf_bytes = _make_sample_pdf_bytes("FAR 52.225-5 TAA Draft SOW Power Inverter")
        res_payload = json.dumps({
            "_embedded": {
                "opportunityAttachmentList": [
                    {
                        "opportunityId": "OPP_TEST_MIME",
                        "attachments": [
                            {
                                "attachmentId": "att1",
                                "resourceId": "res1",
                                "name": "Draft SOW",
                                "type": "file",
                                "accessLevel": "public",
                                "exportControlled": "0",
                                "deletedFlag": "0",
                                "mimeType": ".pdf",
                                "size": len(pdf_bytes),
                            },
                            {
                                "attachmentId": "att2",
                                "resourceId": "res2",
                                "name": "Technical Spec",
                                "type": "file",
                                "accessLevel": "public",
                                "exportControlled": "0",
                                "deletedFlag": "0",
                                "mimeType": "application/pdf",
                                "size": len(pdf_bytes),
                            },
                        ],
                    }
                ]
            }
        })
        with (
            patch(
                "sovereign_tariff_fleet.govcon_spec_capture._http_fetch",
                return_value={"ok": True, "http_status": 200, "text": res_payload, "raw_http_sha256": "abc"},
            ),
            patch(
                "sovereign_tariff_fleet.govcon_spec_capture._http_fetch_bytes",
                return_value={"ok": True, "http_status": 200, "bytes": pdf_bytes, "raw_http_sha256": "def"},
            ),
        ):
            out = fetch_sam_notice_resources("OPP_TEST_MIME", download_attachments=True, max_attachments_download=2)
        self.assertTrue(out["ok"])
        self.assertEqual(out["downloaded_attachments_count"], 2)
        self.assertEqual(out["attachments"][0]["download_status"], "downloaded_and_extracted")
        self.assertEqual(out["attachments"][1]["download_status"], "downloaded_and_extracted")
        self.assertIn("FAR 52.225-5", out["combined_attachment_text"])

    def test_parse_solicitation_technical_spec_extracts_clauses_nsns_and_specs(self) -> None:
        sow = (
            "DLA Land and Maritime Sources Sought for NSN 1H-5935-010090606-L1 and NSN 6130-01-456-7890.\n"
            "QTY 389 EA. Incumbent CAGE: 1ABC9. Part Number: INV-480V-250KW.\n"
            "Electrical: 480 VAC input, 250 kW output, 1000 kWh storage, 60 Hz.\n"
            "Standards: UL 9540, IEEE 1547, MIL-STD-810G, FIPS 140-3, IP65.\n"
            "Applicable Clauses: FAR 52.225-5, DFARS 252.225-7021, FAR 52.204-25, FAR 52.219-14, FAR 52.209-1.\n"
            "Submit capability responses to jane.doe@dla.mil."
        )
        parsed = parse_solicitation_technical_spec(sow)
        clause_ids = {c["clause"] for c in parsed["far_dfars_clauses"]}
        self.assertIn("FAR 52.225-5", clause_ids)
        self.assertIn("DFARS 252.225-7021", clause_ids)
        self.assertIn("FAR 52.204-25", clause_ids)
        self.assertIn("FAR 52.219-14", clause_ids)
        self.assertIn("FAR 52.209-1", clause_ids)
        self.assertTrue(parsed["taa_clause_detected"])
        self.assertTrue(parsed["section_889_detected"])
        self.assertTrue(parsed["limitations_on_subcontracting_detected"])
        self.assertIn("1H-5935-010090606-L1", parsed["nsns"])
        self.assertIn("6130-01-456-7890", parsed["nsns"])
        self.assertIn("1ABC9", parsed["referenced_cage_codes"])
        self.assertIn("INV-480V-250KW", parsed["part_numbers"])
        self.assertEqual(parsed["extracted_quantities"][0], {"qty": 389, "uom": "EA"})
        self.assertIn("UL 9540", parsed["technical_standards"])
        self.assertIn("FIPS 140-3", parsed["technical_standards"])
        self.assertIn("jane.doe@dla.mil", parsed["emails_found_in_text"])

    def test_set_aside_and_hts_anchor_normalization(self) -> None:
        self.assertEqual(normalize_set_aside("SDVOSBC"), "SDVOSB")
        self.assertEqual(normalize_set_aside("HZC"), "HUBZONE")
        self.assertEqual(normalize_set_aside("8AN"), "8A")
        self.assertEqual(normalize_set_aside("EDWOSB"), "WOSB")
        self.assertEqual(normalize_set_aside("SBA"), "SBA")
        self.assertEqual(normalize_set_aside("NONE"), "UNRESTRICTED")

        self.assertEqual(resolve_hts8_anchor(naics_code="335910"), "8507.60.00")
        self.assertEqual(resolve_hts8_anchor(cpv_code="09331200"), "8541.43.00")
        self.assertEqual(resolve_hts8_anchor(domain_key="telecom_routers"), "8517.62.00")
        self.assertEqual(resolve_hts8_anchor(hts_override="85044095"), "8504.40.95")

    def test_solve_prime_teaming_split_z3_unquoted_sat_and_unsat(self) -> None:
        # Unquoted -> MUST emit None + [CALLER_BOM_QUOTE_REQUIRED], NEVER fabricate prices
        unquoted = solve_prime_teaming_split_z3(
            incumbent_benchmark_unit_usd=None,
            our_landed_taa_unit_usd=None,
        )
        self.assertEqual(unquoted["pricing_status"], "CALLER_BOM_QUOTE_REQUIRED")
        self.assertEqual(unquoted["placeholder_tag"], CALLER_BOM_QUOTE_REQUIRED)
        self.assertIsNone(unquoted["optimal_prime_bid_unit_usd"])
        self.assertIsNone(unquoted["subcontractor_net_margin_unit_usd"])
        self.assertIsNone(unquoted["total_contract_bid_usd"])

        # Quoted SAT: incumbent=$10,000, landed_TAA=$5,000, prime_fee=800bps (8%), undercut>=12%, margin>=18%
        # max_bid = 8800, prime_fee = 704, sub_net = 8096 (>= 5900), sub_margin = 3096
        sat_res = solve_prime_teaming_split_z3(
            incumbent_benchmark_unit_usd=Fraction(10000),
            our_landed_taa_unit_usd=Fraction(5000),
            prime_pass_through_fee_bps=800,
            target_margin_floor_bps=1800,
            undercut_floor_bps=1200,
            estimated_quantity=25,
        )
        self.assertIn("solved", sat_res["pricing_status"])
        self.assertAlmostEqual(sat_res["optimal_prime_bid_unit_usd"], 8800.0, places=2)
        self.assertAlmostEqual(sat_res["prime_pass_through_fee_unit_usd"], 704.0, places=2)
        self.assertAlmostEqual(sat_res["subcontractor_net_price_unit_usd"], 8096.0, places=2)
        self.assertAlmostEqual(sat_res["subcontractor_net_margin_unit_usd"], 3096.0, places=2)
        self.assertAlmostEqual(sat_res["undercut_vs_incumbent_pct"], 12.0, places=2)
        self.assertAlmostEqual(sat_res["total_contract_bid_usd"], 220000.0, places=2)
        self.assertAlmostEqual(sat_res["total_subcontractor_margin_usd"], 77400.0, places=2)

        # Quoted UNSAT: landed cost too high relative to incumbent cliff + prime fee
        unsat_res = solve_prime_teaming_split_z3(
            incumbent_benchmark_unit_usd=Fraction(1000),
            our_landed_taa_unit_usd=Fraction(850),
            prime_pass_through_fee_bps=1000,
            target_margin_floor_bps=1800,
            undercut_floor_bps=1200,
        )
        self.assertEqual(unsat_res["pricing_status"], "unsat_prime_fee_and_margin_exceed_incumbent_cliff")
        self.assertIsNone(unsat_res["optimal_prime_bid_unit_usd"])

        with self.assertRaises(ValueError):
            solve_prime_teaming_split_z3(
                incumbent_benchmark_unit_usd=Fraction(1000),
                our_landed_taa_unit_usd=Fraction(400),
                prime_pass_through_fee_bps=6000,
            )
        with self.assertRaises(ValueError):
            solve_prime_teaming_split_z3(
                incumbent_benchmark_unit_usd=Fraction(-100),
                our_landed_taa_unit_usd=Fraction(400),
            )
        with self.assertRaises(ValueError):
            solve_prime_teaming_split_z3(
                incumbent_benchmark_unit_usd=Fraction(1000),
                our_landed_taa_unit_usd=Fraction(400),
                estimated_quantity=-5,
            )
        neg_draft = draft_co_rfi_response(
            solicitation_payload={"notice_id": "N1", "title": "Inverter RFI"},
            incumbent_benchmark_unit_usd="-50",
        )
        self.assertFalse(neg_draft["ok"])
        self.assertEqual(neg_draft["error"], "negative_pricing_input")

        # Bug #1 & #2 regressions: >100000 margin bps, bool guards, and non-int strings fail upfront with 0 network calls
        for bad_kwargs in (
            {"estimated_quantity": True},
            {"prime_pass_through_fee_bps": True},
            {"target_margin_floor_bps": True},
            {"undercut_floor_bps": False},
            {"target_margin_floor_bps": 150000},
            {"estimated_quantity": "not_an_int"},
            {"prime_pass_through_fee_bps": "bad_bps"},
            {"incumbent_benchmark_unit_usd": True},
        ):
            with self.assertRaises(ValueError):
                solve_prime_teaming_split_z3(
                    incumbent_benchmark_unit_usd=bad_kwargs.get("incumbent_benchmark_unit_usd", Fraction(1000)),
                    our_landed_taa_unit_usd=Fraction(400),
                    prime_pass_through_fee_bps=bad_kwargs.get("prime_pass_through_fee_bps", 500),
                    target_margin_floor_bps=bad_kwargs.get("target_margin_floor_bps", 1800),
                    undercut_floor_bps=bad_kwargs.get("undercut_floor_bps", 1200),
                    estimated_quantity=bad_kwargs.get("estimated_quantity", 10),
                )
            res_bad = draft_co_rfi_response(
                solicitation_payload={"notice_id": "N1", "title": "Inverter RFI"},
                **bad_kwargs,
            )
            self.assertFalse(res_bad["ok"], f"Expected failure for {bad_kwargs}, got {res_bad}")

    def test_compile_packet_metamorphic_distinct_targets_and_taa_verification(self) -> None:
        ch99_batt = classify_ch99_entry(
            "9903.91.03",
            "Lithium-ion non-EV batteries, products of China",
            "The duty provided in the applicable subheading + 25%",
            "",
            primary_hts8="85076000",
        )
        sched_batt = USITCRateSchedule(
            hts_code="85076000",
            description="Lithium-ion storage batteries",
            general_mfn_rate=Fraction(34, 1000),
            special_fta_iso2=frozenset({"MX", "CA", "SG", "KR"}),
            ch99_surcharges=(ch99_batt,),
            cn_applicable_ch99_rate=Fraction(25, 100),
        )
        ch99_pv = classify_ch99_entry(
            "9903.91.02",
            "Solar cells, products of China",
            "The duty provided in the applicable subheading + 50%",
            "",
            primary_hts8="85414300",
        )
        sched_pv = USITCRateSchedule(
            hts_code="85414300",
            description="Photovoltaic cells assembled in modules",
            general_mfn_rate=Fraction(0),
            special_fta_iso2=frozenset({"MX", "CA", "SG", "KR"}),
            ch99_surcharges=(ch99_pv,),
            cn_applicable_ch99_rate=Fraction(50, 100),
        )

        notice_batt = {
            "notice_id": "SAM_BATT_001",
            "source": "SAM_GOV",
            "domain_key": "lithium_batteries",
            "notice_type": "Sources Sought",
            "title": "LDES Lithium Battery Storage System",
            "agency": "Department of Energy",
            "solicitation_number": "DE-RFI-2026-LDES",
            "naics_code": "335910",
            "psc_code": "6140",
            "set_aside_raw": "SDVOSBC",
            "set_aside_canonical": "SDVOSB",
            "deadline": "2026-12-20",
            "primary_co_name": "Alex Carter",
            "primary_co_email": "alex.carter@inl.gov",
            "url": "https://sam.gov/opp/SAM_BATT_001/view",
            "technical_spec": parse_solicitation_technical_spec("FAR 52.225-5 UL 9540 1000 kWh"),
            "hts8_anchor": "8507.60.00",
        }
        prime_batt = {
            "ok": True,
            "query_scope_used": "naics_psc_agency",
            "far_subcontracting_framework": "FAR 52.219-14 / 13 CFR 125.6",
            "incumbent_history": {"award_count": 4, "median_award_usd": 4_250_000.0, "min_award_usd": 1_000_000.0, "max_award_usd": 12_000_000.0},
            "prime_teaming_candidates_count": 1,
            "prime_teaming_candidates": [
                {
                    "recipient_name": "TEST VET POWER LLC",
                    "sam_uei": "UEI123456789",
                    "hq_city": "AUSTIN",
                    "hq_state": "TX",
                    "recent_awards_count": 3,
                    "total_matched_obligated_usd": 6_500_000.0,
                    "far_52_219_14_teaming_track": "FAR 52.219-14 / 13 CFR 125.6",
                }
            ],
        }

        pkt_batt_unquoted = compile_taa_rfi_spec_packet(
            notice=notice_batt,
            prime_teaming_report=prime_batt,
            usitc_schedule=sched_batt,
            proposed_origin_iso2="MX",
        )
        self.assertTrue(pkt_batt_unquoted["ok"])
        self.assertTrue(pkt_batt_unquoted["z3_taa_arbitrage"]["taa_verified"])
        self.assertIsNone(pkt_batt_unquoted["prime_sub_back_to_back_split"]["optimal_prime_bid_unit_usd"])
        self.assertIn(CALLER_BOM_QUOTE_REQUIRED, pkt_batt_unquoted["rfi_response_markdown"])
        self.assertIn("alex.carter@inl.gov", pkt_batt_unquoted["rfi_response_markdown"])
        self.assertIn("UEI123456789", pkt_batt_unquoted["prime_teaming_outreach_markdown"])

        # Non-TAA origin CN must fail Z3 FAR 25.4 compliance
        pkt_cn = compile_taa_rfi_spec_packet(
            notice=notice_batt,
            prime_teaming_report=prime_batt,
            usitc_schedule=sched_batt,
            proposed_origin_iso2="CN",
        )
        self.assertFalse(pkt_cn["z3_taa_arbitrage"]["taa_verified"])
        self.assertIn("FAR_25_4_NON_TAA_DESIGNATED_ORIGIN", pkt_cn["z3_taa_arbitrage"]["taa_violations"])

        # Distinct target (Solar PV 8541.43) must produce distinct USITC rates & SHA-256
        notice_pv = dict(notice_batt, notice_id="SAM_PV_002", title="Microgrid Solar PV Array", naics_code="334413", hts8_anchor="8541.43.00")
        prime_pv = dict(prime_batt, incumbent_history={"award_count": 2, "median_award_usd": 9_100_000.0, "min_award_usd": 5_000_000.0, "max_award_usd": 13_200_000.0})
        pkt_pv_quoted = compile_taa_rfi_spec_packet(
            notice=notice_pv,
            prime_teaming_report=prime_pv,
            usitc_schedule=sched_pv,
            proposed_origin_iso2="SG",
            incumbent_benchmark_unit_usd=Fraction(500),
            our_landed_taa_unit_usd=Fraction(260),
            prime_pass_through_fee_bps=700,
            estimated_quantity=1000,
        )
        self.assertNotEqual(
            pkt_batt_unquoted["usitc_z3_tariff_analysis"]["live_observed_ch99_add_rate_pct"],
            pkt_pv_quoted["usitc_z3_tariff_analysis"]["live_observed_ch99_add_rate_pct"],
        )
        self.assertNotEqual(pkt_batt_unquoted["packet_sha256"], pkt_pv_quoted["packet_sha256"])
        self.assertEqual(pkt_pv_quoted["prime_sub_back_to_back_split"]["optimal_prime_bid_unit_usd"], 440.0)
        self.assertNotIn(CALLER_BOM_QUOTE_REQUIRED, pkt_pv_quoted["rfi_response_markdown"])


class TestGovConSpecCaptureLive(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("LIVE_TARIFF_TESTS") == "1", "Set LIVE_TARIFF_TESTS=1 for live .gov API tests")
    def test_live_sam_deep_harvester_usaspending_primes_and_rfi_compiler(self) -> None:
        # 1. Harvest across live SAM.gov hardware domains + EU TED v3
        harvest = harvest_govcon_rfi_opportunities(
            domains=("power_inverters", "lithium_batteries", "telecom_routers"),
            notice_types="r,p",
            per_domain_size=2,
            include_eu_ted=True,
            ted_limit=2,
            enrich_deep_limit=3,
            download_attachments=True,
            timeout=20.0,
        )
        self.assertTrue(harvest["ok"], f"Harvest failed: {harvest}")
        self.assertGreaterEqual(harvest["sam_count"], 3)
        self.assertGreaterEqual(harvest["sam_deep_enriched_count"], 1)
        self.assertTrue(harvest["eu_ted_summary"]["ok"])

        # 2. Verify live USASpending incumbent history + SDVOSB/HUBZone/8(a)/WOSB/SBA active UEI prime teaming
        prime_sdvosb = fetch_usaspending_prime_teaming_candidates(
            naics_code="335311",
            awarding_agency="Department of Defense",
            set_aside="SDVOSB",
            limit=10,
            enrich_profiles=2,
            timeout=20.0,
        )
        self.assertTrue(prime_sdvosb["ok"])
        self.assertGreater(prime_sdvosb["incumbent_history"]["award_count"], 0)
        self.assertGreater(prime_sdvosb["prime_teaming_candidates_count"], 0)
        self.assertTrue(any(p.get("sam_uei") for p in prime_sdvosb["prime_teaming_candidates"]))

        # Distinct NAICS must yield distinct real USASpending incumbent median (metamorphic proof)
        prime_telecom = fetch_usaspending_prime_teaming_candidates(
            naics_code="334210",
            set_aside="SBA",
            limit=10,
            enrich_profiles=2,
            timeout=20.0,
        )
        self.assertTrue(prime_telecom["ok"])
        self.assertNotEqual(
            prime_sdvosb["incumbent_history"]["median_award_usd"],
            prime_telecom["incumbent_history"]["median_award_usd"],
        )

        # 3. End-to-end live pipeline compiling CO-ready RFI Spec-Shaping Packets (zero fabricated prices!)
        pipe = run_govcon_rfi_capture_pipeline(
            domains=("power_inverters", "lithium_batteries"),
            per_domain_size=2,
            max_packets=2,
            include_eu_ted=True,
            ted_limit=2,
            proposed_origin_iso2="MX",
            download_attachments=True,
            timeout=20.0,
        )
        self.assertTrue(pipe["ok"])
        self.assertGreaterEqual(pipe["packets_compiled"], 2)
        self.assertGreaterEqual(pipe["distinct_verified_prime_ueis_count"], 1)
        for pkt in pipe["packets"]:
            self.assertIsNone(pkt["prime_sub_back_to_back_split"]["optimal_prime_bid_unit_usd"])
            self.assertEqual(pkt["prime_sub_back_to_back_split"]["pricing_status"], "CALLER_BOM_QUOTE_REQUIRED")
            self.assertIn(CALLER_BOM_QUOTE_REQUIRED, pkt["rfi_response_markdown"])
            self.assertTrue(pkt["z3_taa_arbitrage"]["taa_verified"])

        # 4. Verify direct deep SAM detail + attachment fetch & POST /api/govcon/rfi-draft handler
        first_sam_id = next(
            r["notice_id"] for r in harvest["records"] if r["source"] == "SAM_GOV" and r["notice_id"]
        )
        deep_one = fetch_sam_notice_deep(first_sam_id, download_attachments=True, max_attachments_download=1, timeout=20.0)
        self.assertTrue(deep_one["ok"])
        self.assertEqual(deep_one["notice_id"], first_sam_id)
        self.assertIn("technical_spec", deep_one)

        draft = draft_co_rfi_response(
            notice_id=first_sam_id,
            proposed_origin_iso2="MX",
            incumbent_benchmark_unit_usd="12000",
            our_landed_taa_unit_usd="6200",
            prime_pass_through_fee_bps=800,
            estimated_quantity=10,
            download_attachments=True,
            timeout=20.0,
        )
        self.assertTrue(draft["ok"])
        self.assertEqual(draft["solicitation"]["notice_id"], first_sam_id)
        self.assertIsNotNone(draft["prime_sub_back_to_back_split"]["optimal_prime_bid_unit_usd"])
        self.assertIn("Back-to-Back Prime/Subcontractor Teaming", draft["prime_teaming_outreach_markdown"])

        # Confirm all 5 domain definitions are present
        self.assertEqual(len(HARDWARE_DOMAINS), 5)


if __name__ == "__main__":
    unittest.main()
