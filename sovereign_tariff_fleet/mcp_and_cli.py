"""Zero-dependency Stdio JSON-RPC 2.0 MCP Server & CLI for Sovereign Tariff Fleet (v2.0)."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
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
    parse_optional_fraction,
    to_fraction,
)
from .z3_core import (
    invert_tariff_tree,
    prove_drawback_match_and_optimize,
    solve_taa_rfi_arbitrage,
)

MCP_INSTRUCTIONS = (
    "Sovereign Tariff, Duty Drawback (19 U.S.C. 1313(j)(2)) & TAA Procurement Arbitrage MCP v2.0. "
    "Uses real symbolic Z3 SMT/Optimize solvers with zero synthetic fallback numbers. "
    "Use `tariff_xray` for live USITC HTS/Ch.99 + SEC EDGAR XBRL + SAM.gov/USASpending/EU TED analysis, "
    "`drawback_substitution_prove` for Z3 statutory drawback matching on real CBP 7501 lots, "
    "`tariff_tree_invert` for joint Z3 BOM/FTZ/RVC/WTO-Art8 decoupling, "
    "and `rfi_taa_capture_scan` for live TAA pre-solicitation GovCon RFI spec capture."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "tariff_xray",
        "description": (
            "Live end-to-end 4-stage X-Ray across USITC HTS/Ch.99, SEC EDGAR XBRL 301/drawback filers, "
            "SAM.gov RFIs + USASpending NAICS history, EU TED v3 valued tenders, and real Z3 statutory solvers "
            "(accepts optional real CBP 7501 lots / BOM; emits None instead of synthetic fallback numbers when omitted)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "hts_or_keyword": {"type": "string", "default": "8507.60"},
                "sam_query": {"type": "string", "default": "inverter OR sensor OR router"},
                "proposed_origin_iso2": {"type": "string", "default": "MX"},
                "imports": {"type": "array"},
                "exports": {"type": "array"},
                "origin_scenario": {"type": "object"},
                "incumbent_unit_benchmark_usd": {"type": "number"},
                "landed_unit_cost_usd": {"type": "number"},
                "annual_imported_cogs_usd": {"type": "number"},
            },
        },
    },
    {
        "name": "drawback_substitution_prove",
        "description": "Verify and optimize 19 U.S.C. 1313(j)(2) 8-digit HTS substitution drawback claims via Z3 Optimize.",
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
        "description": "Joint Z3 Optimize solver over BOM origin shifts, coupled RVC x WTO Art. 8(1)(c) hardware-AI decoupling, and US FTZ 19 CFR 146.65.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sku_id": {"type": "string"},
                "finished_hts_code": {"type": "string"},
                "finished_mfn_rate": {"type": "string"},
                "finished_sec301_rate_if_cn": {"type": "string", "default": "25%"},
                "total_retail_or_b2b_price_usd": {"type": "number"},
                "components": {"type": "array"},
                "local_assembly_value_add_usd": {"type": "number", "default": 0},
                "local_substance_kwh_monthly": {"type": "integer", "default": 5000},
                "local_substance_ftes": {"type": "integer", "default": 8},
                "hardware_standalone_base_utility": {"type": "boolean", "default": True},
                "post_import_ai_optional": {"type": "boolean", "default": True},
                "software_not_condition_of_sale": {"type": "boolean", "default": True},
                "post_import_intelligence_value_usd": {"type": "number", "default": 0},
                "candidate_assembly_hubs": {"type": "array", "items": {"type": "string"}},
                "rvc_threshold_pct": {"type": "string", "default": "35%"},
                "usitc_special_fta_iso2": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["finished_hts_code", "total_retail_or_b2b_price_usd", "components"],
        },
    },
    {
        "name": "rfi_taa_capture_scan",
        "description": "Live SAM.gov + USASpending + EU TED v3 scanner paired with Z3 48 CFR 25.4 TAA & FAR-15 bid-cliff optimizer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": "sensor OR router OR hardware"},
                "proposed_origin_iso2": {"type": "string", "default": "MX"},
                "incumbent_benchmark_unit_usd": {"type": "number"},
                "our_landed_taa_unit_usd": {"type": "number"},
            },
        },
    },
]


def _parse_import_lots(raw_list: list[dict[str, Any]]) -> list[DrawbackImportLot]:
    return [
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
        for i in raw_list
    ]


def _parse_export_lots(raw_list: list[dict[str, Any]]) -> list[DrawbackExportLot]:
    return [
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
        for e in raw_list
    ]


def _parse_origin_scenario(args: dict[str, Any]) -> OriginSplitScenario:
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
            weight_kg=to_fraction(c.get("weight_kg", "0.5")),
            undergoes_tariff_shift=bool(c.get("undergoes_tariff_shift", True)),
        )
        for c in args["components"]
    )
    raw_hubs = args.get("candidate_assembly_hubs")
    hubs = (
        tuple(str(h).strip().upper() for h in raw_hubs if str(h).strip())
        if isinstance(raw_hubs, (list, tuple))
        else ("CN", "MX", "VN", "SG", "PL", "US_FTZ")
    )
    return OriginSplitScenario(
        sku_id=str(args.get("sku_id", "SKU-1")),
        product_name=str(args.get("product_name", "Hardware SKU")),
        destination_iso2=str(args.get("destination_iso2", "US")),
        finished_hts_code=str(args["finished_hts_code"]),
        finished_mfn_rate=to_fraction(args.get("finished_mfn_rate", "0%")),
        finished_sec301_rate_if_cn=to_fraction(args.get("finished_sec301_rate_if_cn", "25%")),
        total_retail_or_b2b_price_usd=to_fraction(args["total_retail_or_b2b_price_usd"]),
        components=comps,
        candidate_assembly_hubs=hubs,
        local_assembly_value_add_usd=to_fraction(args.get("local_assembly_value_add_usd", 0)),
        local_substance_kwh_monthly=int(args.get("local_substance_kwh_monthly", 5000)),
        local_substance_ftes=int(args.get("local_substance_ftes", 8)),
        hardware_standalone_base_utility=bool(args.get("hardware_standalone_base_utility", True)),
        post_import_ai_optional=bool(args.get("post_import_ai_optional", True)),
        software_not_condition_of_sale=bool(args.get("software_not_condition_of_sale", True)),
        post_import_intelligence_value_usd=to_fraction(args.get("post_import_intelligence_value_usd", 0)),
        ip_entity_iso2=str(args.get("ip_entity_iso2", "SG")),
        rvc_threshold_pct=to_fraction(args.get("rvc_threshold_pct", "35%")),
    )


def handle_tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "tariff_xray":
        imps = _parse_import_lots(args["imports"]) if args.get("imports") else None
        exps = _parse_export_lots(args["exports"]) if args.get("exports") else None
        sc = _parse_origin_scenario(args["origin_scenario"]) if isinstance(args.get("origin_scenario"), dict) else None
        return run_live_tariff_xray(
            hts_or_keyword=str(args.get("hts_or_keyword") or "8507.60"),
            sam_query=str(args.get("sam_query") or "inverter OR sensor OR router"),
            proposed_origin_iso2=str(args.get("proposed_origin_iso2") or "MX"),
            import_lots=imps,
            export_lots=exps,
            origin_scenario=sc,
            incumbent_unit_benchmark_usd=parse_optional_fraction(args.get("incumbent_unit_benchmark_usd")),
            landed_unit_cost_usd=parse_optional_fraction(args.get("landed_unit_cost_usd")),
            annual_imported_cogs_usd=parse_optional_fraction(args.get("annual_imported_cogs_usd")),
            compose_bazaar=bool(args.get("compose_bazaar", False)),
        )
    if name == "drawback_substitution_prove":
        imps = _parse_import_lots(args["imports"])
        exps = _parse_export_lots(args["exports"])
        return prove_drawback_match_and_optimize(
            imps, exps, contingency_fee_bps=int(args.get("contingency_fee_bps", 2500))
        )
    if name == "tariff_tree_invert":
        sc = _parse_origin_scenario(args)
        raw_fta = args.get("usitc_special_fta_iso2")
        fta_iso2 = (
            frozenset(str(x).strip().upper() for x in raw_fta if str(x).strip())
            if isinstance(raw_fta, (list, tuple))
            else None
        )
        return invert_tariff_tree(sc, usitc_special_fta_iso2=fta_iso2)
    if name == "rfi_taa_capture_scan":
        sam = fetch_sam_gov_rfi_opportunities(query=str(args.get("query") or "sensor OR router OR hardware"))
        ted = fetch_eu_ted_tenders(limit=4)
        opps = list(sam.get("opportunities") or []) + list(ted.get("opportunities") or [])
        bench = parse_optional_fraction(args.get("incumbent_benchmark_unit_usd"))
        cost = parse_optional_fraction(args.get("our_landed_taa_unit_usd"))
        if bench is not None or cost is not None:
            opps = [
                replace(o, incumbent_benchmark_unit_usd=bench, our_landed_taa_unit_usd=cost)
                for o in opps
            ]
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
                    "serverInfo": {"name": "sovereign-tariff-fleet", "version": "2.0.1"},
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
    ap = argparse.ArgumentParser(description="Instant Uncastrated Sovereign Tariff & Drawback X-Ray CLI v2.0")
    ap.add_argument("query", nargs="?", default="8507.60")
    ap.add_argument("--sam-query", default="inverter OR sensor OR router")
    ap.add_argument("--proposed-origin", default="MX", help="Candidate TAA assembly hub ISO-2 (default: MX)")
    ap.add_argument("--bom-json", default="", help="Optional JSON path containing an OriginSplitScenario BOM")
    ap.add_argument("--lots-json", default="", help="Optional JSON path containing {'imports':[...],'exports':[...]}")
    ap.add_argument("--incumbent-usd", default="", help="Optional real incumbent unit price benchmark (USD)")
    ap.add_argument("--landed-usd", default="", help="Optional real landed TAA unit cost quote (USD)")
    ap.add_argument("--annual-cogs-usd", default="", help="Optional real annual imported COGS (USD)")
    args = ap.parse_args()

    sc = _parse_origin_scenario(json.loads(Path(args.bom_json).read_text(encoding="utf-8"))) if args.bom_json else None
    imps = exps = None
    if args.lots_json:
        lots_obj = json.loads(Path(args.lots_json).read_text(encoding="utf-8"))
        imps = _parse_import_lots(lots_obj.get("imports") or [])
        exps = _parse_export_lots(lots_obj.get("exports") or [])

    packet = run_live_tariff_xray(
        hts_or_keyword=args.query,
        sam_query=args.sam_query,
        proposed_origin_iso2=args.proposed_origin,
        import_lots=imps,
        export_lots=exps,
        origin_scenario=sc,
        incumbent_unit_benchmark_usd=parse_optional_fraction(args.incumbent_usd),
        landed_unit_cost_usd=parse_optional_fraction(args.landed_usd),
        annual_imported_cogs_usd=parse_optional_fraction(args.annual_cogs_usd),
    )
    print(json.dumps(packet, indent=2, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Sovereign Tariff Fleet MCP & CLI v2.0")
    ap.add_argument("--mcp-stdio", action="store_true", help="Run JSON-RPC 2.0 stdio MCP server")
    ap.add_argument("--xray", default="", help="Run live 4-stage tariff X-Ray for HTS/keyword")
    ap.add_argument("--hts", default="", help="Quick live USITC HTS lookup")
    ap.add_argument("--sec-bleed", action="store_true", help="Scan SEC EDGAR Section 301 & drawback filers with XBRL")
    ap.add_argument("--sam-rfi", default="", help="Scan active SAM.gov RFI/Sources Sought + USASpending history")
    ap.add_argument("--fedreg", default="", help="Scan Federal Register notices")
    args = ap.parse_args()

    if args.mcp_stdio:
        return serve_stdio_mcp()
    if args.xray:
        print(json.dumps(run_live_tariff_xray(hts_or_keyword=args.xray), indent=2, ensure_ascii=False))
        return 0
    if args.hts:
        res = fetch_usitc_hts(args.hts)
        if "schedule" in res and res["schedule"] is not None:
            res["schedule"] = res["schedule"].__dict__
        print(json.dumps(res, indent=2, ensure_ascii=False, default=str))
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
