"""Mixin: подбор и балансировка уравнений реакции.

Перенесены из ``agent.py`` без изменений логики:

- ``_equations`` — молекулярное уравнение (прямая балансировка, затем
  staged-балансировка через промежуточные частицы, затем с добавлением H2O);
- ``_ionic_equation`` — ионная форма с раскрытием гидроксокомплексов и
  HSO4- и сокращением H+/OH-/H2O.
"""
from __future__ import annotations

import math

from .agent_common import _Solver, _species_G
from .parser.formula import Composition, parse_formula
from .parser.naming import display_formula
from .search.balance import balance, format_side
from .search.hypotheses import nominal_species_for_reagent
from .search.ranker import Analysis, ProductEntry
from .search.rules import Reagent
from .search.staged_balancer import staged_balance
from .thermo.equilibrium import SOLVENT
from .thermo.gibbs import R
from .agent_common import LN10
from .uncertainty.propagation import sigma_logK


class _EquationsMixin:
    def _equations(self, solver: _Solver, system, an: Analysis, T: float):
        if not an.reaction_occurred:
            return [], None
        prods = [p for p in an.products if p.kind != "ion" or not any(
            q.parts and p.species_idx[0] in [i for i, _ in q.parts] for q in an.products)]
        prods = prods[:8]

        if solver.voltage_V > 0:
            prods = [p for p in prods if p.formula not in ("H+", "OH-")]

        reag = []
        for r in system.reagents:
            if r.moles <= 1e-10:
                continue
            same = next((x for x in reag if x.comp.key == r.comp.key), None)
            if same:
                same.moles += r.moles
            else:
                reag.append(Reagent(r.formula, r.comp, r.moles, r.phase))
        net: dict[tuple, float] = {}
        for sp_, d in zip(system.species, an.delta):
            net[sp_.key] = net.get(sp_.key, 0.0) + d
        pkeys = {p.key for p in prods}
        wkey = parse_formula("H2O").key
        if system.aqueous and wkey not in pkeys and net.get(wkey, 0.0) < -1e-3 * an.ref_moles:
            reag.append(Reagent("H2O", parse_formula("H2O"), -net[wkey], "l"))
        for k in sorted(system.atm_keys, key=str):
            if net.get(k, 0.0) < -1e-3 * an.ref_moles and k not in pkeys:
                c = Composition(k[0], k[1])
                reag.append(Reagent(display_formula(c), c, -net[k], "g"))
        rc = [dict(r.comp.elements) for r in reag]
        rq = [r.comp.charge for r in reag]
        pc = [dict(p.key[0]) for p in prods]
        pq = [p.key[1] for p in prods]
        parallel = False
        res = balance(rc, rq, pc, pq, [p.moles for p in prods])
        if res is None:
            res = balance(rc, rq, pc, pq)
        if res is None:
            from itertools import combinations
            all_idx = list(range(len(prods)))
            for size in range(min(4, len(prods)), 0, -1):
                for comb in combinations(all_idx, size):
                    if 0 not in comb:
                        continue
                    sel = list(comb)
                    r2 = balance(rc, rq, [pc[i] for i in sel], [pq[i] for i in sel], [prods[i].moles for i in sel])
                    if r2 is not None:
                        dropped = [prods[i] for i in range(len(prods)) if i not in sel]
                        parallel = any(d.moles >= 0.1 * prods[0].moles for d in dropped)
                        prods = [prods[i] for i in sel]
                        pc = [pc[i] for i in sel]
                        pq = [pq[i] for i in sel]
                        res = r2
                        break
                if res is not None:
                    break
        stages = None
        if res is None:  # W-02: стадии через промежуточные частицы
            st = staged_balance(rc, rq, pc, pq, [p.moles for p in prods],
                                reac_names=[r.formula for r in reag], prod_names=[p.formula for p in prods],
                                reac_dissolved=[r.phase == "aq" for r in reag],
                                prod_dissolved=[p.kind in ("salt_solution", "ion", "molecule_aq") for p in prods])
            if st is not None:
                res = (st.reactants, st.products)
                stages = st.stages
                parallel = any(prods[j].moles >= 0.1 * prods[0].moles for j in st.dropped_products)
        wi = next((i for i, k in enumerate(system.kinds) if k == SOLVENT), None)
        if res is None and wi is not None and wkey not in pkeys:
            w = ProductEntry("H2O", "l", "molecule", 0.0, wkey, species_idx=[wi])
            st = staged_balance(rc, rq, pc + [dict(wkey[0])], pq + [0], [p.moles for p in prods] + [0.0],
                                reac_names=[r.formula for r in reag], prod_names=[p.formula for p in prods] + ["H2O"],
                                reac_dissolved=[r.phase == "aq" for r in reag],
                                prod_dissolved=[p.kind in ("salt_solution", "ion", "molecule_aq") for p in prods] + [False])
            if st is not None:
                prods = prods + [w]
                res = (st.reactants, st.products)
                stages = st.stages
                parallel = any(prods[j].moles >= 0.1 * prods[0].moles for j in st.dropped_products if j < len(prods) - 1)
        eqs = []
        main = None
        if res is not None:
            cr, cp = res
            rnames = [r.formula for r in reag]
            pnames = [p.formula + ("↓" if p.kind == "precipitate" else "↑" if p.kind == "gas" or p.phase == "g" else "") for p in prods]
            text = format_side(cr, rnames) + " -> " + format_side(cp, pnames)
            parts: list[tuple[int, float]] = []
            srcs: dict[str, str] = {}
            ok = True
            for c, r in zip(cr, reag):
                if c == 0:
                    continue
                m = nominal_species_for_reagent(system.species, r.comp, r.phase, system.aqueous)
                if m is None:
                    ok = False
                    break
                parts += [(i, -c * k) for i, k in m]
                srcs[r.formula] = "+".join(sorted({system.species[i].source for i, _ in m}))
            for c, p in zip(cp, prods):
                if c == 0:
                    continue
                pp, _ = self._participant_G(solver, p)
                parts += [(i, c * k) for i, k in pp]
                srcs[p.formula] = "+".join(sorted({system.species[i].source for i, _ in pp}))
            if ok:
                merged: dict[int, float] = {}
                for i, c in parts:
                    merged[i] = merged.get(i, 0.0) + c
                idx = [(i, c) for i, c in merged.items() if abs(c) > 1e-12]
                dG, sG, dH = _species_G(solver, idx)
                lnK = -dG / (R * T)
                K = math.exp(lnK) if abs(lnK) < 700 else None
                dS = (dH - dG) / T * 1000.0 if dH is not None else None
                main = {"equation": text, "delta_G_kJ_mol": dG, "delta_G_uncertainty": sG,
                        "delta_H_kJ_mol": dH, "delta_S_J_mol_K": dS, "equilibrium_constant": K,
                        "log10_K": -dG / (R * T * LN10), "log10_K_uncertainty": sigma_logK(sG, T),
                        "feasible": bool(dG < 0 and an.reaction_occurred), "confidence": None,
                        "parallel_reactions": parallel,
                        "energy_sources": srcs, "type": "molecular",
                        "balancer": "staged" if stages else "direct", "stages": stages,
                        "_parts": idx, "_coef_reagents": dict(zip([r.formula for r in reag], cr)),
                        "_extent_mol": (prods[0].moles / cp[0]) if cp and cp[0] else None,
                        "_reagents": [(r.formula, c, r.moles) for r, c in zip(reag, cr)]}
            else:
                main = {"equation": text, "delta_G_kJ_mol": None, "delta_G_uncertainty": None,
                        "delta_H_kJ_mol": None, "delta_S_J_mol_K": None, "equilibrium_constant": None,
                        "feasible": an.reaction_occurred, "confidence": None, "energy_sources": srcs,
                        "type": "molecular"}
            eqs.append(main)
        return eqs, main

    def _ionic_equation(self, system, an: Analysis) -> dict | None:
        if not an.reaction_occurred:
            return None
        sp = system.species
        net: dict[tuple, float] = {}
        rep: dict[tuple, int] = {}
        rep_d: dict[tuple, float] = {}
        idx_of = {(s.formula, s.phase): i for i, s in enumerate(sp)}
        from .search.ranker import hydroxo_parents
        hp = hydroxo_parents(sp)
        for i, d in enumerate(an.delta):
            items = [(i, 1.0)]
            if sp[i].formula == "HSO4-" and ("SO4-2", "aq") in idx_of and ("H+", "aq") in idx_of:
                items = [(idx_of[("SO4-2", "aq")], 1.0), (idx_of[("H+", "aq")], 1.0)]
            elif i in hp and ("OH-", "aq") in idx_of:
                items = [(hp[i][0], 1.0), (idx_of[("OH-", "aq")], float(hp[i][1]))]
            for j, k in items:
                key = sp[j].key
                net[key] = net.get(key, 0.0) + k * d
                if key not in rep or abs(k * d) > rep_d.get(key, 0.0):
                    rep[key] = j
                    rep_d[key] = abs(k * d)
        kH, kOH, kW = (parse_formula(f).key for f in ("H+", "OH-", "H2O"))
        if kH in net and kOH in net and kW in net and net[kH] * net[kOH] < 0:
            t = min(abs(net[kH]), abs(net[kOH]))
            sgn = 1.0 if net[kOH] > 0 else -1.0
            net[kOH] -= sgn * t
            net[kH] += sgn * t
            net[kW] += sgn * t
        big = max([abs(v) for v in net.values()] + [1e-300])
        cons = [(rep[k], -v) for k, v in net.items() if -v > 0.01 * big]
        form = [(rep[k], v) for k, v in net.items() if v > 0.01 * big]
        if not cons or not form:
            return None
        res = balance([dict(sp[i].elements) for i, _ in cons], [sp[i].charge for i, _ in cons],
                      [dict(sp[i].elements) for i, _ in form], [sp[i].charge for i, _ in form],
                      [d for _, d in form])

        def lab(i, formed=False):
            s = sp[i]
            if not formed:
                return s.formula
            suffix = "↓" if (s.phase == "s" and system.aqueous) else "↑" if s.phase == "g" else ""
            return s.formula + suffix

        if res is None:  # W-02
            st = staged_balance([dict(sp[i].elements) for i, _ in cons], [sp[i].charge for i, _ in cons],
                                [dict(sp[i].elements) for i, _ in form], [sp[i].charge for i, _ in form],
                                [d for _, d in form], reac_names=[sp[i].formula for i, _ in cons],
                                prod_names=[sp[i].formula for i, _ in form],
                                reac_dissolved=[False] * len(cons), prod_dissolved=[False] * len(form),
                                main=max(range(len(form)), key=lambda j: form[j][1]))
            if st is not None:
                res = (st.reactants, st.products)
        if res is None:
            txt = " + ".join(lab(i) for i, _ in cons) + " -> " + " + ".join(lab(i, True) for i, _ in form) + \
                  " (коэффициенты не подобраны)"
            return {"equation": txt, "balanced": False}
        cr, cp = res
        return {"equation": format_side(cr, [lab(i) for i, _ in cons]) + " -> " +
                            format_side(cp, [lab(i, True) for i, _ in form]), "balanced": True}
