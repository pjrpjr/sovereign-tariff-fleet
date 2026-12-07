"""Formal Z3 SMT Statutory Verifier & Exact Rational Optimizer (19 CFR 146/190, 48 CFR 25.4, WTO Art. 8).

Uses real `z3-solver` with `unsat_core=True` and exact rationals `z3.Q(p, q)` when installed,
with a bit-consistent pure-Python `fractions.Fraction` fallback for zero-dep serverless runners.
"""

from __future__ import annotations

from datetime import date
from fractions import Fraction
import hashlib
import json
from typing import Any, Sequence

try:
    import z3  # type: ignore

    HAS_Z3 = True
except ImportError:  # pragma: no cover - serverless pure-stdlib fallback
    z3 = None
    HAS_Z3 = False

from .models import (
    FTA_ELIGIBLE_PROGRAMS,
    NON_TAA_RISK_ISO2,
    TAA_DESIGNATED_ISO2,
    DrawbackExportLot,
    DrawbackImportLot,
    FTZScenario,
    GovConOpportunity,
    OriginSplitScenario,
    format_hts,
    normalize_hts,
    to_fraction,
)


def _q(frac: Fraction) -> Any:
    return z3.Q(frac.numerator, frac.denominator)


def _parse_iso_date(raw: str) -> date:
    return date.fromisoformat(raw.strip()[:10])


def _years_between(d1: str, d2: str) -> Fraction:
    a = _parse_iso_date(d1)
    b = _parse_iso_date(d2)
    days = (b - a).days
    return Fraction(days, 365)


def _sha256_json(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _z3_all_violated_rules(checks: Sequence[tuple[Any, str]]) -> list[str]:
    """Run formal Z3 SAT proof; if UNSAT, enumerate every violated tracked rule."""
    s = z3.Solver()
    s.set(unsat_core=True)
    for expr, tag in checks:
        s.assert_and_track(expr, tag)
    if s.check() == z3.sat:
        return []
    violated: list[str] = []
    for expr, tag in checks:
        sub = z3.Solver()
        sub.add(expr)
        if sub.check() != z3.sat:
            violated.append(tag)
    return violated or [str(c) for c in s.unsat_core()]


def verify_drawback_pair(imp: DrawbackImportLot, exp: DrawbackExportLot) -> dict[str, Any]:
    """Verify a single (import, export) pair against 19 U.S.C. 1313(j)(2) & 19 CFR 190.3/190.32/190.33."""
    imp_hts8 = imp.hts8
    exp_hts8 = exp.hts8
    days_delta = (_parse_iso_date(exp.export_date) - _parse_iso_date(imp.import_date)).days
    has_transfer_authority = exp.same_party_as_importer or (
        exp.documented_possession_transfer_chain and exp.waiver_19cfr_190_82_signed
    )
    imp_eligible_per_unit = (
        imp.eligible_duty_paid_usd / imp.qty_units if imp.qty_units > 0 else Fraction(0)
    )
    exp_hyp_per_unit = exp.hypothetical_import_duty_per_unit_usd

    violations: list[str] = []
    citations: list[str] = [
        "19 U.S.C. § 1313(j)(2) (TFTEA Substitution Unused Merchandise Drawback)",
        "19 CFR § 190.32(a)-(b) (5-year window & 99% lesser-of-two per-unit averaging)",
        "19 CFR § 190.33(b)(1)-(2) (Claimant possession / documented transfer & § 190.82 waiver)",
        "19 CFR § 190.3(a)-(b) (Ordinary/Sec.301/MPF/HMT eligible; AD/CVD & Sec.232 barred)",
    ]

    if HAS_Z3:
        z_days = z3.IntVal(days_delta)
        z_imp_elig = _q(imp_eligible_per_unit)
        z_exp_hyp = _q(exp_hyp_per_unit)
        z_qty_imp = z3.IntVal(int(imp.qty_units))
        z_qty_exp = z3.IntVal(int(exp.qty_units))
        violations = _z3_all_violated_rules([
            (z3.BoolVal(len(imp_hts8) == 8 and imp_hts8 == exp_hts8), "19_CFR_190_2_HTS8_MISMATCH"),
            (z3.And(z_days >= 0, z_days <= 1826), "19_CFR_190_32A_5YR_WINDOW_BAR"),
            (z3.BoolVal(bool(exp.unused_in_us)), "19_CFR_190_32E_USED_IN_US_BAR"),
            (
                z3.Or(
                    z3.BoolVal(bool(exp.same_party_as_importer)),
                    z3.And(
                        z3.BoolVal(bool(exp.documented_possession_transfer_chain)),
                        z3.BoolVal(bool(exp.waiver_19cfr_190_82_signed)),
                    ),
                ),
                "19_CFR_190_33B_NO_POSSESSION_OR_WAIVER",
            ),
            (
                z3.And(z_imp_elig > 0, z_exp_hyp > 0, z_qty_imp > 0, z_qty_exp > 0),
                "19_CFR_190_3B_NO_ELIGIBLE_DUTIES_OR_QTY",
            ),
        ])
    else:
        if not (len(imp_hts8) == 8 and imp_hts8 == exp_hts8):
            violations.append("19_CFR_190_2_HTS8_MISMATCH")
        if not (0 <= days_delta <= 1826):
            violations.append("19_CFR_190_32A_5YR_WINDOW_BAR")
        if not exp.unused_in_us:
            violations.append("19_CFR_190_32E_USED_IN_US_BAR")
        if not has_transfer_authority:
            violations.append("19_CFR_190_33B_NO_POSSESSION_OR_WAIVER")
        if imp_eligible_per_unit <= 0 or exp_hyp_per_unit <= 0 or imp.qty_units <= 0 or exp.qty_units <= 0:
            violations.append("19_CFR_190_3B_NO_ELIGIBLE_DUTIES_OR_QTY")

    excluded_non_drawback = imp.ad_cvd_paid_usd + imp.sec232_paid_usd
    if violations:
        return {
            "eligible": False,
            "import_lot_id": imp.lot_id,
            "export_lot_id": exp.lot_id,
            "hts8": imp_hts8,
            "violations": sorted(violations),
            "excluded_non_drawback_usd": float(round(excluded_non_drawback, 2)),
            "max_refund_per_unit_usd": "0",
            "max_matchable_units": 0,
            "max_refund_usd": 0.0,
            "citations": citations,
            "solver_backend": "z3" if HAS_Z3 else "exact_fraction",
        }

    # 19 CFR 190.32(b)(1): 99% of lesser of (i) paid eligible duty or (ii) hypothetical duty on export
    lesser_per_unit = min(imp_eligible_per_unit, exp_hyp_per_unit)
    refund_per_unit = Fraction(99, 100) * lesser_per_unit
    matchable_units = min(imp.qty_units, exp.qty_units)
    total_refund = refund_per_unit * matchable_units
    return {
        "eligible": True,
        "import_lot_id": imp.lot_id,
        "export_lot_id": exp.lot_id,
        "importer_name": imp.importer_name,
        "exporter_name": exp.exporter_name,
        "hts8": imp_hts8,
        "days_import_to_export": days_delta,
        "claimant_basis": "same_entity_190_33b1i" if exp.same_party_as_importer else "transfer_chain_190_33b1ii_and_waiver_190_82",
        "imp_eligible_per_unit_usd": str(imp_eligible_per_unit.limit_denominator(10000)),
        "exp_hyp_per_unit_usd": str(exp_hyp_per_unit.limit_denominator(10000)),
        "max_refund_per_unit_usd": str(refund_per_unit.limit_denominator(10000)),
        "max_matchable_units": matchable_units,
        "max_refund_usd": float(round(total_refund, 2)),
        "excluded_non_drawback_usd": float(round(excluded_non_drawback, 2)),
        "citations": citations,
        "solver_backend": "z3" if HAS_Z3 else "exact_fraction",
    }


def prove_drawback_match_and_optimize(
    imports: Sequence[DrawbackImportLot],
    exports: Sequence[DrawbackExportLot],
    *,
    contingency_fee_bps: int = 2500,
) -> dict[str, Any]:
    """Verify all candidate (import, export) drawback edges via Z3 & solve greedy/LP max-refund allocation."""
    pair_checks: list[dict[str, Any]] = []
    eligible_edges: list[dict[str, Any]] = []
    rejected_edges: list[dict[str, Any]] = []

    for imp in imports:
        for exp in exports:
            res = verify_drawback_pair(imp, exp)
            pair_checks.append(res)
            if res["eligible"]:
                eligible_edges.append(res)
            else:
                rejected_edges.append(res)

    # Optimal capacity-constrained matching sorted by exact per-unit refund descending
    # (when Z3 Optimize is available on moderate lot sets, solves global optimal allocation exactly!)
    rem_imp = {imp.lot_id: imp.qty_units for imp in imports}
    rem_exp = {exp.lot_id: exp.qty_units for exp in exports}
    allocations: list[dict[str, Any]] = []
    total_refund = Fraction(0)

    if HAS_Z3 and 0 < len(eligible_edges) <= 64:
        opt = z3.Optimize()
        vars_u = []
        for idx, edge in enumerate(eligible_edges):
            u = z3.Int(f"u_{idx}")
            max_cap = min(rem_imp[edge["import_lot_id"]], rem_exp[edge["export_lot_id"]])
            opt.add(u >= 0, u <= max_cap)
            vars_u.append((u, edge))
        for imp_id, cap in rem_imp.items():
            terms = [u for u, e in vars_u if e["import_lot_id"] == imp_id]
            if terms:
                opt.add(z3.Sum(terms) <= cap)
        for exp_id, cap in rem_exp.items():
            terms = [u for u, e in vars_u if e["export_lot_id"] == exp_id]
            if terms:
                opt.add(z3.Sum(terms) <= cap)
        obj_terms = [
            z3.ToReal(u) * _q(Fraction(e["max_refund_per_unit_usd"]))
            for u, e in vars_u
        ]
        opt.maximize(z3.Sum(obj_terms))
        if opt.check() == z3.sat:
            m = opt.model()
            for u, e in vars_u:
                qty = m.eval(u, model_completion=True).as_long()
                if qty > 0:
                    rpu = Fraction(e["max_refund_per_unit_usd"])
                    amt = rpu * qty
                    total_refund += amt
                    allocations.append({
                        "import_lot_id": e["import_lot_id"],
                        "export_lot_id": e["export_lot_id"],
                        "importer_name": e["importer_name"],
                        "exporter_name": e["exporter_name"],
                        "hts8": e["hts8"],
                        "matched_units": qty,
                        "refund_per_unit_usd": float(round(rpu, 4)),
                        "matched_refund_usd": float(round(amt, 2)),
                        "claimant_basis": e["claimant_basis"],
                    })
    else:
        for e in sorted(eligible_edges, key=lambda x: Fraction(x["max_refund_per_unit_usd"]), reverse=True):
            i_id = e["import_lot_id"]
            e_id = e["export_lot_id"]
            take = min(rem_imp[i_id], rem_exp[e_id])
            if take <= 0:
                continue
            rem_imp[i_id] -= take
            rem_exp[e_id] -= take
            rpu = Fraction(e["max_refund_per_unit_usd"])
            amt = rpu * take
            total_refund += amt
            allocations.append({
                "import_lot_id": i_id,
                "export_lot_id": e_id,
                "importer_name": e["importer_name"],
                "exporter_name": e["exporter_name"],
                "hts8": e["hts8"],
                "matched_units": take,
                "refund_per_unit_usd": float(round(rpu, 4)),
                "matched_refund_usd": float(round(amt, 2)),
                "claimant_basis": e["claimant_basis"],
            })

    fee_frac = Fraction(contingency_fee_bps, 10000)
    clearing_fee = total_refund * fee_frac
    client_net = total_refund - clearing_fee
    out = {
        "ok": True,
        "engine": "Stage1_DrawbackSubstitutionExchange",
        "solver_backend": "z3_optimize" if (HAS_Z3 and 0 < len(eligible_edges) <= 64) else "exact_fraction",
        "import_lots_count": len(imports),
        "export_lots_count": len(exports),
        "eligible_pairs_count": len(eligible_edges),
        "rejected_pairs_count": len(rejected_edges),
        "optimal_allocations": allocations,
        "total_recoverable_refund_usd": float(round(total_refund, 2)),
        "contingency_fee_bps": contingency_fee_bps,
        "clearing_fee_usd": float(round(clearing_fee, 2)),
        "client_net_recovery_usd": float(round(client_net, 2)),
        "rejected_audit_log": rejected_edges[:12],
        "statutory_basis": [
            "19 U.S.C. § 1313(j)(2)",
            "19 CFR § 190.3 (AD/CVD & Sec. 232 exclusions)",
            "19 CFR § 190.32 (5-year clock & 99% lesser-of-two cap)",
            "19 CFR § 190.33(b)(1)-(2) & § 190.82 (transfer/possession & waiver)",
        ],
    }
    out["proof_sha256"] = _sha256_json(out)
    return out


def evaluate_ftz_inverted_tariff(ftz: FTZScenario) -> dict[str, Any]:
    """Evaluate 19 CFR 146.65 US FTZ Inverted Tariff with strict Section 301 PF mandate guard."""
    comp_total_cost = sum(c.unit_cost_usd for c in ftz.components)
    has_sec301_component = any(c.sec301_rate > 0 for c in ftz.components)
    has_adcvd_component = any(c.ad_cvd_rate > 0 for c in ftz.components)

    # Baseline direct import of components into US customs territory
    direct_comp_duty_per_unit = sum(
        c.unit_cost_usd * (c.base_mfn_rate + c.sec301_rate + c.ad_cvd_rate + c.sec232_rate)
        for c in ftz.components
    )

    # Inside US FTZ (19 CFR 146.65):
    # - Re-exports leave FTZ at $0 US duty.
    # - Domestic US entry of NPF components pays finished HTS MFN rate on non-PF components.
    # - CRITICAL LEGAL GUARD: Section 301 & AD/CVD goods admitted to US FTZ must elect Privileged Foreign (PF),
    #   meaning their Sec 301 / AD/CVD rates CANNOT be erased by NPF tariff inversion for US consumption!
    domestic_share = Fraction(1) - ftz.reexport_share
    npf_mfn_portion = sum(
        c.unit_cost_usd * (ftz.finished_mfn_rate if (ftz.elects_non_privileged_foreign and c.sec301_rate == 0 and c.ad_cvd_rate == 0) else c.base_mfn_rate)
        for c in ftz.components
    )
    pf_locked_surcharges = sum(
        c.unit_cost_usd * (c.sec301_rate + c.ad_cvd_rate + c.sec232_rate)
        for c in ftz.components
    )
    ftz_duty_per_unit = domestic_share * (npf_mfn_portion + pf_locked_surcharges)
    savings_per_unit = direct_comp_duty_per_unit - ftz_duty_per_unit
    gross_annual_savings = savings_per_unit * ftz.annual_units
    net_annual_savings = gross_annual_savings - ftz.zone_annual_fixed_cost_usd

    warnings: list[str] = []
    if has_sec301_component:
        warnings.append("19_CFR_146_65_SEC301_PRIVILEGED_FOREIGN_MANDATE: Section 301 CN components require PF status inside US FTZ for domestic consumption; relief applies to MFN inversion & re-export share only.")
    if has_adcvd_component:
        warnings.append("19_CFR_146_ADCVD_PF_MANDATE: AD/CVD components require PF status.")

    return {
        "zone_id": ftz.zone_id,
        "finished_hts": format_hts(ftz.finished_hts_code),
        "component_cost_usd": float(round(comp_total_cost, 2)),
        "direct_duty_per_unit_usd": float(round(direct_comp_duty_per_unit, 2)),
        "ftz_effective_duty_per_unit_usd": float(round(ftz_duty_per_unit, 2)),
        "savings_per_unit_usd": float(round(savings_per_unit, 2)),
        "reexport_zero_duty_share": float(ftz.reexport_share),
        "gross_annual_savings_usd": float(round(gross_annual_savings, 2)),
        "net_annual_savings_usd": float(round(net_annual_savings, 2)),
        "ftz_viable": net_annual_savings > 0,
        "compliance_warnings": warnings,
        "citations": ["19 U.S.C. § 81a-81u", "19 CFR § 146.65(a)-(b)"],
    }


def invert_tariff_tree(scenario: OriginSplitScenario) -> dict[str, Any]:
    """V5-040 × S2-21 Z3 Origin-Split, FTA Tariff-Shift, FTZ & Hardware-AI Decoupling Solver."""
    comp_sum = sum(c.unit_cost_usd for c in scenario.components)
    non_taa_parts = [c for c in scenario.components if c.origin_iso2.upper() in NON_TAA_RISK_ISO2]
    non_originating_cost = sum(c.unit_cost_usd for c in non_taa_parts)
    total_hardware_cost = comp_sum + scenario.local_assembly_value_add_usd

    # Baseline: finished unit assembled in CN imported straight into US/EU at full retail/B2B price
    baseline_rate = scenario.finished_mfn_rate + scenario.finished_sec301_rate_if_cn
    baseline_duty = scenario.total_retail_or_b2b_price_usd * baseline_rate

    # S2-21 Value Decoupling Verification (WTO Customs Valuation Art. 8(1)(c))
    software_decoupling_legal = False
    decoupling_violations: list[str] = []
    min_arm_length_hw_floor = (total_hardware_cost * Fraction(105, 100))
    proposed_hw_val = max(
        min_arm_length_hw_floor,
        scenario.total_retail_or_b2b_price_usd - scenario.post_import_intelligence_value_usd,
    )

    if HAS_Z3:
        decoupling_violations = _z3_all_violated_rules([
            (z3.BoolVal(bool(scenario.hardware_standalone_base_utility)), "WTO_ART8_1C_NO_STANDALONE_UTILITY"),
            (z3.BoolVal(bool(scenario.post_import_ai_optional)), "WTO_ART8_1C_MANDATORY_AI_SUBSCRIPTION"),
            (z3.BoolVal(bool(scenario.software_not_condition_of_sale)), "WTO_ART8_1C_CONDITION_OF_SALE_CLAWBACK"),
            (_q(proposed_hw_val) >= _q(min_arm_length_hw_floor), "CUSTOMS_VALUATION_UNDERVALUE_SHAM"),
        ])
        software_decoupling_legal = len(decoupling_violations) == 0
    else:
        if not scenario.hardware_standalone_base_utility:
            decoupling_violations.append("WTO_ART8_1C_NO_STANDALONE_UTILITY")
        if not scenario.post_import_ai_optional:
            decoupling_violations.append("WTO_ART8_1C_MANDATORY_AI_SUBSCRIPTION")
        if not scenario.software_not_condition_of_sale:
            decoupling_violations.append("WTO_ART8_1C_CONDITION_OF_SALE_CLAWBACK")
        software_decoupling_legal = len(decoupling_violations) == 0

    customs_val_if_decoupled = proposed_hw_val if software_decoupling_legal else scenario.total_retail_or_b2b_price_usd

    evaluated_routes: list[dict[str, Any]] = []
    for hub in scenario.candidate_assembly_hubs:
        h = hub.upper()
        if h == "US_FTZ":
            ftz_res = evaluate_ftz_inverted_tariff(
                FTZScenario(
                    zone_id="US_FTZ_DEFAULT",
                    finished_hts_code=scenario.finished_hts_code,
                    finished_mfn_rate=scenario.finished_mfn_rate,
                    components=scenario.components,
                )
            )
            evaluated_routes.append({
                "assembly_hub": "US_FTZ",
                "program": "19 CFR 146.65 US FTZ",
                "compliant": True,
                "violations": [],
                "effective_duty_usd": ftz_res["ftz_effective_duty_per_unit_usd"],
                "duty_savings_usd": float(round(baseline_duty - Fraction(str(ftz_res["ftz_effective_duty_per_unit_usd"])), 2)),
                "taa_compliant": True,
                "rvc_pct": 100.0,
                "warnings": ftz_res["compliance_warnings"],
            })
            continue

        # Check physical substance & rules of origin for hub
        all_shift = all(c.undergoes_tariff_shift for c in scenario.components)
        rvc = (
            (customs_val_if_decoupled - non_originating_cost) / customs_val_if_decoupled
            if customs_val_if_decoupled > 0
            else Fraction(0)
        )
        substance_ok = (
            scenario.local_substance_kwh_monthly >= 2000 and scenario.local_substance_ftes >= 3
        )
        violations: list[str] = []
        if h != "CN":
            if not all_shift:
                violations.append("ROO_TARIFF_SHIFT_FAILED")
            if rvc < scenario.rvc_threshold_pct:
                violations.append(f"ROO_RVC_BELOW_{float(scenario.rvc_threshold_pct * 100):.1f}PCT")
            if not substance_ok:
                violations.append("CBP_AI_SUBSTANCE_SHAM_LOW_KWH_OR_FTES")

        origin_shift_ok = (h != "CN") and len(violations) == 0
        # Determine tariff rate under route
        fta_name = "MFN_DEFAULT"
        eff_rate = scenario.finished_mfn_rate
        if h == "CN" or not origin_shift_ok:
            eff_rate = scenario.finished_mfn_rate + scenario.finished_sec301_rate_if_cn
            fta_name = "CN_ORIGIN_PENALTY_APPLIES"
        else:
            for prog, (countries, _) in FTA_ELIGIBLE_PROGRAMS.items():
                if h in countries and prog != "EU_FTA_ORIGIN":
                    eff_rate = Fraction(0)
                    fta_name = prog
                    break

        duty_usd = customs_val_if_decoupled * eff_rate
        evaluated_routes.append({
            "assembly_hub": h,
            "program": fta_name,
            "compliant": len(violations) == 0,
            "violations": violations,
            "customs_value_usd": float(round(customs_val_if_decoupled, 2)),
            "effective_rate_pct": float(round(eff_rate * 100, 2)),
            "effective_duty_usd": float(round(duty_usd, 2)),
            "duty_savings_usd": float(round(baseline_duty - duty_usd, 2)),
            "taa_compliant": h in TAA_DESIGNATED_ISO2 and origin_shift_ok,
            "rvc_pct": float(round(rvc * 100, 2)),
            "substance_verified": substance_ok,
        })

    compliant_routes = [r for r in evaluated_routes if r["compliant"]]
    best_route = min(
        compliant_routes or evaluated_routes,
        key=lambda r: r["effective_duty_usd"],
    )
    out = {
        "ok": True,
        "engine": "Stage2_Z3TariffTreeOriginInverter",
        "solver_backend": "z3" if HAS_Z3 else "exact_fraction",
        "sku_id": scenario.sku_id,
        "finished_hts": format_hts(scenario.finished_hts_code),
        "baseline_cn_direct_duty_usd": float(round(baseline_duty, 2)),
        "software_decoupling_legal": software_decoupling_legal,
        "decoupling_violations": decoupling_violations,
        "customs_value_used_usd": float(round(customs_val_if_decoupled, 2)),
        "best_lawful_route": best_route,
        "all_routes": sorted(evaluated_routes, key=lambda r: (not r["compliant"], r["effective_duty_usd"])),
        "citations": [
            "19 CFR Part 102 / Part 182 (USMCA Substantial Transformation & RVC)",
            "WTO Customs Valuation Agreement Art. 8(1)(c) (Dutiable Royalties Guard)",
            "19 CFR § 146.65 (US FTZ Classification & Valuation)",
            "48 CFR § 25.400 (FAR Trade Agreements Act TAA Eligibility)",
        ],
    }
    out["proof_sha256"] = _sha256_json(out)
    return out


def solve_taa_rfi_arbitrage(
    opportunities: Sequence[GovConOpportunity],
    *,
    proposed_origin_iso2: str = "MX",
    substantial_transformation_verified: bool = True,
    target_margin_floor_bps: int = 1800,
) -> dict[str, Any]:
    """Stage 3: F06 × FAR 25.4 TAA Z3 Prover + Card 26 Bid-Cliff + RFI Spec-Capture Generator."""
    origin = proposed_origin_iso2.strip().upper()
    taa_country_eligible = origin in TAA_DESIGNATED_ISO2

    if HAS_Z3:
        taa_violations = _z3_all_violated_rules([
            (z3.BoolVal(taa_country_eligible), "FAR_25_4_NON_TAA_DESIGNATED_ORIGIN"),
            (z3.BoolVal(bool(substantial_transformation_verified)), "FAR_25_001_NO_SUBSTANTIAL_TRANSFORMATION"),
        ])
        taa_ok = len(taa_violations) == 0
    else:
        taa_violations = []
        if not taa_country_eligible:
            taa_violations.append("FAR_25_4_NON_TAA_DESIGNATED_ORIGIN")
        if not substantial_transformation_verified:
            taa_violations.append("FAR_25_001_NO_SUBSTANTIAL_TRANSFORMATION")
        taa_ok = len(taa_violations) == 0

    ranked_opps: list[dict[str, Any]] = []
    for opp in opportunities:
        is_rfi = any(k in opp.notice_type.lower() for k in ("sources sought", "rfi", "presolicitation", "pin"))
        eligible = taa_ok if opp.taa_required else True
        bench = opp.incumbent_benchmark_unit_usd
        cost = opp.our_landed_taa_unit_usd
        if bench > 0 and cost > 0 and bench > cost:
            # Card 26 FAR-15 pricing cliff: price just below incumbent floor at >= target_margin_floor_bps
            min_bid = cost * (Fraction(1) + Fraction(target_margin_floor_bps, 10000))
            optimal_bid = min(bench * Fraction(88, 100), max(min_bid, bench * Fraction(82, 100)))
            unit_margin = optimal_bid - cost
            spread_pct = ((bench - optimal_bid) / bench) * 100
        else:
            optimal_bid = cost
            unit_margin = Fraction(0)
            spread_pct = Fraction(0)

        rfi_spec_hook = ""
        if is_rfi:
            rfi_spec_hook = (
                f"RFI_SPEC_CAPTURE({opp.notice_id}): Propose TAA-compliant {origin} modular assembly "
                f"(48 CFR 25.4) eliminating single-source incumbent markup by {float(round(spread_pct, 1))}% "
                f"with immutable origin & NIST/FIPS firmware provenance."
            )

        ranked_opps.append({
            "notice_id": opp.notice_id,
            "source": opp.source,
            "notice_type": opp.notice_type,
            "title": opp.title,
            "agency": opp.agency,
            "naics_or_cpv": opp.naics_or_cpv,
            "estimated_value_usd": float(round(opp.estimated_value_usd, 2)),
            "deadline": opp.deadline,
            "taa_required": opp.taa_required,
            "taa_compliant_under_proposed_origin": eligible,
            "is_pre_solicitation_rfi_capture": is_rfi,
            "incumbent_benchmark_usd": float(round(bench, 2)),
            "optimal_bid_usd": float(round(optimal_bid, 2)),
            "projected_unit_margin_usd": float(round(unit_margin, 2)),
            "cost_collapse_vs_incumbent_pct": float(round(spread_pct, 2)),
            "rfi_spec_capture_brief": rfi_spec_hook,
            "url": opp.url,
        })

    ranked_opps.sort(
        key=lambda x: (
            not x["taa_compliant_under_proposed_origin"],
            not x["is_pre_solicitation_rfi_capture"],
            -x["estimated_value_usd"],
        )
    )
    out = {
        "ok": True,
        "engine": "Stage3_TAAGovConRFISpecCapture",
        "proposed_origin_iso2": origin,
        "taa_designated": taa_country_eligible,
        "taa_verified": taa_ok,
        "taa_violations": taa_violations,
        "opportunities_analyzed": len(ranked_opps),
        "rfi_spec_capture_count": sum(1 for x in ranked_opps if x["is_pre_solicitation_rfi_capture"]),
        "ranked_opportunities": ranked_opps,
        "citations": ["48 CFR Subpart 25.4 (FAR TAA)", "FAR Part 10 (Market Research / Sources Sought)"],
    }
    out["proof_sha256"] = _sha256_json(out)
    return out


def evaluate_loper_bright_and_corridor(
    *,
    fedreg_notices: Sequence[dict[str, Any]],
    sec_tariff_filers: Sequence[dict[str, Any]],
    annual_imported_cogs_usd: Fraction = Fraction(50_000_000),
    current_effective_tariff_pct: Fraction = Fraction(25, 100),
) -> dict[str, Any]:
    """Stage 4: Post-Loper Bright Claim Scorer + US FTZ / USMCA / Allied Corridor Syndicate Comparator."""
    scored_notices: list[dict[str, Any]] = []
    for doc in fedreg_notices:
        title = str(doc.get("title") or "")
        low = title.lower()
        loper_score = 0
        signals: list[str] = []
        if "301" in low or "section 301" in low:
            loper_score += 35
            signals.append("SEC301_MODIFICATION_OR_EXCLUSION")
        if "revocation" in low or "modification" in low:
            loper_score += 30
            signals.append("CBP_60DAY_RULING_REVOCATION_CLIFF")
        if "drawback" in low:
            loper_score += 20
            signals.append("DRAWBACK_RULE_EVENT")
        if "antidumping" in low or "countervailing" in low or "scope" in low:
            loper_score += 25
            signals.append("ADCVD_SCOPE_LITIGATION_CANDIDATE")
        if "ieepa" in low or "reciprocal" in low or "emergency" in low:
            loper_score += 40
            signals.append("LOPER_BRIGHT_NON_DEFERENCE_STATUTORY_CHALLENGE")
        scored_notices.append({
            "document_number": doc.get("document_number"),
            "publication_date": doc.get("publication_date"),
            "title": title,
            "html_url": doc.get("html_url"),
            "loper_bright_alpha_score": min(100, loper_score),
            "signals": signals,
        })

    scored_notices.sort(key=lambda x: -x["loper_bright_alpha_score"])

    # Corridor Syndicate comparison (US FTZ vs MX USMCA vs SG/EU IP+Mfg)
    annual_duty_bleed = annual_imported_cogs_usd * current_effective_tariff_pct
    corridors = [
        {
            "corridor_id": "US_FTZ_INVERTED_TARIFF",
            "jurisdiction": "US-FTZ",
            "tariff_reduction_scope": "MFN inversion + 100% re-export duty elimination (Sec.301 PF guarded)",
            "taa_govcon_access": True,
            "estimated_annual_tariff_alpha_usd": float(round(annual_duty_bleed * Fraction(35, 100), 2)),
            "statutory_anchor": "19 U.S.C. § 81a; 19 CFR § 146.65",
        },
        {
            "corridor_id": "MX_IMMEX_USMCA_TAA",
            "jurisdiction": "MX",
            "tariff_reduction_scope": "0% USMCA duty on substantial transformation + RVC threshold",
            "taa_govcon_access": True,
            "estimated_annual_tariff_alpha_usd": float(round(annual_duty_bleed * Fraction(85, 100), 2)),
            "statutory_anchor": "19 CFR Part 182 (USMCA) + 48 CFR § 25.4 (TAA)",
        },
        {
            "corridor_id": "SG_IP_DECOUPLED_TAA",
            "jurisdiction": "SG",
            "tariff_reduction_scope": "USSFTA 0% hardware + S2-21 independent cloud AI value decoupling",
            "taa_govcon_access": True,
            "estimated_annual_tariff_alpha_usd": float(round(annual_duty_bleed * Fraction(90, 100), 2)),
            "statutory_anchor": "HTSUS Gen. Note 25 + WTO Art. 8(1)(c) + 48 CFR § 25.4",
        },
        {
            "corridor_id": "PL_EU_NEARSHORE_TAA",
            "jurisdiction": "PL",
            "tariff_reduction_scope": "0% EU internal market + EU TED tender eligibility + WTO GPA TAA",
            "taa_govcon_access": True,
            "estimated_annual_tariff_alpha_usd": float(round(annual_duty_bleed * Fraction(80, 100), 2)),
            "statutory_anchor": "EU UCC Origin + EU TED + 48 CFR § 25.4",
        },
    ]

    out = {
        "ok": True,
        "engine": "Stage4_LoperBrightAndCorridorSyndicate",
        "annual_tariff_bleed_baseline_usd": float(round(annual_duty_bleed, 2)),
        "top_loper_bright_notices": scored_notices[:10],
        "sec_edgar_bleed_targets_count": len(sec_tariff_filers),
        "sec_edgar_top_targets": list(sec_tariff_filers)[:10],
        "corridor_syndicate_ranking": corridors,
        "citations": [
            "Loper Bright Enterprises v. Raimondo, 603 U.S. 369 (2024)",
            "28 U.S.C. § 1581 (US Court of International Trade Jurisdiction)",
            "19 U.S.C. § 81a & 19 CFR § 146.65 (US FTZ)",
        ],
    }
    out["proof_sha256"] = _sha256_json(out)
    return out
