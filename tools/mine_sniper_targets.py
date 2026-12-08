#!/usr/bin/env python3
"""Private capsule: mine real verified 1v1 sniper targets from official APIs / live exchange.
Extracts CBP licensed brokers with emails, SEC EDGAR tariff-bleed filers, SAM.gov CO + SDVOSB primes,
and US FTZ Board Grantees with emails. Zero synthetic numbers; saves packet to empire_bus/packets/.
Run `--help` for usage.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sovereign_tariff_fleet.drawback_exchange import (
    fetch_cbp_licensed_brokers,
    fetch_hts_bilateral_liquidity,
    scan_sec_drawback_leaderboard,
)
from sovereign_tariff_fleet.ftz_syndicate import fetch_us_ftz_grantee_directory, fetch_us_ftz_zone_detail
from sovereign_tariff_fleet.govcon_spec_capture import run_govcon_rfi_capture_pipeline

PACKETS_DIR = REPO_ROOT / "empire_bus" / "packets"


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Mine verified 1v1 sniper targets across all 4 blades.")
    ap.add_argument("--track", required=True, choices=["cbp_brokers", "sec_filers", "govcon_primes", "ftz_grantees", "hts_liquidity"])
    ap.add_argument("--hts", default="8507.60.00", help="HTS8 code for hts_liquidity")
    ap.add_argument("--query", default="inverter", help="Search query for govcon_primes / cbp_brokers")
    ap.add_argument("--state", default="", help="US state filter (e.g. TX, CA, OH)")
    ap.add_argument("--limit", type=int, default=15, help="Max results")
    ap.add_argument("--save-id", default="", help="Optional packet id to save under empire_bus/packets/<id>.json")
    args = ap.parse_args(argv)

    if args.track == "cbp_brokers":
        res = fetch_cbp_licensed_brokers(state=args.state or None, require_email=True, limit=args.limit)
    elif args.track == "sec_filers":
        res = scan_sec_drawback_leaderboard(limit=args.limit, enrich_xbrl_count=min(args.limit, 25), fetch_excerpts_count=min(args.limit, 10))
    elif args.track == "hts_liquidity":
        res = fetch_hts_bilateral_liquidity(args.hts, include_usitc=True)
    elif args.track == "govcon_primes":
        res = run_govcon_rfi_capture_pipeline(query=args.query, max_packets=min(args.limit, 5), include_eu_ted=False, download_attachments=True)
    else:
        zones_res = fetch_us_ftz_grantee_directory(state=args.state, limit=args.limit)
        enriched = []
        for z in (zones_res.get("zones") or [])[: min(args.limit, 8)]:
            oid = z.get("ofis_id")
            if oid:
                try:
                    det = fetch_us_ftz_zone_detail(str(oid))
                    enriched.append({**z, "detail": det})
                except Exception:
                    enriched.append(z)
        res = {"ok": True, "total_active_zones": zones_res.get("total_active_zones"), "enriched_zones": enriched}

    if args.save_id:
        PACKETS_DIR.mkdir(parents=True, exist_ok=True)
        packet = {
            "id": args.save_id,
            "from": "tools/mine_sniper_targets.py",
            "kind": f"sniper_{args.track}",
            "ev_usd": None,
            "expires_at": "2026-12-12T06:30:00Z",
            "live_url": "https://tariff.fastmesh.dev",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "payload": res,
        }
        out_path = PACKETS_DIR / f"{args.save_id}.json"
        out_path.write_text(json.dumps(packet, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps({"ok": True, "saved_packet": str(out_path), "track": args.track}, indent=2))
        return 0

    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
