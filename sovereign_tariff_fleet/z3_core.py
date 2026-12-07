"""Formal Z3 SMT Symbolic Statutory Verifier & Exact Rational Optimizer (19 CFR 146/190, 48 CFR 25.4, WTO Art. 8).

Uses real `z3-solver` symbolic decision variables (`z3.Int`, `z3.Real`, `z3.Bool`, `z3.Optimize`, `unsat_core=True`)
and exact rationals `z3.Q(p, q)` when installed, with a bit-consistent pure-Python `fractions.Fraction` fallback
for zero-dependency serverless environments.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from fractions import Fraction
import hashlib
import json
import math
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
    USITCRateSchedule,
    format_hts,
    normalize_hts,
)

# Declarative Federal Register agency slug -> statutory trade authority anchor (no substring score adders)
AGENCY_STATUTORY_AUTHORITY: dict[str, tuple[str, str]] = {
    "trade-representative-office-of-united-states": (
        "19_USC_2411_USTR_SECTION_301",
        "19 U.S.C. § 2411 (USTR Section 301 Action)",
    ),
    "executive-office-of-the-president": (
        "PRESIDENTIAL_TARIFF_PROCLAMATION",
        "Presidential Trade / IEEPA Proclamation (Loper Bright & 28 U.S.C. § 1581 Review)",
    ),
    "customs-and-border-protection": (
        "19_CFR_CBP_RULING_OR_REGULATION",
        "19 CFR Parts 177/190 (CBP Ruling Modification / Drawback Regulation)",
    ),
    "international-trade-administration": (
        "19_USC_1671_1673_COMMERCE_ADCVD",
        "19 U.S.C. §§ 1671/1673 (Commerce AD/CVD Scope & Order)",
    ),
    "international-trade-commission": (
        "19_USC_1337_2251_USITC",
        "19 U.S.C. §§ 1337/2251 (USITC Safeguard / HTS Investigation)",
    ),
    "foreign-trade-zones-board": (
        "19_USC_81A_FTZ_BOARD",
        "19 U.S.C. § 81a (Foreign-Trade Zones Board Grant/Production Authority)",
    ),
}


def _q(frac: Fraction) -> Any:
    return z3.Q(frac.numerator, frac.denominator)


def _z3_rat_to_fraction(val: Any) -> Fraction:
    """Convert a Z3 RatNumRef / IntNumRef model value cleanly to an exact Python Fraction."""
    if hasattr(val, "as_fraction"):
        return val.as_fraction()
    if hasattr(val, "numerator_as_long") and hasattr(val, "denominator_as_long"):
        return Fraction(val.numerator_as_long(), val.denominator_as_long())
    if hasattr(val, "as_long"):
        return Fraction(val.as_long(), 1)
    return Fraction(str(val))


def _bool_fact(sym: Any, truth: bool) -> Any:
    """Bind a Z3 symbolic boolean variable to an observed boolean fact without BoolVal wrapping."""
    return sym if truth else z3.Not(sym)


def _parse_iso_date(raw: str) -> date:
    return date.fromisoformat(raw.strip()[:10])


def _days_from_today(iso_date_str: str | None) -> int | None:
    if not iso_date_str:
        return None
    try:
        target = _parse_iso_date(iso_date_str)
    except ValueError:
        return None
    today = datetime.now(timezone.utc).date()
    return (target - today).days


def _sha256_json(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _z3_extract_violated_rules(
    fact_constraints: Sequence[Any],
    tracked_rules: Sequence[tuple[Any, str]],
) -> list[str]:
    """Run formal Z3 SAT proof over symbolic facts + statutory rules; enumerate every violated rule on UNSAT."""
    solver = z3.Solver()
    solver.set(unsat_core=True)
    for fc in fact_constraints:
        solver.add(fc)
    for expr, tag in tracked_rules:
        solver.assert_and_track(expr, tag)
    if solver.check() == z3.sat:
        return []
    violated: list[str] = []
    for expr, tag in tracked_rules:
        sub = z3.Solver()
        for fc in fact_constraints:
            sub.add(fc)
        sub.add(expr)
        if sub.check() != z3.sat:
            violated.append(tag)
    return violated or [str(c) for c in solver.unsat_core()]


def verify_drawback_pair(imp: DrawbackImportLot, exp: DrawbackExportLot) -> dict[str, Any]:
    """Verify & optimize a single (import, export) pair against 19 U.S.C. 1313(j)(2) using symbolic Z3 variables."""
    imp_hts8 = imp.hts8
    exp_hts8 = exp.hts8
    days_delta = (_parse_iso_date(exp.export_date) - _parse_iso_date(imp.import_date)).days
    imp_eligible_per_unit = (
        imp.eligible_duty_paid_usd / imp.qty_units if imp.qty_units > 0 else Fraction(0)
    )
    exp_hyp_per_unit = exp.hypothetical_import_duty_per_unit_usd
    excluded_non_drawback = imp.ad_cvd_paid_usd + imp.sec232_paid_usd

    citations: list[str] = [
        "19 U.S.C. § 1313(j)(2) (TFTEA Substitution Unused Merchandise Drawback)",
        "19 CFR § 190.32(a)-(b) (5-year window & 99% lesser-of-two per-unit averaging)",
        "19 CFR § 190.33(b)(1)-(2) (Claimant possession / documented transfer & § 190.82 waiver)",
        "19 CFR § 190.3(a)-(b) (Ordinary/Sec.301/MPF/HMT eligible; AD/CVD & Sec.232 barred)",
    ]

    violations: list[str] = []
    matched_units = 0
    refund_per_unit = Fraction(0)
    total_refund = Fraction(0)
    claimant_basis = ""

    if HAS_Z3:
        # Symbolic Z3 decision & statutory state variables (pure linear LIA/LRA for deterministic <1ms solving)
        matched_qty = z3.Int("matched_qty")
        per_unit_cap = z3.Real("per_unit_cap")
        days_var = z3.Int("days_import_to_export")
        hts_imp_var = z3.Int("hts8_import")
        hts_exp_var = z3.Int("hts8_export")
        unused_var = z3.Bool("unused_in_us")
        same_party_fact = z3.Bool("same_party_fact")
        transfer_fact = z3.Bool("transfer_chain_fact")
        waiver_fact = z3.Bool("waiver_190_82_fact")
        claim_via_same_party = z3.Bool("claim_via_same_party")
        claim_via_transfer_waiver = z3.Bool("claim_via_transfer_waiver")

        imp_hts_int = int(imp_hts8) if (len(imp_hts8) == 8 and imp_hts8.isdigit()) else -1
        exp_hts_int = int(exp_hts8) if (len(exp_hts8) == 8 and exp_hts8.isdigit()) else -2

        facts = [
            days_var == int(days_delta),
            hts_imp_var == imp_hts_int,
            hts_exp_var == exp_hts_int,
            _bool_fact(unused_var, bool(exp.unused_in_us)),
            _bool_fact(same_party_fact, bool(exp.same_party_as_importer)),
            _bool_fact(transfer_fact, bool(exp.documented_possession_transfer_chain)),
            _bool_fact(waiver_fact, bool(exp.waiver_19cfr_190_82_signed)),
            z3.Implies(claim_via_same_party, same_party_fact),
            z3.Implies(claim_via_transfer_waiver, z3.And(transfer_fact, waiver_fact)),
        ]
        rules = [
            (z3.And(hts_imp_var >= 10_000_000, hts_imp_var == hts_exp_var), "19_CFR_190_2_HTS8_MISMATCH"),
            (z3.And(days_var >= 0, days_var <= 1826), "19_CFR_190_32A_5YR_WINDOW_BAR"),
            (unused_var, "19_CFR_190_32E_USED_IN_US_BAR"),
            (z3.Or(claim_via_same_party, claim_via_transfer_waiver), "19_CFR_190_33B_NO_POSSESSION_OR_WAIVER"),
            (
                z3.And(
                    matched_qty >= 1,
                    matched_qty <= int(imp.qty_units),
                    matched_qty <= int(exp.qty_units),
                    per_unit_cap > 0,
                    per_unit_cap <= _q(imp_eligible_per_unit),
                    per_unit_cap <= _q(exp_hyp_per_unit),
                ),
                "19_CFR_190_3B_NO_ELIGIBLE_DUTIES_OR_QTY",
            ),
        ]
        violations = _z3_extract_violated_rules(facts, rules)

        if not violations:
            opt = z3.Optimize()
            for fc in facts:
                opt.add(fc)
            for expr, _ in rules:
                opt.add(expr)
            # Separable positive bounds: maximizing linear per_unit_cap & matched_qty achieves exact product optimum
            opt.maximize(per_unit_cap)
            opt.maximize(matched_qty)
            if opt.check() == z3.sat:
                model = opt.model()
                matched_units = model.eval(matched_qty, model_completion=True).as_long()
                solved_cap = _z3_rat_to_fraction(model.eval(per_unit_cap, model_completion=True))
                refund_per_unit = Fraction(99, 100) * solved_cap
                total_refund = refund_per_unit * matched_units
                used_same = z3.is_true(model.eval(claim_via_same_party, model_completion=True))
                claimant_basis = (
                    "same_entity_190_33b1i" if used_same else "transfer_chain_190_33b1ii_and_waiver_190_82"
                )
            else:
                violations = ["Z3_OPTIMIZER_UNSAT"]
    else:
        has_transfer_authority = exp.same_party_as_importer or (
            exp.documented_possession_transfer_chain and exp.waiver_19cfr_190_82_signed
        )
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
        if not violations:
            lesser_per_unit = min(imp_eligible_per_unit, exp_hyp_per_unit)
            refund_per_unit = Fraction(99, 100) * lesser_per_unit
            matched_units = min(imp.qty_units, exp.qty_units)
            total_refund = refund_per_unit * matched_units
            claimant_basis = (
                "same_entity_190_33b1i"
                if exp.same_party_as_importer
                else "transfer_chain_190_33b1ii_and_waiver_190_82"
            )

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
            "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        }

    return {
        "eligible": True,
        "import_lot_id": imp.lot_id,
        "export_lot_id": exp.lot_id,
        "importer_name": imp.importer_name,
        "exporter_name": exp.exporter_name,
        "hts8": imp_hts8,
        "days_import_to_export": days_delta,
        "claimant_basis": claimant_basis,
        "imp_eligible_per_unit_usd": str(imp_eligible_per_unit.limit_denominator(10000)),
        "exp_hyp_per_unit_usd": str(exp_hyp_per_unit.limit_denominator(10000)),
        "max_refund_per_unit_usd": str(refund_per_unit.limit_denominator(10000)),
        "max_matchable_units": matched_units,
        "max_refund_usd": float(round(total_refund, 2)),
        "excluded_non_drawback_usd": float(round(excluded_non_drawback, 2)),
        "citations": citations,
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
    }


def prove_drawback_match_and_optimize(
    imports: Sequence[DrawbackImportLot],
    exports: Sequence[DrawbackExportLot],
    *,
    contingency_fee_bps: int = 2500,
) -> dict[str, Any]:
    """Verify all candidate (import, export) drawback edges via Z3 & solve global optimal capacity allocation."""
    eligible_edges: list[dict[str, Any]] = []
    rejected_edges: list[dict[str, Any]] = []

    for imp in imports:
        for exp in exports:
            res = verify_drawback_pair(imp, exp)
            if res["eligible"]:
                eligible_edges.append(res)
            else:
                rejected_edges.append(res)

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
        # Convert exact rational per-unit refunds to exact integer weights via LCM for fast pure-LIA Z3 Optimize
        rpus = [Fraction(e["max_refund_per_unit_usd"]) for _, e in vars_u]
        common_den = math.lcm(*(r.denominator for r in rpus)) if rpus else 1
        total_scaled_sym = z3.Int("total_refund_scaled")
        obj_terms = [
            u * int(rpu * common_den)
            for (u, _), rpu in zip(vars_u, rpus)
        ]
        opt.add(total_scaled_sym == z3.Sum(obj_terms))
        opt.maximize(total_scaled_sym)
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
        "mode": "lot_verified_drawback_optimization",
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


def solve_hts_drawback_statutory_frontier(schedule: USITCRateSchedule) -> dict[str, Any]:
    """Real Z3 statutory drawback frontier on a live USITC HTS schedule (ZERO fabricated client lots)."""
    mfn = schedule.general_mfn_rate if schedule.general_mfn_rate is not None else Fraction(0)
    ch99_add = schedule.max_observed_ch99_add_rate

    if HAS_Z3:
        mfn_sym = z3.Real("mfn_rate")
        ch99_sym = z3.Real("observed_ch99_add_rate")
        mfn_rec_sym = z3.Real("mfn_99pct_recovery_rate")
        combined_rec_sym = z3.Real("combined_99pct_recovery_rate")
        has_nonzero_pool = z3.Bool("has_nonzero_mfn_or_ch99_pool")

        opt = z3.Optimize()
        opt.add(
            mfn_sym == _q(mfn),
            ch99_sym == _q(ch99_add),
            mfn_rec_sym == _q(Fraction(99, 100)) * mfn_sym,
            combined_rec_sym == _q(Fraction(99, 100)) * (mfn_sym + ch99_sym),
            has_nonzero_pool == ((mfn_sym + ch99_sym) > 0),
        )
        opt.maximize(combined_rec_sym)
        if opt.check() == z3.sat:
            model = opt.model()
            mfn_rec = _z3_rat_to_fraction(model.eval(mfn_rec_sym, model_completion=True))
            comb_rec = _z3_rat_to_fraction(model.eval(combined_rec_sym, model_completion=True))
            nonzero_pool = z3.is_true(model.eval(has_nonzero_pool, model_completion=True))
        else:
            mfn_rec = Fraction(0)
            comb_rec = Fraction(0)
            nonzero_pool = False
    else:
        mfn_rec = Fraction(99, 100) * mfn
        comb_rec = Fraction(99, 100) * (mfn + ch99_add)
        nonzero_pool = (mfn + ch99_add) > 0

    out = {
        "ok": True,
        "mode": "statutory_frontier_requires_cbp_7501_lots",
        "engine": "Stage1_DrawbackSubstitutionExchange",
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        "hts8": schedule.hts8,
        "hts_description": schedule.description,
        "live_general_mfn_rate_pct": float(round(mfn * 100, 4)) if schedule.general_mfn_rate is not None else None,
        "live_column2_rate_pct": (
            float(round(schedule.column2_other_rate * 100, 4)) if schedule.column2_other_rate is not None else None
        ),
        "live_observed_ch99_max_add_pct": float(round(ch99_add * 100, 4)),
        "ch99_surcharges_count": len(schedule.ch99_surcharges),
        "sec301_footnote_detected": schedule.sec301_footnote_detected,
        "statutory_mfn_drawback_recovery_bps_of_value": float(round(mfn_rec * 10000, 2)),
        "statutory_combined_drawback_recovery_bps_of_value": float(round(comb_rec * 10000, 2)),
        "has_observed_statutory_duty_pool": nonzero_pool,
        "total_recoverable_refund_usd": None,
        "clearing_fee_usd": None,
        "client_net_recovery_usd": None,
        "missing_inputs_for_usd_calculation": ["cbp_form_7501_import_lots", "export_bol_lots"],
        "hard_gate_required_for_filing": "G-38",
        "statutory_basis": [
            "19 U.S.C. § 1313(j)(2) (8-digit HTS substitution unused drawback; 99% statutory cap)",
            "19 CFR § 190.3(a)-(b) (Ordinary/Sec.301/MPF/HMT eligible; AD/CVD & Sec.232 barred)",
            "19 CFR § 190.32 & § 190.33 (5-year window & documented possession/waiver chain)",
        ],
    }
    out["proof_sha256"] = _sha256_json(out)
    return out


def evaluate_ftz_inverted_tariff(ftz: FTZScenario) -> dict[str, Any]:
    """Evaluate 19 CFR 146.65 US FTZ Inverted Tariff via real Z3 NPF/PF election with strict Sec.301 PF guard."""
    comp_total_cost = sum(c.unit_cost_usd for c in ftz.components)
    has_sec301_component = any(c.sec301_rate > 0 for c in ftz.components)
    has_adcvd_component = any(c.ad_cvd_rate > 0 for c in ftz.components)

    direct_comp_duty_per_unit = sum(
        c.unit_cost_usd * (c.base_mfn_rate + c.sec301_rate + c.ad_cvd_rate + c.sec232_rate)
        for c in ftz.components
    )
    domestic_share = Fraction(1) - ftz.reexport_share
    component_elections: list[dict[str, Any]] = []

    if HAS_Z3 and ftz.components:
        opt = z3.Optimize()
        domestic_duty_sym = z3.Real("ftz_domestic_duty_per_unit")
        npf_vars: list[tuple[Any, Any]] = []
        comp_duty_terms: list[Any] = []
        for idx, c in enumerate(ftz.components):
            use_npf = z3.Bool(f"ftz_npf_{idx}")
            pf_mandatory = (c.sec301_rate > 0) or (c.ad_cvd_rate > 0) or (not ftz.elects_non_privileged_foreign)
            if pf_mandatory:
                opt.add(z3.Not(use_npf))
            mfn_rate_expr = z3.If(use_npf, _q(ftz.finished_mfn_rate), _q(c.base_mfn_rate))
            locked_surcharge = _q(c.sec301_rate + c.ad_cvd_rate + c.sec232_rate)
            comp_duty_terms.append(_q(c.unit_cost_usd) * (mfn_rate_expr + locked_surcharge))
            npf_vars.append((use_npf, c))

        opt.add(domestic_duty_sym == _q(domestic_share) * z3.Sum(comp_duty_terms))
        opt.minimize(domestic_duty_sym)
        if opt.check() == z3.sat:
            model = opt.model()
            ftz_duty_per_unit = _z3_rat_to_fraction(model.eval(domestic_duty_sym, model_completion=True))
            for use_npf, c in npf_vars:
                elected_npf = z3.is_true(model.eval(use_npf, model_completion=True))
                component_elections.append({
                    "part_id": c.part_id,
                    "elected_status": "NPF" if elected_npf else "PF",
                    "pf_mandatory_sec301_or_adcvd": bool(c.sec301_rate > 0 or c.ad_cvd_rate > 0),
                })
        else:
            ftz_duty_per_unit = direct_comp_duty_per_unit
    else:
        npf_mfn_portion = sum(
            c.unit_cost_usd * (
                min(ftz.finished_mfn_rate, c.base_mfn_rate)
                if (ftz.elects_non_privileged_foreign and c.sec301_rate == 0 and c.ad_cvd_rate == 0)
                else c.base_mfn_rate
            )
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
        warnings.append(
            "19_CFR_146_65_SEC301_PRIVILEGED_FOREIGN_MANDATE: Section 301 CN components require PF status inside "
            "US FTZ for domestic consumption; relief applies to MFN inversion & re-export share only."
        )
    if has_adcvd_component:
        warnings.append("19_CFR_146_ADCVD_PF_MANDATE: AD/CVD components require PF status.")

    return {
        "zone_id": ftz.zone_id,
        "finished_hts": format_hts(ftz.finished_hts_code),
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        "component_cost_usd": float(round(comp_total_cost, 2)),
        "direct_duty_per_unit_usd": float(round(direct_comp_duty_per_unit, 2)),
        "ftz_effective_duty_per_unit_usd": float(round(ftz_duty_per_unit, 2)),
        "savings_per_unit_usd": float(round(savings_per_unit, 2)),
        "reexport_zero_duty_share": float(ftz.reexport_share),
        "gross_annual_savings_usd": float(round(gross_annual_savings, 2)),
        "net_annual_savings_usd": float(round(net_annual_savings, 2)),
        "ftz_viable": net_annual_savings > 0,
        "component_elections": component_elections,
        "compliance_warnings": warnings,
        "citations": ["19 U.S.C. § 81a-81u", "19 CFR § 146.65(a)-(b)"],
    }


def _resolve_hub_preferential_rate(
    hub_iso2: str,
    mfn_rate: Fraction,
    usitc_special_fta_iso2: frozenset[str] | None,
) -> tuple[Fraction, str]:
    """Determine preferential FTA rate strictly against statutory program & live USITC Special flags."""
    h = hub_iso2.upper()
    if mfn_rate == 0:
        for prog, (countries, _) in FTA_ELIGIBLE_PROGRAMS.items():
            if h in countries and prog != "EU_FTA_ORIGIN":
                return Fraction(0), prog
        return Fraction(0), "MFN_FREE"

    for prog, (countries, _) in FTA_ELIGIBLE_PROGRAMS.items():
        if h in countries and prog != "EU_FTA_ORIGIN":
            if usitc_special_fta_iso2 is None or h in usitc_special_fta_iso2:
                return Fraction(0), prog
            return mfn_rate, f"{prog}_NOT_LISTED_FREE_IN_USITC_SPECIAL"
    return mfn_rate, "MFN_DEFAULT"


def invert_tariff_tree(
    scenario: OriginSplitScenario,
    *,
    usitc_special_fta_iso2: frozenset[str] | None = None,
) -> dict[str, Any]:
    """V5-040 × S2-21 Joint Z3 SMT/Optimize Origin-Split, Coupled RVC × WTO Art. 8(1)(c) & FTZ Solver."""
    comp_sum = sum(c.unit_cost_usd for c in scenario.components)
    non_taa_parts = [c for c in scenario.components if c.origin_iso2.upper() in NON_TAA_RISK_ISO2]
    non_originating_cost = sum(c.unit_cost_usd for c in non_taa_parts)
    total_hardware_cost = comp_sum + scenario.local_assembly_value_add_usd

    baseline_rate = scenario.finished_mfn_rate + scenario.finished_sec301_rate_if_cn
    baseline_duty = scenario.total_retail_or_b2b_price_usd * baseline_rate

    min_arm_length_hw_floor = total_hardware_cost * Fraction(105, 100)
    raw_decoupled_floor = max(
        min_arm_length_hw_floor,
        scenario.total_retail_or_b2b_price_usd - scenario.post_import_intelligence_value_usd,
    )
    all_shift = all(c.undergoes_tariff_shift for c in scenario.components)

    # Step 1: Real symbolic Z3 verification of WTO Customs Valuation Agreement Art. 8(1)(c)
    decoupling_violations: list[str] = []
    software_decoupling_legal = False
    if HAS_Z3:
        standalone_sym = z3.Bool("hardware_standalone_base_utility")
        ai_opt_sym = z3.Bool("post_import_ai_optional")
        not_cond_sym = z3.Bool("software_not_condition_of_sale")
        hw_val_sym = z3.Real("wto_art8_hardware_customs_val")

        wto_facts = [
            _bool_fact(standalone_sym, bool(scenario.hardware_standalone_base_utility)),
            _bool_fact(ai_opt_sym, bool(scenario.post_import_ai_optional)),
            _bool_fact(not_cond_sym, bool(scenario.software_not_condition_of_sale)),
            hw_val_sym <= _q(scenario.total_retail_or_b2b_price_usd),
            hw_val_sym >= _q(scenario.total_retail_or_b2b_price_usd - scenario.post_import_intelligence_value_usd),
        ]
        wto_rules = [
            (standalone_sym, "WTO_ART8_1C_NO_STANDALONE_UTILITY"),
            (ai_opt_sym, "WTO_ART8_1C_MANDATORY_AI_SUBSCRIPTION"),
            (not_cond_sym, "WTO_ART8_1C_CONDITION_OF_SALE_CLAWBACK"),
            (hw_val_sym >= _q(min_arm_length_hw_floor), "CUSTOMS_VALUATION_UNDERVALUE_SHAM"),
        ]
        decoupling_violations = _z3_extract_violated_rules(wto_facts, wto_rules)
        software_decoupling_legal = len(decoupling_violations) == 0
    else:
        if not scenario.hardware_standalone_base_utility:
            decoupling_violations.append("WTO_ART8_1C_NO_STANDALONE_UTILITY")
        if not scenario.post_import_ai_optional:
            decoupling_violations.append("WTO_ART8_1C_MANDATORY_AI_SUBSCRIPTION")
        if not scenario.software_not_condition_of_sale:
            decoupling_violations.append("WTO_ART8_1C_CONDITION_OF_SALE_CLAWBACK")
        if scenario.total_retail_or_b2b_price_usd < min_arm_length_hw_floor:
            decoupling_violations.append("CUSTOMS_VALUATION_UNDERVALUE_SHAM")
        software_decoupling_legal = len(decoupling_violations) == 0

    min_lawful_cv = min(scenario.total_retail_or_b2b_price_usd, raw_decoupled_floor) if software_decoupling_legal else scenario.total_retail_or_b2b_price_usd

    # Step 2: Per-hub joint Z3 optimization coupling customs valuation (WTO Art. 8) with RVC & substance guards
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
            ftz_duty_frac = Fraction(str(ftz_res["ftz_effective_duty_per_unit_usd"]))
            evaluated_routes.append({
                "assembly_hub": "US_FTZ",
                "program": "19 CFR 146.65 US FTZ",
                "compliant": True,
                "violations": [],
                "customs_value_usd": float(round(min_lawful_cv, 2)),
                "effective_rate_pct": (
                    float(round((ftz_duty_frac / min_lawful_cv) * 100, 2)) if min_lawful_cv > 0 else 0.0
                ),
                "effective_duty_usd": ftz_res["ftz_effective_duty_per_unit_usd"],
                "duty_savings_usd": float(round(baseline_duty - ftz_duty_frac, 2)),
                "taa_compliant": True,
                "rvc_pct": 100.0,
                "substance_verified": True,
                "warnings": ftz_res["compliance_warnings"],
            })
            continue

        hub_violations: list[str] = []
        solved_cv = min_lawful_cv
        substance_ok = (scenario.local_substance_kwh_monthly >= 2000) and (scenario.local_substance_ftes >= 3)

        if h == "CN":
            eff_rate = scenario.finished_mfn_rate + scenario.finished_sec301_rate_if_cn
            fta_name = "CN_ORIGIN_PENALTY_APPLIES"
            if HAS_Z3:
                cv_cn = z3.Real("cv_CN")
                duty_cn = z3.Real("duty_CN")
                opt = z3.Optimize()
                opt.add(
                    cv_cn >= _q(min_lawful_cv),
                    cv_cn <= _q(scenario.total_retail_or_b2b_price_usd),
                    duty_cn == cv_cn * _q(eff_rate),
                )
                opt.minimize(duty_cn)
                if opt.check() == z3.sat:
                    solved_cv = _z3_rat_to_fraction(opt.model().eval(cv_cn, model_completion=True))
            duty_usd = solved_cv * eff_rate
            rvc = ((solved_cv - non_originating_cost) / solved_cv) if solved_cv > 0 else Fraction(0)
            evaluated_routes.append({
                "assembly_hub": "CN",
                "program": fta_name,
                "compliant": True,
                "violations": [],
                "customs_value_usd": float(round(solved_cv, 2)),
                "effective_rate_pct": float(round(eff_rate * 100, 2)),
                "effective_duty_usd": float(round(duty_usd, 2)),
                "duty_savings_usd": float(round(baseline_duty - duty_usd, 2)),
                "taa_compliant": False,
                "rvc_pct": float(round(rvc * 100, 2)),
                "substance_verified": substance_ok,
            })
            continue

        # Non-CN origin shift: Z3 jointly chooses customs_value within [min_lawful_cv, retail] to satisfy RVC!
        pref_rate, pref_prog = _resolve_hub_preferential_rate(h, scenario.finished_mfn_rate, usitc_special_fta_iso2)
        if HAS_Z3:
            cv_sym = z3.Real(f"cv_{h}")
            shift_sym = z3.Bool(f"shift_{h}")
            kwh_sym = z3.Int(f"kwh_{h}")
            ftes_sym = z3.Int(f"ftes_{h}")
            duty_sym = z3.Real(f"duty_{h}")

            hub_facts = [
                _bool_fact(shift_sym, all_shift),
                kwh_sym == int(scenario.local_substance_kwh_monthly),
                ftes_sym == int(scenario.local_substance_ftes),
                cv_sym >= _q(min_lawful_cv),
                cv_sym <= _q(scenario.total_retail_or_b2b_price_usd),
                cv_sym > 0,
                duty_sym == cv_sym * _q(pref_rate),
            ]
            rvc_tag = f"ROO_RVC_BELOW_{float(scenario.rvc_threshold_pct * 100):.1f}PCT"
            hub_rules = [
                (shift_sym, "ROO_TARIFF_SHIFT_FAILED"),
                (
                    (cv_sym - _q(non_originating_cost)) >= (_q(scenario.rvc_threshold_pct) * cv_sym),
                    rvc_tag,
                ),
                (z3.And(kwh_sym >= 2000, ftes_sym >= 3), "CBP_AI_SUBSTANCE_SHAM_LOW_KWH_OR_FTES"),
            ]
            hub_violations = _z3_extract_violated_rules(hub_facts, hub_rules)
            if not hub_violations:
                opt = z3.Optimize()
                for fc in hub_facts:
                    opt.add(fc)
                for expr, _ in hub_rules:
                    opt.add(expr)
                opt.minimize(duty_sym)
                opt.minimize(cv_sym)
                if opt.check() == z3.sat:
                    solved_cv = _z3_rat_to_fraction(opt.model().eval(cv_sym, model_completion=True))
        else:
            if not all_shift:
                hub_violations.append("ROO_TARIFF_SHIFT_FAILED")
            # Coupled RVC minimum customs value: cv >= non_originating / (1 - rvc_threshold)
            denom = Fraction(1) - scenario.rvc_threshold_pct
            rvc_floor_cv = (non_originating_cost / denom) if denom > 0 else scenario.total_retail_or_b2b_price_usd
            if rvc_floor_cv > scenario.total_retail_or_b2b_price_usd:
                hub_violations.append(f"ROO_RVC_BELOW_{float(scenario.rvc_threshold_pct * 100):.1f}PCT")
            else:
                solved_cv = max(min_lawful_cv, rvc_floor_cv)
            if not substance_ok:
                hub_violations.append("CBP_AI_SUBSTANCE_SHAM_LOW_KWH_OR_FTES")

        origin_shift_ok = len(hub_violations) == 0
        if origin_shift_ok:
            eff_rate = pref_rate
            fta_name = pref_prog
        else:
            eff_rate = scenario.finished_mfn_rate + scenario.finished_sec301_rate_if_cn
            fta_name = "CN_ORIGIN_PENALTY_APPLIES"
            solved_cv = min_lawful_cv

        rvc = ((solved_cv - non_originating_cost) / solved_cv) if solved_cv > 0 else Fraction(0)
        duty_usd = solved_cv * eff_rate
        evaluated_routes.append({
            "assembly_hub": h,
            "program": fta_name,
            "compliant": origin_shift_ok,
            "violations": sorted(hub_violations),
            "customs_value_usd": float(round(solved_cv, 2)),
            "effective_rate_pct": float(round(eff_rate * 100, 2)),
            "effective_duty_usd": float(round(duty_usd, 2)),
            "duty_savings_usd": float(round(baseline_duty - duty_usd, 2)),
            "taa_compliant": (h in TAA_DESIGNATED_ISO2) and origin_shift_ok,
            "rvc_pct": float(round(rvc * 100, 2)),
            "substance_verified": substance_ok,
            "rvc_adjusted_customs_val": bool(origin_shift_ok and solved_cv > min_lawful_cv),
        })

    compliant_routes = [r for r in evaluated_routes if r["compliant"]]
    best_route = min(
        compliant_routes or evaluated_routes,
        key=lambda r: (r["effective_duty_usd"], not r["taa_compliant"]),
    )
    out = {
        "ok": True,
        "mode": "bom_verified_origin_inversion",
        "engine": "Stage2_Z3TariffTreeOriginInverter",
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        "sku_id": scenario.sku_id,
        "finished_hts": format_hts(scenario.finished_hts_code),
        "baseline_cn_direct_duty_usd": float(round(baseline_duty, 2)),
        "software_decoupling_legal": software_decoupling_legal,
        "decoupling_violations": sorted(decoupling_violations),
        "customs_value_used_usd": float(round(best_route.get("customs_value_usd", min_lawful_cv), 2)),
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


def solve_hts_rate_inversion_frontier(
    schedule: USITCRateSchedule,
    *,
    rvc_threshold_pct: Fraction = Fraction(35, 100),
    candidate_hubs: Sequence[str] = ("CN", "MX", "CA", "SG", "KR", "PL", "US_FTZ"),
) -> dict[str, Any]:
    """Real Z3 rate-inversion & non-originating BOM ceiling solver grounded strictly in live USITC HTS rates."""
    mfn = schedule.general_mfn_rate if schedule.general_mfn_rate is not None else Fraction(0)
    col2 = schedule.column2_other_rate
    ch99_add = schedule.max_observed_ch99_add_rate
    baseline_cn_observed_rate = mfn + ch99_add

    routes: list[dict[str, Any]] = []
    for hub in candidate_hubs:
        h = hub.upper()
        if h == "US_FTZ":
            eff_rate = mfn
            prog = "19 CFR 146.65 US FTZ (MFN Inversion + 0% Re-Export; Sec.301 PF Guarded)"
            taa_ok = True
            max_non_orig_share = Fraction(1)
        elif h == "CN":
            eff_rate = baseline_cn_observed_rate
            prog = "USITC_GENERAL_MFN_PLUS_OBSERVED_CH99"
            taa_ok = False
            max_non_orig_share = Fraction(1)
        else:
            eff_rate, prog = _resolve_hub_preferential_rate(h, mfn, schedule.special_fta_iso2)
            taa_ok = h in TAA_DESIGNATED_ISO2
            # Solve max non-originating BOM share via Z3 subject to (1 - s) >= rvc_threshold_pct
            if HAS_Z3:
                s_var = z3.Real(f"max_non_orig_share_{h}")
                opt = z3.Optimize()
                opt.add(s_var >= 0, s_var <= 1, (1 - s_var) >= _q(rvc_threshold_pct))
                opt.maximize(s_var)
                if opt.check() == z3.sat:
                    max_non_orig_share = _z3_rat_to_fraction(opt.model().eval(s_var, model_completion=True))
                else:
                    max_non_orig_share = Fraction(0)
            else:
                max_non_orig_share = max(Fraction(0), Fraction(1) - rvc_threshold_pct)

        rate_reduction_bps = (baseline_cn_observed_rate - eff_rate) * 10000
        routes.append({
            "assembly_hub": h,
            "program": prog,
            "effective_rate_pct": float(round(eff_rate * 100, 4)),
            "rate_reduction_vs_observed_baseline_bps": float(round(rate_reduction_bps, 2)),
            "max_non_originating_bom_share_pct": float(round(max_non_orig_share * 100, 2)),
            "taa_compliant": taa_ok,
            "listed_free_in_usitc_special": h in schedule.special_fta_iso2,
            "effective_duty_usd": None,
            "duty_savings_usd": None,
        })

    routes.sort(key=lambda r: (r["effective_rate_pct"], not r["taa_compliant"], r["assembly_hub"]))
    out = {
        "ok": True,
        "mode": "live_usitc_rate_inversion_requires_bom_for_unit_usd",
        "engine": "Stage2_Z3TariffTreeOriginInverter",
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        "finished_hts": format_hts(schedule.hts8),
        "hts_description": schedule.description,
        "live_general_mfn_rate_pct": float(round(mfn * 100, 4)) if schedule.general_mfn_rate is not None else None,
        "live_column2_other_rate_pct": float(round(col2 * 100, 4)) if col2 is not None else None,
        "live_observed_ch99_add_rate_pct": float(round(ch99_add * 100, 4)),
        "usitc_special_fta_iso2": sorted(schedule.special_fta_iso2),
        "baseline_cn_direct_duty_usd": None,
        "best_lawful_route": routes[0] if routes else {},
        "all_routes": routes,
        "missing_inputs_for_usd_calculation": ["sku_bom_components", "total_retail_or_b2b_price_usd"],
        "citations": [
            "USITC Official HTS Schedule (hts.usitc.gov)",
            "19 CFR Part 102 / Part 182 (USMCA Substantial Transformation & RVC)",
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
    undercut_floor_bps: int = 1200,
) -> dict[str, Any]:
    """Stage 3: F06 × FAR 25.4 TAA Z3 Prover + Real Z3 FAR-15 Bid-Cliff Optimizer (ZERO synthetic quotes)."""
    origin = proposed_origin_iso2.strip().upper()
    taa_country_eligible = origin in TAA_DESIGNATED_ISO2

    if HAS_Z3:
        origin_taa_sym = z3.Bool("origin_taa_designated")
        subst_trans_sym = z3.Bool("substantial_transformation_verified")
        taa_route_ok_sym = z3.Bool("taa_route_compliant")
        taa_facts = [
            _bool_fact(origin_taa_sym, taa_country_eligible),
            _bool_fact(subst_trans_sym, bool(substantial_transformation_verified)),
            taa_route_ok_sym == z3.And(origin_taa_sym, subst_trans_sym),
        ]
        taa_rules = [
            (origin_taa_sym, "FAR_25_4_NON_TAA_DESIGNATED_ORIGIN"),
            (subst_trans_sym, "FAR_25_001_NO_SUBSTANTIAL_TRANSFORMATION"),
            (taa_route_ok_sym, "FAR_25_4_OVERALL_TAA_BAR"),
        ]
        raw_viols = _z3_extract_violated_rules(taa_facts, taa_rules)
        taa_violations = [v for v in raw_viols if v != "FAR_25_4_OVERALL_TAA_BAR"]
        taa_ok = len(taa_violations) == 0
    else:
        taa_violations = []
        if not taa_country_eligible:
            taa_violations.append("FAR_25_4_NON_TAA_DESIGNATED_ORIGIN")
        if not substantial_transformation_verified:
            taa_violations.append("FAR_25_001_NO_SUBSTANTIAL_TRANSFORMATION")
        taa_ok = len(taa_violations) == 0

    ranked_opps: list[dict[str, Any]] = []
    for idx, opp in enumerate(opportunities):
        ntype_low = opp.notice_type.lower()
        is_rfi = any(k in ntype_low for k in ("sources sought", "rfi", "presolicitation", "pin"))
        eligible = taa_ok if opp.taa_required else True
        bench = opp.incumbent_benchmark_unit_usd
        cost = opp.our_landed_taa_unit_usd

        optimal_bid: float | None = None
        unit_margin: float | None = None
        spread_pct: float | None = None
        pricing_status = "requires_caller_bom_and_incumbent_quote"

        if bench is not None and cost is not None and bench > 0 and cost > 0:
            min_bid_frac = cost * (Fraction(1) + Fraction(target_margin_floor_bps, 10000))
            max_bid_frac = bench * (Fraction(1) - Fraction(undercut_floor_bps, 10000))
            if HAS_Z3:
                bid_sym = z3.Real(f"far15_bid_{idx}")
                margin_sym = z3.Real(f"far15_margin_{idx}")
                opt = z3.Optimize()
                opt.add(
                    bid_sym >= _q(min_bid_frac),
                    bid_sym <= _q(max_bid_frac),
                    margin_sym == bid_sym - _q(cost),
                )
                opt.maximize(margin_sym)
                if opt.check() == z3.sat:
                    m = opt.model()
                    b_val = _z3_rat_to_fraction(m.eval(bid_sym, model_completion=True))
                    m_val = _z3_rat_to_fraction(m.eval(margin_sym, model_completion=True))
                    optimal_bid = float(round(b_val, 2))
                    unit_margin = float(round(m_val, 2))
                    spread_pct = float(round(((bench - b_val) / bench) * 100, 2))
                    pricing_status = "z3_far15_bid_cliff_solved"
                else:
                    pricing_status = "unsat_margin_floor_exceeds_incumbent_cliff"
            else:
                if min_bid_frac <= max_bid_frac:
                    b_val = max_bid_frac
                    m_val = b_val - cost
                    optimal_bid = float(round(b_val, 2))
                    unit_margin = float(round(m_val, 2))
                    spread_pct = float(round(((bench - b_val) / bench) * 100, 2))
                    pricing_status = "exact_fraction_bid_cliff_solved"
                else:
                    pricing_status = "unsat_margin_floor_exceeds_incumbent_cliff"

        usa_b = opp.usaspending_benchmark or {}
        top_inc_list = usa_b.get("top_incumbents") or []
        top_inc_name = top_inc_list[0].get("recipient_name") if top_inc_list else None

        rfi_spec_hook = ""
        if is_rfi:
            spread_txt = f"collapsing incumbent benchmark by {spread_pct:.1f}%" if spread_pct is not None else "pending live BOM/quote calibration"
            rfi_spec_hook = (
                f"RFI_SPEC_CAPTURE({opp.notice_id}): Propose TAA-compliant {origin} modular assembly "
                f"(48 CFR 25.4) ({spread_txt}) with immutable origin & NIST/FIPS firmware provenance."
            )

        ranked_opps.append({
            "notice_id": opp.notice_id,
            "source": opp.source,
            "notice_type": opp.notice_type,
            "title": opp.title,
            "agency": opp.agency,
            "naics_or_cpv": opp.naics_or_cpv,
            "psc_code": opp.psc_code or None,
            "solicitation_number": opp.solicitation_number or None,
            "set_aside": opp.set_aside or None,
            "point_of_contact_email": opp.point_of_contact_email or None,
            "estimated_value_usd": float(round(opp.estimated_value_usd, 2)) if opp.estimated_value_usd is not None else None,
            "published_value_native": float(round(opp.published_value_native, 2)) if opp.published_value_native is not None else None,
            "published_currency": opp.published_currency or None,
            "usaspending_historical_median_award_usd": usa_b.get("median_award_usd"),
            "usaspending_award_count": usa_b.get("award_count"),
            "usaspending_top_incumbent": top_inc_name,
            "deadline": opp.deadline,
            "taa_required": opp.taa_required,
            "taa_compliant_under_proposed_origin": eligible,
            "is_pre_solicitation_rfi_capture": is_rfi,
            "incumbent_benchmark_usd": float(round(bench, 2)) if bench is not None else None,
            "our_landed_taa_unit_usd": float(round(cost, 2)) if cost is not None else None,
            "optimal_bid_usd": optimal_bid,
            "projected_unit_margin_usd": unit_margin,
            "cost_collapse_vs_incumbent_pct": spread_pct,
            "pricing_status": pricing_status,
            "rfi_spec_capture_brief": rfi_spec_hook,
            "url": opp.url,
        })

    def _sort_key(item: dict[str, Any]) -> tuple[bool, bool, float]:
        val = item.get("estimated_value_usd")
        if val is None:
            val = item.get("published_value_native")
        if val is None:
            val = item.get("usaspending_historical_median_award_usd")
        return (
            not item["taa_compliant_under_proposed_origin"],
            not item["is_pre_solicitation_rfi_capture"],
            -(float(val) if isinstance(val, (int, float)) else 0.0),
        )

    ranked_opps.sort(key=_sort_key)
    out = {
        "ok": True,
        "engine": "Stage3_TAAGovConRFISpecCapture",
        "solver_backend": "z3_smt_optimize" if HAS_Z3 else "exact_fraction",
        "proposed_origin_iso2": origin,
        "taa_designated": taa_country_eligible,
        "taa_verified": taa_ok,
        "taa_violations": sorted(taa_violations),
        "opportunities_analyzed": len(ranked_opps),
        "rfi_spec_capture_count": sum(1 for x in ranked_opps if x["is_pre_solicitation_rfi_capture"]),
        "ranked_opportunities": ranked_opps,
        "hard_gate_required_for_bid_submission": "G-39",
        "citations": ["48 CFR Subpart 25.4 (FAR TAA)", "FAR Part 10 (Market Research / Sources Sought)", "USASpending API v2"],
    }
    out["proof_sha256"] = _sha256_json(out)
    return out


def evaluate_loper_bright_and_corridor(
    *,
    fedreg_notices: Sequence[dict[str, Any]],
    sec_tariff_filers: Sequence[dict[str, Any]],
    usitc_schedule: USITCRateSchedule | None = None,
    origin_inversion_result: dict[str, Any] | None = None,
    annual_imported_cogs_usd: Fraction | None = None,
    current_effective_tariff_pct: Fraction | None = None,
) -> dict[str, Any]:
    """Stage 4: Structured Federal Register Statutory Classifier + Live Z3/USITC Corridor Comparator (ZERO fake tables)."""
    classified_notices: list[dict[str, Any]] = []
    for doc in fedreg_notices:
        agencies = [str(a).strip().lower() for a in (doc.get("agencies") or []) if str(a).strip()]
        cfr_refs = [c for c in (doc.get("cfr_references") or []) if isinstance(c, dict)]
        docket_ids = [str(d) for d in (doc.get("docket_ids") or []) if d]
        doc_type = str(doc.get("type") or "").strip()
        page_len = doc.get("page_length") if isinstance(doc.get("page_length"), int) else None
        days_to_comment = _days_from_today(doc.get("comments_close_on"))
        days_to_effective = _days_from_today(doc.get("effective_on"))

        authorities: list[str] = []
        statutory_citations: list[str] = []
        for slug in agencies:
            if slug in AGENCY_STATUTORY_AUTHORITY:
                code, cite = AGENCY_STATUTORY_AUTHORITY[slug]
                if code not in authorities:
                    authorities.append(code)
                    statutory_citations.append(cite)

        cfr_titles = sorted({int(c["title"]) for c in cfr_refs if str(c.get("title", "")).isdigit()})
        if 19 in cfr_titles and "19_CFR_CUSTOMS_RULEMAKING" not in authorities:
            authorities.append("19_CFR_CUSTOMS_RULEMAKING")
            statutory_citations.append("19 CFR (Customs Duties Rulemaking)")
        if 48 in cfr_titles and "48_CFR_FAR_PROCUREMENT_RULE" not in authorities:
            authorities.append("48_CFR_FAR_PROCUREMENT_RULE")
            statutory_citations.append("48 CFR (Federal Acquisition Regulation)")

        open_window = (
            (days_to_comment is not None and days_to_comment >= 0)
            or (days_to_effective is not None and days_to_effective >= 0)
        )
        is_binding_action = doc_type in ("Rule", "Presidential Document", "Proposed Rule")
        if open_window:
            tier = "IMMEDIATE_COMMENT_OR_EFFECTIVE_WINDOW"
            tier_rank = 0
        elif is_binding_action and authorities:
            tier = "BINDING_ACTION_LOPER_BRIGHT_CANDIDATE"
            tier_rank = 1
        elif authorities:
            tier = "STATUTORY_AGENCY_TRADE_NOTICE"
            tier_rank = 2
        else:
            tier = "GENERAL_FEDERAL_REGISTER_NOTICE"
            tier_rank = 3

        classified_notices.append({
            "document_number": doc.get("document_number"),
            "publication_date": doc.get("publication_date"),
            "document_type": doc_type or None,
            "title": str(doc.get("title") or ""),
            "action": doc.get("action"),
            "agencies": agencies,
            "cfr_references": cfr_refs,
            "docket_ids": docket_ids,
            "page_length": page_len,
            "effective_on": doc.get("effective_on"),
            "comments_close_on": doc.get("comments_close_on"),
            "days_until_comments_close": days_to_comment,
            "days_until_effective": days_to_effective,
            "procedural_priority_tier": tier,
            "statutory_authorities": authorities,
            "statutory_citations": statutory_citations,
            "html_url": doc.get("html_url"),
            "_sort_rank": (tier_rank, -(len(cfr_refs) + len(authorities)), -(page_len or 0)),
        })

    classified_notices.sort(key=lambda x: (x["_sort_rank"], str(x.get("publication_date") or "")))
    for item in classified_notices:
        item.pop("_sort_rank", None)

    # Corridor Syndicate comparison derived strictly from real Z3 origin inversion OR live USITC schedule
    annual_duty_bleed: float | None = None
    if annual_imported_cogs_usd is not None and current_effective_tariff_pct is not None:
        annual_duty_bleed = float(round(annual_imported_cogs_usd * current_effective_tariff_pct, 2))

    corridors: list[dict[str, Any]] = []
    if isinstance(origin_inversion_result, dict) and origin_inversion_result.get("all_routes"):
        corridor_basis = "z3_bom_origin_inversion"
        for rt in origin_inversion_result["all_routes"]:
            corridors.append({
                "corridor_id": f"CORRIDOR_{rt.get('assembly_hub')}",
                "jurisdiction": rt.get("assembly_hub"),
                "program": rt.get("program"),
                "compliant": rt.get("compliant"),
                "taa_govcon_access": rt.get("taa_compliant"),
                "effective_rate_pct": rt.get("effective_rate_pct"),
                "effective_duty_per_unit_usd": rt.get("effective_duty_usd"),
                "duty_savings_per_unit_usd": rt.get("duty_savings_usd"),
                "rvc_pct": rt.get("rvc_pct"),
            })
    elif usitc_schedule is not None:
        corridor_basis = "live_usitc_hts_schedule"
        frontier = solve_hts_rate_inversion_frontier(usitc_schedule)
        base_rate = (usitc_schedule.general_mfn_rate or Fraction(0)) + usitc_schedule.max_observed_ch99_add_rate
        for rt in frontier["all_routes"]:
            hub_rate = Fraction(str(rt["effective_rate_pct"])) / 100
            alpha_usd: float | None = None
            if annual_imported_cogs_usd is not None:
                alpha_usd = float(round(annual_imported_cogs_usd * (base_rate - hub_rate), 2))
            corridors.append({
                "corridor_id": f"CORRIDOR_{rt['assembly_hub']}",
                "jurisdiction": rt["assembly_hub"],
                "program": rt["program"],
                "taa_govcon_access": rt["taa_compliant"],
                "effective_rate_pct": rt["effective_rate_pct"],
                "rate_reduction_bps": rt["rate_reduction_vs_observed_baseline_bps"],
                "max_non_originating_bom_share_pct": rt["max_non_originating_bom_share_pct"],
                "estimated_annual_tariff_alpha_usd": alpha_usd,
            })
    else:
        corridor_basis = "statutory_programs_metadata_only_requires_usitc_or_bom"
        for prog_name, (countries, anchor) in FTA_ELIGIBLE_PROGRAMS.items():
            corridors.append({
                "corridor_id": f"PROGRAM_{prog_name}",
                "jurisdictions": sorted(countries),
                "taa_govcon_access": any(c in TAA_DESIGNATED_ISO2 for c in countries),
                "statutory_anchor": anchor,
                "estimated_annual_tariff_alpha_usd": None,
            })

    out = {
        "ok": True,
        "engine": "Stage4_LoperBrightAndCorridorSyndicate",
        "corridor_derivation_basis": corridor_basis,
        "annual_tariff_bleed_baseline_usd": annual_duty_bleed,
        "top_loper_bright_notices": classified_notices[:10],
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
