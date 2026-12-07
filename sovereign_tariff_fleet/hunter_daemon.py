"""24x7 Autonomous Uncastrated Tariff, Drawback, RFI & Corridor Hunting Daemon (v2.0, RackNerd systemd)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
from .mcp_and_cli import TOOLS, handle_tool_call
from .z3_core import HAS_Z3

_STOP = threading.Event()
DEFAULT_STATE_DIR = Path.home() / ".sovereign-tariff-fleet"

TRACKED_HTS_TARGETS: tuple[str, ...] = ("8507.60", "8541.43", "8708.29", "8471.50", "8504.40", "8517.62")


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
        "schema_version": "sovereign-tariff-xray/2.0",
        "service": "crossborder-tariff-sovereignty-fleet",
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


class _FleetHTTPHandler(BaseHTTPRequestHandler):
    state_dir: Path = DEFAULT_STATE_DIR

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _send_json(self, code: int, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.startswith("/radar"):
            fp = self.state_dir / "latest_radar_packet.json"
        else:
            fp = self.state_dir / "daemon_status.json"
        if fp.is_file():
            try:
                self._send_json(200, json.loads(fp.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError) as exc:
                self._send_json(503, {"ok": False, "error": f"state_read_failed:{exc}"})
        else:
            self._send_json(200, {"ok": False, "status": "initializing"})

    def do_POST(self) -> None:
        if self.path.rstrip("/") != "/mcp":
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        try:
            ln = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid_content_length"}})
            return
        if ln < 0 or ln > 1_048_576:
            self._send_json(413, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "payload_too_large"}})
            return
        raw = self.rfile.read(ln) if ln > 0 else b"{}"
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse_error:{exc}"}})
            return
        if not isinstance(msg, dict):
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid_request"}})
            return
        req_id = msg.get("id")
        method = msg.get("method")
        if method == "initialize":
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "sovereign-tariff-fleet", "version": "2.1.0"},
                    },
                },
            )
        elif method == "tools/list":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            tname = str(params.get("name") or "")
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                res = handle_tool_call(tname, targs)
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]},
                    },
                )
            except Exception as exc:
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]},
                    },
                )
        else:
            self._send_json(404, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "not_found"}})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--hts", default="", help="Optional single HTS override for --once verification")
    ap.add_argument("--interval-sec", type=int, default=1800)
    ap.add_argument(
        "--host",
        default=os.environ.get("TARIFF_FLEET_HOST", "127.0.0.1"),
        help="Bind host (pass '0.0.0.0' behind TLS reverse proxy)",
    )
    ap.add_argument("--port", type=int, default=18896)
    ap.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    ap.add_argument("--compose-bazaar", action="store_true")
    ap.add_argument("--dispatch-dossier-to", default="", help="Optional verified recipient email (requires G-38 Resend domain)")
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

    _FleetHTTPHandler.state_dir = sdir
    srv = ThreadingHTTPServer((args.host, args.port), _FleetHTTPHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    while not _STOP.is_set():
        try:
            run_hunting_cycle(sdir, compose_bazaar=args.compose_bazaar)
        except Exception as exc:
            err_file = sdir / "daemon_status.json"
            err_file.write_text(json.dumps({"ok": False, "error": str(exc)[:240]}) + "\n", encoding="utf-8")
        _STOP.wait(max(60, args.interval_sec))
    srv.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
