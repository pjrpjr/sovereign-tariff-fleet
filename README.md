# Sovereign Tariff Fleet (`sovereign-tariff-fleet` v2.1.1)

Formal symbolic Z3 SMT/Optimize customs compiler, live USITC Chapter 99 Subchapter III U.S. Notes parser (`2026HTSRev24`), `19 U.S.C. § 1313(j)(2)` substitution duty-drawback matcher, US FTZ (`19 CFR § 146.65`) inverted-tariff solver, coupled USMCA/FTA RVC × WTO Customs Valuation Art. 8(1)(c) hardware-intelligence decoupler, and TAA (`48 CFR § 25.4`) pre-solicitation `SAM.gov` + `USASpending` + `EU TED v3` procurement arbitrage MCP.

> **Zero-Fabrication & Non-UPL Boundary**: v2.1.1 eliminates all synthetic fallback lots, placeholder bid prices, static ratio tables, and hardcoded HTS-to-tariff mappings. Every statutory rate is derived dynamically from live official USITC HTS + `releaseList` + `exportList` + `Chapter 99` Subchapter III U.S. Notes PDF (release-keyed disk cache, pure Python stdlib), eCFR, SEC EDGAR EFTS/XBRL, Federal Register, SAM.gov Detail, USASpending, and EU TED v3 feeds plus caller-supplied CBP Form 7501 lots or BOMs (emitting `null` when upstream/caller figures are absent). Designed exclusively for licensed customs brokers (`19 CFR § 111`), trade counsel (`28 U.S.C. § 1581`), and certified procurement teams.

## Capabilities (v2.1.1)

1. **Live USITC Chapter 99 Subchapter III U.S. Notes Ingestion (`usitc_ch99_notes.py`)**:
   - Pure Python stdlib PDF `/ObjStm` + `/FlateDecode` parser ingesting live official `hts.usitc.gov/reststop/releaseList`, `exportList` (`9903.01.01–9903.99.99`), and `Chapter 99` PDF with release-keyed atomic disk caching (`usitc-ch99-notes-index/1.3`, `~7.6s` cold / `~5ms` warm inside isolated `python3 -I` under `RLIMIT_AS=768MB` at `56.9 MB` peak RSS, zero external binaries, zero hardcoded HTS lookup tables).
   - Evaluates temporal status (active vs suspended/expired/future across Notes 2, 5, 14, 17, 18 and `exportList` superior-row indent headers/footnotes), active USTR Section 301 exclusions (`Note 20(vvv)/(www)` -> `9903.88.69`/`.70`), Section 301 Lists 1–4A (`Note 20`, including `9903.88.04` Note 20(g) partial subheadings with 10-digit stat carve-out caveats) & 2024–2026 increases (`Note 31`), Section 232 Auto Parts (`Note 33` with USMCA `MX`/`CA` `0%` exemption and EU/KR/JP `15%` / UK `10%` caps), Section 232 Steel/Aluminum/Copper (`Note 16`, confining UK `9903.82.04` 25% cap strictly to aluminum/steel), Section 232 Timber/Wood Furniture/Cabinets (`Note 37`), Section 232 Medium/Heavy Trucks & Buses (`Note 38`), conditional AI-GPU Section 232 caveats (`Note 39`), Section 232 Solar/Polysilicon (`Note 42` Proclamation 11052 `9903.45.40–53`, strictly barred from `1313(j)(2)` drawback), Brazil Section 301 (`Note 50`), and multi-economy Section 301 (`Note 52` with `9903.05.86–97` global, pharma, USMCA, and country-specific exemptions), enforcing hub-aware multi-authority stacking (`max` within authority group, `sum` across distinct authorities).
2. **Stage 1 — Substitution Unused Merchandise Drawback (`19 U.S.C. § 1313(j)(2)`)**:
   - Symbolic Z3 SMT (`z3.Int`, `z3.Real`, `z3.Bool`, `z3.Optimize`, `unsat_core=True`) and exact-`Fraction` pure-LIA global bipartite matcher enforcing 8-digit HTSUS equality, 5-year statutory window (`19 CFR § 190.32`), unused-in-US status, possession/transfer chains & `§ 190.82` waivers (`19 CFR § 190.33(b)`), `99%` lesser-of-two per-unit averaging, and mandatory exclusions for AD/CVD and Section 232 (`19 CFR § 190.3(b)`).
   - In live scan mode without CBP Form 7501 lots, solves the live USITC statutory drawback recovery frontier in basis points (`total_recoverable_refund_usd: null`).
3. **Stage 2 — Joint Z3 Tariff-Tree, Coupled RVC × WTO Art. 8(1)(c) & FTZ Inverter (`19 CFR §§ 102, 146.65, 182`)**:
   - Jointly optimizes declared customs hardware valuation under WTO Art. 8(1)(c) and USMCA/FTA Regional Value Content (automatically discovering optimal partial decoupling when full software decoupling would breach RVC), strictly enforces USITC Special FTA indicators (`S`, `SG`, `KR`, `AU`, etc.), and optimizes per-component US FTZ `NPF`/`PF` elections (`19 CFR § 146.65`, locking `PF` on Section 301 / Section 232 / AD-CVD parts and protecting non-inverted low-MFN parts).
4. **Stage 3 — Live `SAM.gov` Detail + `USASpending` + `EU TED v3` TAA Arbitrage (`48 CFR § 25.4`)**:
   - Enriches active `SAM.gov` RFIs/Solicitations with real primary NAICS, PSC, solicitation numbers, and contracting-officer POCs, pairs them with live US Treasury `USASpending` historical contract award medians/incumbents, ingests real published `EU TED v3` procedure values/currencies, and runs a Z3 FAR-15 bid-cliff optimizer when real landed cost & benchmark quotes are provided (`null` otherwise).
5. **Stage 4 — Structured Federal Register *Loper Bright* Classifier & SEC EDGAR XBRL Corridor Engine**:
   - Classifies `Federal Register` notices using official agency authorities, `cfr_references`, `docket_ids`, `page_length`, and live comment/effective deadlines paired with `SEC EDGAR` XBRL audited annual COGS/Revenue/Inventory (`data.sec.gov/api/xbrl/companyfacts`) and USITC/Z3 corridor rates.

## Quickstart (CLI & Stdio MCP)

```bash
pip install "git+https://github.com/pjrpjr/sovereign-tariff-fleet.git"
# Optional full Z3 SMT solver support (runs pure-stdlib exact-Fraction fallback without extras):
pip install "sovereign-tariff-fleet[z3]"

# Live 4-stage X-Ray across USITC HTS/Ch.99, SEC EDGAR XBRL, SAM.gov+USASpending, EU TED v3, Federal Register
tariff-xray 8507.60
tariff-xray 8541.43 --bom-json my_bom.json --lots-json my_cbp7501_lots.json

# Run as zero-dependency stdio MCP server
sovereign-tariff-fleet --mcp-stdio
```

## Live Hosted Clearing, Registries & Prospect Dossiers

- **Portal & Release**: https://pjrpjr.github.io/sovereign-tariff-fleet/ · https://github.com/pjrpjr/sovereign-tariff-fleet
- **Official MCP Registry**: `io.github.pjrpjr/sovereign-tariff-fleet@2.1.1` (`active`, `isLatest: true` — `https://registry.modelcontextprotocol.io/v0.1/servers?search=sovereign-tariff-fleet`)
- **Causal Bazaar x402 Streamable HTTP Endpoints** (`eip155:8453` Base Mainnet USDC, `10%` ArchiveCache repeat pricing, `$0` fail-closed):
  - `z3_hts_tariff_drawback_inverter_live` (`$0.25`): `https://bazaar.fastmesh.dev/x402/cards/z3_hts_tariff_drawback_inverter_live/mcp` ([card](https://bazaar.fastmesh.dev/card/z3_hts_tariff_drawback_inverter_live))
  - `crossborder_rfi_taa_arbitrage_fleet_live` (`$0.50`): `https://bazaar.fastmesh.dev/x402/cards/crossborder_rfi_taa_arbitrage_fleet_live/mcp` ([card](https://bazaar.fastmesh.dev/card/crossborder_rfi_taa_arbitrage_fleet_live))
- **SEC EDGAR Contingency Dossiers**: [`dossiers/`](./dossiers/) (`VICR`, `RVP`, `KOSS`, `HELE`)
- **License**: MIT
