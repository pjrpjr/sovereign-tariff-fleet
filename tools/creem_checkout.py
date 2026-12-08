#!/usr/bin/env python3
"""Private capsule: retrieve verified live Creem checkout & Base USDC x402 clearing links.
Supports creating a live dynamic Creem checkout session (--create-live) or printing verified offers.
Never echoes raw API keys. Run `--help` for usage.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import List

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sovereign_tariff_fleet.outreach_and_clearing import (
    create_creem_checkout_session,
    get_clearing_catalog,
)


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Live Creem & Base USDC x402 clearing links capsule.")
    ap.add_argument("--offer", default="", help="Specific offer_key (omit to print full catalog)")
    ap.add_argument("--create-live", action="store_true", help="Create a live Creem /v1/checkouts session URL")
    ap.add_argument("--request-id", default="", help="Optional correlation request_id")
    args = ap.parse_args(argv)

    if not args.offer:
        print(json.dumps(get_clearing_catalog(), indent=2, ensure_ascii=False))
        return 0

    res = create_creem_checkout_session(
        offer_key=args.offer,
        create_live_session=bool(args.create_live),
        request_id=args.request_id,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
