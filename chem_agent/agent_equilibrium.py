"""Mixin: методы равновесия и активности для :class:`chem_agent.agent.Agent`.

Перенесены из ``agent.py`` без изменений логики. Содержит:

- ``_no_sublimation`` — отсечение нелетучих веществ в открытой системе;
- ``_self_equilibrated_initial`` — стартовый состав через равновесие воды;
- ``_equilibrium`` — расчёт равновесия (+ pH-титрование);
- ``_register_titrant`` — учёт добавленного титранта для pH-стата;
- ``_pH`` / ``_activity`` / ``_SI`` — вспомогательные активности.
"""
from __future__ import annotations

import math

import numpy as np

from .agent_common import LN10, _Solver
from .parser.formula import parse_formula
from .search.hypotheses import nominal_species_for_reagent
from .search.rules import Reagent, RuleContext
from .thermo.equilibrium import AQ, COND, GAS, SOLVENT
from .thermo.gibbs import R


class _EquilibriumMixin:
    # ------------------------------------------------------------------ static
    @staticmethod
    def _no_sublimation(solver: _Solver, warnings: list) -> None:
        species = solver.system.species
        cond = {}
        for j, s in enumerate(species):
            if s.phase in ("s", "l"):
                cond[s.key] = min(cond.get(s.key, np.inf), solver.G[j])
        dropped = []
        for i, s in enumerate(species):
            if s.phase == "g" and s.key in cond:
                ln_p = -(solver.G[i] - cond[s.key]) / (R * solver.T)
                if ln_p < np.log(1e-3):
                    solver.G[i] += 300.0 * R * solver.T
                    dropped.append(s.formula)
        if dropped:
            warnings.append("Открытая система: нелетучие вещества не испаряются (давление пара < 1e-3 бар): "
                            + ", ".join(sorted(set(dropped))))

    def _self_equilibrated_initial(self, solver: _Solver, system) -> None:
        if not system.aqueous or len(system.reagents) < 2:
            return
        from .search.hypotheses import species_components
        share = system.water_mol
        wrow = species_components(parse_formula("H2O").elements, 0, system.rules.decouple)
        total = np.zeros(len(system.species))
        n_aq = 0
        for r in system.reagents:
            elemental = len(r.comp.elements) == 1
            if (elemental or r.comp.charge != 0 or RuleContext.is_strong_oxidant(r.comp)
                    or RuleContext.is_peroxide(r.comp)):
                m = nominal_species_for_reagent(system.species, r.comp, r.phase, True)
                if m is None:
                    return
                for i, k in m:
                    total[i] += k * r.moles
                continue
            n_aq += 1
            b = np.zeros(len(system.components))
            rrow = species_components(r.comp.elements, r.comp.charge, system.rules.decouple)
            for row, mult in ((rrow, r.moles), (wrow, share)):
                for k, v in row.items():
                    if k not in system.components:
                        return
                    b[system.components.index(k)] += v * mult
            try:
                eq = solver.run(b=b)
            except Exception:
                return
            if eq.residual > 1e-5:
                return
            total += eq.n
        wi = next((i for i, k in enumerate(system.kinds) if k == SOLVENT), None)
        if wi is not None:
            if n_aq == 0:
                return
            total[wi] -= (n_aq - 1) * system.water_mol
        if system.atm_initial is not None:
            total += system.atm_initial
        system.initial = total

    def _equilibrium(self, solver: _Solver, titration: float | None, warm=None):
        if titration is None:
            return solver.run(warm=warm), None
        sysm = solver.system
        hcl = np.zeros(len(sysm.components))
        naoh = np.zeros(len(sysm.components))
        from .search.hypotheses import species_components
        for vec, f in ((hcl, "HCl"), (naoh, "NaOH")):
            c = parse_formula(f)
            for k, v in species_components(c.elements, c.charge, sysm.rules.decouple).items():
                if k in sysm.components:
                    vec[sysm.components.index(k)] = v
        cap = 10.0 * sum(r.moles for r in sysm.reagents) + 1.0

        def pH_at(x):
            b = sysm.b + (hcl * x if x > 0 else naoh * (-x))
            eq = solver.run(b=b)
            return self._pH(solver, eq), eq, b

        lo, hi = -cap, cap
        eq_lo = pH_at(lo)
        eq_hi = pH_at(hi)
        best = None
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            ph, eq, b = pH_at(mid)
            best = (eq, b)
            if ph is None:
                break
            if abs(ph - titration) < 1e-4:
                break
            if ph > titration:
                lo = mid
            else:
                hi = mid
        _ = (eq_lo, eq_hi)
        return best

    def _register_titrant(self, solver, system, b_used, target, eq, warnings) -> None:
        extra = b_used - system.b
        system.b = b_used
        from .search.hypotheses import species_components
        for f in ("HCl", "NaOH"):
            c = parse_formula(f)
            row = species_components(c.elements, c.charge, system.rules.decouple)
            el = "Cl" if f == "HCl" else "Na"
            if el in system.components:
                x = float(extra[system.components.index(el)])
                if x > 1e-12:
                    m = nominal_species_for_reagent(system.species, c, "aq", True)
                    if m:
                        for i, k in m:
                            system.initial[i] += k * x
                    system.reagents.append(Reagent(f, c, x, "aq"))
                    warnings.append(f"Для поддержания pH добавлено {x:.3g} моль {f}")
            _ = row
        ph = self._pH(solver, eq)
        if ph is None or abs(ph - target) > 0.01:
            warnings.append(f"Заданный pH {target} не достигнут (получено {ph if ph is None else round(ph, 3)})")

    def _pH(self, solver: _Solver, eq) -> float | None:
        sysm = solver.system
        if not sysm.aqueous:
            return None
        ih = next((i for i, s in enumerate(sysm.species) if s.formula == "H+" and s.phase == "aq"), None)
        if ih is None or eq.water_kg <= 0:
            return None
        m = eq.n[ih] / eq.water_kg
        if m <= 0:
            return None
        return float(-(math.log(m) + eq.ln_gamma[ih]) / LN10)

    def _activity(self, solver: _Solver, eq, i: int) -> float | None:
        sysm = solver.system
        k = sysm.kinds[i]
        if k == AQ:
            if eq.water_kg <= 0:
                return None
            return float(eq.n[i] / eq.water_kg * math.exp(eq.ln_gamma[i]))
        if k == GAS:
            return float(eq.n[i] / eq.gas_total * solver.P_bar) if eq.gas_total > 0 else None
        return 1.0 if eq.n[i] > 0 else None

    def _SI(self, solver: _Solver, eq, i: int) -> float:
        a = solver.system.A[i]
        return float((a @ eq.lam - solver.G[i] / (R * solver.T)) / LN10)
