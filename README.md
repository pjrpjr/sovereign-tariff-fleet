# Sovereign Tariff Fleet (`sovereign-tariff-fleet`)

Formal Z3 statutory compiler, `19 U.S.C. § 1313(j)(2)` substitution duty-drawback matcher, US FTZ (`19 CFR § 146.65`) inverted-tariff solver, WTO Customs Valuation Art. 8(1)(c) hardware-intelligence decoupler, and TAA (`48 CFR § 25.4`) pre-solicitation `SAM.gov` / `EU TED` procurement arbitrage MCP.

> **Disclaimer**: Deterministic analytical mathematical compliance software grounded in live official USITC HTS, eCFR, SEC EDGAR, Federal Register, SAM.gov, and EU TED feeds. Designed exclusively for licensed customs brokers, trade counsel, and certified procurement teams (non-UPL).

## Capabilities

1. **Stage 1 — Substitution Unused Merchandise Drawback (`19 U.S.C. § 1313(j)(2)`)**:
   - Z3 SMT & exact-`Fraction` LP solver enforcing 8-digit HTSUS matching, 5-year statutory clock (`19 CFR § 190.32`), unused-in-US verification, documented possession/transfer chains & `§ 190.82` waivers (`19 CFR § 190.33(b)`), `99%` lesser-of-two per-unit averaging, and mandatory exclusions for AD/CVD and Section 232 (`19 CFR § 190.3(b)`).
2. **Stage 2 — Z3 Tariff-Tree & Origin-Split Inverter (`19 CFR §§ 102, 146.65, 182`)**:
   - Optimizes multi-component BOMs across US Foreign-Trade Zones (strictly enforcing Privileged Foreign status for Section 301 components), USMCA / bilateral FTAs (Tariff Shift + RVC + physical factory substance anti-sham check), and WTO Art. 8(1)(c) software/AI decoupling.
3. **Stage 3 — TAA Pre-Solicitation RFI Capture & Bid-Cliff Compiler (`48 CFR § 25.4`)**:
   - Monitors active `SAM.gov` Sources Sought / Presolicitation RFIs and `EU TED` notices, proves Trade Agreements Act designated-country eligibility, and outputs FAR-15 bid-cliff pricing margins.
4. **Stage 4 — Post-*Loper Bright* Regulatory Shock & Corridor Syndicate**:
   - Scores `Federal Register` Section 301 / CBP ruling modification notices alongside `SEC EDGAR` 10-K/10-Q tariff & drawback filers.

## Quickstart (CLI & Stdio MCP)

```bash
pip install sovereign-tariff-fleet
# Optional full Z3 SMT solver support (runs pure-stdlib exact-Fraction fallback without extras):
pip install "sovereign-tariff-fleet[z3]"

# Instant live 4-stage X-Ray across USITC HTS, SEC EDGAR, SAM.gov, EU TED, Federal Register
tariff-xray 8504.40

# Run as zero-dependency stdio MCP server
sovereign-tariff-fleet --mcp-stdio
```

## Live Hosted Clearing, Registries & Prospect Dossiers

- **Portal & Release**: https://pjrpjr.github.io/sovereign-tariff-fleet/ · https://github.com/pjrpjr/sovereign-tariff-fleet/releases/tag/v1.0.0
- **Official MCP Registry**: `io.github.pjrpjr/sovereign-tariff-fleet@1.0.0` (`https://registry.modelcontextprotocol.io/v0.1/servers?search=sovereign-tariff-fleet`)
- **Causal Bazaar x402 Streamable HTTP Endpoints** (`eip155:8453` Base Mainnet USDC, `10%` ArchiveCache repeat pricing, `$0` fail-closed):
  - `z3_hts_tariff_drawback_inverter_live` (`$0.25`): `https://bazaar.fastmesh.dev/x402/cards/z3_hts_tariff_drawback_inverter_live/mcp` ([card](https://bazaar.fastmesh.dev/card/z3_hts_tariff_drawback_inverter_live))
  - `crossborder_rfi_taa_arbitrage_fleet_live` (`$0.50`): `https://bazaar.fastmesh.dev/x402/cards/crossborder_rfi_taa_arbitrage_fleet_live/mcp` ([card](https://bazaar.fastmesh.dev/card/crossborder_rfi_taa_arbitrage_fleet_live))
- **SEC EDGAR Contingency Dossiers**: [`dossiers/`](./dossiers/) (`VICR`, `RVP`, `KOSS`, `HELE`)
- **License**: MIT
