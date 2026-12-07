"""Mixin: кинетика, ансамбль неопределённостей и температурный скан.

Перенесены из ``agent.py`` без изменений логики:

- ``_kinetics`` — барьер/константа скорости (классификация, модель BEP/Marcus,
  интегрирование кинетического профиля);
- ``_model_barrier`` (static) — расчёт барьера по BEP/Marcus из ΔG/ΔH реакции;
- ``_ensemble`` — Monte Carlo/bootstrap ансамбль, апостериорная вероятность,
  аналитический 95% CI для ΔG;
- ``_temperature_scan`` — ΔG(T) и профиль продуктов по точкам температуры.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

from .agent_common import LN10, _Solver
from .conditions import catalyst as cat_mod
from .conditions import solvent as solv_mod
from .conditions.temperature import profile_points, scan_range
from .kinetics import barrier as barrier_mod
from .kinetics.integration import integrate
from .search.ranker import Analysis, analyze
from .thermo.gibbs import R, T0, dGf_T
from .uncertainty.ensemble import SIZES, draws, summarize


class _KineticsMixin:
    def _kinetics(self, opts, cond, system, an: Analysis, main_eq, eq, T):
        if opts.get("kinetics_model") == "none":
            return None
        user = opts.get("kinetics") or {}
        consumed_ions = {system.species[i].formula for i, _ in an.consumed}
        klass = barrier_mod.classify({p.kind for p in an.products}, consumed_ions)
        catalyst = cond.get("catalyst") if opts.get("include_catalysis") or (cond.get("catalyst") or {}).get("barrier_kJ_mol") else None
        model_note = None
        if opts.get("kinetics_model") in ("marcus", "bep"):  # W-10: барьер из ΔG/ΔH основной реакции
            user, model_note = self._model_barrier(opts["kinetics_model"], user, main_eq)
        info = barrier_mod.resolve(user, T, klass, catalyst)
        if model_note:
            info.model, info.note = model_note
        out = {"barrier_kJ_mol": info.barrier_kJ_mol, "rate_constant": info.rate_constant,
               "rate_constant_units": "М⁻¹·с⁻¹" if info.order >= 2 else "с⁻¹", "order": info.order,
               "half_life_s": None, "model": info.model, "uncertainty": info.sigma_kJ, "note": info.note,
               "requested_model": opts.get("kinetics_model"), "profile": None}
        if opts.get("kinetics_model") in ("ml_ts", "neb"):
            out["note"] = (f"Модель {opts['kinetics_model']} недоступна офлайн (нет весов/структур); "
                           + (out["note"] or ""))
        cat_txt = cat_mod.describe(cond.get("catalyst"))
        if cat_txt:
            out["catalyst"] = cat_txt
        if info.rate_constant and main_eq and main_eq.get("_reagents") and eq.water_kg >= 0:
            V = float(cond["volume_L"])
            reag = [(f, c, m) for f, c, m in main_eq["_reagents"] if c > 0]
            if reag:
                reag.sort(key=lambda x: x[2] / x[1])
                a0 = reag[0][2] / V / reag[0][1]
                b0 = (reag[1][2] / V / reag[1][1]) if len(reag) > 1 else a0
                xi_eq = (main_eq.get("_extent_mol") or 0.0) / V
                prof = integrate(info.rate_constant, info.order, a0, b0, min(xi_eq, a0, b0),
                                 n_points=max(20, int(cond["time"]["sample_points"]) * 3))
                out["half_life_s"] = prof["half_life_s"]
                out["profile"] = {"t_s": prof["t_s"], "extent_M": prof["extent_M"],
                                  "reagents": [reag[0][0]] + ([reag[1][0]] if len(reag) > 1 else [])}
                if cond["time"]["mode"] == "kinetic" and cond["time"].get("duration_s"):
                    d = float(cond["time"]["duration_s"])
                    xi_d = float(np.interp(d, prof["t_s"], prof["extent_M"]))
                    out["extent_at_duration"] = {"t_s": d, "fraction_of_equilibrium":
                                                 xi_d / xi_eq if xi_eq > 0 else None}
        return out

    @staticmethod
    def _model_barrier(model: str, user: dict, main_eq) -> tuple[dict, tuple[str, str] | None]:
        from .kinetics import bep, marcus
        user = dict(user)
        if model == "marcus":
            lam = user.get("lambda_kJ_mol")
            dG = (main_eq or {}).get("delta_G_kJ_mol")
            if lam is None or dG is None:
                return user, ("Marcus", "Нужны options.kinetics.lambda_kJ_mol и уравнение с ΔG; барьер не рассчитан")
            n = int(user.get("n_electrons", 1))
            user["barrier_kJ_mol"] = marcus.barrier(float(lam), float(dG), n)
            inv = " (инвертированная область: -ΔG° > λ)" if marcus.inverted(float(lam), float(dG), n) else ""
            return user, ("Marcus (внешнесферный перенос электрона)",
                          f"ΔG‡ = λ/4·(1 + ΔG°/λ)², λ = {float(lam):g}, ΔG° = {float(dG) / n:.1f} кДж/моль на e{inv}; "
                          "работа сближения не учтена")
        a, b = user.get("alpha"), user.get("beta_kJ_mol")
        dH = (main_eq or {}).get("delta_H_kJ_mol")
        if a is None or b is None or dH is None:
            return user, ("BEP", "Нужны options.kinetics.alpha, beta_kJ_mol и уравнение с ΔH; барьер не рассчитан")
        user["barrier_kJ_mol"] = bep.barrier(float(a), float(b), float(dH))
        return user, ("BEP (Белл-Эванс-Поляни)", f"Ea = {float(a):g}·ΔH + {float(b):g}, ΔH = {float(dH):.1f} кДж/моль; "
                      "параметры α, β - для семейства реакций, заданы пользователем")

    def _ensemble(self, solver: _Solver, system, an: Analysis, main_eq, opts, titration, eq0=None):
        size = opts.get("ensemble_size") or SIZES[opts["accuracy"]]
        sig_rt = solver.sigma
        dist = "uniform" if opts["uncertainty_method"] == "bootstrap" else "normal"
        sources = [s.source for s in system.species]
        D = draws(sig_rt, size, opts["random_seed"], dist, sources=sources)
        top0 = an.products[0].key if an.products else None
        amounts: dict[tuple, list[float]] = {p.key: [] for p in an.products[:10]}
        dGs: list[float] = []
        phs: list[float] = []
        same_top = 0
        same_occ = 0
        failed = 0
        contrib = np.zeros(len(system.species))

        for k in range(size):
            try:
                eqk = solver.run(dG_shift=D[k], warm=eq0)
            except Exception:
                failed += 1
                continue

            ph_val = self._pH(solver, eqk)
            if ph_val is not None:
                phs.append(ph_val)

            ank = analyze(system, eqk.n)
            if ank.reaction_occurred == an.reaction_occurred:
                same_occ += 1

            topk = ank.products[0].key if ank.products else None
            if topk == top0:
                same_top += 1

            got = {p.key: p.moles for p in ank.products}
            for key in amounts:
                amounts[key].append(got.get(key, 0.0))

            if main_eq and main_eq.get("_parts"):
                G = solver.G + D[k]
                dGs.append(sum(G[i] * c for i, c in main_eq["_parts"]))

        n_ok = max(1, size - failed)

        # Bayesian posterior probability
        posterior_probability = (same_top / n_ok) if an.reaction_occurred else (same_occ / n_ok)

        if main_eq and main_eq.get("_parts"):
            for i, c in main_eq["_parts"]:
                contrib[i] = (c * solver.sigma[i]) ** 2

        tot = contrib.sum()
        contributions = []
        if tot > 0:
            for i in np.argsort(-contrib)[:8]:
                if contrib[i] <= 0:
                    break
                contributions.append({
                    "species": system.species[i].label,
                    "source": system.species[i].source,
                    "share": float(contrib[i] / tot),
                    "sigma_kJ": float(solver.sigma[i])
                })

        analytical_95_ci = None
        if main_eq and main_eq.get("_parts"):
            from .uncertainty.propagation import sigma_sum_corr
            from .uncertainty.ensemble import analytical_credible_interval

            idx_coefs = main_eq["_parts"]
            sigma_dG = sigma_sum_corr(idx_coefs, solver.sigma, sources)
            mean_dG = sum(solver.G[i] * c for i, c in idx_coefs)
            analytical_95_ci = analytical_credible_interval(mean_dG, sigma_dG, 0.95)

        return {
            "method": opts["uncertainty_method"],
            "members": size,
            "failed": failed,

        #posterior_probability (байесовская интерпретация)
            "posterior_probability": round(float(posterior_probability), 3),
            "confidence": round(float(posterior_probability), 3),  # alias для обратной совместимости
            "posterior_probability_definition": (
                "P(основной продукт | данные) — апостериорная вероятность того, что основной продукт верен"
                if an.reaction_occurred
                else "P(реакция не идет | данные) — апостериорная вероятность отсутствия реакции"
            ),
            "confidence_definition": (
                "доля членов ансамбля, в которых основной продукт тот же (частотная интерпретация)"
                if an.reaction_occurred
                else "доля членов ансамбля, в которых реакция тоже не идет"
            ),
            "products": [
                {
                    "formula": next(p.formula for p in an.products if p.key == key),
                    **summarize(v)
                }
                for key, v in amounts.items()
            ],
            "delta_G": summarize(dGs) if dGs else None,
            "delta_G_analytical_95_CI": analytical_95_ci,
            "pH": summarize(phs) if phs else None,
            "contributions": contributions,
        }

    def _temperature_scan(self, solver: _Solver, main_eq, T, cond, system, opts, titration, all_species,
                          reagents, gases, rules, P_bar, water_kg):
        out: dict[str, Any] = {"dG_T": [], "profile": []}
        if main_eq and main_eq.get("_parts"):
            for Tk in scan_range(T):
                G = 0.0
                sig2 = 0.0
                for i, c in main_eq["_parts"]:
                    g, s, _ = dGf_T(system.species[i], Tk)
                    G += c * g
                    sig2 += (c * s) ** 2
                out["dG_T"].append({"T_K": Tk, "delta_G_kJ_mol": G, "sigma": math.sqrt(sig2),
                                    "log10_K": -G / (R * Tk * LN10)})
        pts = profile_points(cond)
        if pts:
            for pt in pts:
                try:
                    sv = _Solver(system, pt["T_K"], P_bar, opts["activity_model"],
                                 solv_mod.dielectric(cond["solvent"], pt["T_K"]) if system.aqueous else None,
                                 cond["solvent"].get("ionic_strength_M") if system.aqueous else None)
                    eq = sv.run()
                    ank = analyze(system, eq.n)
                    out["profile"].append({"T_K": pt["T_K"], "t_s": pt["t_s"], "pH": self._pH(sv, eq),
                                           "products": {p.formula: p.moles for p in ank.products[:6]}})
                except Exception as e:
                    out["profile"].append({"T_K": pt["T_K"], "t_s": pt["t_s"], "error": str(e)})
            out["profile_note"] = ("Набор кандидатов и кинетические правила взяты при основной температуре; "
                                   "равновесие пересчитано в каждой точке профиля")
        return out
