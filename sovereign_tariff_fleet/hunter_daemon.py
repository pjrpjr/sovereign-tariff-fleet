"""24x7 Autonomous Tariff, Drawback, RFI & Corridor Hunting Daemon (RackNerd systemd)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import signal
import threading
import time
from typing import Any

from .dossier_and_clearing import run_live_tariff_xray, write_prospect_dossier_md
from .mcp_and_cli import TOOLS, handle_tool_call

_STOP = threading.Event()
DEFAULT_STATE_DIR = Path.home() / ".sovereign-tariff-fleet"

TRACKED_HTS_TARGETS: tuple[str, ...] = ("8504.40", "8541.43", "8471.50", "8517.62")


def run_hunting_cycle(state_dir: Path = DEFAULT_STATE_DIR, *, compose_bazaar: bool = False) -> dict[str, Any]:
    t0 = time.monotonic()
    state_dir.mkdir(parents=True, exist_ok=True)
    dossiers_dir = state_dir / "dossiers"
    dossiers_dir.mkdir(parents=True, exist_ok=True)

    target_idx = int(time.time() // 1800) % len(TRACKED_HTS_TARGETS)
    hts = TRACKED_HTS_TARGETS[target_idx]
    packet = run_live_tariff_xray(hts_or_keyword=hts, compose_bazaar=compose_bazaar)

    dossier_path = dossiers_dir / f"dossier_{hts.replace('.', '')}.md"
    write_prospect_dossier_md(packet, dossier_path)

    status = {
        "ok": True,
        "service": "crossborder-tariff-sovereignty-fleet",
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cycle_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "active_hts_target": hts,
        "live_sources_status": packet.get("live_sources_status"),
        "stage1_recoverable_usd": packet.get("stage1_drawback", {}).get("total_recoverable_refund_usd", 0.0),
        "stage2_best_route": packet.get("stage2_origin_inversion", {}).get("best_lawful_route", {}),
        "stage3_rfi_count": packet.get("stage3_rfi_taa_arbitrage", {}).get("rfi_spec_capture_count", 0),
        "stage4_sec_targets_count": packet.get("stage4_loper_bright_corridor", {}).get("sec_edgar_bleed_targets_count", 0),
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
            self._send_json(200, json.loads(fp.read_text(encoding="utf-8")))
        else:
            self._send_json(200, {"ok": False, "status": "initializing"})

    def do_POST(self) -> None:
        if self.path.rstrip("/") != "/mcp":
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        ln = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(ln) if ln > 0 else b"{}"
        msg = json.loads(raw.decode("utf-8"))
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
                        "serverInfo": {"name": "sovereign-tariff-fleet", "version": "1.0.0"},
                    },
                },
            )
        elif method == "tools/list":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = msg.get("params") or {}
            res = handle_tool_call(str(params.get("name") or ""), params.get("arguments") or {})
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]},
                },
            )
        else:
            self._send_json(404, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "not_found"}})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval-sec", type=int, default=1800)
    ap.add_argument("--port", type=int, default=18896)
    ap.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    ap.add_argument("--compose-bazaar", action="store_true")
    args = ap.parse_args()
    sdir = Path(args.state_dir).expanduser().resolve()

    if args.once:
        print(json.dumps(run_hunting_cycle(sdir, compose_bazaar=args.compose_bazaar), indent=2, ensure_ascii=False))
        return 0

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: _STOP.set())

    _FleetHTTPHandler.state_dir = sdir
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), _FleetHTTPHandler)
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
