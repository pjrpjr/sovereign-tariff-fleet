"""Domain models & statutory tables grounded in 19 CFR Parts 146/190 and 48 CFR Subpart 25.4."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
import re
from typing import Any


def to_fraction(val: Any) -> Fraction:
    """Convert numeric or percentage string cleanly to exact Fraction without float drift."""
    if isinstance(val, Fraction):
        return val
    if isinstance(val, bool):
        raise ValueError("Boolean is not a valid rational quantity")
    if isinstance(val, int):
        return Fraction(val, 1)
    s = str(val).strip()
    if not s:
        raise ValueError("Empty numeric value")
    is_pct = s.endswith("%")
    if is_pct:
        s = s[:-1].strip()
    if s.lower() == "free":
        return Fraction(0, 1)
    f = Fraction(s)
    return (f / 100) if is_pct else f


def normalize_hts(hts: str) -> str:
    """Return digits-only HTS code (minimum 4, typically 6/8/10 digits)."""
    digits = re.sub(r"\D", "", (hts or "").strip())
    return digits


def format_hts(digits: str) -> str:
    d = normalize_hts(digits)
    if len(d) >= 10:
        return f"{d[:4]}.{d[4:6]}.{d[6:8]}.{d[8:10]}"
    if len(d) >= 8:
        return f"{d[:4]}.{d[4:6]}.{d[6:8]}"
    if len(d) >= 6:
        return f"{d[:4]}.{d[4:6]}"
    return d


# 48 CFR 25.400 / FAR 25.003 Trade Agreements Act (TAA) designated countries:
# WTO GPA + USMCA (MX/CA) + Bilateral FTAs + LDCs (strictly excludes CN, VN, MY, IN, TH, ID, RU, etc.)
TAA_DESIGNATED_ISO2: frozenset[str] = frozenset(
    {
        # USMCA & Domestic
        "US", "CA", "MX",
        # EU27 (WTO GPA)
        "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR",
        "HU", "IE", "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK",
        "SI", "ES", "SE",
        # Other WTO GPA / Bilateral FTA partners under FAR 25.003
        "AU", "BH", "CL", "CO", "CR", "DO", "GB", "GT", "HN", "IL", "IS", "JP",
        "JO", "KR", "LI", "MA", "MD", "ME", "NI", "NO", "NZ", "OM", "PA", "PE",
        "SG", "SV", "CH", "TW", "UA", "AM", "MK",
    }
)

# Countries explicitly non-TAA designated for US federal procurement under FAR 25.4
NON_TAA_RISK_ISO2: frozenset[str] = frozenset({"CN", "HK", "VN", "MY", "IN", "TH", "ID", "BR", "TR", "RU", "BY"})

# Bilateral / Regional FTA rate presets verified against USITC Special indicators
FTA_ELIGIBLE_PROGRAMS: dict[str, tuple[frozenset[str], str]] = {
    "USMCA": (frozenset({"MX", "CA"}), "19 CFR Part 182 / HTSUS General Note 11"),
    "KORUS": (frozenset({"KR"}), "HTSUS General Note 33"),
    "USSFTA": (frozenset({"SG"}), "HTSUS General Note 25"),
    "AUSFTA": (frozenset({"AU"}), "HTSUS General Note 28"),
    "US_JORDAN": (frozenset({"JO"}), "HTSUS General Note 18"),
    "US_MOROCCO": (frozenset({"MA"}), "HTSUS General Note 27"),
    "CAFTA_DR": (frozenset({"CR", "DO", "SV", "GT", "HN", "NI"}), "HTSUS General Note 29"),
    "EU_FTA_ORIGIN": (
        frozenset({"PL", "DE", "NL", "IE", "CZ", "HU", "ES", "FR", "IT"}),
        "EU Non-Preferential / Tariff-Shift Origin (tariffs vary by destination)",
    ),
}

# Statutory exclusions under 19 CFR 190.3(b) and Section 232 proclamations
INELIGIBLE_DRAWBACK_DUTY_CLASSES: frozenset[str] = frozenset({"ad_cvd", "section_232"})
ELIGIBLE_DRAWBACK_DUTY_CLASSES: frozenset[str] = frozenset(
    {"mfn_ordinary", "section_301", "reciprocal_tariffs", "marking_304c", "mpf", "hmt"}
)


@dataclass(frozen=True)
class DrawbackImportLot:
    """Single import entry line eligible for 19 U.S.C. 1313(j)(2) audit."""

    lot_id: str
    importer_name: str
    hts_code: str
    import_date: str  # YYYY-MM-DD
    qty_units: int
    unit_value_usd: Fraction
    mfn_duty_paid_usd: Fraction
    sec301_duty_paid_usd: Fraction = Fraction(0)
    ad_cvd_paid_usd: Fraction = Fraction(0)
    sec232_paid_usd: Fraction = Fraction(0)
    mpf_hmt_paid_usd: Fraction = Fraction(0)
    origin_iso2: str = "CN"

    @property
    def hts8(self) -> str:
        return normalize_hts(self.hts_code)[:8]

    @property
    def eligible_duty_paid_usd(self) -> Fraction:
        # 19 CFR 190.3(a)-(b): ordinary, Section 301 (unless statutorily barred), MPF/HMT eligible;
        # AD/CVD (19 U.S.C. 1673/1677) and Section 232 steel/aluminum strictly excluded.
        return self.mfn_duty_paid_usd + self.sec301_duty_paid_usd + self.mpf_hmt_paid_usd


@dataclass(frozen=True)
class DrawbackExportLot:
    """Single export event line for 19 U.S.C. 1313(j)(2) substitution matching."""

    lot_id: str
    exporter_name: str
    hts_code: str
    export_date: str  # YYYY-MM-DD
    qty_units: int
    hypothetical_import_duty_per_unit_usd: Fraction
    unused_in_us: bool = True
    same_party_as_importer: bool = False
    documented_possession_transfer_chain: bool = False
    waiver_19cfr_190_82_signed: bool = False
    destination_iso2: str = "CA"

    @property
    def hts8(self) -> str:
        return normalize_hts(self.hts_code)[:8]


@dataclass(frozen=True)
class BOMComponent:
    """Physical BOM sub-component for Z3 tariff-shift & RVC optimization."""

    part_id: str
    description: str
    origin_iso2: str
    hts_code: str
    unit_cost_usd: Fraction
    base_mfn_rate: Fraction
    sec301_rate: Fraction = Fraction(0)
    ad_cvd_rate: Fraction = Fraction(0)
    sec232_rate: Fraction = Fraction(0)
    weight_kg: Fraction = Fraction(1, 2)
    undergoes_tariff_shift: bool = True


@dataclass(frozen=True)
class OriginSplitScenario:
    """Target product architecture evaluated across origin, FTZ, and software decoupling."""

    sku_id: str
    product_name: str
    destination_iso2: str
    finished_hts_code: str
    finished_mfn_rate: Fraction
    finished_sec301_rate_if_cn: Fraction
    total_retail_or_b2b_price_usd: Fraction
    components: tuple[BOMComponent, ...]
    candidate_assembly_hubs: tuple[str, ...] = ("CN", "MX", "VN", "SG", "PL", "US_FTZ")
    local_assembly_value_add_usd: Fraction = Fraction(0)
    local_substance_kwh_monthly: int = 0
    local_substance_ftes: int = 0
    hardware_standalone_base_utility: bool = False
    post_import_ai_optional: bool = False
    software_not_condition_of_sale: bool = False
    post_import_intelligence_value_usd: Fraction = Fraction(0)
    ip_entity_iso2: str = "SG"
    rvc_threshold_pct: Fraction = Fraction(35, 100)


@dataclass(frozen=True)
class FTZScenario:
    """Explicit 19 CFR 146.65 US Foreign-Trade Zone inverted-tariff evaluation."""

    zone_id: str
    finished_hts_code: str
    finished_mfn_rate: Fraction
    components: tuple[BOMComponent, ...]
    reexport_share: Fraction = Fraction(0)
    elects_non_privileged_foreign: bool = True
    zone_annual_fixed_cost_usd: Fraction = Fraction(25000)
    annual_units: int = 10000


@dataclass(frozen=True)
class GovConOpportunity:
    """Live SAM.gov / EU TED / USASpending procurement opportunity."""

    notice_id: str
    source: str  # SAM_GOV | EU_TED | USASPENDING
    notice_type: str  # Sources Sought | Presolicitation | Solicitation | Tender
    title: str
    agency: str
    naics_or_cpv: str
    estimated_value_usd: Fraction
    deadline: str
    taa_required: bool = True
    incumbent_benchmark_unit_usd: Fraction = Fraction(0)
    our_landed_taa_unit_usd: Fraction = Fraction(0)
    assembly_origin_iso2: str = "MX"
    url: str = ""
    raw_metadata: dict[str, Any] = field(default_factory=dict)
