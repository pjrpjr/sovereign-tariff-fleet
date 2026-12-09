"""Deterministic & Live .gov Tests for Blade 1 (`sovereign_tariff_fleet.drawback_exchange`)."""

from __future__ import annotations

from fractions import Fraction
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import sovereign_tariff_fleet.drawback_exchange as dbx_mod
from sovereign_tariff_fleet.drawback_exchange import (
    CBP_BROKERS_LISTING_URL,
    DrawbackExchange,
    USMCA_EXCLUDED_EXPORT_ISO2,
    _parse_cbp_brokers_html,
    _parse_census_table_rows,
    _sanitize_url,
    _validate_exchange_url,
    build_cbp_7551_clearing_dossier,
    calculate_contingency_split,
    fetch_cbp_licensed_brokers,
    fetch_hts_bilateral_liquidity,
    scan_sec_drawback_leaderboard,
    verify_cross_entity_statutory_rules,
)
from sovereign_tariff_fleet.models import USITCRateSchedule

RUN_LIVE = os.environ.get("LIVE_TARIFF_TESTS") == "1"


class TestDrawbackExchangeOrderbookAndZ3(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "exchange.sqlite3"
        self.ex = DrawbackExchange(self.db_path)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_persistent_orderbook_z3_multiparty_match_commit_and_dossier(self) -> None:
        # Party A1: 100 units @ $30/unit eligible duty ($5 MFN + $25 Sec.301) + $800 Sec.232 excluded
        r_a1 = self.ex.submit_import_lot(
            entry_id="CBP-7501-A1",
            importer_ref="ImporterAlpha-US",
            hts_code="8507.60.00.20",
            import_date="2024-03-10",
            available_qty=100,
            mfn_paid_usd=Fraction(500),
            sec301_paid_usd=Fraction(2500),
            sec232_excluded_usd=Fraction(800),
            ad_cvd_excluded_usd=Fraction(200),
            unit_value_usd=Fraction(100),
            source_proof_ref="ACE-7501-HASH-A1",
        )
        self.assertTrue(r_a1["ok"])
        self.assertEqual(r_a1["lot"]["hts8"], "85076000")
        self.assertEqual(r_a1["lot"]["hts10"], "8507600020")

        # Party A2: 100 units @ $10/unit eligible duty
        self.ex.submit_lot(
            {
                "side": "import",
                "entry_id": "CBP-7501-A2",
                "importer_ref": "ImporterBeta-US",
                "hts_code": "8507.60.00",
                "import_date": "2024-06-01",
                "available_qty": 100,
                "unit_duty_paid_usd": "10",
                "unit_value_usd": "100",
            }
        )

        # Party B1: 100 units exported to DE (non-USMCA) @ $25/unit hypothetical duty
        self.ex.submit_export_lot(
            export_id="BOL-EXP-B1",
            exporter_ref="ExporterGamma-DE",
            hts_code="8507.60.00.10",
            export_date="2026-01-15",
            destination_iso2="DE",
            qty=100,
            unit_value_usd=Fraction(110),
            hypothetical_unit_duty_usd=Fraction(25),
        )
        # Party B2: 100 units exported to JP (non-USMCA) @ $30/unit hypothetical duty
        self.ex.submit_lot(
            {
                "side": "export",
                "export_id": "BOL-EXP-B2",
                "exporter_ref": "ExporterDelta-JP",
                "hts_code": "8507.60.00",
                "export_date": "2026-02-20",
                "destination_iso2": "JP",
                "qty": 100,
                "hypothetical_unit_duty_usd": "30",
            }
        )

        # Re-open fresh SQLite instance to prove real persistence across connections
        ex2 = DrawbackExchange(self.db_path)
        book = ex2.get_orderbook(hts8="8507.60.00")
        self.assertEqual(book["open_import_lots_count"], 2)
        self.assertEqual(book["open_export_lots_count"], 2)

        # Preview first (commit=False): must NOT mutate available_qty
        preview = ex2.match_orderbook(hts8="85076000", commit=False, contingency_fee_bps=2000, importer_net_split_bps=6000)
        self.assertTrue(preview["ok"])
        self.assertFalse(preview["committed"])
        # Global optimal Z3 matching: A1 ($30) <-> B2 ($30) = 100 * 30 * 0.99 = $2,970
        #                           + A2 ($10) <-> B1 ($25) = 100 * 10 * 0.99 = $990 -> total $3,960.00!
        self.assertEqual(preview["total_recoverable_refund_usd"], 3960.0)
        self.assertEqual(preview["platform_fee_usd"], 792.0)
        self.assertEqual(preview["importer_net_total_usd"], 1900.8)
        self.assertEqual(preview["exporter_net_total_usd"], 1267.2)
        self.assertEqual(ex2.get_orderbook()["open_import_lots_count"], 2)

        # Now commit atomically
        committed = ex2.match_orderbook(hts8="85076000", commit=True, contingency_fee_bps=2000, importer_net_split_bps=6000)
        self.assertTrue(committed["committed"])
        self.assertEqual(committed["matched_pairs_count"], 2)
        self.assertEqual(committed["total_recoverable_refund_usd"], 3960.0)

        # Verify CBP Form 7551 / ACE Disclaim-Notice / Transfer-Certificate dossier structure & excluded Sec.232
        dossiers_by_imp = {m["import_entry_id"]: m["dossier"] for m in committed["matches"]}
        d_a1 = dossiers_by_imp["CBP-7501-A1"]
        self.assertEqual(d_a1["drawback_provision_code"], "56")
        self.assertTrue(d_a1["usmca_1313j4_cleared"])
        self.assertEqual(d_a1["cbp_form_7551_header"]["excluded_sec232_usd"], 800.0)
        self.assertEqual(d_a1["cbp_form_7551_header"]["excluded_ad_cvd_usd"], 200.0)
        self.assertEqual(d_a1["cbp_form_7551_header"]["gross_drawback_claim_usd"], 2970.0)
        self.assertEqual(d_a1["ace_disclaim_notice_19cfr_190_82"]["party_a_importer_ref"], "ImporterAlpha-US")
        self.assertEqual(d_a1["transfer_certificate_19cfr_190_32b"]["hts8"], "85076000")
        self.assertEqual(len(d_a1["receipt_sha256"]), 64)

        # After commit, open orderbook must be depleted and clearing_matches persisted
        after = ex2.get_orderbook(hts8="85076000")
        self.assertEqual(after["open_import_lots_count"], 0)
        self.assertEqual(after["open_export_lots_count"], 0)
        self.assertEqual(after["settled_matches_count"], 2)
        hist = ex2.list_matches(hts8="85076000")
        self.assertEqual(len(hist), 2)

    def test_usmca_1313j4_bar_rejects_canada_and_mexico_exports(self) -> None:
        self.assertEqual(USMCA_EXCLUDED_EXPORT_ISO2, frozenset({"CA", "MX"}))
        self.ex.submit_import_lot(
            entry_id="IMP-CN-1",
            importer_ref="ImpUS",
            hts_code="8541.43.00",
            import_date="2024-05-01",
            available_qty=50,
            unit_duty_paid_usd=Fraction(20),
        )
        r_ca = self.ex.submit_export_lot(
            export_id="EXP-CA-BARRED",
            exporter_ref="ExpNorth",
            hts_code="8541.43.00",
            export_date="2025-07-01",
            destination_iso2="CA",
            qty=50,
            hypothetical_unit_duty_usd=Fraction(20),
        )
        self.assertTrue(r_ca["lot"]["usmca_1313j4_barred"])
        self.assertTrue(any("1313J4" in w for w in r_ca["warnings"]))

        self.ex.submit_export_lot(
            export_id="EXP-MX-BARRED",
            exporter_ref="ExpSouth",
            hts_code="8541.43.00",
            export_date="2025-07-01",
            destination_iso2="MX",
            qty=50,
            hypothetical_unit_duty_usd=Fraction(20),
        )

        res = self.ex.match_orderbook(commit=True)
        self.assertEqual(res["matched_pairs_count"], 0)
        self.assertEqual(res["rejected_pairs_count"], 2)
        self.assertEqual(res["total_recoverable_refund_usd"], 0.0)
        for rej in res["rejected_audit_log"]:
            self.assertIn("19_USC_1313J4_USMCA_SUBSTITUTION_BAR", rej["violations"])

    def test_statutory_5yr_anniversary_used_possession_and_hts8_mismatch(self) -> None:
        imp_ok = {
            "entry_id": "I-LEAP",
            "importer_ref": "A",
            "hts8": "87082951",
            "import_date": "2020-02-29",  # leap day -> 5-yr anniversary is 2025-02-28 (1826 days)
            "available_qty": 10,
            "eligible_unit_duty_usd": "15",
            "unused_verified": True,
            "possession_verified": True,
        }
        exp_on_deadline = {
            "export_id": "E-OK",
            "exporter_ref": "B",
            "hts8": "87082951",
            "export_date": "2025-02-28",
            "destination_iso2": "NL",
            "available_qty": 10,
            "hypothetical_unit_duty_usd": "15",
            "unused_verified": True,
            "possession_transfer_ready": True,
            "waiver_190_82_ready": True,
            "same_party_as_importer": False,
        }
        chk_ok = verify_cross_entity_statutory_rules(imp_ok, exp_on_deadline)
        self.assertTrue(chk_ok["eligible"], chk_ok)

        exp_one_day_late = dict(
            exp_on_deadline,
            export_id="E-LATE",
            export_date="2025-03-01",
            unused_verified=False,
            waiver_190_82_ready=False,
            hts8="87082999",
        )
        chk_bad = verify_cross_entity_statutory_rules(imp_ok, exp_one_day_late)
        self.assertFalse(chk_bad["eligible"])
        viols = set(chk_bad["violations"])
        self.assertIn("19_CFR_190_32A_5YR_WINDOW_BAR", viols)
        self.assertIn("19_CFR_190_32E_USED_IN_US_BAR", viols)
        self.assertIn("19_CFR_190_33B_POSSESSION_OR_WAIVER_REQUIRED", viols)
        self.assertIn("19_CFR_190_2_HTS8_MISMATCH", viols)

    def test_zero_fabrication_when_usd_inputs_omitted_and_exact_penny_split(self) -> None:
        # Missing USD returns None everywhere — never fabricates!
        none_split = calculate_contingency_split(None, platform_fee_bps=2500, importer_net_split_bps=5500)
        self.assertIsNone(none_split["gross_refund_usd"])
        self.assertIsNone(none_split["platform_fee_usd"])
        self.assertIsNone(none_split["importer_net_usd"])
        self.assertIsNone(none_split["exporter_net_usd"])

        # Exact penny conservation on irregular amount
        odd = calculate_contingency_split("1234.57", platform_fee_bps=1750, importer_net_split_bps=6250)
        self.assertEqual(
            round(odd["platform_fee_usd"] + odd["importer_net_usd"] + odd["exporter_net_usd"], 2),
            1234.57,
        )

        # Orderbook lots with omitted USD inputs fail cleanly with None totals
        self.ex.submit_import_lot(
            entry_id="IMP-NOUSD",
            importer_ref="ImpNoPrice",
            hts_code="8507.60.00",
            import_date="2025-01-01",
            available_qty=40,
            unit_duty_paid_usd=None,
        )
        self.ex.submit_export_lot(
            export_id="EXP-NOUSD",
            exporter_ref="ExpNoPrice",
            hts_code="8507.60.00",
            export_date="2025-06-01",
            destination_iso2="GB",
            qty=40,
            hypothetical_unit_duty_usd=None,
        )
        res = self.ex.match_orderbook(commit=False)
        self.assertIsNone(res["total_recoverable_refund_usd"])
        self.assertIsNone(res["platform_fee_usd"])
        self.assertEqual(res["missing_usd_lot_ids"], ["EXP-NOUSD", "IMP-NOUSD"])
        self.assertIn("19_CFR_190_32B_MISSING_REQUIRED_USD_INPUT", res["rejected_audit_log"][0]["violations"])

    def test_partial_fill_leaves_remaining_balance_open(self) -> None:
        self.ex.submit_import_lot(
            entry_id="IMP-BIG",
            importer_ref="BigImp",
            hts_code="8504.40.95",
            import_date="2024-01-15",
            available_qty=100,
            unit_duty_paid_usd=Fraction(20),
        )
        self.ex.submit_export_lot(
            export_id="EXP-SMALL",
            exporter_ref="SmallExp",
            hts_code="8504.40.95",
            export_date="2025-05-01",
            destination_iso2="SG",
            qty=35,
            hypothetical_unit_duty_usd=Fraction(18),
        )
        res = self.ex.match_orderbook(commit=True)
        self.assertEqual(res["matched_pairs_count"], 1)
        # 35 * 18 * 0.99 = 623.70
        self.assertEqual(res["total_recoverable_refund_usd"], 623.7)
        book = self.ex.get_orderbook()
        self.assertEqual(book["open_import_lots_count"], 1)
        self.assertEqual(book["import_lots"][0]["available_qty"], 65)
        self.assertEqual(book["import_lots"][0]["status"], "PARTIALLY_MATCHED")
        self.assertEqual(book["open_export_lots_count"], 0)

    def test_dossier_builder_handles_none_refund_cleanly(self) -> None:
        d = build_cbp_7551_clearing_dossier(
            {"matched_units": 10, "matched_refund_usd": None, "refund_per_unit_usd": None, "claimant_basis": "test"},
            {"entry_id": "E1", "importer_ref": "A", "hts8": "85076000", "import_date": "2024-01-01"},
            {"export_id": "X1", "exporter_ref": "B", "hts8": "85076000", "export_date": "2025-01-01", "destination_iso2": "DE"},
        )
        self.assertIsNone(d["cbp_form_7551_header"]["gross_drawback_claim_usd"])
        self.assertEqual(len(d["receipt_sha256"]), 64)


class TestExchangeParsersAndOfflineFeeds(unittest.TestCase):
    def test_url_sanitization_and_ssrf_allowlist(self) -> None:
        raw = "https://api.census.gov/data/timeseries/intltrade/imports/hs?get=GEN_VAL_YR&key=secret40hexvalue123456&time=2026-09"
        clean = _sanitize_url(raw)
        self.assertNotIn("secret40hexvalue123456", clean)
        self.assertIn("key=[REDACTED]", clean)
        self.assertNotIn("tok_abc_12345678", _sanitize_url("Authorization: Bearer tok_abc_12345678 failed"))
        with self.assertRaises(ValueError):
            _validate_exchange_url("http://api.census.gov/data")
        with self.assertRaises(ValueError):
            _validate_exchange_url("https://127.0.0.1/secret")
        with self.assertRaises(ValueError):
            _validate_exchange_url("https://example.invalid/evil")

    def test_reject_bool_qty_and_negative_duty_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ex = DrawbackExchange(Path(td) / "edge.sqlite3")
            with self.assertRaises(ValueError):
                ex.submit_import_lot(
                    entry_id="BAD-BOOL",
                    importer_ref="Imp",
                    hts_code="8507.60.00",
                    import_date="2025-01-01",
                    available_qty=True,  # type: ignore[arg-type]
                    unit_duty_paid_usd="10",
                )
            with self.assertRaises(ValueError):
                ex.submit_export_lot(
                    export_id="BAD-BOOL-EXP",
                    exporter_ref="Exp",
                    hts_code="8507.60.00",
                    export_date="2025-06-01",
                    destination_iso2="DE",
                    qty=True,  # type: ignore[arg-type]
                    hypothetical_unit_duty_usd="10",
                )
            with self.assertRaises(ValueError):
                ex.submit_import_lot(
                    entry_id="BAD-NEG",
                    importer_ref="Imp",
                    hts_code="8507.60.00",
                    import_date="2025-01-01",
                    available_qty=10,
                    unit_duty_paid_usd="-5",
                )
            with self.assertRaises(ValueError):
                calculate_contingency_split("-10.00")

            # submit_lot must NOT pre-cast bool True -> 1 or silently accept missing/zero qty
            with self.assertRaises(ValueError):
                ex.submit_lot(
                    {
                        "side": "import",
                        "entry_id": "BAD-LOT-BOOL-IMP",
                        "importer_ref": "Imp",
                        "hts_code": "8507.60.00",
                        "import_date": "2025-01-01",
                        "available_qty": True,
                        "unit_duty_paid_usd": "10",
                    }
                )
            with self.assertRaises(ValueError):
                ex.submit_lot(
                    {
                        "side": "export",
                        "export_id": "BAD-LOT-BOOL-EXP",
                        "exporter_ref": "Exp",
                        "hts_code": "8507.60.00",
                        "export_date": "2025-06-01",
                        "destination_iso2": "DE",
                        "qty": True,
                        "hypothetical_unit_duty_usd": "10",
                    }
                )
            with self.assertRaises(ValueError):
                ex.submit_lot(
                    {
                        "side": "export",
                        "export_id": "BAD-LOT-ZERO",
                        "exporter_ref": "Exp",
                        "hts_code": "8507.60.00",
                        "export_date": "2025-06-01",
                        "destination_iso2": "DE",
                        "qty": 0,
                        "hypothetical_unit_duty_usd": "10",
                    }
                )

    def test_cross_party_same_party_bypass_blocked_and_export_only_missing_usd_tracked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ex = DrawbackExchange(Path(td) / "verifier_edge.sqlite3")

            # 1) Export-only orderbook with omitted USD must still report missing_usd_lot_ids
            ex.submit_export_lot(
                export_id="EXP-ONLY-NOUSD",
                exporter_ref="SoloExporter",
                hts_code="8507.60.00",
                export_date="2025-07-01",
                destination_iso2="DE",
                qty=25,
                hypothetical_unit_duty_usd=None,
            )
            solo_res = ex.match_orderbook(commit=False)
            self.assertEqual(solo_res["missing_usd_lot_ids"], ["EXP-ONLY-NOUSD"])

        with tempfile.TemporaryDirectory() as td:
            ex2 = DrawbackExchange(Path(td) / "same_party.sqlite3")
            # 2) Stranger export claiming same_party_as_importer=True without transfer/waiver MUST be rejected
            ex2.submit_import_lot(
                entry_id="IMP-PARTY-A",
                importer_ref="PartyA-Corp",
                hts_code="8507.60.00",
                import_date="2024-06-01",
                available_qty=50,
                unit_duty_paid_usd="20",
            )
            ex2.submit_export_lot(
                export_id="EXP-PARTY-B-FORGED-SAME",
                exporter_ref="PartyB-Stranger",
                hts_code="8507.60.00",
                export_date="2025-06-01",
                destination_iso2="DE",
                qty=50,
                hypothetical_unit_duty_usd="20",
                possession_transfer_ready=False,
                waiver_190_82_ready=False,
                same_party_as_importer=True,
            )
            blocked = ex2.match_orderbook(commit=False)
            self.assertEqual(blocked["matched_pairs_count"], 0)
            self.assertIn(
                "19_CFR_190_33B_POSSESSION_OR_WAIVER_REQUIRED",
                blocked["rejected_audit_log"][0]["violations"],
            )

            # 3) Mixed orderbook: PartyA high-duty stranger ImpB ($40/u) vs PartyA self-export ($40/u, no waiver)
            #    PartyA self-export must ONLY match PartyA ($20/u), NEVER stranger PartyB ($40/u)!
            ex2.submit_import_lot(
                entry_id="IMP-STRANGER-HIGH",
                importer_ref="PartyC-HighDuty",
                hts_code="8507.60.00",
                import_date="2024-06-01",
                available_qty=50,
                unit_duty_paid_usd="40",
            )
            ex2.submit_export_lot(
                export_id="EXP-PARTY-A-SELF",
                exporter_ref="PartyA-Corp",
                hts_code="8507.60.00",
                export_date="2025-06-01",
                destination_iso2="JP",
                qty=50,
                hypothetical_unit_duty_usd="40",
                possession_transfer_ready=False,
                waiver_190_82_ready=False,
                same_party_as_importer=True,
            )
            ex2.submit_export_lot(
                export_id="EXP-WAIVED-CROSS",
                exporter_ref="PartyD-Waived",
                hts_code="8507.60.00",
                export_date="2025-06-01",
                destination_iso2="NL",
                qty=10,
                hypothetical_unit_duty_usd="40",
                possession_transfer_ready=True,
                waiver_190_82_ready=True,
                same_party_as_importer=False,
            )
            mixed = ex2.match_orderbook(commit=False)
            pairs = {(m["import_entry_id"], m["export_id"]): m["matched_qty"] for m in mixed["matches"]}
            self.assertNotIn(("IMP-STRANGER-HIGH", "EXP-PARTY-A-SELF"), pairs)
            self.assertEqual(pairs.get(("IMP-PARTY-A", "EXP-PARTY-A-SELF")), 50)
            self.assertEqual(pairs.get(("IMP-STRANGER-HIGH", "EXP-WAIVED-CROSS")), 10)

    def test_census_bilateral_liquidity_excludes_usmca_and_fuses_usitc_rate(self) -> None:
        imp_rows = [
            ["I_COMMODITY", "I_COMMODITY_SDESC", "COMM_LVL", "GEN_VAL_MO", "GEN_VAL_YR", "CAL_DUT_MO", "CAL_DUT_YR", "CTY_CODE", "CTY_NAME", "time"],
            ["8507600010", "LITHIUM ION BATTERIES", "HS10", "100000", "1000000", "28400", "284000", "5700", "CHINA", "2026-09"],
            ["8507600020", "LITHIUM ION BATTERIES", "HS10", "50000", "500000", "14200", "142000", "5700", "CHINA", "2026-09"],
            ["8507600010", "LITHIUM ION BATTERIES", "HS10", "300000", "3000000", "40000", "400000", "-", "TOTAL FOR ALL COUNTRIES", "2026-09"],
        ]
        exp_rows = [
            ["E_COMMODITY", "E_COMMODITY_SDESC", "COMM_LVL", "ALL_VAL_MO", "ALL_VAL_YR", "CTY_CODE", "CTY_NAME", "time"],
            ["8507600000", "LITHIUM ION BATTERIES", "HS10", "200000", "2000000", "-", "TOTAL FOR ALL COUNTRIES", "2026-09"],
            ["8507600000", "LITHIUM ION BATTERIES", "HS10", "50000", "600000", "1220", "CANADA", "2026-09"],
            ["8507600000", "LITHIUM ION BATTERIES", "HS10", "40000", "400000", "2010", "MEXICO", "2026-09"],
            ["8507600000", "LITHIUM ION BATTERIES", "HS10", "60000", "550000", "4280", "GERMANY", "2026-09"],
        ]
        self.assertEqual(len(_parse_census_table_rows(json.dumps(imp_rows))), 3)

        def fake_http(url: str, **_: object) -> dict[str, object]:
            if "imports/hs" in url:
                return {"ok": True, "http_status": 200, "url": _sanitize_url(url), "raw_http_sha256": "a" * 64, "fetched_at_utc": "2026-12-08T00:00:00Z", "text": json.dumps(imp_rows)}
            return {"ok": True, "http_status": 200, "url": _sanitize_url(url), "raw_http_sha256": "b" * 64, "fetched_at_utc": "2026-12-08T00:00:00Z", "text": json.dumps(exp_rows)}

        fake_sched = USITCRateSchedule(
            hts_code="85076000",
            description="Lithium-ion batteries",
            general_mfn_rate=Fraction(34, 1000),
            drawback_eligible_ch99_rate=Fraction(25, 100),
        )
        fixture_token = "_".join(("fixture", "census", "placeholder"))
        with patch.object(dbx_mod, "_http_get_text", side_effect=fake_http), patch.object(
            dbx_mod, "fetch_usitc_hts", return_value={"ok": True, "schedule": fake_sched}
        ):
            res = fetch_hts_bilateral_liquidity("8507.60.00", period="2026-09", **{"census_api_key": fixture_token})

        self.assertTrue(res["ok"])
        # CN imports = 1,000,000 + 500,000 = 1,500,000; non-USMCA exports = 2,000,000 - 600,000 - 400,000 = 1,000,000
        self.assertEqual(res["cn_imports_ytd_usd"], 1_500_000.0)
        self.assertEqual(res["non_usmca_exports_ytd_usd"], 1_000_000.0)
        self.assertEqual(res["bilateral_1313j2_matching_pool_ytd_usd"], 1_000_000.0)
        # Combined 99% drawback rate = 0.99 * (3.4% + 25.0%) = 28.116% -> $281,160.00
        self.assertAlmostEqual(res["usitc_combined_99pct_drawback_rate_pct"], 28.116, places=3)
        self.assertAlmostEqual(res["statutory_max_bilateral_refund_ceiling_ytd_usd"], 281_160.0, places=2)
        self.assertIsNone(res["client_lot_verified_refund_usd"])
        for u in res["source_urls"]:
            self.assertNotIn(fixture_token, u)

    def test_cbp_brokers_html_parser_and_filter(self) -> None:
        sample_html = """
        <html><body><table><thead><tr><th>Filer</th></tr></thead><tbody>
        <tr><th><strong>256</strong></th><td>JOSE G FLORES INC</td><td>GUAYNABO</td><td>PR</td><td>787-793-2400</td><td></td><td>gaponte@jgfloresinc.com</td></tr>
        <tr><th><strong>U47</strong></th><td>B &amp; H CUSTOMS SERVICE INC.</td><td>SPRINGFIELD GARDENS</td><td>NY</td><td></td><td></td><td>ben@bhchb.com</td></tr>
        <tr><th><strong>WMV</strong></th><td>C-AIR BROKERS</td><td>Miami</td><td>FL</td><td>305-555-0100</td><td>12</td><td></td></tr>
        </tbody></table></body></html>
        """
        rows = _parse_cbp_brokers_html(sample_html)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]["broker_name"], "B & H CUSTOMS SERVICE INC.")

        with patch.object(
            dbx_mod,
            "_http_get_text",
            return_value={
                "ok": True,
                "http_status": 200,
                "url": CBP_BROKERS_LISTING_URL,
                "raw_http_sha256": "c" * 64,
                "fetched_at_utc": "2026-12-08T00:00:00Z",
                "text": sample_html,
            },
        ):
            res = fetch_cbp_licensed_brokers(require_email=True, use_cache=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["matched_count"], 2)
        # Broker with BOTH email & phone ranked first
        self.assertEqual(res["brokers"][0]["filer_code"], "256")

    def test_sec_leaderboard_ranking_diversity_and_null_when_no_usd_disclosed(self) -> None:
        # Build 26 distinct issuers spanning diverse letters (A-Z) to prove non-alphabetical ranking
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        hits = []
        for idx, ch in enumerate(alphabet):
            cik = str(1000000 + idx).zfill(10)
            hits.append(
                {
                    "_id": f"0001000{idx:03d}-26-000001:doc{idx}.htm",
                    "_score": 10.0 + idx,
                    "_source": {
                        "ciks": [cik],
                        "display_names": [f"{ch}eta Hardware Corp (T{ch}) (CIK {cik})"],
                        "form": "10-K",
                        "file_date": "2026-03-01",
                        "adsh": f"0001000{idx:03d}-26-000001",
                        "sics": ["3674"],
                        "biz_states": ["CA"],
                    },
                }
            )
        efts_payload = json.dumps({"hits": {"total": {"value": 26}, "hits": hits}})
        filing_html = "<html><body><p>We pursue duty drawback on eligible imported assemblies without quantifying refund dollars.</p></body></html>"

        def fake_http(url: str, **_: object) -> dict[str, object]:
            if "efts.sec.gov" in url:
                return {"ok": True, "http_status": 200, "url": url, "raw_http_sha256": "d" * 64, "fetched_at_utc": "2026-12-08T00:00:00Z", "text": efts_payload}
            return {"ok": True, "http_status": 200, "url": url, "raw_http_sha256": "e" * 64, "fetched_at_utc": "2026-12-08T00:00:00Z", "text": filing_html}

        def fake_xbrl(cik: str, **_: object) -> dict[str, object]:
            num = int(cik) - 1000000
            return {
                "ok": True,
                "cik": cik,
                "entity_name": f"{alphabet[num]}eta Hardware Corp",
                "xbrl_annual_cogs_usd": float((num + 1) * 10_000_000),
                "xbrl_cogs_fy": 2025,
                "xbrl_annual_revenue_usd": float((num + 1) * 18_000_000),
                "xbrl_inventory_net_usd": float((num + 1) * 2_000_000),
            }

        with patch.object(dbx_mod, "_http_get_text", side_effect=fake_http), patch.object(
            dbx_mod, "fetch_sec_xbrl_companyfacts", side_effect=fake_xbrl
        ):
            res = scan_sec_drawback_leaderboard(
                limit=26, enrich_xbrl_count=26, fetch_excerpts_count=3, use_cache=False
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["returned_issuers_count"], 26)
        # Highest COGS ('Zeta Hardware Corp') must rank #1, NOT 'Aeta'!
        self.assertEqual(res["leaderboard"][0]["entity_name"], "Zeta Hardware Corp")
        self.assertLess(res["sampling_diversity"]["max_single_letter_share_pct"], 10.0)
        # No USD stated in filing HTML -> disclosed_refund_or_tariff_usd MUST be None!
        self.assertIsNone(res["leaderboard"][0]["disclosed_refund_or_tariff_usd"])
        self.assertIn("duty drawback", res["leaderboard"][0]["disclosed_excerpt"].lower())


@unittest.skipUnless(RUN_LIVE, "Set LIVE_TARIFF_TESTS=1 to run live .gov Census, SEC EDGAR & CBP broker tests")
class TestLiveGovDrawbackExchange(unittest.TestCase):
    def test_live_census_and_usitc_bilateral_liquidity_metamorphic_variance(self) -> None:
        liq_batt = fetch_hts_bilateral_liquidity("8507.60.00", include_usitc=True)
        liq_solar = fetch_hts_bilateral_liquidity("8541.43.00", include_usitc=True)

        self.assertTrue(liq_batt["ok"], liq_batt)
        self.assertTrue(liq_solar["ok"], liq_solar)
        self.assertEqual(liq_batt["data_source"], "api.census.gov/data/timeseries/intltrade")
        self.assertGreater(liq_batt["cn_imports_ytd_usd"], 0.0)
        self.assertGreater(liq_batt["total_exports_ytd_usd"], 0.0)
        self.assertLessEqual(liq_batt["non_usmca_exports_ytd_usd"], liq_batt["total_exports_ytd_usd"])
        self.assertGreater(liq_batt["bilateral_1313j2_matching_pool_ytd_usd"], 0.0)
        self.assertIsNone(liq_batt["client_lot_verified_refund_usd"])
        # Metamorphic check: distinct HTS codes produce distinct real Census bilateral liquidity pools
        self.assertNotEqual(
            liq_batt["bilateral_1313j2_matching_pool_ytd_usd"],
            liq_solar["bilateral_1313j2_matching_pool_ytd_usd"],
        )
        for u in liq_batt["source_urls"]:
            self.assertNotIn("key=", u.replace("key=[REDACTED]", ""))

    def test_live_sec_edgar_full_market_leaderboard_ge_25_issuers(self) -> None:
        res = scan_sec_drawback_leaderboard(
            limit=30,
            enrich_xbrl_count=25,
            fetch_excerpts_count=6,
            use_cache=False,
        )
        self.assertTrue(res["ok"], res)
        self.assertGreaterEqual(res["returned_issuers_count"], 25)
        self.assertGreaterEqual(res["xbrl_enriched_count"], 15)
        self.assertGreaterEqual(res["excerpts_extracted_count"], 3)
        # Anti-Check-K diversity proof (never an alphabetical head slice!)
        self.assertLess(res["sampling_diversity"]["max_single_letter_share_pct"], 45.0)
        self.assertGreaterEqual(res["sampling_diversity"]["distinct_starting_letters"], 10)
        top0 = res["leaderboard"][0]
        self.assertTrue(top0["primary_filing_url"].startswith("https://www.sec.gov/"))

    def test_live_cbp_licensed_customs_broker_directory(self) -> None:
        res = fetch_cbp_licensed_brokers(require_email=True, limit=15, use_cache=False)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["http_status"], 200)
        self.assertGreaterEqual(res["total_directory_brokers"], 1000)
        self.assertGreaterEqual(res["directory_brokers_with_email"], 100)
        self.assertEqual(len(res["brokers"]), 15)
        self.assertIn("@", res["brokers"][0]["email"])
        self.assertTrue(len(res["brokers"][0]["filer_code"]) >= 2)


if __name__ == "__main__":
    unittest.main()
