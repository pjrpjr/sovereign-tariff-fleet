"""Comprehensive HTTP, CORS, MCP, 4-Blade Integration & Anti-Loopback Tests for exchange_server.py (v3.0.0)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from sovereign_tariff_fleet import __version__
from sovereign_tariff_fleet.dossier_and_clearing import CLEARING_OFFERS
from sovereign_tariff_fleet.exchange_server import (
    DEFAULT_BIND_HOST,
    create_exchange_server,
)
from sovereign_tariff_fleet.mcp_and_cli import TOOLS


def _http_req(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict[str, str], dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8")
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
            return exc.code, hdrs, json.loads(raw) if raw.strip() else {}
        finally:
            exc.close()


class TestExchangeServerV3(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._td.name)
        self.srv = create_exchange_server(
            host="127.0.0.1",
            port=0,
            state_dir=self.state_dir,
            public_url="https://tariff.fastmesh.dev",
        )
        self.port = self.srv.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._thread.join(timeout=5)
        self._td.cleanup()

    def test_default_bind_is_non_loopback_and_version_is_v3(self) -> None:
        self.assertEqual(DEFAULT_BIND_HOST, "0.0.0.0")
        self.assertEqual(__version__, "3.0.0")
        # Legacy Patent-Anything mislink must be completely gone from CLEARING_OFFERS
        serialized = json.dumps(CLEARING_OFFERS)
        self.assertNotIn("prod_Tg3mwBcmtAL6Rh5WNZVlA", serialized)
        self.assertIn("prod_77HHkWGZY5lPDRfy53hTOE", serialized)
        self.assertIn("prod_4IWR6NQmTryWidvHUdaJp5", serialized)

    def test_health_discovery_and_cors_preflight(self) -> None:
        code, hdrs, root = _http_req(self.base_url, "/")
        self.assertEqual(code, 200)
        self.assertTrue(root["ok"])
        self.assertEqual(root["version"], "3.0.0")
        self.assertEqual(hdrs.get("access-control-allow-origin"), "*")

        code, hdrs, health = _http_req(self.base_url, "/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["version"], "3.0.0")
        self.assertEqual(health["public_url"], "https://tariff.fastmesh.dev")
        for bkey in (
            "blade1_drawback_exchange",
            "blade2_govcon_rfi",
            "blade3_loper_bright_cit",
            "blade4_ftz_syndicate",
        ):
            self.assertEqual(health["blades"][bkey]["status"], "online")

        # CORS OPTIONS preflight
        code, hdrs, _ = _http_req(self.base_url, "/api/exchange/lots", method="OPTIONS")
        self.assertEqual(code, 204)
        self.assertEqual(hdrs.get("access-control-allow-origin"), "*")
        self.assertIn("POST", hdrs.get("access-control-allow-methods", ""))

    def test_blade1_orderbook_submit_and_z3_match_e2e(self) -> None:
        imp_payload = {
            "side": "import",
            "entry_id": "IMP-HTTP-001",
            "importer_ref": "Acme Battery Importers LLC",
            "hts_code": "8507.60.00",
            "import_date": "2024-06-01",
            "qty_units": 100,
            "unit_value_usd": 100.0,
            "mfn_paid_usd": 340.0,
            "sec301_paid_usd": 2500.0,
            "sec232_excluded_usd": 0.0,
            "origin_iso2": "CN",
            "unused_verified": True,
            "possession_verified": True,
        }
        code, _, r_imp = _http_req(self.base_url, "/api/exchange/lots", method="POST", payload=imp_payload)
        self.assertEqual(code, 200)
        self.assertTrue(r_imp["ok"])

        exp_payload = {
            "side": "export",
            "export_id": "EXP-HTTP-001",
            "exporter_ref": "EuroGrid Export Corp",
            "hts_code": "8507.60.00.30",
            "export_date": "2026-05-01",
            "destination_iso2": "DE",
            "qty_units": 80,
            "unit_value_usd": 110.0,
            "hypothetical_unit_duty_usd": 28.4,
            "unused_verified": True,
            "possession_verified": True,
            "waiver_19cfr_190_82_signed": True,
        }
        code, _, r_exp = _http_req(self.base_url, "/api/exchange/lots", method="POST", payload=exp_payload)
        self.assertEqual(code, 200)
        self.assertTrue(r_exp["ok"])

        code, _, book = _http_req(self.base_url, "/api/exchange/orderbook?hts=85076000")
        self.assertEqual(code, 200)
        self.assertEqual(book["open_import_lots_count"], 1)
        self.assertEqual(book["open_export_lots_count"], 1)

        code, _, match = _http_req(
            self.base_url,
            "/api/exchange/match",
            method="POST",
            payload={"hts8": "85076000", "commit": True, "contingency_fee_bps": 2000},
        )
        self.assertEqual(code, 200)
        self.assertTrue(match["ok"])
        # 80 * 28.4 * 0.99 = 2249.28
        self.assertAlmostEqual(match["total_recoverable_refund_usd"], 2249.28, places=2)
        self.assertEqual(match["matched_pairs_count"], 1)
        self.assertEqual(len(match["matches"]), 1)

    def test_blade4_ftz_auction_and_z3_bid_ranking_e2e(self) -> None:
        code, _, rfp = _http_req(
            self.base_url,
            "/api/ftz/auctions",
            method="POST",
            payload={
                "cohort_name": "EV Battery & Inverter Importers Cohort",
                "finished_hts": "8708.29.15",
                "component_hts_codes": ["8507.60.00", "8504.40.95"],
                "aggregated_annual_import_usd": 20000000,
                "aggregated_annual_units": 100000,
                "required_taa_compliant": True,
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(rfp["ok"])
        rfp_id = rfp["rfp"]["rfp_id"]

        for bid in (
            {
                "rfp_id": rfp_id,
                "bidder_name": "FTZ-068 El Paso Operator",
                "corridor_type": "US_FTZ",
                "jurisdiction_iso2": "US_FTZ",
                "effective_duty_rate_pct": 2.5,
                "annual_fixed_fee_usd": 120000,
                "handling_fee_per_unit_usd": 1.25,
                "turnaround_days": 10,
                "committed_quota_units": 100000,
                "ftz_zone_number": "68",
            },
            {
                "rfp_id": rfp_id,
                "bidder_name": "Monterrey USMCA Corridor Hub",
                "corridor_type": "MX_USMCA",
                "jurisdiction_iso2": "MX",
                "effective_duty_rate_pct": 0.0,
                "annual_fixed_fee_usd": 180000,
                "handling_fee_per_unit_usd": 0.90,
                "turnaround_days": 12,
                "committed_quota_units": 120000,
            },
        ):
            bcode, _, bres = _http_req(self.base_url, "/api/ftz/bids", method="POST", payload=bid)
            self.assertEqual(bcode, 200)
            self.assertTrue(bres["ok"])

        code, _, auctions = _http_req(self.base_url, "/api/ftz/auctions")
        self.assertEqual(code, 200)
        self.assertTrue(auctions["ok"])
        self.assertEqual(len(auctions["auctions"]), 1)
        first_auc = auctions["auctions"][0]
        ranked = first_auc.get("ranked_bids") or []
        self.assertEqual(len(ranked), 2)
        self.assertEqual(first_auc["bids_count"], 2)
        self.assertIsNotNone(first_auc["z3_winning_bid"])

    def test_clearing_intake_and_catalog_e2e(self) -> None:
        code, _, cat = _http_req(self.base_url, "/api/clearing/catalog")
        self.assertEqual(code, 200)
        self.assertTrue(cat["ok"])
        self.assertEqual(cat["public_exchange_url"], "https://tariff.fastmesh.dev")

        code, _, res = _http_req(
            self.base_url,
            "/api/clearing/intake",
            method="POST",
            payload={
                "intake_type": "broker_drawback_referral",
                "counterparty_name": "Pacific Customs Brokerage LLP",
                "counterparty_email": "intake@example.com",
                "hts_code": "8507.60.00",
                "notes": "CBP 7501 lots ready for licensed review",
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["stored_in_ledger"])
        self.assertIsNone(res["payload"]["declared_value_usd"])
        self.assertEqual(len(res["payload_sha256"]), 64)
        self.assertIn("prod_77HHkWGZY5lPDRfy53hTOE", res["clearing_rails"]["creem_checkout_url"])

    def test_streamable_http_mcp_exposes_all_4_blades(self) -> None:
        code, _, init = _http_req(
            self.base_url,
            "/mcp",
            method="POST",
            payload={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        self.assertEqual(code, 200)
        self.assertEqual(init["result"]["serverInfo"]["version"], "3.0.0")

        code, _, lst = _http_req(
            self.base_url,
            "/mcp",
            method="POST",
            payload={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        self.assertEqual(code, 200)
        tool_names = {t["name"] for t in lst["result"]["tools"]}
        self.assertEqual(len(tool_names), len(TOOLS))
        for required in (
            "tariff_xray",
            "drawback_exchange_liquidity",
            "drawback_exchange_orderbook",
            "sec_drawback_leaderboard",
            "govcon_rfi_spec_capture",
            "loper_bright_cross_cit_catalysts",
            "ftz_syndicate_corridor",
            "clearing_intake_submit",
        ):
            self.assertIn(required, tool_names)

        # Invoke clearing_intake_submit catalog over /mcp
        code, _, call = _http_req(
            self.base_url,
            "/mcp",
            method="POST",
            payload={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "clearing_intake_submit", "arguments": {"action": "catalog"}},
            },
        )
        self.assertEqual(code, 200)
        parsed = json.loads(call["result"]["content"][0]["text"])
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["public_exchange_url"], "https://tariff.fastmesh.dev")

    def test_mocked_get_blade_routes_and_tg008_portal(self) -> None:
        with (
            patch("sovereign_tariff_fleet.exchange_server.fetch_hts_bilateral_liquidity", return_value={"ok": True, "hts8": "85076000"}),
            patch("sovereign_tariff_fleet.exchange_server.scan_sec_drawback_leaderboard", return_value={"ok": True, "issuers": []}),
            patch("sovereign_tariff_fleet.exchange_server.run_govcon_rfi_capture_pipeline", return_value={"ok": True, "packets": []}),
            patch("sovereign_tariff_fleet.exchange_server.get_cross_cit_catalysts", return_value={"ok": True, "hts": "8507.60"}),
            patch("sovereign_tariff_fleet.exchange_server.fetch_us_ftz_grantee_directory", return_value={"ok": True, "zones": []}),
        ):
            for path in (
                "/api/exchange/liquidity?hts=8507.60",
                "/api/leaderboard/sec-refunds",
                "/api/govcon/rfi-packets?q=inverter",
                "/api/cross-cit/catalysts?hts=8507.60",
                "/api/ftz/zones?state=TX",
            ):
                code, _, data = _http_req(self.base_url, path)
                self.assertEqual(code, 200, path)
                self.assertTrue(data["ok"], path)

        # TG-008 portal size & zero-CDN/secret check
        portal = Path(__file__).resolve().parent.parent / "docs" / "index.html"
        html = portal.read_text(encoding="utf-8")
        self.assertLess(len(html.encode("utf-8")), 51200)
        self.assertIn("https://tariff.fastmesh.dev", html)
        for bad in ("cdn.tailwindcss", "unpkg.com", "jsdelivr", "sslip.io", "/Users/", "prod_Tg3mwBcmtAL6Rh5WNZVlA"):
            self.assertNotIn(bad, html)

    def test_string_false_booleans_and_strict_int_bounds_validation(self) -> None:
        # 1. String "false" on commit must NOT commit live orderbook lots
        _http_req(
            self.base_url,
            "/api/exchange/lots",
            method="POST",
            payload={
                "side": "import",
                "entry_id": "IMP-BOOL-01",
                "importer_ref": "Alpha LLC",
                "hts_code": "8507.60.00",
                "import_date": "2024-06-01",
                "available_qty": 50,
                "mfn_paid_usd": 170.0,
                "sec301_paid_usd": 1250.0,
                "unused_verified": True,
                "possession_verified": True,
            },
        )
        _http_req(
            self.base_url,
            "/api/exchange/lots",
            method="POST",
            payload={
                "side": "export",
                "export_id": "EXP-BOOL-01",
                "exporter_ref": "Beta Export",
                "hts_code": "8507.60.00",
                "export_date": "2026-05-01",
                "destination_iso2": "DE",
                "qty": 50,
                "hypothetical_unit_duty_usd": 28.4,
                "unused_verified": True,
                "possession_verified": True,
                "waiver_19cfr_190_82_signed": True,
            },
        )
        code, _, mres = _http_req(
            self.base_url,
            "/api/exchange/match",
            method="POST",
            payload={"hts8": "85076000", "commit": "false"},
        )
        self.assertEqual(code, 200)
        self.assertFalse(mres["committed"])
        _, _, book = _http_req(self.base_url, "/api/exchange/orderbook?hts=85076000")
        self.assertEqual(book["open_import_lots_count"], 1)

        # 2. String "false" on dispatch_email must NOT attempt live email dispatch
        code, _, clr = _http_req(
            self.base_url,
            "/api/clearing/intake",
            method="POST",
            payload={
                "intake_type": "broker_drawback_referral",
                "counterparty_name": "No-Send Test Broker",
                "counterparty_email": "test@example.com",
                "dispatch_email": "false",
            },
        )
        self.assertEqual(code, 200)
        self.assertFalse(clr["email_dispatch"]["requested"])
        self.assertEqual(clr["email_dispatch"]["status"], "not_requested")

        # 3. Reject bool / negative / out-of-range integers with HTTP 400
        for path, bad_body in (
            ("/api/govcon/rfi-draft", {"notice_id": "X", "estimated_quantity": True}),
            ("/api/govcon/rfi-draft", {"notice_id": "X", "estimated_quantity": -5}),
            ("/api/govcon/rfi-draft", {"notice_id": "X", "prime_pass_through_fee_bps": 5000}),
            ("/api/ftz/inverted-tariff", {"finished_hts": "8708.29.15", "component_hts_list": ["8507.60.00"], "annual_units": True}),
            ("/api/ftz/inverted-tariff", {"finished_hts": "8708.29.15", "component_hts_list": ["8507.60.00"], "annual_units": -10}),
            ("/api/ftz/auctions", {"cohort_name": "C", "finished_hts": "8708.29.15", "aggregated_annual_units": True}),
        ):
            bcode, _, bdata = _http_req(self.base_url, path, method="POST", payload=bad_body)
            self.assertEqual(bcode, 400, f"Expected 400 for {path} {bad_body}, got {bcode}: {bdata}")

        # 4. Reject bool / negative / >5000 bps on /api/ftz/bids
        _, _, rfp = _http_req(
            self.base_url,
            "/api/ftz/auctions",
            method="POST",
            payload={"cohort_name": "Bounds Cohort", "finished_hts": "8708.29.15"},
        )
        rfp_id = rfp["rfp"]["rfp_id"]
        for bad_bid in (
            {"rfp_id": rfp_id, "bidder_name": "B1", "jurisdiction_iso2": "US_FTZ", "committed_quota_units": True},
            {"rfp_id": rfp_id, "bidder_name": "B1", "jurisdiction_iso2": "US_FTZ", "committed_quota_units": -1},
            {"rfp_id": rfp_id, "bidder_name": "B1", "jurisdiction_iso2": "US_FTZ", "corridor_equity_or_rebate_bps": 5001},
        ):
            bcode, _, bdata = _http_req(self.base_url, "/api/ftz/bids", method="POST", payload=bad_bid)
            self.assertEqual(bcode, 400, f"Expected 400 for bid {bad_bid}, got {bcode}: {bdata}")

    def test_root_serves_english_html_for_browsers_and_mcp_tool_annotations(self) -> None:
        # Browser Accept: text/html and default */* must receive clean institutional English HTML
        for accept in ("text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "*/*"):
            req = urllib.request.Request(f"{self.base_url}/", headers={"Accept": accept})
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                self.assertEqual(resp.status, 200)
                ctype = (resp.headers.get("Content-Type") or "").lower()
                self.assertIn("text/html", ctype)
                html = resp.read().decode("utf-8")
                self.assertIn("<html", html.lower())
                self.assertNotIn("RAF-36", html)
                self.assertNotIn("V2-OP-08", html)
                self.assertNotIn("agentmail.to", html)
                self.assertFalse(any("\u4e00" <= ch <= "\u9fff" for ch in html), "Root HTML must be clean English")

        # Explicit JSON callers keep route discovery at /api and /?format=json
        code, _, api_idx = _http_req(self.base_url, "/api")
        self.assertEqual(code, 200)
        self.assertTrue(api_idx["ok"])
        self.assertIn("POST /mcp", api_idx["routes"])

        # All 11 MCP tools must expose standard MCP annotations
        code, _, rpc = _http_req(
            self.base_url,
            "/mcp",
            method="POST",
            payload={"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}},
        )
        self.assertEqual(code, 200)
        listed = rpc["result"]["tools"]
        self.assertEqual(len(listed), len(TOOLS))
        for tool in listed:
            ann = tool.get("annotations")
            self.assertIsInstance(ann, dict, f"Missing annotations on {tool.get('name')}")
            for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                self.assertIsInstance(ann.get(hint), bool, f"Missing {hint} on {tool.get('name')}")
            self.assertFalse(ann["destructiveHint"])

    @unittest.skipUnless(os.environ.get("LIVE_TARIFF_TESTS") == "1", "Set LIVE_TARIFF_TESTS=1 for live .gov HTTP probe")
    def test_live_xray_and_ftz_zones_over_http(self) -> None:
        code, _, x1 = _http_req(self.base_url, "/api/xray?hts=8507.60", timeout=45.0)
        self.assertEqual(code, 200)
        self.assertTrue(x1["ok"])
        self.assertEqual(x1["resolved_hts8"], "85076000")

        code, _, zones = _http_req(self.base_url, "/api/ftz/zones?state=TX&limit=20", timeout=45.0)
        self.assertEqual(code, 200)
        self.assertTrue(zones["ok"])
        self.assertGreater(len(zones.get("zones") or []), 5)


if __name__ == "__main__":
    unittest.main()
