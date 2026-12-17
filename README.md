# Sovereign Tariff & 4-Blade Sovereignty Exchange Fleet (`sovereign-tariff-fleet` v3.0.0)

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-pjrpjr-sovereign-tariff-fleet-0e58813f/badge.svg)](https://www.tensorblock.co/mcp/servers/github-pjrpjr-sovereign-tariff-fleet-0e58813f)

Live 4-Blade formal symbolic **Z3 SMT/Optimize** customs exchange, live USITC Chapter 99 Subchapter III U.S. Notes parser (`2026HTSRev24`), persistent cross-entity **`19 U.S.C. § 1313(j)(2)` duty-drawback dark pool** backed by US Census bilateral HTS liquidity & full-market SEC EDGAR XBRL scanning, **SAM.gov / EU TED TAA RFI spec-capture** with USASpending SDVOSB/HUBZone prime teaming, **Post-*Loper Bright* CBP CROSS & CIT `28 U.S.C. § 1581(i)` catalyst terminal**, and **US FTZ (`19 U.S.C. § 81a`) Syndicate Reverse-Auction**.

- **Live Public HTTPS Exchange API & Streamable HTTP MCP**: https://tariff.fastmesh.dev (`POST https://tariff.fastmesh.dev/mcp`)
- **Interactive 4-Blade Web Exchange Portal**: https://pjrpjr.github.io/sovereign-tariff-fleet/
- **Official MCP Registry**: `io.github.pjrpjr/sovereign-tariff-fleet@3.0.0` (`https://registry.modelcontextprotocol.io/v0.1/servers?search=sovereign-tariff-fleet`)

> **Zero-Fabrication & Statutory Compliance Boundary**: v3.0.0 emits zero synthetic fallback lots, placeholder bid prices, keyword-adder theater, or static corridor ratio tables. Every rate, trade flow, filing, solicitation, ruling, and FTZ record is ingested live from official `.gov`/EU APIs (`hts.usitc.gov`, `api.census.gov`, `efts.sec.gov`, `data.sec.gov`, `cbp.gov`, `sam.gov`, `api.usaspending.gov`, `api.ted.europa.eu`, `cit.uscourts.gov`, `federalregister.gov`, `ofis.trade.gov`) plus caller-supplied CBP Form 7501 lots or BOMs (`null` whenever omitted). Binding CBP ACE filings require a licensed US Customs Broker (`19 CFR § 111`), binding federal offers require an active SAM.gov prime (`48 CFR § 9.1` / SDVOSB teaming), and CIT appearances require admitted US trade counsel (`CIT Rule 74`).

## 4-Blade Sovereignty Exchange Architecture (v3.0.0)

1. **Blade 0 — Live USITC Chapter 99 Notes & Joint Z3 Tariff-Tree X-Ray (`usitc_ch99_notes.py`, `z3_core.py`, `dossier_and_clearing.py`)**:
   - Pure-stdlib USITC Chapter 99 Subchapter III U.S. Notes PDF + `releaseList` + `exportList` parser covering Notes 16, 20, 31, 33, 37, 38, 39, 42, 50, 52 (active vs suspended/expired, hub-aware non-stacking, Section 232 drawback exclusions).
   - Joint Z3 `Optimize` over BOM tariff shifts, coupled USMCA/FTA RVC × WTO Art. 8(1)(c) hardware-intelligence decoupling, and US FTZ `19 CFR § 146.65` PF-guarded NPF elections.
2. **Blade 1 — Cross-Entity `19 U.S.C. § 1313(j)(2)` Duty-Drawback Exchange (`drawback_exchange.py`)**:
   - Persistent SQLite WAL orderbook (`DrawbackExchange`) matching taxed Party A import lots with unused Party B export lots under Z3 symbolic rules (8-digit HTS equality, 5-year leap-aware window, `19 U.S.C. § 1313(j)(4)` USMCA CA/MX bar, Sec.232/AD-CVD exclusion, `19 CFR § 190.33(b)` possession/waiver chain, `99%` lesser-of-two cap) with CBP Form 7551 / ACE Disclaim-Notice / Transfer-Certificate clearing dossiers + SHA-256 receipts.
   - Live **US Census Bureau International Trade API** bilateral CN imports vs non-USMCA exports liquidity pool fused with live USITC Ch.99 drawback-eligible rates.
   - Live full-market **SEC EDGAR EFTS + XBRL** tariff-bleed & refund leaderboard (`>=25` ranked public issuers with verbatim filing excerpts) + live **CBP Licensed Customs Broker** directory (`cbp.gov`).
3. **Blade 2 — Pre-Solicitation SAM.gov / EU TED TAA RFI Spec-Capture & SDVOSB Prime Teaming (`govcon_spec_capture.py`)**:
   - Live deep harvester for active SAM.gov Sources Sought (`r`) & Presolicitation (`p`) notices + downloadable `.docx`/`.pdf` SOW extracts + EU TED v3 hardware tenders.
   - Live **USASpending.gov** NAICS/PSC incumbent award history & active SAM/UEI small-business (`SDVOSB`, `HUBZone`, `8(a)`, `WOSB`) prime-contractor teaming matcher (bypassing `G-39` UEI/CAGE wall via back-to-back FAR 52.219-14 subcontracts).
   - CO-ready TAA RFI technical capability & spec-shaping packet compiler (Z3 `z3.Real`/`z3.Optimize` prime/sub split when caller BOM supplied; `null` + `CALLER_BOM_QUOTE_REQUIRED` otherwise).
4. **Blade 3 — Post-*Loper Bright* CBP CROSS & CIT `28 U.S.C. § 1581(i)` Catalyst Terminal (`loper_bright_alpha.py`)**:
   - Live CBP CROSS status + Customs Bulletin `19 U.S.C. § 1625(c)` proposed revocations/modifications + **US Court of International Trade** (`cit.uscourts.gov` + GovInfo RSS) opinions + **Federal Register** statutory notices paired with Z3 claim-origination economics (`is_public=0` private alpha + public summary).
5. **Blade 4 — Global Tariff-Bleed Syndicate & US FTZ Reverse-Auction (`ftz_syndicate.py`)**:
   - Live official **US FTZ Board Grantee Directory** (`260+` active US zones) + Z3 live inverted-tariff spread discovery (`19 U.S.C. § 81a` / `19 CFR § 146.65`, PF-locked on Sec.301/Sec.232/AD-CVD).
   - Persistent SQLite **Corridor Reverse-Auction RFP & Bid Ledger** (`CorridorReverseAuctionLedger`) with Z3 Pareto frontier ranking across competing US FTZ, USMCA (`MX`/`CA`), and EU (`PL`) corridor bids.
6. **Zero-License Clearinghouse & Public HTTPS Exchange (`exchange_server.py`, `outreach_and_clearing.py`, `hunter_daemon.py`)**:
   - Non-loopback (`0.0.0.0:18896`) REST + CORS + Streamable HTTP MCP server exposed publicly at `https://tariff.fastmesh.dev` via FastMesh Gateway.
   - Signed SHA-256 zero-license intake ledger (`ClearingIntakeLedger`), verified multi-rail email dispatch (Resend `tariff@fastmesh.dev` -> AgentMail `clearing-desk@agentmail.to`), live verified Creem Merchant-of-Record products, and Base Mainnet USDC x402 Causal Bazaar cards.

## Quickstart (CLI, Public Exchange Server & MCP)

```bash
pip install "git+https://github.com/pjrpjr/sovereign-tariff-fleet.git"
pip install "sovereign-tariff-fleet[z3]"

# Live 4-stage tariff X-Ray
tariff-xray 8507.60

# Run the unified 4-Blade Exchange HTTP + CORS + Streamable HTTP MCP server
tariff-exchange --host 0.0.0.0 --port 18896

# Or run as zero-dependency stdio MCP server
sovereign-tariff-fleet --mcp-stdio
```

## Live Hosted Clearing & Settlement Rails

- **Live 4-Blade Public Exchange & MCP**: https://tariff.fastmesh.dev (`POST https://tariff.fastmesh.dev/mcp`)
- **Interactive Web Portal**: https://pjrpjr.github.io/sovereign-tariff-fleet/
- **Causal Bazaar x402 MCP Endpoints (`eip155:8453` Base Mainnet USDC)**:
  - `z3_hts_tariff_drawback_inverter_live` (`$0.25`): `https://bazaar.fastmesh.dev/x402/cards/z3_hts_tariff_drawback_inverter_live/mcp` ([card](https://bazaar.fastmesh.dev/card/z3_hts_tariff_drawback_inverter_live))
  - `crossborder_rfi_taa_arbitrage_fleet_live` (`$0.50`): `https://bazaar.fastmesh.dev/x402/cards/crossborder_rfi_taa_arbitrage_fleet_live/mcp` ([card](https://bazaar.fastmesh.dev/card/crossborder_rfi_taa_arbitrage_fleet_live))
- **Verified Creem Merchant-of-Record Checkout Products**:
  - USITC 2026HTSRev24 & Chapter 99 Audit Pack (`$295`): https://www.creem.io/product/prod_1472kQllIy0U7Pnh5oGs1y
  - CBP 1625(c) Revocation & CIT 1581(i) Dossier (`$350`): https://www.creem.io/product/prod_2odUJXcokQvakYDZwcbiiF
  - 19 U.S.C. 1313(j)(2) Z3 Duty Drawback Recovery Pack (`$650`): https://www.creem.io/product/prod_77HHkWGZY5lPDRfy53hTOE
  - US FTZ (19 CFR 146.65) & Sovereign Corridor Enterprise Pack (`$1,495`): https://www.creem.io/product/prod_4IWR6NQmTryWidvHUdaJp5
- **Trade & Clearing Desk**: `tariff@fastmesh.dev`
- **License**: MIT
