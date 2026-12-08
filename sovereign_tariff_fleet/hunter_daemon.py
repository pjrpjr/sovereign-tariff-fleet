"""24x7 Autonomous Uncastrated 4-Blade Tariff, Drawback, RFI & Corridor Hunting Daemon (v3.0, RackNerd systemd)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import threading
import time
from typing import Any

from .dossier_and_clearing import (
    dispatch_verified_dossier_via_resend,
    run_live_tariff_xray,
    write_prospect_dossier_md,
)
from .exchange_server import (
    DEFAULT_BIND_HOST,
    DEFAULT_BIND_PORT,
    DEFAULT_STATE_DIR,
    ExchangeHTTPHandler,
    create_exchange_server,
)
from .mcp_and_cli import SERVER_VERSION
from .outreach_and_clearing import (
    PUBLIC_EXCHANGE_DEFAULT_URL,
    register_public_exchange_route,
)
from .z3_core import HAS_Z3

_STOP = threading.Event()
TRACKED_HTS_TARGETS: tuple[str, ...] = ("8507.60", "8541.43", "8708.29", "8471.50", "8504.40", "8517.62")

# Backward-compatible HTTP handler alias for existing tests & integrations
_FleetHTTPHandler = ExchangeHTTPHandler


def run_hunting_cycle(
    state_dir: Path = DEFAULT_STATE_DIR,
    *,
    hts_override: str = "",
    compose_bazaar: bool = False,
    dispatch_to_email: str = "",
) -> dict[str, Any]:
    t0 = time.monotonic()
    state_dir.mkdir(parents=True, exist_ok=True)
    dossiers_dir = state_dir / "dossiers"
    dossiers_dir.mkdir(parents=True, exist_ok=True)

    target_idx = int(time.time() // 1800) % len(TRACKED_HTS_TARGETS)
    hts = hts_override.strip() or TRACKED_HTS_TARGETS[target_idx]
    packet = run_live_tariff_xray(hts_or_keyword=hts, compose_bazaar=compose_bazaar)

    hts_slug = re.sub(r"[^A-Za-z0-9_-]", "_", hts.replace(".", "")).strip("_")[:48] or "hts"
    dossier_path = dossiers_dir / f"dossier_{hts_slug}.md"
    write_prospect_dossier_md(packet, dossier_path)

    outreach_result: dict[str, Any] | None = None
    if dispatch_to_email.strip():
        outreach_result = dispatch_verified_dossier_via_resend(
            to_email=dispatch_to_email.strip(),
            subject=f"Statutory Tariff & Drawback Audit Brief ({packet.get('resolved_hts8') or hts})",
            markdown_body=dossier_path.read_text(encoding="utf-8"),
            idempotency_key=f"dossier_{packet.get('packet_sha256', '')[:24]}",
        )

    s1 = packet.get("stage1_drawback", {})
    s2 = packet.get("stage2_origin_inversion", {})
    status = {
        "ok": True,
        "version": SERVER_VERSION,
        "schema_version": "sovereign-tariff-xray/3.0",
        "service": "crossborder-tariff-sovereignty-fleet",
        "public_url": PUBLIC_EXCHANGE_DEFAULT_URL,
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cycle_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "active_hts_target": hts,
        "resolved_hts8": packet.get("resolved_hts8"),
        "live_sources_status": packet.get("live_sources_status"),
        "stage1_mode": s1.get("mode"),
        "stage1_mfn_rate_pct": s1.get("live_general_mfn_rate_pct"),
        "stage1_ch99_max_add_pct": s1.get("live_observed_ch99_max_add_pct"),
        "stage1_recoverable_usd": s1.get("total_recoverable_refund_usd"),
        "stage2_mode": s2.get("mode"),
        "stage2_best_route": s2.get("best_lawful_route", {}),
        "stage3_rfi_count": packet.get("stage3_rfi_taa_arbitrage", {}).get("rfi_spec_capture_count", 0),
        "stage4_sec_targets_count": packet.get("stage4_loper_bright_corridor", {}).get("sec_edgar_bleed_targets_count", 0),
        "outreach_dispatch": outreach_result,
        "latest_packet_sha256": packet.get("packet_sha256"),
        "latest_dossier_path": str(dossier_path),
    }

    for fname, obj in (("daemon_status.json", status), ("latest_radar_packet.json", packet)):
        dst = state_dir / fname
        tmp = dst.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
        tmp.replace(dst)
    return status


def main() -> int:
    ap = argparse.ArgumentParser(description="Sovereign Tariff Fleet 24x7 Hunting Daemon & Unified 4-Blade Exchange v3.0")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--hts", default="", help="Optional single HTS override for --once verification")
    ap.add_argument("--interval-sec", type=int, default=1800)
    ap.add_argument(
        "--host",
        default=os.environ.get("TARIFF_FLEET_HOST", DEFAULT_BIND_HOST),
        help="Bind host (default 0.0.0.0 behind FastMesh wildcard TLS gateway)",
    )
    ap.add_argument("--port", type=int, default=int(os.environ.get("TARIFF_FLEET_PORT", str(DEFAULT_BIND_PORT))))
    ap.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    ap.add_argument("--public-url", default=os.environ.get("TARIFF_FLEET_PUBLIC_URL", PUBLIC_EXCHANGE_DEFAULT_URL))
    ap.add_argument("--compose-bazaar", action="store_true")
    ap.add_argument("--register-public-route", action="store_true", help="Register https://tariff.fastmesh.dev via FastMesh Gateway")
    ap.add_argument("--dispatch-dossier-to", default="", help="Optional recipient email (live Resend tariff@fastmesh.dev -> AgentMail)")
    args = ap.parse_args()
    sdir = Path(args.state_dir).expanduser().resolve()

    if args.once:
        print(
            json.dumps(
                run_hunting_cycle(
                    sdir,
                    hts_override=args.hts,
                    compose_bazaar=args.compose_bazaar,
                    dispatch_to_email=args.dispatch_dossier_to,
                ),
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: _STOP.set())

    if args.register_public_route:
        try:
            register_public_exchange_route(slug="tariff", upstream_port=args.port)
        except Exception:
            pass

    srv = create_exchange_server(
        host=args.host,
        port=args.port,
        state_dir=sdir,
        public_url=args.public_url,
        warm_cache=True,
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    while not _STOP.is_set():
        try:
            run_hunting_cycle(
                sdir,
                compose_bazaar=args.compose_bazaar,
                dispatch_to_email=args.dispatch_dossier_to,
            )
        except Exception as exc:
            err_file = sdir / "daemon_status.json"
            err_file.write_text(json.dumps({"ok": False, "error": str(exc)[:240]}) + "\n", encoding="utf-8")
        _STOP.wait(max(60, args.interval_sec))
    srv.shutdown()
    srv.server_close()
    return 0


__all__ = [
    "DEFAULT_STATE_DIR",
    "TRACKED_HTS_TARGETS",
    "_FleetHTTPHandler",
    "main",
    "run_hunting_cycle",
]

if __name__ == "__main__":
    raise SystemExit(main())
