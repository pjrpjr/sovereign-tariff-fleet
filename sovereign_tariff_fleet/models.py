"""Domain models & statutory tables grounded in 19 CFR Parts 146/190, 48 CFR Subpart 25.4 & HTSUS General Notes."""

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
    s = re.sub(r"<[^>]+>", "", s).strip()
    is_pct = s.endswith("%")
    if is_pct:
        s = s[:-1].strip()
    if s.lower() == "free":
        return Fraction(0, 1)
    f = Fraction(s)
    return (f / 100) if is_pct else f


def parse_optional_fraction(val: Any) -> Fraction | None:
    """Parse optional numeric value; return None cleanly when absent or non-numeric."""
    if val is None:
        return None
    if isinstance(val, str) and not val.strip():
        return None
    try:
        return to_fraction(val)
    except (ValueError, ZeroDivisionError):
        return None


def parse_usitc_rate_fraction(raw_rate: Any) -> Fraction | None:
    """Parse an official USITC HTS ad-valorem rate string (e.g., 'Free', '3.4%', '2.5% <u></u>') into Fraction."""
    if raw_rate is None:
        return None
    cleaned = re.sub(r"<[^>]+>", " ", str(raw_rate)).strip()
    if not cleaned:
        return None
    low = cleaned.lower()
    if low == "free" or low.startswith("free "):
        return Fraction(0, 1)
    if "no change" in low:
        return None
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", cleaned)
    if not m:
        return None
    return Fraction(m.group(1)) / 100


def parse_ch99_rate_details(raw_rate: Any) -> dict[str, Any]:
    """Parse Chapter 99 rate cell into structured ad-valorem/additive/specific components."""
    if raw_rate is None:
        return {"ad_valorem_rate": None, "is_additive": False, "specific_duty_text": None}
    cleaned = re.sub(r"<[^>]+>", " ", str(raw_rate)).strip()
    if not cleaned:
        return {"ad_valorem_rate": None, "is_additive": False, "specific_duty_text": None}
    low = cleaned.lower()
    if "no change" in low or low == "free":
        return {"ad_valorem_rate": Fraction(0, 1), "is_additive": False, "specific_duty_text": None}
    m_plus = re.search(r"(?:\+|plus)\s*([0-9]+(?:\.[0-9]+)?)\s*%", cleaned, re.IGNORECASE)
    if m_plus:
        return {
            "ad_valorem_rate": Fraction(m_plus.group(1)) / 100,
            "is_additive": True,
            "specific_duty_text": None,
        }
    m_pct = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", cleaned)
    if m_pct:
        return {
            "ad_valorem_rate": Fraction(m_pct.group(1)) / 100,
            "is_additive": False,
            "specific_duty_text": None,
        }
    if "$" in cleaned or "cents" in low or "¢" in cleaned:
        return {"ad_valorem_rate": None, "is_additive": ("+" in cleaned or "plus" in low), "specific_duty_text": cleaned}
    return {"ad_valorem_rate": None, "is_additive": False, "specific_duty_text": None}


def parse_ch99_incremental_rate(raw_rate: Any) -> Fraction | None:
    """Parse Chapter 99 ad-valorem surcharge (e.g. 'subheading + 15%', 'plus 25%', '100%')."""
    return parse_ch99_rate_details(raw_rate)["ad_valorem_rate"]


def normalize_hts(hts: str) -> str:
    """Return digits-only HTS code (minimum 4, typically 6/8/10 digits)."""
    return re.sub(r"\D", "", (hts or "").strip())


def format_hts(digits: str) -> str:
    d = normalize_hts(digits)
    if len(d) >= 10:
        return f"{d[:4]}.{d[4:6]}.{d[6:8]}.{d[8:10]}"
    if len(d) >= 8:
        return f"{d[:4]}.{d[4:6]}.{d[6:8]}"
    if len(d) >= 6:
        return f"{d[:4]}.{d[4:6]}"
    return d


# Official HTSUS General Note 3(c)(i) Special Rate Program Symbols -> ISO-2 country sets
USITC_SPECIAL_SYMBOL_TO_ISO2: dict[str, frozenset[str]] = {
    "S": frozenset({"MX", "CA"}),       # USMCA (General Note 11)
    "S+": frozenset({"MX", "CA"}),      # USMCA (certain agricultural/textile)
    "SG": frozenset({"SG"}),            # US-Singapore FTA (General Note 25)
    "KR": frozenset({"KR"}),            # US-Korea FTA (General Note 33)
    "AU": frozenset({"AU"}),            # US-Australia FTA (General Note 28)
    "BH": frozenset({"BH"}),            # US-Bahrain FTA (General Note 30)
    "CL": frozenset({"CL"}),            # US-Chile FTA (General Note 26)
    "CO": frozenset({"CO"}),            # US-Colombia TPA (General Note 34)
    "IL": frozenset({"IL"}),            # US-Israel FTA (General Note 8)
    "JO": frozenset({"JO"}),            # US-Jordan FTA (General Note 18)
    "MA": frozenset({"MA"}),            # US-Morocco FTA (General Note 27)
    "OM": frozenset({"OM"}),            # US-Oman FTA (General Note 31)
    "PA": frozenset({"PA"}),            # US-Panama TPA (General Note 35)
    "PE": frozenset({"PE"}),            # US-Peru TPA (General Note 32)
    "P": frozenset({"CR", "DO", "SV", "GT", "HN", "NI"}),   # CAFTA-DR (General Note 29)
    "P+": frozenset({"CR", "DO", "SV", "GT", "HN", "NI"}),  # CAFTA-DR
}


def parse_usitc_special_fta_iso2(special_raw: str | None) -> frozenset[str]:
    """Extract zero-duty FTA ISO-2 partner countries explicitly listed in a live USITC 'special' cell."""
    if not special_raw:
        return frozenset()
    cleaned = re.sub(r"<[^>]+>", " ", str(special_raw)).strip()
    if not cleaned:
        return frozenset()
    out: set[str] = set()
    # Match Free (<symbols>) clauses specifically so non-Free preferential lines aren't treated as 0%
    for grp in re.findall(r"Free\s*\(([^)]+)\)", cleaned, re.IGNORECASE):
        for tok in grp.split(","):
            sym = tok.strip().upper().rstrip("*")
            if sym in USITC_SPECIAL_SYMBOL_TO_ISO2:
                out.update(USITC_SPECIAL_SYMBOL_TO_ISO2[sym])
    return frozenset(out)


EU27_ISO2: frozenset[str] = frozenset(
    {
        "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR",
        "HU", "IE", "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK",
        "SI", "ES", "SE",
    }
)

# 48 CFR 25.400 / FAR 25.003 Trade Agreements Act (TAA) designated countries:
# WTO GPA + USMCA (MX/CA) + Bilateral FTAs + LDCs (strictly excludes CN, VN, MY, IN, TH, ID, RU, etc.)
TAA_DESIGNATED_ISO2: frozenset[str] = frozenset(
    {
        # USMCA & Domestic
        "US", "CA", "MX",
        # Other WTO GPA / Bilateral FTA partners under FAR 25.003
        "AU", "BH", "CL", "CO", "CR", "DO", "GB", "GT", "HN", "IL", "IS", "JP",
        "JO", "KR", "LI", "MA", "MD", "ME", "NI", "NO", "NZ", "OM", "PA", "PE",
        "SG", "SV", "CH", "TW", "UA", "AM", "MK",
    }
    | EU27_ISO2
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
        EU27_ISO2,
        "EU Non-Preferential / Tariff-Shift Origin (tariffs vary by destination)",
    ),
}


def originating_territory_for_hub(hub_iso2: str, destination_iso2: str = "US") -> frozenset[str]:
    """Return originating country territory for RVC under the hub's applicable FTA or bilateral origin rules."""
    h = hub_iso2.strip().upper()
    dest = destination_iso2.strip().upper() or "US"
    if h == "US_FTZ":
        return frozenset({"US"})
    if h in EU27_ISO2:
        return EU27_ISO2 if dest in EU27_ISO2 else frozenset({h})
    for prog, (countries, _) in FTA_ELIGIBLE_PROGRAMS.items():
        if h in countries and prog != "EU_FTA_ORIGIN":
            return frozenset({dest}) | countries
    return frozenset({h})


_CH99_COUNTRY_PATTERNS: tuple[tuple[re.Pattern[str], frozenset[str]], ...] = (
    (re.compile(r"\bhong\s+kong\b", re.I), frozenset({"HK"})),
    (re.compile(r"\b(?:people'?s\s+republic\s+of\s+)?china\b", re.I), frozenset({"CN"})),
    (
        re.compile(
            r"\bmember\s+(?:nations?|states?)\s+of\s+the\s+european\s+union\b"
            r"|\beuropean\s+union(?:\s+member\s+country)?\b",
            re.I,
        ),
        EU27_ISO2,
    ),
    (re.compile(r"\bunited\s+kingdom\b", re.I), frozenset({"GB"})),
    (re.compile(r"\bsouth\s+korea\b|\brepublic\s+of\s+korea\b", re.I), frozenset({"KR"})),
    (re.compile(r"\bjapan\b", re.I), frozenset({"JP"})),
    (re.compile(r"\bliechtenstein\b", re.I), frozenset({"LI"})),
    (re.compile(r"\bswitzerland\b", re.I), frozenset({"CH"})),
    (re.compile(r"\btaiwan\b", re.I), frozenset({"TW"})),
    (re.compile(r"\bmexico\b", re.I), frozenset({"MX"})),
    (re.compile(r"\bcanada\b", re.I), frozenset({"CA"})),
    (re.compile(r"\brussia(?:n\s+federation)?\b", re.I), frozenset({"RU"})),
    (re.compile(r"\bvietnam\b", re.I), frozenset({"VN"})),
    (re.compile(r"\bsingapore\b", re.I), frozenset({"SG"})),
    (re.compile(r"\bmalaysia\b", re.I), frozenset({"MY"})),
    (re.compile(r"\bthailand\b", re.I), frozenset({"TH"})),
    (re.compile(r"\bindonesia\b", re.I), frozenset({"ID"})),
    (re.compile(r"\bindia\b", re.I), frozenset({"IN"})),
    (re.compile(r"\bbrazil\b", re.I), frozenset({"BR"})),
    (re.compile(r"\baustralia\b", re.I), frozenset({"AU"})),
    (re.compile(r"\bnicaragua\b", re.I), frozenset({"NI"})),
    (re.compile(r"\bargentina\b", re.I), frozenset({"AR"})),
    (re.compile(r"\bcolombia\b", re.I), frozenset({"CO"})),
    (re.compile(r"\bchile\b", re.I), frozenset({"CL"})),
    (re.compile(r"\bperu\b", re.I), frozenset({"PE"})),
    (re.compile(r"\bisrael\b", re.I), frozenset({"IL"})),
    (re.compile(r"\bjordan\b", re.I), frozenset({"JO"})),
    (re.compile(r"\bmorocco\b", re.I), frozenset({"MA"})),
    (re.compile(r"\boman\b", re.I), frozenset({"OM"})),
    (re.compile(r"\bpanama\b", re.I), frozenset({"PA"})),
    (re.compile(r"\bbahrain\b", re.I), frozenset({"BH"})),
    (re.compile(r"\bcosta\s+rica\b", re.I), frozenset({"CR"})),
    (re.compile(r"\bdominican\s+republic\b", re.I), frozenset({"DO"})),
    (re.compile(r"\bel\s+salvador\b", re.I), frozenset({"SV"})),
    (re.compile(r"\bguatemala\b", re.I), frozenset({"GT"})),
    (re.compile(r"\bhonduras\b", re.I), frozenset({"HN"})),
    (re.compile(r"\bnorway\b", re.I), frozenset({"NO"})),
    (re.compile(r"\bnew\s+zealand\b", re.I), frozenset({"NZ"})),
    (re.compile(r"\bturkey\b|\bt[uü]rkiye\b", re.I), frozenset({"TR"})),
    (re.compile(r"\bphilippines\b", re.I), frozenset({"PH"})),
    (re.compile(r"\bukraine\b", re.I), frozenset({"UA"})),
    (re.compile(r"\bsouth\s+africa\b", re.I), frozenset({"ZA"})),
    (re.compile(r"\bcambodia\b", re.I), frozenset({"KH"})),
    (re.compile(r"\becuador\b", re.I), frozenset({"EC"})),
    (re.compile(r"\bbangladesh\b", re.I), frozenset({"BD"})),
    (re.compile(r"\bpakistan\b", re.I), frozenset({"PK"})),
    (re.compile(r"\bsri\s+lanka\b", re.I), frozenset({"LK"})),
    (re.compile(r"\begypt\b", re.I), frozenset({"EG"})),
    (re.compile(r"\balgeria\b", re.I), frozenset({"DZ"})),
    (re.compile(r"\bangola\b", re.I), frozenset({"AO"})),
    (re.compile(r"\bsaudi\s+arabia\b", re.I), frozenset({"SA"})),
    (re.compile(r"\bunited\s+arab\s+emirates\b", re.I), frozenset({"AE"})),
)


def _extract_ch99_named_countries(description: str) -> frozenset[str]:
    """Extract countries named in a Ch.99 'product of ...' or 'of <country>' clause."""
    m = re.search(
        r"\b(?:articles?\s+)?(?:that\s+are\s+)?(?:the\s+)?products?\s+of\s+([^;.\n]+)",
        description,
        re.I,
    )
    if not m:
        # Handle headings like "parts of passenger vehicles and light trucks of the United Kingdom"
        m = re.search(r"\b(?:vehicles|trucks|parts|articles)\s+of\s+(?:the\s+)?([A-Z][^,;.\n]+)", description)
    if not m:
        return frozenset()
    clause = m.group(1)
    # Trim trailing "as provided for in ..." or "with an ad valorem ..."
    clause = re.split(r"\b(?:as\s+provided|as\s+specified|with\s+an\s+ad\s+valorem|classified\s+in|except\b)", clause, maxsplit=1, flags=re.I)[0]
    found: set[str] = set()
    for pat, iso_set in _CH99_COUNTRY_PATTERNS:
        if pat.search(clause):
            found.update(iso_set)
    # "Hong Kong, China" refers specifically to Hong Kong SAR, not mainland China alone
    if "HK" in found and re.search(r"\bhong\s+kong\s*,\s*china\b", clause, re.I) and not re.search(r"\bchina\s+and\s+hong\s+kong\b", clause, re.I):
        found.discard("CN")
    return frozenset(found)


def _ch99_matches_primary_hts(description: str, primary_hts8: str) -> bool:
    """Verify whether a Chapter 99 description actually covers primary_hts8 when subheadings are explicitly listed."""
    p = normalize_hts(primary_hts8)
    if len(p) < 4:
        return True
    cited = [normalize_hts(tok) for tok in re.findall(r"\b\d{4}\.\d{2}(?:\.\d{2}(?:\.\d{2})?)?\b", description)]
    # Ignore self-references to Chapter 99 headings (e.g. 'Except as provided in headings 9903.45.41')
    non_ch99_cited = [c for c in cited if not c.startswith("99")]
    if not non_ch99_cited:
        return True
    for c in non_ch99_cited:
        if p.startswith(c) or c.startswith(p):
            return True
    return False


def classify_ch99_entry(
    htsno: str,
    description: str,
    general_raw: Any,
    special_raw: Any = "",
    primary_hts8: str = "",
    *,
    exempt_countries: tuple[str, ...] | list[str] = (),
    note_ref: str = "",
    effective_status: str = "active",
    conditional_end_use: bool = False,
    conditional_note: str = "",
    matches_primary_override: bool | None = None,
) -> dict[str, Any]:
    """Classify a live USITC Chapter 99 heading by statutory authority, country scope, stacking, drawback & FTZ PF rules."""
    digits = normalize_hts(htsno)
    gen_det = parse_ch99_rate_details(general_raw)
    spec_det = parse_ch99_rate_details(special_raw)
    rate_frac: Fraction | None = gen_det["ad_valorem_rate"]
    spec_rate_frac: Fraction | None = spec_det["ad_valorem_rate"]
    applies_to_special = bool(
        (spec_rate_frac is not None and spec_rate_frac > 0) or spec_det["specific_duty_text"] is not None
    )
    matches_primary = (
        bool(matches_primary_override)
        if matches_primary_override is not None
        else _ch99_matches_primary_hts(description, primary_hts8)
    )
    named_iso2 = _extract_ch99_named_countries(description)
    exempt_set = tuple(sorted({str(c).strip().upper() for c in exempt_countries if str(c).strip()}))

    is_suspension_9902 = digits.startswith("9902")
    is_sec301_88 = digits.startswith("990388")
    is_sec301_91 = digits.startswith(("990391", "990392"))
    is_sec301_note52 = digits.startswith("990305") and len(digits) >= 8 and 20 <= int(digits[6:8]) <= 84
    is_sec301_note50_br = digits.startswith("990305") and len(digits) >= 8 and 1 <= int(digits[6:8]) <= 9
    is_sec232_note42 = digits.startswith("990345") and len(digits) >= 8 and 40 <= int(digits[6:8]) <= 53
    is_sec232_note40_pharma = digits.startswith("990304") and len(digits) >= 8 and 60 <= int(digits[6:8]) <= 70
    is_sec232_note43_uas = digits.startswith("990308") and len(digits) >= 8 and 20 <= int(digits[6:8]) <= 26
    is_sec232 = (
        digits.startswith(("990380", "990381", "990382", "990385", "990394", "990374", "990376", "990379"))
        or is_sec232_note42
        or is_sec232_note40_pharma
        or is_sec232_note43_uas
    )
    is_sec201_solar = digits.startswith("990345") and not is_sec232_note42
    is_jp_note5 = digits.startswith("990341")
    is_ru_note30 = digits.startswith("990390")
    is_ca_note51 = digits.startswith("990303") and len(digits) >= 8 and 12 <= int(digits[6:8]) <= 16
    is_ieepa = digits.startswith(("990301", "990302", "990303")) and not is_ca_note51

    has_positive_rate = bool((rate_frac is not None and rate_frac > 0) or gen_det["specific_duty_text"])
    is_active = effective_status == "active"

    if is_suspension_9902:
        program_class = "MTB_9902_SUSPENSION"
        stacking_group = "NONE"
        country_scope = "NONE"
        scoped_countries: tuple[str, ...] = ()
        drawback_eligible = False
        ftz_pf_mandatory = False
        is_surcharge = False
    elif is_sec301_88 or is_sec301_91:
        program_class = "SECTION_301_CHINA"
        stacking_group = "SECTION_301_CN"
        country_scope = "CN_ONLY"
        scoped_countries = ("CN",)
        drawback_eligible = True
        ftz_pf_mandatory = True
        is_surcharge = has_positive_rate and is_active
    elif is_sec301_note52:
        # U.S. Note 52 (9903.05.20-84): Active 2026 multi-economy Section 301 actions (91 FR / 2026-15181)
        program_class = "SECTION_301_NOTE52_COUNTRY"
        stacking_group = "SECTION_301_NOTE52"
        country_scope = "COUNTRY_SPECIFIC" if named_iso2 else "PROCLAMATION_SCOPED"
        scoped_countries = tuple(sorted(named_iso2))
        drawback_eligible = True
        ftz_pf_mandatory = True
        is_surcharge = has_positive_rate and is_active
    elif is_sec301_note50_br:
        program_class = "SECTION_301_BRAZIL_NOTE50"
        stacking_group = "SECTION_301_COUNTRY"
        country_scope = "COUNTRY_SPECIFIC"
        scoped_countries = tuple(sorted(named_iso2)) if named_iso2 else ("BR",)
        drawback_eligible = True
        ftz_pf_mandatory = True
        is_surcharge = has_positive_rate and is_active
    elif is_sec232:
        program_class = "SECTION_232_NATIONAL_SECURITY"
        stacking_group = "SECTION_232"
        country_scope = "COUNTRY_SPECIFIC" if named_iso2 else "GLOBAL"
        scoped_countries = tuple(sorted(named_iso2))
        drawback_eligible = False  # 19 CFR 190.3(b) & Section 232 Proclamations bar drawback
        ftz_pf_mandatory = True
        is_surcharge = has_positive_rate and is_active
    elif is_jp_note5:
        # Subchapter III U.S. Note 5 (1987 Japan semiconductor sanctions; never China Section 301)
        program_class = "SUBCHAPTER_III_NOTE5_JAPAN"
        stacking_group = "COUNTRY_SANCTION"
        country_scope = "COUNTRY_SPECIFIC"
        scoped_countries = tuple(sorted(named_iso2)) if named_iso2 else ("JP",)
        drawback_eligible = False
        ftz_pf_mandatory = False
        is_surcharge = has_positive_rate and is_active
    elif is_ru_note30:
        program_class = "RUSSIA_COLUMN2_NOTE30"
        stacking_group = "COUNTRY_SANCTION"
        country_scope = "COUNTRY_SPECIFIC"
        scoped_countries = tuple(sorted(named_iso2)) if named_iso2 else ("RU",)
        drawback_eligible = False
        ftz_pf_mandatory = True
        is_surcharge = has_positive_rate and is_active
    elif is_ca_note51:
        program_class = "SECTION_338_CANADA_NOTE51"
        stacking_group = "COUNTRY_SANCTION"
        country_scope = "COUNTRY_SPECIFIC"
        scoped_countries = tuple(sorted(named_iso2)) if named_iso2 else ("CA",)
        drawback_eligible = False
        ftz_pf_mandatory = True
        is_surcharge = has_positive_rate and is_active
    elif is_sec201_solar:
        program_class = "SECTION_201_SAFEGUARD"
        stacking_group = "SECTION_201"
        country_scope = "COUNTRY_SPECIFIC" if named_iso2 else "GLOBAL"
        scoped_countries = tuple(sorted(named_iso2))
        drawback_eligible = True
        ftz_pf_mandatory = True
        is_surcharge = has_positive_rate and is_active
    elif is_ieepa:
        program_class = "IEEPA_OR_RECIPROCAL_PROCLAMATION"
        stacking_group = "IEEPA_RECIPROCAL"
        country_scope = "COUNTRY_SPECIFIC" if named_iso2 else "PROCLAMATION_SCOPED"
        scoped_countries = tuple(sorted(named_iso2))
        drawback_eligible = False
        ftz_pf_mandatory = True
        is_surcharge = has_positive_rate and is_active
    else:
        program_class = "OTHER_CH99_PROCLAMATION"
        stacking_group = "OTHER_CH99"
        if named_iso2:
            country_scope = "COUNTRY_SPECIFIC"
            scoped_countries = tuple(sorted(named_iso2))
        elif applies_to_special:
            country_scope = "GLOBAL"
            scoped_countries = ()
        else:
            country_scope = "PROCLAMATION_SCOPED"
            scoped_countries = ()
        drawback_eligible = False
        ftz_pf_mandatory = True
        is_surcharge = has_positive_rate and is_active

    return {
        "htsno": htsno,
        "hts_digits": digits,
        "description": description[:220],
        "general_rate_raw": general_raw,
        "special_rate_raw": special_raw,
        "incremental_rate_pct": float(round(rate_frac * 100, 4)) if rate_frac is not None else None,
        "is_additive": gen_det["is_additive"],
        "specific_duty_text": gen_det["specific_duty_text"],
        "program_class": program_class,
        "stacking_group": stacking_group,
        "country_scope": country_scope,
        "scoped_countries": list(scoped_countries),
        "exempt_countries": list(exempt_set),
        "applies_to_special_fta": applies_to_special,
        "matches_primary_hts": matches_primary,
        "drawback_eligible": drawback_eligible,
        "ftz_pf_mandatory": ftz_pf_mandatory,
        "is_surcharge": is_surcharge,
        "is_sec301": bool(is_sec301_88 or is_sec301_91 or is_sec301_note52 or is_sec301_note50_br),
        "is_sec301_9903_88": is_sec301_88,
        "is_sec301_9903_91": is_sec301_91,
        "is_suspension_9902": is_suspension_9902,
        "note_ref": note_ref,
        "effective_status": effective_status,
        "conditional_end_use": bool(conditional_end_use),
        "conditional_note": conditional_note[:360] if conditional_note else "",
    }


def _infer_stacking_group(entry: dict[str, Any]) -> str:
    sg = str(entry.get("stacking_group") or "").strip()
    if sg:
        return sg
    pc = str(entry.get("program_class") or "")
    if pc == "SECTION_301_CHINA":
        return "SECTION_301_CN"
    if pc == "SECTION_301_NOTE52_COUNTRY":
        return "SECTION_301_NOTE52"
    if pc == "SECTION_232_NATIONAL_SECURITY":
        return "SECTION_232"
    if pc in ("SECTION_201_SAFEGUARD", "SECTION_201_OR_NOTE42_SAFEGUARD"):
        return "SECTION_201"
    if pc in ("SUBCHAPTER_III_NOTE5_JAPAN", "RUSSIA_COLUMN2_NOTE30", "SECTION_338_CANADA_NOTE51"):
        return "COUNTRY_SANCTION"
    if pc == "IEEPA_OR_RECIPROCAL_PROCLAMATION":
        return "IEEPA_RECIPROCAL"
    return "OTHER_CH99"


def compute_ch99_rate_for_hub(
    ch99_surcharges: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    base_rate: Fraction,
    hub_iso2: str,
    *,
    is_ftz_domestic: bool = False,
    fallback_cn_add_rate: Fraction = Fraction(0),
) -> tuple[Fraction, list[str]]:
    """Compute legally applicable stacked Chapter 99 ad-valorem surcharge for a specific hub ISO-2 or US FTZ domestic entry.

    Within each statutory authority (`stacking_group`), prefers explicit country-specific headings over global catch-alls
    and takes max(); across distinct stackable authorities (e.g., Section 301 + Section 201/Note 42 or Section 301 +
    Section 232), sums additively while honoring statutory non-stacking rules (e.g., Note 52(f) exemption when Sec. 232
    or Note 42 applies).
    """
    h = hub_iso2.strip().upper()
    if not ch99_surcharges:
        if fallback_cn_add_rate > 0 and (h == "CN" or is_ftz_domestic):
            return fallback_cn_add_rate, ["OBSERVED_CH99_FALLBACK"]
        return Fraction(0), []

    # Per stacking_group: collect country_specific hits vs global/proclamation hits
    group_country: dict[str, list[tuple[Fraction, str]]] = {}
    group_global: dict[str, list[tuple[Fraction, str]]] = {}
    active_non_note52_groups: set[str] = set()

    for c in ch99_surcharges:
        if not isinstance(c, dict):
            continue
        if not c.get("is_surcharge", not c.get("is_suspension_9902", False)):
            continue
        if c.get("effective_status", "active") != "active":
            continue
        if c.get("conditional_end_use", False):
            continue
        if not c.get("matches_primary_hts", True):
            continue
        raw_pct = c.get("incremental_rate_pct")
        if raw_pct is None:
            continue
        r = Fraction(str(raw_pct)) / 100
        if r <= 0:
            continue
        # For non-additive replacement rates (e.g. '15%'), the incremental addition over base_rate is max(0, r - base_rate)
        eff_add = r if c.get("is_additive", True) else max(Fraction(0), r - base_rate)
        scope = str(c.get("country_scope") or "PROCLAMATION_SCOPED")
        scoped = set(c.get("scoped_countries") or ())
        exempt = {str(x).strip().upper() for x in (c.get("exempt_countries") or ())}
        sgroup = _infer_stacking_group(c)
        digits_c = normalize_hts(str(c.get("htsno") or c.get("hts_digits") or ""))
        tag = f"{c.get('htsno') or c.get('hts_digits')}:{c.get('program_class', 'CH99')}"

        if is_ftz_domestic:
            # 19 CFR 146.65: PF-mandatory CN / global surcharges remain locked for US domestic consumption from FTZ
            if c.get("ftz_pf_mandatory", True) and (scope == "GLOBAL" or "CN" in scoped):
                if scope in ("CN_ONLY", "COUNTRY_SPECIFIC") and "CN" in scoped:
                    group_country.setdefault(sgroup, []).append((eff_add, tag))
                else:
                    group_global.setdefault(sgroup, []).append((eff_add, tag))
                if sgroup == "SECTION_232":
                    active_non_note52_groups.add(sgroup)
            continue

        if h in exempt:
            # U.S. Note 52(f)(3) & (6): USMCA-exempt auto/truck parts (9903.94.06 / 9903.74.10) remain exempt from Note 52
            if sgroup == "SECTION_232" and digits_c.startswith(("990394", "990374")):
                active_non_note52_groups.add(sgroup)
            continue

        matched_for_hub = False
        if scope in ("CN_ONLY", "COUNTRY_SPECIFIC"):
            if h in scoped:
                group_country.setdefault(sgroup, []).append((eff_add, tag))
                matched_for_hub = True
        elif scope == "GLOBAL":
            if h == "CN" or c.get("applies_to_special_fta", True):
                group_global.setdefault(sgroup, []).append((eff_add, tag))
                matched_for_hub = True
        elif scope == "PROCLAMATION_SCOPED":
            if h == "CN":
                group_global.setdefault(sgroup, []).append((eff_add, tag))
                matched_for_hub = True

        if matched_for_hub and sgroup == "SECTION_232":
            active_non_note52_groups.add(sgroup)

    # U.S. Note 52(f) (9903.05.90) & Note 50(a)(vi) (9903.05.07): Do NOT stack Note 52 or Note 50 on Sec. 232 goods
    if active_non_note52_groups:
        group_country.pop("SECTION_301_NOTE52", None)
        group_global.pop("SECTION_301_NOTE52", None)
        group_country.pop("SECTION_301_COUNTRY", None)
        group_global.pop("SECTION_301_COUNTRY", None)

    total_rate = Fraction(0)
    applied_tags: list[str] = []
    all_groups = sorted(set(group_country.keys()) | set(group_global.keys()))
    for sg in all_groups:
        c_hits = group_country.get(sg)
        g_hits = group_global.get(sg)
        # Prefer explicit country-specific heading (e.g. 9903.94.53 for EU, 9903.45.42 for GB) over catch-all global
        chosen = c_hits if c_hits else g_hits
        if not chosen:
            continue
        best_r = max(x[0] for x in chosen)
        total_rate += best_r
        # Attach only headings contributing to or matching the winning tier
        for r_val, tag in sorted(set(chosen)):
            if r_val == best_r:
                applied_tags.append(tag)
                break

    return total_rate, sorted(set(applied_tags))


def compute_drawback_eligible_ch99_rate(
    ch99_surcharges: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    base_rate: Fraction,
) -> Fraction:
    """Compute stacked CN-applicable Chapter 99 surcharge rate eligible for 19 U.S.C. 1313(j)(2) drawback (excludes Sec.232)."""
    if not ch99_surcharges:
        return Fraction(0)
    # Check Note 52(f) non-stacking specifically against Sec. 232 surcharges that actually apply to CN
    def _applies_sec232_to_cn(c: Any) -> bool:
        if not isinstance(c, dict):
            return False
        if not c.get("is_surcharge", not c.get("is_suspension_9902", False)):
            return False
        if c.get("effective_status", "active") != "active" or c.get("conditional_end_use", False):
            return False
        if not c.get("matches_primary_hts", True):
            return False
        if _infer_stacking_group(c) != "SECTION_232":
            return False
        exempt = {str(x).strip().upper() for x in (c.get("exempt_countries") or ())}
        if "CN" in exempt:
            return False
        scope = str(c.get("country_scope") or "GLOBAL")
        scoped = set(c.get("scoped_countries") or ())
        return scope in ("GLOBAL", "PROCLAMATION_SCOPED") or "CN" in scoped

    has_cn_sec232 = any(_applies_sec232_to_cn(c) for c in ch99_surcharges)
    elig_rows = [
        c
        for c in ch99_surcharges
        if isinstance(c, dict)
        and c.get("drawback_eligible", False)
        and not (has_cn_sec232 and _infer_stacking_group(c) in ("SECTION_301_NOTE52", "SECTION_301_COUNTRY"))
    ]
    if not elig_rows:
        return Fraction(0)
    rate, _ = compute_ch99_rate_for_hub(elig_rows, base_rate, "CN")
    return rate


# Statutory exclusions under 19 CFR 190.3(b) and Section 232 proclamations
INELIGIBLE_DRAWBACK_DUTY_CLASSES: frozenset[str] = frozenset({"ad_cvd", "section_232"})
ELIGIBLE_DRAWBACK_DUTY_CLASSES: frozenset[str] = frozenset(
    {"mfn_ordinary", "section_301", "section_201", "reciprocal_tariffs", "marking_304c", "mpf", "hmt"}
)


@dataclass(frozen=True)
class USITCRateSchedule:
    """Live statutory tariff schedule resolved from official USITC HTS REST API + Chapter 99 Subchapter III U.S. Notes."""

    hts_code: str
    description: str
    general_mfn_rate: Fraction | None
    column2_other_rate: Fraction | None = None
    special_raw: str = ""
    special_fta_iso2: frozenset[str] = frozenset()
    ch99_surcharges: tuple[dict[str, Any], ...] = ()
    max_observed_ch99_add_rate: Fraction = Fraction(0)
    cn_applicable_ch99_rate: Fraction | None = None
    drawback_eligible_ch99_rate: Fraction | None = None
    ch99_specific_duty_notes: tuple[str, ...] = ()
    ch99_exclusion_notices: tuple[str, ...] = ()
    ch99_conditional_notices: tuple[str, ...] = ()
    ch99_release_name: str = ""
    ch99_release_date: str = ""
    sec301_footnote_detected: bool = False
    raw_http_sha256: str = ""
    source_url: str = ""

    @property
    def hts8(self) -> str:
        return normalize_hts(self.hts_code)[:8]

    @property
    def effective_cn_ch99_rate(self) -> Fraction:
        if self.cn_applicable_ch99_rate is not None:
            return self.cn_applicable_ch99_rate
        if self.ch99_surcharges:
            r, _ = compute_ch99_rate_for_hub(
                self.ch99_surcharges,
                self.general_mfn_rate or Fraction(0),
                "CN",
            )
            return r
        return self.max_observed_ch99_add_rate

    @property
    def effective_drawback_ch99_rate(self) -> Fraction:
        if self.drawback_eligible_ch99_rate is not None:
            return self.drawback_eligible_ch99_rate
        if self.ch99_surcharges:
            return compute_drawback_eligible_ch99_rate(
                self.ch99_surcharges,
                self.general_mfn_rate or Fraction(0),
            )
        return self.max_observed_ch99_add_rate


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
    """Live SAM.gov / EU TED / USASpending procurement opportunity (None when upstream omits figures)."""

    notice_id: str
    source: str  # SAM_GOV | EU_TED | USASPENDING
    notice_type: str  # Sources Sought | Presolicitation | Solicitation | EU Contract Notice
    title: str
    agency: str
    naics_or_cpv: str
    estimated_value_usd: Fraction | None = None
    deadline: str = ""
    taa_required: bool = True
    incumbent_benchmark_unit_usd: Fraction | None = None
    our_landed_taa_unit_usd: Fraction | None = None
    assembly_origin_iso2: str = "MX"
    url: str = ""
    published_value_native: Fraction | None = None
    published_currency: str = ""
    solicitation_number: str = ""
    psc_code: str = ""
    set_aside: str = ""
    point_of_contact_email: str = ""
    point_of_contact_name: str = ""
    usaspending_benchmark: dict[str, Any] = field(default_factory=dict)
    raw_metadata: dict[str, Any] = field(default_factory=dict)
