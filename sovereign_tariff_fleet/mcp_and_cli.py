"""Zero-dependency Stdio JSON-RPC 2.0 MCP Server & CLI for Sovereign Tariff Fleet."""

from __future__ import annotations

import argparse
from fractions import Fraction
import json
import sys
from typing import Any

from .dossier_and_clearing import run_live_tariff_xray
from .live_feeds import (
    fetch_eu_ted_tenders,
    fetch_federal_register,
    fetch_sam_gov_rfi_opportunities,
    fetch_sec_edgar_tariff_filers,
    fetch_usitc_hts,
)
from .models import (
    BOMComponent,
    DrawbackExportLot,
    DrawbackImportLot,
    OriginSplitScenario,
    to_fraction,
)
from .z3_core import (
    evaluate_loper_bright_and_corridor,
    invert_tariff_tree,
    prove_drawback_match_and_optimize,
    solve_taa_rfi_arbitrage,
)

MCP_INSTRUCTIONS = (
    "Sovereign Tariff, Duty Drawback (19 U.S.C. 1313(j)(2)) & TAA Procurement Arbitrage MCP. "
    "Use `tariff_xray` for instant live USITC HTS + SEC EDGAR + SAM.gov/EU TED arbitrage analysis, "
    "`drawback_substitution_prove` for Z3 statutory drawback matching, `tariff_tree_invert` for BOM/FTZ/WTO-Art8 decoupling, "
    "and `rfi_taa_capture_scan` for live TAA pre-solicitation GovCon RFI spec capture."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "tariff_xray",
        "description": "Live end-to-end 4-stage X-Ray across USITC HTS/Ch.99, SEC EDGAR 301/drawback filers, SAM.gov RFIs, EU TED tenders, and Z3 recovery proofs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hts_or_keyword": {"type": "string", "default": "8504.40"},
                "sam_query": {"type": "string", "default": "inverter OR sensor OR router"},
            },
        },
    },
    {
        "name": "drawback_substitution_prove",
        "description": "Verify and optimize 19 U.S.C. 1313(j)(2) 8-digit HTS substitution drawback claims under 19 CFR 190.3/190.32/190.33.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "imports": {"type": "array"},
                "exports": {"type": "array"},
                "contingency_fee_bps": {"type": "integer", "default": 2500},
            },
            "required": ["imports", "exports"],
        },
    },
    {
        "name": "tariff_tree_invert",
        "description": "Z3 solver over BOM origin shifts, US FTZ 19 CFR 146.65 inverted tariffs (Sec.301 PF guarded), and WTO Art. 8(1)(c) hardware-AI value decoupling.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sku_id": {"type": "string"},
                "finished_hts_code": {"type": "string"},
                "finished_mfn_rate": {"type": "string"},
                "finished_sec301_rate_if_cn": {"type": "string", "default": "25%"},
                "total_retail_or_b2b_price_usd": {"type": "number"},
                "components": {"type": "array"},
                "local_substance_kwh_monthly": {"type": "integer", "default": 5000},
                "local_substance_ftes": {"type": "integer", "default": 8},
                "hardware_standalone_base_utility": {"type": "boolean", "default": True},
                "post_import_ai_optional": {"type": "boolean", "default": True},
                "software_not_condition_of_sale": {"type": "boolean", "default": True},
                "post_import_intelligence_value_usd": {"type": "number", "default": 0},
            },
            "required": ["finished_hts_code", "total_retail_or_b2b_price_usd", "components"],
        },
    },
    {
        "name": "rfi_taa_capture_scan",
        "description": "Live SAM.gov Sources Sought / EU TED scanner paired with 48 CFR 25.4 TAA Z3 verification and pre-solicitation RFI spec-capture matrix.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": "sensor OR router OR hardware"},
                "proposed_origin_iso2": {"type": "string", "default": "MX"},
            },
        },
    },
]


def handle_tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "tariff_xray":
        return run_live_tariff_xray(
            hts_or_keyword=str(args.get("hts_or_keyword") or "8504.40"),
            sam_query=str(args.get("sam_query") or "inverter OR sensor OR router"),
            compose_bazaar=bool(args.get("compose_bazaar", False)),
        )
    if name == "drawback_substitution_prove":
        imps = [
            DrawbackImportLot(
                lot_id=str(i["lot_id"]),
                importer_name=str(i.get("importer_name", "Importer")),
                hts_code=str(i["hts_code"]),
                import_date=str(i["import_date"]),
                qty_units=int(i["qty_units"]),
                unit_value_usd=to_fraction(i.get("unit_value_usd", 0)),
                mfn_duty_paid_usd=to_fraction(i.get("mfn_duty_paid_usd", 0)),
                sec301_duty_paid_usd=to_fraction(i.get("sec301_duty_paid_usd", 0)),
                ad_cvd_paid_usd=to_fraction(i.get("ad_cvd_paid_usd", 0)),
                sec232_paid_usd=to_fraction(i.get("sec232_paid_usd", 0)),
                mpf_hmt_paid_usd=to_fraction(i.get("mpf_hmt_paid_usd", 0)),
                origin_iso2=str(i.get("origin_iso2", "CN")),
            )
            for i in args["imports"]
        ]
        exps = [
            DrawbackExportLot(
                lot_id=str(e["lot_id"]),
                exporter_name=str(e.get("exporter_name", "Exporter")),
                hts_code=str(e["hts_code"]),
                export_date=str(e["export_date"]),
                qty_units=int(e["qty_units"]),
                hypothetical_import_duty_per_unit_usd=to_fraction(e["hypothetical_import_duty_per_unit_usd"]),
                unused_in_us=bool(e.get("unused_in_us", True)),
                same_party_as_importer=bool(e.get("same_party_as_importer", False)),
                documented_possession_transfer_chain=bool(e.get("documented_possession_transfer_chain", False)),
                waiver_19cfr_190_82_signed=bool(e.get("waiver_19cfr_190_82_signed", False)),
                destination_iso2=str(e.get("destination_iso2", "CA")),
            )
            for e in args["exports"]
        ]
        return prove_drawback_match_and_optimize(
            imps, exps, contingency_fee_bps=int(args.get("contingency_fee_bps", 2500))
        )
    if name == "tariff_tree_invert":
        comps = tuple(
            BOMComponent(
                part_id=str(c.get("part_id", "PART")),
                description=str(c.get("description", "")),
                origin_iso2=str(c.get("origin_iso2", "CN")),
                hts_code=str(c.get("hts_code", args["finished_hts_code"])),
                unit_cost_usd=to_fraction(c["unit_cost_usd"]),
                base_mfn_rate=to_fraction(c.get("base_mfn_rate", "0%")),
                sec301_rate=to_fraction(c.get("sec301_rate", "0%")),
                ad_cvd_rate=to_fraction(c.get("ad_cvd_rate", "0%")),
                sec232_rate=to_fraction(c.get("sec232_rate", "0%")),
                undergoes_tariff_shift=bool(c.get("undergoes_tariff_shift", True)),
            )
            for c in args["components"]
        )
        sc = OriginSplitScenario(
            sku_id=str(args.get("sku_id", "SKU-1")),
            product_name=str(args.get("product_name", "Hardware SKU")),
            destination_iso2=str(args.get("destination_iso2", "US")),
            finished_hts_code=str(args["finished_hts_code"]),
            finished_mfn_rate=to_fraction(args.get("finished_mfn_rate", "0%")),
            finished_sec301_rate_if_cn=to_fraction(args.get("finished_sec301_rate_if_cn", "25%")),
            total_retail_or_b2b_price_usd=to_fraction(args["total_retail_or_b2b_price_usd"]),
            components=comps,
            local_assembly_value_add_usd=to_fraction(args.get("local_assembly_value_add_usd", 0)),
            local_substance_kwh_monthly=int(args.get("local_substance_kwh_monthly", 5000)),
            local_substance_ftes=int(args.get("local_substance_ftes", 8)),
            hardware_standalone_base_utility=bool(args.get("hardware_standalone_base_utility", True)),
            post_import_ai_optional=bool(args.get("post_import_ai_optional", True)),
            software_not_condition_of_sale=bool(args.get("software_not_condition_of_sale", True)),
            post_import_intelligence_value_usd=to_fraction(args.get("post_import_intelligence_value_usd", 0)),
        )
        return invert_tariff_tree(sc)
    if name == "rfi_taa_capture_scan":
        sam = fetch_sam_gov_rfi_opportunities(query=str(args.get("query") or "sensor OR router OR hardware"))
        ted = fetch_eu_ted_tenders(limit=4)
        opps = list(sam.get("opportunities") or []) + list(ted.get("opportunities") or [])
        return solve_taa_rfi_arbitrage(
            opps,
            proposed_origin_iso2=str(args.get("proposed_origin_iso2") or "MX"),
        )
    raise ValueError(f"Unknown tool: {name}")


def serve_stdio_mcp() -> int:
    """Serve JSON-RPC 2.0 MCP over stdin/stdout with zero external dependencies."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        req_id = msg.get("id")
        method = msg.get("method")
        if method == "notifications/initialized":
            continue
        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "sovereign-tariff-fleet", "version": "1.0.0"},
                    "instructions": MCP_INSTRUCTIONS,
                },
            }
        elif method == "tools/list":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        elif method == "tools/call":
            params = msg.get("params") or {}
            tname = str(params.get("name") or "")
            targs = params.get("arguments") or {}
            try:
                res = handle_tool_call(tname, targs)
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]},
                }
            except Exception as exc:
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]},
                }
        else:
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


def xray_cli() -> int:
    ap = argparse.ArgumentParser(description="Instant Sovereign Tariff & Drawback X-Ray CLI")
    ap.add_argument("query", nargs="?", default="8504.40")
    ap.add_argument("--sam-query", default="inverter OR sensor OR router")
    args = ap.parse_args()
    print(json.dumps(run_live_tariff_xray(hts_or_keyword=args.query, sam_query=args.sam_query), indent=2, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Sovereign Tariff Fleet MCP & CLI")
    ap.add_argument("--mcp-stdio", action="store_true", help="Run JSON-RPC 2.0 stdio MCP server")
    ap.add_argument("--xray", default="", help="Run live 4-stage tariff X-Ray for HTS/keyword")
    ap.add_argument("--hts", default="", help="Quick live USITC HTS lookup")
    ap.add_argument("--sec-bleed", action="store_true", help="Scan SEC EDGAR Section 301 & drawback filers")
    ap.add_argument("--sam-rfi", default="", help="Scan active SAM.gov RFI/Sources Sought")
    ap.add_argument("--fedreg", default="", help="Scan Federal Register notices")
    args = ap.parse_args()

    if args.mcp_stdio:
        return serve_stdio_mcp()
    if args.xray:
        print(json.dumps(run_live_tariff_xray(hts_or_keyword=args.xray), indent=2, ensure_ascii=False))
        return 0
    if args.hts:
        print(json.dumps(fetch_usitc_hts(args.hts), indent=2, ensure_ascii=False))
        return 0
    if args.sec_bleed:
        print(json.dumps(fetch_sec_edgar_tariff_filers(), indent=2, ensure_ascii=False))
        return 0
    if args.sam_rfi:
        res = fetch_sam_gov_rfi_opportunities(query=args.sam_rfi)
        res["opportunities"] = [o.__dict__ for o in res.get("opportunities", [])]
        print(json.dumps(res, indent=2, ensure_ascii=False, default=str))
        return 0
    if args.fedreg:
        print(json.dumps(fetch_federal_register(args.fedreg), indent=2, ensure_ascii=False))
        return 0
    return serve_stdio_mcp()


if __name__ == "__main__":
    raise SystemExit(main())
