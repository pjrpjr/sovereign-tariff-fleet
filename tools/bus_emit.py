#!/usr/bin/env python3
"""Private capsule: write a thin-header payload packet to empire_bus/packets/ and print a 1-line doorbell.
Enforces empire-fractal-host thin routing header {id, from, kind, ev_usd, expires_at, live_url, payload}
with completely free JSON payload from stdin or --payload-file. Run `--help` for usage.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import List

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKETS_DIR = REPO_ROOT / "empire_bus" / "packets"


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Write thin-header empire bus packet and emit 1-line doorbell.")
    ap.add_argument("--id", required=True, help="Unique packet ID (filename stem)")
    ap.add_argument("--from-peer", required=True, help="Sender peer role name")
    ap.add_argument("--kind", required=True, help="Packet kind (e.g. sec_sniper_pack, sdvosb_rfi_pack, oss_pr_target)")
    ap.add_argument("--ev-usd", type=float, default=None, help="Optional verified EV USD (omit if unknown)")
    ap.add_argument("--expires-at", default="2026-12-12T06:30:00Z", help="ISO8601 expiry")
    ap.add_argument("--live-url", default="https://tariff.fastmesh.dev", help="Relevant live URL")
    ap.add_argument("--payload-file", default="", help="JSON file to embed as payload (else read stdin)")
    args = ap.parse_args(argv)

    raw = Path(args.payload_file).read_text(encoding="utf-8") if args.payload_file else sys.stdin.read()
    payload = json.loads(raw) if raw.strip() else {}

    PACKETS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = PACKETS_DIR / f"{args.id}.json"
    packet = {
        "id": args.id,
        "from": args.from_peer,
        "kind": args.kind,
        "ev_usd": args.ev_usd,
        "expires_at": args.expires_at,
        "live_url": args.live_url,
        "written_at_utc": datetime.now(timezone.utc).isoformat(),
        "payload": payload,
    }
    out_path.write_text(json.dumps(packet, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    doorbell = f"[BUS:{args.kind}] id={args.id} from={args.from_peer} file={out_path} live={args.live_url}"
    print(json.dumps({"ok": True, "path": str(out_path), "doorbell": doorbell}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
