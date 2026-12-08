"""Comprehensive Offline Deterministic + Live .gov Tests for Blades 3 & 4 (Loper Bright/CROSS/CIT & US FTZ Syndicate)."""

from __future__ import annotations

from datetime import date
from fractions import Fraction
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import sovereign_tariff_fleet.ftz_syndicate as ftz_mod
from sovereign_tariff_fleet.ftz_syndicate import (
    CorridorReverseAuctionLedger,
    create_syndicate_rfp,
    discover_live_ftz_inverted_tariff,
    fetch_ftz_board_production_notices,
    fetch_us_ftz_grantee_directory,
    fetch_us_ftz_zone_detail,
    list_syndicate_auctions,
    parse_ofis_zone_detail_html,
    rank_corridor_bids_z3,
    submit_corridor_bid,
)
import sovereign_tariff_fleet.loper_bright_alpha as lb_mod
from sovereign_tariff_fleet.loper_bright_alpha import (
    _unescape_pdf_str,
    _validate_blade3_url,
    build_loper_bright_catalyst_dossier,
    fetch_cbp_bulletin_revocations,
    fetch_cbp_cross_status,
    fetch_cit_slip_opinions,
    get_cross_cit_catalysts,
    parse_cbp_bulletin_1625_notices,
    parse_cit_slip_opinions_html,
    parse_govinfo_cit_rss,
    solve_loper_bright_claim_economics,
)
from sovereign_tariff_fleet.models import USITCRateSchedule, classify_ch99_entry


SAMPLE_BULLETIN_TEXT = (
    "PROPOSED REVOCATION OF ONE RULING LETTER AND PROPOSED REVOCATION OF TREATMENT "
    "RELATING TO THE COUNTRY OF ORIGIN OF OUTDOOR SPLIT AIR CONDITIONING UNITS "
    "Pursuant to 19 U.S.C. § 1625(c)(2), U.S. Customs and Border Protection is proposing to revoke "
    "NY N311459 and modify HQ H321787 (referencing HQ H354597) covering subheading 8415.90.80 "
    "where components from China were not substantially transformed in Thailand."
)

SAMPLE_CIT_HTML = """
<table><tbody>
<tr>
<td><a href="/sites/cit/files/26-146.pdf">26-146</a></td>
<td>Comm. Overseeing Action for Lumber v. United States</td>
<td>12/04/2026</td>
<td>Consol. 19-00122</td>
<td>Barnett</td>
<td>1581(i)</td>
</tr>
<tr>
<td><a href="/sites/cit/files/26-140.pdf">26-140</a></td>
<td>Acme Battery Importers LLC v. United States</td>
<td>11/15/2026</td>
<td>25-00111</td>
<td>Katzmann</td>
<td>1581(a)</td>
</tr>
<tr>
<td><a href="/sites/cit/files/26-139.pdf">26-139</a></td>
<td>Steel Producers Inc. v. United States</td>
<td>11/10/2026</td>
<td>24-00088</td>
<td>Kelly</td>
<td>1581(c)</td>
</tr>
</tbody></table>
"""

SAMPLE_GOVINFO_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
<item>
  <guid isPermaLink="false">USCOURTS-cit-1_26-cv-02462</guid>
  <title>1:26-cv-02462 - Trade Plaintiff LLC v. United States</title>
  <pubDate>Fri, 17 Jul 2026 00:08:18 +0000</pubDate>
  <link>https://www.govinfo.gov/app/details/USCOURTS-cit-1_26-cv-02462/context</link>
</item>
</channel></rss>
"""

SAMPLE_OFIS_DETAIL_HTML = """
<html><body><main>
<div>Zone Number</div><div>138</div>
<div>Approved on Date</div><div>03/13/1987</div>
<div>Grantee</div><div>Columbus Regional Airport Authority</div>
<div>Location</div><div>Franklin County</div>
<div>Status</div><div>Active</div>
<div>Port of Entry</div><div>OH, Columbus</div>
<div>Contact Name</div><div>Bryan Schreiber</div>
<div>Email Address</div><div>BSchreiber@ColumbusAirports.com</div>
<div>Phone Number</div><div>(614) 409-3621</div>
<div>City</div><div>Columbus</div>
<div>State</div><div>OH</div>
<div>Zip Code</div><div>43217</div>
<div>Website</div><div>www.ftz138.com</div>
<div>Activation Limit</div><div>2000</div>
<div>Total Activated Acres</div><div>1234.69</div>
<table><tr><td>001</td><td>Rickenbacker</td><td>Active</td></tr><tr><td>017</td><td>Site B</td><td>Active</td></tr></table>
</main></body></html>
"""


def _make_schedule(
    hts8: str,
    desc: str,
    mfn: Fraction,
    *,
    cn_sec301: Fraction = Fraction(0),
    global_sec232: Fraction = Fraction(0),
    fta_iso2: frozenset[str] = frozenset({"MX", "CA", "KR", "SG"}),
) -> USITCRateSchedule:
    surcharges: list[dict] = []
    if cn_sec301 > 0:
        surcharges.append(
            classify_ch99_entry(
                "9903.88.03",
                f"Articles the product of China as provided in {hts8}",
                f"The duty provided in the applicable subheading + {float(cn_sec301 * 100):.1f}%",
                "",
                primary_hts8=hts8,
            )
        )
    if global_sec232 > 0:
        surcharges.append(
            classify_ch99_entry(
                "9903.81.87",
                f"Steel derivative articles provided for in {hts8}",
                f"The duty provided in the applicable subheading + {float(global_sec232 * 100):.1f}%",
                f"The duty provided in the applicable subheading + {float(global_sec232 * 100):.1f}%",
                primary_hts8=hts8,
            )
        )
    return USITCRateSchedule(
        hts_code=hts8,
        description=desc,
        general_mfn_rate=mfn,
        special_fta_iso2=fta_iso2,
        ch99_surcharges=tuple(surcharges),
        max_observed_ch99_add_rate=cn_sec301 + global_sec232,
        cn_applicable_ch99_rate=cn_sec301 + global_sec232,
        drawback_eligible_ch99_rate=cn_sec301,
        sec301_footnote_detected=cn_sec301 > 0,
    )


class TestBlade3LoperBrightAlpha(unittest.TestCase):
    def test_pdf_unescape_and_1625c_window_parsing(self) -> None:
        self.assertEqual(_unescape_pdf_str(r"19 U.S.C. 1625\(c\) \036ling \226 notice"), "19 U.S.C. 1625(c) filing - notice")

        notices_open = parse_cbp_bulletin_1625_notices(
            SAMPLE_BULLETIN_TEXT,
            bulletin_title="Customs Bulletin Weekly Vol 60, November 25, 2026, No. 38",
            publication_date="2026-11-25",
            pdf_url="https://www.cbp.gov/sites/default/files/2026-11/26_1125_bulletin_vol_60_no_38.pdf",
            pdf_sha256="abc123",
            as_of=date(2026, 12, 8),
        )
        self.assertEqual(len(notices_open), 1)
        n = notices_open[0]
        self.assertEqual(n["action_stage"], "PROPOSED_1625C_REVOCATION_MODIFICATION")
        self.assertEqual(n["comment_deadline_30d_iso"], "2026-12-25")
        self.assertEqual(n["effective_date_60d_iso"], "2027-01-24")
        self.assertEqual(n["days_until_60d_effective"], 47)
        self.assertTrue(n["statutory_60d_window_open"])
        self.assertIn("NY N311459", n["ruling_numbers"])
        self.assertIn("HQ H321787", n["ruling_numbers"])
        self.assertIn("8415.90.80", n["hts_codes"])
        self.assertIn("COUNTRY_OF_ORIGIN_SUBSTANTIAL_TRANSFORMATION", n["legal_topics"])

        notices_expired = parse_cbp_bulletin_1625_notices(
            SAMPLE_BULLETIN_TEXT,
            bulletin_title="Customs Bulletin Weekly Vol 60, November 25, 2026, No. 38",
            publication_date="2026-11-25",
            pdf_url="https://www.cbp.gov/sites/default/files/2026-11/26_1125_bulletin_vol_60_no_38.pdf",
            pdf_sha256="abc123",
            as_of=date(2027, 2, 1),
        )
        self.assertFalse(notices_expired[0]["statutory_60d_window_open"])

    def test_cit_slip_opinions_and_govinfo_parsing(self) -> None:
        ops = parse_cit_slip_opinions_html(SAMPLE_CIT_HTML, year=2026)
        self.assertEqual(len(ops), 3)
        self.assertEqual(ops[0]["slip_number"], "26-146")
        self.assertEqual(ops[0]["decision_date"], "2026-12-04")
        self.assertEqual(ops[0]["jurisdiction_code"], "1581(i)")
        self.assertEqual(ops[0]["statutory_jurisdiction_class"], "RESIDUAL_TRADE_CHALLENGE_301_IEEPA_232")
        self.assertTrue(ops[0]["loper_bright_de_novo_exposure"])
        self.assertEqual(ops[0]["pdf_url"], "https://www.cit.uscourts.gov/sites/cit/files/26-146.pdf")
        self.assertEqual(ops[1]["jurisdiction_code"], "1581(a)")
        self.assertEqual(ops[2]["jurisdiction_code"], "1581(c)")

        rss = parse_govinfo_cit_rss(SAMPLE_GOVINFO_RSS)
        self.assertEqual(len(rss), 1)
        self.assertEqual(rss[0]["docket_no"], "1:26-cv-02462")
        self.assertEqual(rss[0]["govinfo_package_id"], "USCOURTS-cit-1_26-cv-02462")

        # Verify amended / non-ISO CIT dates never crash fetch_cit_slip_opinions sorting
        amended_html = SAMPLE_CIT_HTML.replace("12/04/2026", "12/04/2026 (Amended)").replace("11/10/2026", "Unparsed Date")
        cit_res = fetch_cit_slip_opinions(
            years=(2026,),
            include_govinfo_rss=False,
            http_get=lambda _u, **_kw: {
                "ok": True,
                "bytes": amended_html.encode("utf-8"),
                "raw_http_sha256": "abc",
                "fetched_at_utc": "2026-12-08T00:00:00Z",
            },
        )
        self.assertTrue(cit_res["ok"])
        self.assertEqual(cit_res["total_slip_opinions"], 3)
        self.assertEqual(cit_res["opinions"][0]["decision_date"], "2026-12-04")

    def test_z3_claim_economics_zero_fabrication_and_parity(self) -> None:
        with self.assertRaises(ValueError):
            solve_loper_bright_claim_economics(affected_import_value_usd=Fraction(-100), disputed_ch99_rate=Fraction(25, 100))
        with self.assertRaises(ValueError):
            solve_loper_bright_claim_economics(affected_import_value_usd=Fraction(1000), disputed_ch99_rate=Fraction(-1, 10))

        # 1. Without importer entry value -> ALL USD fields MUST be None
        res_frontier = solve_loper_bright_claim_economics(
            affected_import_value_usd=None,
            disputed_ch99_rate=Fraction(25, 100),
            buyout_discount_bps=3500,
            contingency_fee_bps=2500,
            statutory_interest_annual_bps=700,
            expected_litigation_months=18,
        )
        self.assertEqual(res_frontier["mode"], "statutory_rate_frontier_requires_importer_entry_value")
        self.assertIsNone(res_frontier["principal_disputed_duty_usd"])
        self.assertIsNone(res_frontier["max_discounted_buyout_offer_usd"])
        self.assertIsNone(res_frontier["gross_recovery_with_interest_usd"])
        # 25% * (1 + 7% * 1.5) = 27.625% = 2762.5 bps
        self.assertEqual(res_frontier["gross_recovery_with_interest_bps_of_value"], 2762.5)
        # 25% * (1 - 0.35) = 16.25% = 1625.0 bps
        self.assertEqual(res_frontier["discounted_buyout_ceiling_bps_of_value"], 1625.0)

        # 2. With real importer value -> exact Z3 USD solution + fallback parity
        res_z3 = solve_loper_bright_claim_economics(
            affected_import_value_usd=Fraction(2_000_000),
            disputed_ch99_rate=Fraction(25, 100),
            buyout_discount_bps=3500,
            contingency_fee_bps=2500,
            statutory_interest_annual_bps=700,
            expected_litigation_months=18,
        )
        self.assertEqual(res_z3["principal_disputed_duty_usd"], 500000.0)
        self.assertEqual(res_z3["accrued_statutory_interest_usd"], 52500.0)
        self.assertEqual(res_z3["gross_recovery_with_interest_usd"], 552500.0)
        self.assertEqual(res_z3["max_discounted_buyout_offer_usd"], 325000.0)
        self.assertEqual(res_z3["contingency_fee_usd"], 138125.0)
        self.assertEqual(res_z3["client_net_contingency_usd"], 414375.0)

        with patch.object(lb_mod, "HAS_Z3", False):
            res_fb = solve_loper_bright_claim_economics(
                affected_import_value_usd=Fraction(2_000_000),
                disputed_ch99_rate=Fraction(25, 100),
                buyout_discount_bps=3500,
                contingency_fee_bps=2500,
                statutory_interest_annual_bps=700,
                expected_litigation_months=18,
            )
        for k in (
            "principal_disputed_duty_usd",
            "accrued_statutory_interest_usd",
            "gross_recovery_with_interest_usd",
            "max_discounted_buyout_offer_usd",
            "contingency_fee_usd",
            "client_net_contingency_usd",
        ):
            self.assertEqual(res_z3[k], res_fb[k])

    def test_catalyst_dossier_private_vs_public_and_metamorphic_distinctness(self) -> None:
        sched_a = _make_schedule("85076000", "Lithium-ion storage batteries", Fraction(34, 1000), cn_sec301=Fraction(25, 100))
        sched_b = _make_schedule("85414300", "Photovoltaic cells assembled in modules", Fraction(0), cn_sec301=Fraction(50, 100))

        common_kwargs = {
            "cross_status_override": {
                "ok": True,
                "total_searchable_rulings_count": 222553,
                "most_recent_ruling_date": "2026-11-25T00:00:00",
                "search_api_access_status": "recaptcha_enterprise_gated_by_cbp_no_bypass",
            },
            "bulletin_override": {
                "ok": True,
                "open_60d_windows_count": 1,
                "notices": parse_cbp_bulletin_1625_notices(
                    SAMPLE_BULLETIN_TEXT,
                    bulletin_title="Vol 60 No 38",
                    publication_date="2026-11-25",
                    pdf_url="https://www.cbp.gov/test.pdf",
                    pdf_sha256="deadbeef",
                    as_of=date(2026, 12, 8),
                ),
            },
            "cit_override": {
                "ok": True,
                "total_slip_opinions": 3,
                "count_1581i": 1,
                "count_1581a": 1,
                "count_1581c": 1,
                "govinfo_rss_ok": True,
                "govinfo_rss_count": 1,
                "opinions": parse_cit_slip_opinions_html(SAMPLE_CIT_HTML, year=2026),
                "govinfo_recent_sample": parse_govinfo_cit_rss(SAMPLE_GOVINFO_RSS),
            },
            "fedreg_override": {"ok": True, "results": []},
            "sec_override": {"ok": True, "filers": [{"cik": "0000751978", "display_name": "VICOR CORP"}]},
        }

        pkt_private = build_loper_bright_catalyst_dossier(
            hts_or_keyword="8507.60",
            is_public=0,
            usitc_override={"ok": True, "schedule": sched_a},
            **common_kwargs,
        )
        self.assertEqual(pkt_private["is_public"], 0)
        self.assertIn("private_alpha_packet", pkt_private)
        self.assertEqual(pkt_private["public_summary"]["live_disputed_ch99_rate_pct"], 25.0)
        self.assertEqual(len(pkt_private["private_alpha_packet"]["cit_1581i_dockets"]), 1)

        pkt_public = build_loper_bright_catalyst_dossier(
            hts_or_keyword="8541.43",
            is_public=1,
            usitc_override={"ok": True, "schedule": sched_b},
            **common_kwargs,
        )
        self.assertEqual(pkt_public["is_public"], 1)
        self.assertNotIn("private_alpha_packet", pkt_public)
        self.assertEqual(pkt_public["public_summary"]["live_disputed_ch99_rate_pct"], 50.0)
        self.assertNotEqual(
            pkt_private["public_summary"]["claim_economics"]["gross_recovery_with_interest_bps_of_value"],
            pkt_public["public_summary"]["claim_economics"]["gross_recovery_with_interest_bps_of_value"],
        )

    def test_blade3_ssrf_and_cross_status_injected(self) -> None:
        with self.assertRaises(ValueError):
            _validate_blade3_url("http://rulings.cbp.gov/api/health")
        with self.assertRaises(ValueError):
            _validate_blade3_url("https://127.0.0.1/secret")

        def _fake_get(url: str, **_kw):
            if "lastupdate" in url:
                payload = json.dumps({"totalSearchableRulingsCount": 222553, "mostRecentRulingDate": "2026-11-25T00:00:00"}).encode()
            else:
                payload = json.dumps({"overallStatus": "Success"}).encode()
            return {"ok": True, "bytes": payload, "raw_http_sha256": "aaa", "fetched_at_utc": "2026-12-08T00:00:00Z"}

        st = fetch_cbp_cross_status(http_get=_fake_get)
        self.assertTrue(st["ok"])
        self.assertEqual(st["total_searchable_rulings_count"], 222553)
        self.assertEqual(st["overall_health_status"], "Success")


class TestBlade4FTZSyndicate(unittest.TestCase):
    def test_ofis_zone_directory_filter_and_detail_html_parser(self) -> None:
        raw_rows = [
            {"Id": 2, "ZoneNumber": "200", "Grantee": "County of Mercer", "Location": "Mercer", "State": "NJ", "ServiceArea": "Mercer", "PortOfEntry": "PA, Philadelphia"},
            {"Id": 1, "ZoneNumber": "138", "Grantee": "Columbus Regional Airport Authority", "Location": "Franklin", "State": "OH", "ServiceArea": "Central OH", "PortOfEntry": "OH, Columbus"},
            {"Id": 9, "ZoneNumber": "9", "Grantee": "State of Hawaii", "Location": "Honolulu", "State": "HI", "ServiceArea": "Oahu", "PortOfEntry": "HI, Honolulu"},
        ]
        res = fetch_us_ftz_grantee_directory(
            state="OH",
            live_fetcher=lambda **_kw: {"ok": True, "raw_rows": raw_rows, "raw_http_sha256": "111", "fetched_at_utc": "2026-12-08T00:00:00Z"},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["total_active_zones"], 3)
        self.assertEqual(res["filtered_count"], 1)
        self.assertEqual(res["zones"][0]["zone_code"], "FTZ-138")

        detail = parse_ofis_zone_detail_html(SAMPLE_OFIS_DETAIL_HTML, ofis_id=1)
        self.assertEqual(detail["zone_number"], "138")
        self.assertEqual(detail["contact_name"], "Bryan Schreiber")
        self.assertEqual(detail["email"], "BSchreiber@ColumbusAirports.com")
        self.assertEqual(detail["activation_limit_acres"], 2000.0)
        self.assertEqual(detail["activated_acres"], 1234.69)
        self.assertEqual(detail["available_acres"], 765.31)
        self.assertEqual(detail["active_sites_listed"], 2)

    def test_z3_ftz_inverted_tariff_npf_vs_pf_guard_and_reexport(self) -> None:
        schedules = {
            # Finished good: 0% MFN (e.g., photovoltaic/data-processing finished assembly)
            "8471.30": _make_schedule("84713001", "Finished portable computing module", Fraction(0), cn_sec301=Fraction(0)),
            # Component A (JP origin, NO Sec.301/Sec.232): 6.5% MFN -> LAWFUL NPF INVERTED TARIFF to 0%!
            "8504.40": _make_schedule("85044095", "Power inverter component", Fraction(65, 1000), cn_sec301=Fraction(25, 100)),
            # Component B (CN origin, 25% Sec.301): MUST LOCK PF! NO NPF inversion allowed on domestic consumption!
            "8507.60": _make_schedule("85076000", "Lithium-ion cell pack", Fraction(34, 1000), cn_sec301=Fraction(25, 100)),
            # Component C (DE origin, 25% global Sec.232 steel): MUST LOCK PF!
            "7318.15": _make_schedule("73181580", "Steel chassis fastener", Fraction(85, 1000), global_sec232=Fraction(25, 100)),
        }

        def _fake_sched(q: str, **_kw):
            return {"ok": True, "schedule": schedules[q]}

        with self.assertRaises(ValueError):
            discover_live_ftz_inverted_tariff(
                finished_hts="8471.30",
                component_specs=[{"hts_code": "8504.40", "origin_iso2": "JP", "unit_cost_usd": -10}],
                include_live_zones=False,
                schedule_fetcher=_fake_sched,
            )
        with self.assertRaises(ValueError):
            discover_live_ftz_inverted_tariff(
                finished_hts="8471.30",
                component_specs=[{"hts_code": "8504.40", "origin_iso2": "JP"}],
                zone_annual_fixed_cost_usd=Fraction(-500),
                include_live_zones=False,
                schedule_fetcher=_fake_sched,
            )

        # 1. Rate-only mode (no unit_cost_usd) -> USD fields MUST be None, rates exact
        res_rate = discover_live_ftz_inverted_tariff(
            finished_hts="8471.30",
            component_specs=[
                {"part_id": "INV-JP", "hts_code": "8504.40", "origin_iso2": "JP"},
                {"part_id": "CELL-CN", "hts_code": "8507.60", "origin_iso2": "CN"},
                {"part_id": "STEEL-DE", "hts_code": "7318.15", "origin_iso2": "DE"},
            ],
            reexport_share=Fraction(4, 10),
            include_live_zones=False,
            schedule_fetcher=_fake_sched,
        )
        self.assertTrue(res_rate["ok"])
        self.assertIsNone(res_rate["net_annual_savings_usd"])
        self.assertIsNone(res_rate["savings_per_unit_usd"])
        self.assertTrue(res_rate["lawful_npf_mfn_inversion_discovered"])
        self.assertTrue(res_rate["pf_mandatory_surcharge_guard_triggered"])
        self.assertTrue(res_rate["reexport_zero_duty_elimination_active"])

        by_part = {c["part_id"]: c for c in res_rate["component_analyses"]}
        # JP component: 0% Sec.301/Sec.232 -> NPF elected, 650 bps MFN inverted to 0%!
        self.assertEqual(by_part["INV-JP"]["elected_status"], "NPF")
        self.assertEqual(by_part["INV-JP"]["lawful_npf_mfn_inversion_bps"], 650.0)
        self.assertEqual(by_part["INV-JP"]["ftz_blended_effective_rate_pct"], 0.0)
        # CN component: 25% Sec.301 -> PF MANDATORY, 0 bps NPF inversion, 40% re-export eliminates 40% of 28.4% = 1136 bps
        self.assertEqual(by_part["CELL-CN"]["elected_status"], "PF")
        self.assertTrue(by_part["CELL-CN"]["pf_mandatory_surcharge_lock"])
        self.assertEqual(by_part["CELL-CN"]["lawful_npf_mfn_inversion_bps"], 0.0)
        self.assertEqual(by_part["CELL-CN"]["reexport_duty_eliminated_bps"], 1136.0)
        # DE steel component: 25% Sec.232 -> PF MANDATORY, 0 bps NPF inversion
        self.assertEqual(by_part["STEEL-DE"]["elected_status"], "PF")
        self.assertTrue(by_part["STEEL-DE"]["pf_mandatory_surcharge_lock"])
        self.assertEqual(by_part["STEEL-DE"]["lawful_npf_mfn_inversion_bps"], 0.0)

        # 1b. Unit costs provided but annual_units=0 -> savings_per_unit_usd emitted, net_annual_savings_usd MUST be None,
        # and missing_inputs_for_usd_calculation lists ONLY "annual_units" (not component_unit_cost_usd)
        res_zero_units = discover_live_ftz_inverted_tariff(
            finished_hts="8471.30",
            component_specs=[
                {"part_id": "INV-JP", "hts_code": "8504.40", "origin_iso2": "JP", "unit_cost_usd": 100},
            ],
            reexport_share=Fraction(0),
            annual_units=0,
            zone_annual_fixed_cost_usd=Fraction(5000),
            include_live_zones=False,
            schedule_fetcher=_fake_sched,
        )
        self.assertTrue(res_zero_units["ok"])
        self.assertEqual(res_zero_units["savings_per_unit_usd"], 6.5)
        self.assertIsNone(res_zero_units["net_annual_savings_usd"])
        self.assertIsNone(res_zero_units["ftz_bom_z3_evaluation"]["net_annual_savings_usd"])
        self.assertEqual(res_zero_units["missing_inputs_for_usd_calculation"], ["annual_units"])

        # 2. Full BOM USD mode + Z3 vs exact-Fraction parity
        res_bom_z3 = discover_live_ftz_inverted_tariff(
            finished_hts="8471.30",
            component_specs=[
                {"part_id": "INV-JP", "hts_code": "8504.40", "origin_iso2": "JP", "unit_cost_usd": 100},
                {"part_id": "CELL-CN", "hts_code": "8507.60", "origin_iso2": "CN", "unit_cost_usd": 100},
            ],
            reexport_share=Fraction(25, 100),
            annual_units=10000,
            zone_annual_fixed_cost_usd=Fraction(30000),
            include_live_zones=False,
            schedule_fetcher=_fake_sched,
        )
        # Direct duty/unit: JP 6.50 + CN 28.40 = 34.90
        # FTZ domestic duty/unit: JP NPF 0.00 + CN PF 28.40 = 28.40 * 0.75 = 21.30
        # Savings/unit = 13.60 -> Gross = 136,000 -> Net = 106,000
        self.assertEqual(res_bom_z3["savings_per_unit_usd"], 13.6)
        self.assertEqual(res_bom_z3["net_annual_savings_usd"], 106000.0)

        with patch.object(ftz_mod, "HAS_Z3", False):
            res_bom_fb = discover_live_ftz_inverted_tariff(
                finished_hts="8471.30",
                component_specs=[
                    {"part_id": "INV-JP", "hts_code": "8504.40", "origin_iso2": "JP", "unit_cost_usd": 100},
                    {"part_id": "CELL-CN", "hts_code": "8507.60", "origin_iso2": "CN", "unit_cost_usd": 100},
                ],
                reexport_share=Fraction(25, 100),
                annual_units=10000,
                zone_annual_fixed_cost_usd=Fraction(30000),
                include_live_zones=False,
                schedule_fetcher=_fake_sched,
            )
        self.assertEqual(res_bom_z3["net_annual_savings_usd"], res_bom_fb["net_annual_savings_usd"])

    def test_corridor_reverse_auction_sqlite_and_z3_pareto_ranking(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            dbp = Path(tmpd) / "syndicate.sqlite3"
            with self.assertRaises(ValueError):
                create_syndicate_rfp(
                    cohort_name="Bad Negative Cohort",
                    finished_hts="8507.60",
                    aggregated_annual_import_usd="-5000",
                    db_path=dbp,
                )
            rfp_res = create_syndicate_rfp(
                cohort_name="Battery & Inverter Importer Syndicate Q4",
                finished_hts="8507.60",
                component_hts_codes=["8507.90", "8504.40"],
                member_cohorts=[
                    {"importer": "Member A", "cik": "751978", "annual_import_usd": 6_000_000, "annual_units": 30_000},
                    {"importer": "Member B", "cik": "1093557", "annual_import_usd": 4_000_000, "annual_units": 20_000},
                ],
                reexport_share="0.20",
                required_taa_compliant=True,
                db_path=dbp,
            )
            self.assertTrue(rfp_res["ok"])
            rfp_id = rfp_res["rfp"]["rfp_id"]
            self.assertEqual(rfp_res["rfp"]["aggregated_annual_import_usd"], 10_000_000.0)
            self.assertEqual(rfp_res["rfp"]["aggregated_annual_units"], 50_000)

            # Bid 1: Mexico USMCA Park — 0% duty, $120k fixed, $2/unit ($100k), 50 bps equity rebate (-$50k) => $170k net, 10 days, TAA OK
            submit_corridor_bid(
                rfp_id=rfp_id,
                bidder_name="Monterrey USMCA Park Alpha",
                corridor_type="MX_USMCA",
                jurisdiction_iso2="MX",
                effective_duty_rate_pct="0.0",
                annual_fixed_fee_usd="120000",
                handling_fee_per_unit_usd="2.0",
                turnaround_days=10,
                committed_quota_units=60000,
                corridor_equity_or_rebate_bps=50,
                db_path=dbp,
            )
            # Bid 2: US FTZ-138 Columbus — 2.0% duty ($200k), $30k fixed, $1/unit ($50k), 0 bps => $280k net, 4 days (FASTER -> Pareto optimal!), TAA OK
            submit_corridor_bid(
                rfp_id=rfp_id,
                bidder_name="FTZ-138 Columbus Operator",
                corridor_type="US_FTZ",
                jurisdiction_iso2="US",
                ftz_zone_number="138",
                effective_duty_rate_pct="2.0",
                annual_fixed_fee_usd="30000",
                handling_fee_per_unit_usd="1.0",
                turnaround_days=4,
                committed_quota_units=80000,
                corridor_equity_or_rebate_bps=0,
                db_path=dbp,
            )
            # Bid 3: Dominated EU Poland Hub — 3.4% duty ($340k), $50k fixed, $2/unit ($100k) => $490k net, 18 days, 50k quota -> strictly dominated by Bid 1!
            submit_corridor_bid(
                rfp_id=rfp_id,
                bidder_name="Gdansk Slow Logistics",
                corridor_type="EU_PL",
                jurisdiction_iso2="PL",
                effective_duty_rate_pct="3.4",
                annual_fixed_fee_usd="50000",
                handling_fee_per_unit_usd="2.0",
                turnaround_days=18,
                committed_quota_units=50000,
                corridor_equity_or_rebate_bps=0,
                db_path=dbp,
            )
            # Bid 4: Non-TAA Vietnam Hub — cheaper, 0% duty, $10k fixed, BUT VN is non-TAA -> MUST BE INELIGIBLE!
            submit_corridor_bid(
                rfp_id=rfp_id,
                bidder_name="Haiphong Non-TAA Park",
                corridor_type="OTHER",
                jurisdiction_iso2="VN",
                effective_duty_rate_pct="0.0",
                annual_fixed_fee_usd="10000",
                handling_fee_per_unit_usd="0.5",
                turnaround_days=8,
                committed_quota_units=100000,
                corridor_equity_or_rebate_bps=0,
                db_path=dbp,
            )

            ranked = rank_corridor_bids_z3(rfp_id, db_path=dbp)
            self.assertTrue(ranked["ok"])
            self.assertEqual(ranked["bids_count"], 4)
            self.assertEqual(ranked["eligible_bids_count"], 3)
            self.assertEqual(ranked["pareto_optimal_count"], 2)
            self.assertEqual(ranked["z3_winning_bid"]["bidder_name"], "Monterrey USMCA Park Alpha")
            self.assertEqual(ranked["z3_winning_bid"]["projected_net_annual_landed_cost_usd"], 170000.0)

            by_name = {b["bidder_name"]: b for b in ranked["ranked_bids"]}
            self.assertTrue(by_name["Monterrey USMCA Park Alpha"]["is_pareto_optimal"])
            self.assertTrue(by_name["FTZ-138 Columbus Operator"]["is_pareto_optimal"])
            self.assertFalse(by_name["Gdansk Slow Logistics"]["is_pareto_optimal"])
            self.assertFalse(by_name["Haiphong Non-TAA Park"]["eligible"])
            self.assertIn("FAR_25_4_TAA_REQUIRED_BY_RFP", by_name["Haiphong Non-TAA Park"]["eligibility_violations"])

            # Verify Z3 vs exact-Fraction parity on auction ranking
            with patch.object(ftz_mod, "HAS_Z3", False):
                ranked_fb = rank_corridor_bids_z3(rfp_id, db_path=dbp)
            self.assertEqual(ranked["z3_winning_bid"]["bid_id"], ranked_fb["z3_winning_bid"]["bid_id"])
            self.assertEqual(ranked["pareto_optimal_count"], ranked_fb["pareto_optimal_count"])

            # Verify list_syndicate_auctions
            listed = list_syndicate_auctions(db_path=dbp)
            self.assertEqual(listed["auctions_count"], 1)
            self.assertEqual(listed["auctions"][0]["bids_count"], 4)

            with self.assertRaises(ValueError):
                submit_corridor_bid(
                    rfp_id=rfp_id,
                    bidder_name="Bool Trap",
                    corridor_type="MX_USMCA",
                    jurisdiction_iso2="MX",
                    effective_duty_rate_pct="0.0",
                    committed_quota_units=True,  # type: ignore[arg-type]
                    db_path=dbp,
                )

            # Verify rank_bids_z3 / rank_corridor_bids_z3 reject negative/bool overrides & SQLite WAL mode active
            with self.assertRaises(ValueError):
                rank_corridor_bids_z3(rfp_id, annual_volume_usd_override="-1000", db_path=dbp)
            with self.assertRaises(ValueError):
                rank_corridor_bids_z3(rfp_id, annual_volume_usd_override=True, db_path=dbp)
            with self.assertRaises(ValueError):
                rank_corridor_bids_z3(rfp_id, annual_units_override=-5, db_path=dbp)
            with self.assertRaises(ValueError):
                rank_corridor_bids_z3(rfp_id, annual_units_override=True, db_path=dbp)  # type: ignore[arg-type]

            ledger_chk = CorridorReverseAuctionLedger(db_path=dbp)
            conn_chk = ledger_chk._connect()
            try:
                jmode = conn_chk.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(jmode).lower(), "wal")
            finally:
                conn_chk.close()

            # Verify rate-only RFP (no volume supplied -> projected USD fields MUST be None!)
            rfp2 = create_syndicate_rfp(
                cohort_name="Unquoted Exploratory Cohort",
                finished_hts="8541.43",
                db_path=dbp,
            )
            submit_corridor_bid(
                rfp_id=rfp2["rfp"]["rfp_id"],
                bidder_name="Saltillo Park",
                corridor_type="MX_USMCA",
                jurisdiction_iso2="MX",
                effective_duty_rate_pct="0.0",
                corridor_equity_or_rebate_bps=25,
                db_path=dbp,
            )
            r2 = CorridorReverseAuctionLedger(db_path=dbp).rank_bids_z3(rfp2["rfp"]["rfp_id"])
            self.assertEqual(r2["evaluation_basis"], "net_effective_rate_bps")
            self.assertIsNone(r2["z3_winning_bid"]["projected_net_annual_landed_cost_usd"])
            self.assertEqual(r2["z3_winning_bid"]["net_effective_rate_bps"], -25.0)


@unittest.skipUnless(os.environ.get("LIVE_TARIFF_TESTS") == "1", "Set LIVE_TARIFF_TESTS=1 for live .gov API tests")
class TestBlades34LiveOfficialFeeds(unittest.TestCase):
    def test_live_cbp_cross_status_and_customs_bulletin(self) -> None:
        cross = fetch_cbp_cross_status()
        self.assertTrue(cross["ok"], cross)
        self.assertGreater(cross["total_searchable_rulings_count"], 200_000)

        with tempfile.TemporaryDirectory() as tmpd:
            bul = fetch_cbp_bulletin_revocations(max_bulletins=3, cache_dir=tmpd)
            self.assertTrue(bul["ok"], bul)
            self.assertGreater(bul["bulletins_available_on_index"], 100)
            self.assertGreaterEqual(bul["bulletins_scanned_count"], 2)
            # Second call hits disk cache cleanly
            bul2 = fetch_cbp_bulletin_revocations(max_bulletins=3, cache_dir=tmpd)
            self.assertGreaterEqual(bul2["cache_hits"], 1)

    def test_live_cit_slip_opinions_and_govinfo_rss(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            cit = fetch_cit_slip_opinions(years=(2026, 2025), limit=50, cache_dir=tmpd)
            self.assertTrue(cit["ok"], cit)
            self.assertGreater(cit["total_slip_opinions"], 200)
            self.assertGreaterEqual(cit["count_1581i"], 10)
            self.assertGreaterEqual(cit["count_1581a"], 10)
            self.assertTrue(cit["govinfo_rss_ok"])
            self.assertGreater(cit["govinfo_rss_count"], 20)

    def test_live_blade3_catalyst_dossier_metamorphic(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            p1 = get_cross_cit_catalysts(hts="8507.60", is_public=0, max_bulletins=2, cache_dir=tmpd)
            p2 = get_cross_cit_catalysts(hts="8541.43", is_public=1, max_bulletins=2, cache_dir=tmpd)
            self.assertTrue(p1["ok"] and p2["ok"])
            self.assertIn("private_alpha_packet", p1)
            self.assertNotIn("private_alpha_packet", p2)
            self.assertIsNone(p1["public_summary"]["claim_economics"]["principal_disputed_duty_usd"])
            self.assertNotEqual(p1["resolved_hts8"], p2["resolved_hts8"])
            self.assertNotEqual(
                p1["public_summary"]["live_general_mfn_rate_pct"],
                p2["public_summary"]["live_general_mfn_rate_pct"],
            )

    def test_live_ofis_us_ftz_directory_detail_and_fedreg(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            ftz = fetch_us_ftz_grantee_directory(cache_dir=tmpd)
            self.assertTrue(ftz["ok"], ftz)
            self.assertGreaterEqual(ftz["total_active_zones"], 250)
            self.assertGreaterEqual(ftz["states_covered_count"], 45)
            # Second call hits cache
            ftz_ca = fetch_us_ftz_grantee_directory(state="TX", cache_dir=tmpd)
            self.assertTrue(ftz_ca["cache_hit"])
            self.assertGreaterEqual(ftz_ca["filtered_count"], 15)

        det = fetch_us_ftz_zone_detail(1)
        self.assertTrue(det["ok"], det)
        self.assertTrue(det["detail"].get("zone_number"))
        self.assertIn("@", str(det["detail"].get("email") or ""))

        fr = fetch_ftz_board_production_notices(per_page=3)
        self.assertTrue(fr["ok"], fr)
        self.assertGreater(fr["total_count"], 100)

    def test_live_ftz_inverted_tariff_discovery_usitc_z3(self) -> None:
        # Real live USITC HTS inversion: 8507.60 (3.4% MFN; AU has 0% Ch.99 -> lawful NPF 340 bps inversion,
        # while CN has stacked Sec.301 Ch.99 -> mandatory PF lock with 0 bps NPF inversion & lawful 20% re-export relief)
        res = discover_live_ftz_inverted_tariff(
            finished_hts="8471.30",
            component_specs=[
                {"part_id": "BATT-AU", "hts_code": "8507.60", "origin_iso2": "AU", "unit_cost_usd": 50},
                {"part_id": "BATT-CN", "hts_code": "8507.60", "origin_iso2": "CN", "unit_cost_usd": 50},
            ],
            reexport_share=Fraction(2, 10),
            annual_units=5000,
            zone_annual_fixed_cost_usd=Fraction(5000),
            preferred_state="TX",
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["finished_mfn_rate_pct"], 0.0)
        by_part = {c["part_id"]: c for c in res["component_analyses"]}
        self.assertEqual(by_part["BATT-AU"]["elected_status"], "NPF")
        self.assertGreater(by_part["BATT-AU"]["lawful_npf_mfn_inversion_bps"], 0.0)
        self.assertEqual(by_part["BATT-CN"]["elected_status"], "PF")
        self.assertTrue(by_part["BATT-CN"]["pf_mandatory_surcharge_lock"])
        self.assertEqual(by_part["BATT-CN"]["lawful_npf_mfn_inversion_bps"], 0.0)
        self.assertGreater(by_part["BATT-CN"]["reexport_duty_eliminated_bps"], 0.0)
        self.assertGreater(len(res["candidate_us_ftz_zones"]), 0)


if __name__ == "__main__":
    unittest.main()
