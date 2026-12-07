"""Mixin: режим электролиза (последовательные полуреакции, не равновесие).

Перенесён из ``agent.py`` без изменений логики. ``_electrolysis`` вызывается из
``_run`` при ``voltage_V > 0`` в водной среде: строит план полуреакций через
``electrochem.electrolysis.plan``, формирует продукты/уравнение/состав и
сводку. Локальная ``g_of`` восстанавливает ΔGf по формулам и фазам.
"""
from __future__ import annotations

import time

from .agent_common import _Solver  # noqa: F401  (тип в сигнатуре/документации)
from .parser.formula import Composition, parse_formula
from .parser.naming import display_formula, russian_name
from .search.ranker import KIND_RU
from .search.staged_balancer import staged_balance
from .search.balance import format_side


class _ElectrolysisMixin:
    def _electrolysis(self, base, reagents, water_kg, T, voltage_V, el, explanation, t_start) -> dict:
        from .electrochem.electrolysis import plan
        from .search.staged_balancer import decompose
        pl = plan(reagents, water_kg, T, voltage_V, self.db, el.get("current_A"), el.get("duration_s"))
        base["warnings"].extend(pl.notes)
        explanation.append({"step": "Электролиз", "text": "; ".join(pl.notes)})
        base["explanation"] = explanation
        base["metadata"]["methods_used"] = ["Electrolysis: half-reaction selection (Nernst + overpotential), Faraday"]

        def g_of(formula, phase):
            c = parse_formula(formula)
            if phase == "aq":
                parts = decompose(c.key) if c.charge == 0 else {c.key: 1.0}
                tot = 0.0
                for k, n in parts.items():
                    sp_ = [x for x in self.db.species if x.key == k and x.phase == "aq"]
                    if not sp_:
                        return None, ""
                    tot += n * sp_[0].dGf
                return tot, "CRC"
            sp_ = ([x for x in self.db.species if x.key == c.key and x.phase == phase]
                   or [x for x in self.db.species if x.key == c.key])
            return (sp_[0].dGf, sp_[0].source) if sp_ else (None, "")

        if not pl.ok:
            base.update({"status": "no_reaction", "message": "Электролиз не идет при заданном напряжении",
                         "products": [], "balanced_equations": [], "final_composition": [],
                         "summary": {"main_product": None, "main_product_kind": None, "delta_G_kJ_mol": None,
                                     "delta_G_uncertainty": None, "confidence": None, "reaction_occurred": False,
                                     "pH": None, "ionic_strength_M": None},
                         "rules_fired": [], "electrolysis": {"U_decomposition_V": pl.U_decomp_V}})
            base["metadata"]["compute_time_s"] = round(time.perf_counter() - t_start, 3)
            return base
        kinds = {"s": "precipitate", "g": "gas", "aq": "salt_solution", "l": "liquid"}
        products = []
        for f, ph, n in pl.products:
            g, src = g_of(f, ph)
            c = parse_formula(f)
            products.append({"formula": f, "name_ru": russian_name(c), "phase": ph, "kind": kinds[ph],
                             "kind_ru": KIND_RU[kinds[ph]], "moles": n, "mass_g": c.molar_mass() * n,
                             "delta_Gf_kJ_mol": g, "uncertainty": None, "source": src, "activity": None,
                             "saturation_index": None, "score": None})
        # уравнение: реагенты (нули допустимы) + H2O -> продукты
        reac = [(r.formula, r.comp, r.phase) for r in reagents]
        if pl.consumed.get("H2O", 0) > 1e-12:
            reac.append(("H2O", parse_formula("H2O"), "l"))
        rc = [dict(c.elements) for _, c, _ in reac]
        pc = [dict(parse_formula(f).elements) for f, _, _ in pl.products]
        st = staged_balance(rc, [0] * len(rc), pc, [0] * len(pc), [n for _, _, n in pl.products],
                            reac_names=[f for f, _, _ in reac], prod_names=[f for f, _, _ in pl.products], main=0)
        eqs, main_eq = [], None
        if st is not None:
            pn = [f + ("↓" if ph == "s" else "↑" if ph == "g" else "") for f, ph, _ in pl.products]
            text = format_side(st.reactants, [f for f, _, _ in reac]) + " -> " + format_side(st.products, pn)
            dG = 0.0
            for (f, _, ph), k in zip(reac, st.reactants):
                g, _ = g_of(f, ph)
                dG = None if g is None or dG is None else dG - k * g
            for (f, ph, _), k in zip(pl.products, st.products):
                g, _ = g_of(f, ph)
                dG = None if g is None or dG is None else dG + k * g
            main_eq = {"equation": text, "delta_G_kJ_mol": dG, "delta_G_uncertainty": None, "delta_H_kJ_mol": None,
                       "delta_S_J_mol_K": None, "equilibrium_constant": None, "feasible": True, "confidence": None,
                       "energy_sources": {}, "type": "molecular", "balancer": "electrolysis", "stages": [
                           {"stage": "cathode", "equation": f"{pl.cathode.species} -> {pl.cathode.product}"},
                           {"stage": "anode", "equation": f"{pl.anode.species} -> {pl.anode.product}"}],
                       "parallel_reactions": False}
            if dG is not None and dG > 0:
                base["warnings"].append(f"ΔG процесса +{dG:.0f} кДж/моль: идет только за счет работы тока "
                                        f"({pl.n_e:.3g} моль e-)")
            eqs.append(main_eq)
        rows = []
        init: dict[tuple, float] = {}
        for r in reagents:
            for k, n in decompose(r.comp.key).items():
                key = (display_formula(Composition(k[0], k[1])), "aq")
                init[key] = init.get(key, 0.0) + n * r.moles
        for (f, ph), n in init.items():
            fin = max(n - pl.consumed.get(f, 0.0), 0.0)
            rows.append({"formula": f, "phase": ph, "initial_mol": n, "final_mol": fin,
                         "change_mol": fin - n, "activity": None, "source": "CRC"})
        for f, ph, n in pl.products:
            rows.append({"formula": f, "phase": ph, "initial_mol": 0.0, "final_mol": n, "change_mol": n,
                         "activity": None, "source": "electrolysis"})
        base.update({
            "status": "ok", "message": None, "balanced_equations": eqs, "ionic_equation": None,
            "products": products, "final_composition": rows, "kinetics": None, "uncertainty": None, "thermo": None,
            "rules_fired": [],
            "electrolysis": {"cathode": dict(pl.cathode.__dict__), "anode": dict(pl.anode.__dict__),
                             "U_decomposition_V": pl.U_decomp_V, "n_electrons_mol": pl.n_e,
                             "charge_C": pl.n_e * 96485.332},
        })
        base["summary"] = {"main_product": products[0]["formula"], "main_product_kind": products[0]["kind"],
                           "delta_G_kJ_mol": main_eq["delta_G_kJ_mol"] if main_eq else None,
                           "delta_G_uncertainty": None, "confidence": None, "reaction_occurred": True,
                           "pH": None, "ionic_strength_M": None}
        base["metadata"]["compute_time_s"] = round(time.perf_counter() - t_start, 3)
        return base
