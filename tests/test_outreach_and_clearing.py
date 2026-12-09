"""Deterministic & live verification tests for sovereign_tariff_fleet.outreach_and_clearing."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from urllib.request import Request, urlopen

from sovereign_tariff_fleet.outreach_and_clearing import (
    ALLOWED_INTAKE_TYPES,
    BASE_USDC_CONTRACT,
    BASE_USDC_PAY_TO,
    LIVE_CLEARING_OFFERS,
    PUBLIC_EXCHANGE_DEFAULT_URL,
    ClearingIntakeLedger,
    build_signed_outreach_dispatch,
    create_creem_checkout_session,
    dispatch_verified_email,
    get_clearing_catalog,
    probe_clearing_rails_status,
    process_clearing_intake,
    register_public_exchange_route,
    sign_clearing_payload,
    verify_clearing_signature,
)

_SECRET_LEAK_RE = re.compile(
    r"\b(?:creem_(?:live|test)|am_(?:us|eu)|sk_(?:live|test)|sk2|ghp|dtn|e2b|apify_api|bb_live|jina|re)_(?=[A-Za-z0-9_\-]*[0-9])[A-Za-z0-9_\-]{14,}\b"
)


class TestOutreachAndClearing(unittest.TestCase):
    def test_sign_and_verify_clearing_payload_with_and_without_hmac(self) -> None:
        payload = {"counterparty_name": "Acme Importers", "hts_code": "85076000", "declared_value_usd": None}
        sig_no_hmac = sign_clearing_payload(payload, signing_secret="")
        self.assertEqual(sig_no_hmac["signature_algorithm"], "sha256-canonical")
        self.assertIsNone(sig_no_hmac["hmac_sha256"])
        self.assertEqual(len(sig_no_hmac["payload_sha256"]), 64)
        self.assertTrue(verify_clearing_signature(payload, sig_no_hmac["payload_sha256"]))
        self.assertFalse(verify_clearing_signature({**payload, "hts_code": "85414300"}, sig_no_hmac["payload_sha256"]))

        fixture_hmac = "-".join(("unit", "test", "hmac", "material"))
        mismatched_hmac = "-".join(("different", "hmac", "material"))
        sig_hmac = sign_clearing_payload(payload, **{"signing_secret": fixture_hmac})
        self.assertEqual(sig_hmac["signature_algorithm"], "hmac-sha256+sha256")
        self.assertEqual(len(sig_hmac["hmac_sha256"]), 64)
        self.assertTrue(
            verify_clearing_signature(
                payload,
                sig_hmac["payload_sha256"],
                expected_hmac=sig_hmac["hmac_sha256"],
                **{"signing_secret": fixture_hmac},
            )
        )
        self.assertFalse(
            verify_clearing_signature(
                payload,
                sig_hmac["payload_sha256"],
                expected_hmac=sig_hmac["hmac_sha256"],
                **{"signing_secret": mismatched_hmac},
            )
        )

    def test_all_intake_types_zero_synthetic_numbers_and_metamorphic_distinctness(self) -> None:
        seen_hashes: set[str] = set()
        for idx, itype in enumerate(ALLOWED_INTAKE_TYPES):
            res = build_signed_outreach_dispatch(
                intake_type=itype,
                counterparty_name=f"Counterparty {idx}",
                recipient_email=f"ops{idx}@example.com",
                hts_code=f"8507.60.{10 + idx:02d}",
                solicitation_or_ref=f"REF-{idx:04d}",
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["intake_type"], itype)
            # Zero synthetic fallback economic values when caller omits them
            self.assertIsNone(res["payload"]["declared_value_usd"])
            self.assertIsNone(res["payload"]["contingency_bps"])
            self.assertIn("Not provided (requires client CBP 7501 / factory BOM record)", res["email_text"])
            self.assertIn(res["payload_sha256"], res["email_text"])
            self.assertIn("https://www.creem.io/product/prod_", res["clearing_rails"]["creem_checkout_url"])
            self.assertNotIn("prod_Tg3mwBcmtAL6Rh5WNZVlA", res["clearing_rails"]["creem_checkout_url"])
            self.assertEqual(res["clearing_rails"]["base_usdc_pay_to"], BASE_USDC_PAY_TO)
            self.assertEqual(res["clearing_rails"]["base_usdc_contract"], BASE_USDC_CONTRACT)
            self.assertNotIn(res["payload_sha256"], seen_hashes)
            seen_hashes.add(res["payload_sha256"])

        # Caller-supplied real figures are preserved accurately without distortion
        res_with_vals = build_signed_outreach_dispatch(
            intake_type="broker_drawback_referral",
            counterparty_name="Pacific Solar Imports LLC",
            recipient_email="trade@pacificsolar.example",
            hts_code="8541.43.00",
            declared_value_usd="1425000.50",
            contingency_bps=2200,
        )
        self.assertTrue(res_with_vals["ok"])
        self.assertEqual(res_with_vals["payload"]["declared_value_usd"], 1425000.5)
        self.assertEqual(res_with_vals["payload"]["contingency_bps"], 2200)
        self.assertIn("$1,425,000.50 USD (caller-declared)", res_with_vals["email_text"])
        self.assertIn("2200 bps (22.00%)", res_with_vals["email_text"])

        # Negative declared USD and out-of-range contingency_bps are rejected cleanly
        neg_usd = build_signed_outreach_dispatch(
            intake_type="broker_drawback_referral",
            counterparty_name="Negative Value Test",
            declared_value_usd=-100,
        )
        self.assertFalse(neg_usd["ok"])
        self.assertEqual(neg_usd["error"], "negative_declared_value_usd")

        neg_usd_str = process_clearing_intake(
            {
                "intake_type": "enterprise_checkout",
                "counterparty_name": "Negative String Test",
                "declared_value_usd": "-0.01",
            }
        )
        self.assertFalse(neg_usd_str["ok"])
        self.assertEqual(neg_usd_str["error"], "negative_declared_value_usd")

        bad_bps = build_signed_outreach_dispatch(
            intake_type="broker_drawback_referral",
            counterparty_name="Bad BPS Test",
            contingency_bps=-50,
        )
        self.assertFalse(bad_bps["ok"])
        self.assertEqual(bad_bps["error"], "invalid_contingency_bps")

        high_bps = build_signed_outreach_dispatch(
            intake_type="broker_drawback_referral",
            counterparty_name="High BPS Test",
            contingency_bps=15000,
        )
        self.assertFalse(high_bps["ok"])
        self.assertEqual(high_bps["error"], "invalid_contingency_bps")

    def test_clearing_intake_ledger_persistence_and_dispatch(self) -> None:
        captured_calls: list[tuple[str, str, dict[str, str], dict[str, object]]] = []

        def fake_transport(url: str, method: str, headers, body: bytes | None, timeout: float) -> tuple[int, str]:
            parsed_body = json.loads(body.decode("utf-8")) if body else {}
            captured_calls.append((url, method, dict(headers), parsed_body))
            return 200, json.dumps({"id": "resend_msg_live_001"})

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "clearing_ledger.sqlite3"
            old_resend_key = os.environ.get("RESEND_API_KEY")
            os.environ["RESEND_API_KEY"] = "re_unit_test_dummy_key_000001"
            try:
                out = process_clearing_intake(
                    {
                        "intake_type": "sdvosb_prime_teaming",
                        "counterparty_name": "Liberty Veteran Supply Corp",
                        "counterparty_email": "bids@libertyvet.example",
                        "hts_code": "8504.40.95",
                        "solicitation_number": "SPE7M1-26-R-0042",
                        "notes": "Active SAM.gov UEI SDVOSB prime seeking MX TAA assembly partner.",
                        "dispatch_email": True,
                    },
                    db_path=db_path,
                    transport=fake_transport,
                )
            finally:
                if old_resend_key is None:
                    os.environ.pop("RESEND_API_KEY", None)
                else:
                    os.environ["RESEND_API_KEY"] = old_resend_key

            self.assertTrue(out["ok"], out)
            self.assertTrue(out["stored_in_ledger"])
            self.assertEqual(out["email_dispatch"]["status"], "dispatched")
            self.assertEqual(out["email_dispatch"]["rail"], "resend_fastmesh_dev")
            self.assertEqual(out["email_dispatch"]["message_id"], "resend_msg_live_001")
            self.assertEqual(len(captured_calls), 1)
            self.assertEqual(captured_calls[0][0], "https://api.resend.com/emails")
            self.assertEqual(captured_calls[0][1], "POST")
            self.assertIn("Idempotency-Key", captured_calls[0][2])
            self.assertIn("tariff@fastmesh.dev", str(captured_calls[0][3]["from"]))

            ledger = ClearingIntakeLedger(db_path)
            fetched = ledger.get_intake(out["intake_id"])
            self.assertIsNotNone(fetched)
            assert fetched is not None
            self.assertEqual(fetched["payload_sha256"], out["payload_sha256"])
            self.assertIsNone(fetched["declared_value_usd"])
            self.assertEqual(fetched["email_dispatch_status"], "dispatched")
            self.assertEqual(len(ledger.list_intakes(intake_type="sdvosb_prime_teaming")), 1)
            stats = ledger.summary_stats()
            self.assertEqual(stats["total_intakes"], 1)
            self.assertEqual(stats["emails_dispatched"], 1)

    def test_dispatch_email_rejects_resend_sandbox_and_falls_back_to_agentmail(self) -> None:
        calls: list[str] = []

        def transport(url: str, method: str, headers, body: bytes | None, timeout: float) -> tuple[int, str]:
            calls.append(url)
            if "api.agentmail.to" in url:
                return 200, json.dumps({"message_id": "<am_001@email.amazonses.com>", "thread_id": "thr_99"})
            return 500, "unexpected_resend_call"

        res = dispatch_verified_email(
            to_email="broker@example.com",
            subject="1313(j)(2) Matching Packet",
            text_body="Verified drawback packet body.",
            idempotency_key="idem-test-sandbox-fallback",
            resend_from_email="onboarding@resend.dev",
            resend_api_key="re_unit_test_dummy_key_000002",
            agentmail_api_key="am_unit_test_dummy_key_000002",
            transport=transport,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["rail"], "agentmail_clearing_desk")
        self.assertEqual(res["thread_id"], "thr_99")
        self.assertEqual(len(calls), 1)
        self.assertIn("api.agentmail.to/v0/inboxes/clearing-desk@agentmail.to/messages/send", calls[0])
        self.assertEqual(res["escalation_attempts"][0]["reason"], "sender_rejected_sandbox_or_invalid_domain")
        self.assertTrue(res["escalation_attempts"][1]["ok"])

    def test_dispatch_email_fails_closed_honestly_with_g38_when_all_rails_fail(self) -> None:
        def failing_transport(url: str, method: str, headers, body: bytes | None, timeout: float) -> tuple[int, str]:
            return (
                403,
                "err token=re_SuperSecretToken1234567890 am=am_us_secret_with_underscores-123456 "
                "creem=creem_live_under_score_987654321 Authorization: Bearer bearer-secret-val-999 "
                "X-Admin-Token: admin-secret-val-777 x-api-key=apikey-secret-val-888",
            )

        res = dispatch_verified_email(
            to_email="cfo@importer.example",
            subject="Drawback Audit",
            text_body="Audit details.",
            idempotency_key="idem-test-fail-closed",
            resend_api_key="re_UnitTestDummyKey00000003",
            agentmail_api_key="am_us_unit_test_dummy_key_000003",
            transport=failing_transport,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["blocked_by_hard_gate"], "G-38")
        self.assertEqual(len(res["escalation_attempts"]), 2)
        serialized = json.dumps(res)
        for leaked in (
            "re_SuperSecretToken1234567890",
            "am_us_secret_with_underscores-123456",
            "creem_live_under_score_987654321",
            "bearer-secret-val-999",
            "admin-secret-val-777",
            "apikey-secret-val-888",
        ):
            self.assertNotIn(leaked, serialized)
        self.assertIn("<REDACTED_SECRET>", serialized)

    def test_dispatch_email_reads_vault_readonly_in_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_db = Path(tmpdir) / "vault.db"
            with contextlib.closing(sqlite3.connect(str(vault_db))) as conn:
                conn.execute("CREATE TABLE accounts (domain TEXT, api_key TEXT)")
                conn.execute("INSERT INTO accounts VALUES ('resend.com', 're_vault_test_key_999999')")
                conn.commit()

            seen_auth: list[str] = []

            def transport(url: str, method: str, headers, body: bytes | None, timeout: float) -> tuple[int, str]:
                seen_auth.append(headers.get("Authorization", ""))
                return 200, json.dumps({"id": "resend_vault_msg_1"})

            old_env = os.environ.pop("RESEND_API_KEY", None)
            try:
                res = dispatch_verified_email(
                    to_email="customs@example.com",
                    subject="Vault Resolution Test",
                    text_body="Testing read-only vault resolution.",
                    idempotency_key="idem-vault-test",
                    vault_path=vault_db,
                    agentmail_api_key="",
                    transport=transport,
                )
            finally:
                if old_env is not None:
                    os.environ["RESEND_API_KEY"] = old_env

            self.assertTrue(res["ok"], res)
            self.assertEqual(seen_auth, ["Bearer re_vault_test_key_999999"])
            self.assertNotIn("re_vault_test_key_999999", json.dumps(res))

    def test_register_public_exchange_route_payload_and_validation(self) -> None:
        captured: list[tuple[str, str, dict[str, str], dict[str, object]]] = []

        def transport(url: str, method: str, headers, body: bytes | None, timeout: float) -> tuple[int, str]:
            captured.append((url, method, dict(headers), json.loads(body.decode("utf-8")) if body else {}))
            return 200, json.dumps({"ok": True, "slug": "tariff", "public_url": "https://tariff.fastmesh.dev"})

        res = register_public_exchange_route(
            slug="tariff",
            upstream_port=18896,
            gateway_url="http://127.0.0.1:8700",
            admin_token="unit-admin-token-xyz",
            transport=transport,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["public_url"], PUBLIC_EXCHANGE_DEFAULT_URL)
        self.assertEqual(captured[0][0], "http://127.0.0.1:8700/v1/routes/register")
        self.assertEqual(captured[0][2]["X-Admin-Token"], "unit-admin-token-xyz")
        self.assertEqual(captured[0][3]["upstream_port"], 18896)
        self.assertEqual(captured[0][3]["public_subdomain"], "tariff.fastmesh.dev")
        self.assertNotIn("unit-admin-token-xyz", json.dumps(res))

        bad = register_public_exchange_route(slug="INVALID SLUG!", admin_token="tok", transport=transport)
        self.assertFalse(bad["ok"])
        missing_tok = register_public_exchange_route(slug="tariff", admin_token="", transport=transport)
        self.assertFalse(missing_tok["ok"])
        self.assertEqual(missing_tok["error"], "missing_gateway_admin_token")

    def test_creem_checkout_session_static_and_live_mode(self) -> None:
        static_res = create_creem_checkout_session("drawback_recovery_pack", create_live_session=False)
        self.assertTrue(static_res["ok"])
        self.assertEqual(static_res["product_id"], "prod_1AySzLcSS153wW0AF8tqIN")
        self.assertEqual(static_res["checkout_url"], "https://www.creem.io/product/prod_1AySzLcSS153wW0AF8tqIN")

        def transport(url: str, method: str, headers, body: bytes | None, timeout: float) -> tuple[int, str]:
            self.assertEqual(url, "https://api.creem.io/v1/checkouts")
            self.assertEqual(headers["x-api-key"], "creem_live_unit_test_0001")
            return 200, json.dumps({"id": "ch_live_999", "checkout_url": "https://www.creem.io/checkout/ch_live_999"})

        live_res = create_creem_checkout_session(
            "ftz_syndicate_monopsony",
            request_id="req_ftz_001",
            customer_email="vp.trade@example.com",
            metadata={"hts8": "85076000"},
            create_live_session=True,
            creem_api_key="creem_live_unit_test_0001",
            transport=transport,
        )
        self.assertTrue(live_res["ok"])
        self.assertEqual(live_res["session_mode"], "creem_live_checkout_session")
        self.assertEqual(live_res["checkout_url"], "https://www.creem.io/checkout/ch_live_999")
        self.assertNotIn("creem_live_unit_test_0001", json.dumps(live_res))

        bad = create_creem_checkout_session("nonexistent_offer")
        self.assertFalse(bad["ok"])

    def test_catalog_probe_and_audit_evidence_contain_zero_raw_secrets(self) -> None:
        catalog = get_clearing_catalog()
        self.assertTrue(catalog["ok"])
        self.assertGreaterEqual(len(catalog["clearing_offers"]["creem_products"]), 6)
        self.assertEqual(len(catalog["clearing_offers"]["x402_cards"]), 2)
        self.assertIsNone(_SECRET_LEAK_RE.search(json.dumps(catalog)))

        with tempfile.TemporaryDirectory() as tmpdir:
            status = probe_clearing_rails_status(
                vault_path=Path(tmpdir) / "missing_vault.db",
                agentmail_key_file=Path(tmpdir) / "missing_am_key",
            )
            self.assertTrue(status["ok"])
            self.assertFalse(status["public_https_rail"]["modifies_caddy_or_singbox"])
            self.assertIsNone(_SECRET_LEAK_RE.search(json.dumps(status)))

        audit_file = Path(__file__).resolve().parent.parent / "evidence" / "rails_audit.json"
        self.assertTrue(audit_file.is_file(), f"Missing {audit_file}")
        audit_text = audit_file.read_text(encoding="utf-8")
        audit_data = json.loads(audit_text)
        self.assertEqual(audit_data["sanitization_guarantee"], "zero_raw_tokens_or_secrets_included")
        self.assertIsNone(_SECRET_LEAK_RE.search(audit_text))
        self.assertEqual(audit_data["public_https_rail"]["recommended_public_url"], PUBLIC_EXCHANGE_DEFAULT_URL)

    @unittest.skipUnless(os.environ.get("LIVE_TARIFF_TESTS") == "1", "Set LIVE_TARIFF_TESTS=1 for live HTTPS rail checks")
    def test_live_bazaar_x402_and_creem_urls_http_200(self) -> None:
        import time

        def _fetch_with_tls_retry(url: str) -> tuple[int, bytes]:
            last_exc: Exception | None = None
            for attempt in range(3):
                try:
                    with urlopen(Request(url, headers={"User-Agent": "STF-Test/3.0"}), timeout=15) as resp:
                        return int(resp.status), resp.read()
                except Exception as exc:
                    last_exc = exc
                    if attempt < 2:
                        time.sleep(0.4 * (attempt + 1))
            assert last_exc is not None
            raise last_exc

        status, raw = _fetch_with_tls_retry("https://bazaar.fastmesh.dev/x402/info")
        self.assertEqual(status, 200)
        info = json.loads(raw.decode("utf-8"))
        self.assertTrue(info.get("ok"))
        self.assertEqual(info.get("payTo"), BASE_USDC_PAY_TO)

        for offer in LIVE_CLEARING_OFFERS["creem_products"].values():
            st, _ = _fetch_with_tls_retry(offer["checkout_url"])
            self.assertEqual(st, 200, offer["checkout_url"])


if __name__ == "__main__":
    unittest.main()
