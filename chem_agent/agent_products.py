"""Mixin: таблица продуктов, энергии участников и финальный состав.

Перенесены из ``agent.py`` без изменений логики:

- ``_products`` — формирование карточек продуктов из анализа;
- ``_participant_G`` — индексы+коэффициенты для энергии участника реакции;
- ``_composition`` — итоговый состав (начальный/конечный/изменение);
- ``_saturation_warnings`` — предупреждения о близости к насыщению.
"""
from __future__ import annotations

import numpy as np  # noqa: F401  (используется опосредованно через _Solver/G)

from .agent_common import _Solver, _species_G
from .search.ranker import KIND_RU, Analysis, ProductEntry
from .thermo.equilibrium import COND


class _ProductsMixin:
    def _products(self, solver: _Solver, an: Analysis, eq, cons) -> list[dict]:
        out = []
        sysm = solver.system
        for p in an.products[: int(cons.get("max_products") or 10)]:
            if p.parts:
                g, s, _ = _species_G(solver, p.parts)
                src = sorted({sysm.species[i].source for i, _ in p.parts})
                act = None
                ci, ai = p.parts[0][0], p.parts[1][0]
                si = None
            else:
                i = p.species_idx[0]
                g, s = float(solver.G[i]), float(solver.sigma[i])
                src = [sysm.species[i].source]
                act = self._activity(solver, eq, i)
                si = self._SI(solver, eq, i) if sysm.kinds[i] == COND else None
            out.append({
                "formula": p.formula, "name_ru": p.name_ru, "phase": p.phase, "kind": p.kind,
                "kind_ru": KIND_RU[p.kind], "moles": p.moles, "mass_g": p.mass_g,
                "delta_Gf_kJ_mol": g, "uncertainty": s, "source": "+".join(src), "activity": act,
                "saturation_index": si, "score": p.score,
                "_parts_formulas": [sysm.species[i].formula for i, _ in p.parts],
            })
        return out

    def _participant_G(self, solver: _Solver, entry) -> tuple[list[tuple[int, float]] | None, str]:
        if isinstance(entry, ProductEntry):
            if entry.parts:
                return entry.parts, entry.formula
            return [(entry.species_idx[0], 1.0)], entry.formula
        return None, ""

    def _composition(self, solver: _Solver, eq) -> list[dict]:
        sysm = solver.system
        rows = []
        for i, s in enumerate(sysm.species):
            n0, n1 = float(sysm.initial[i]), float(eq.n[i])
            if max(n0, n1) < 1e-10:
                continue
            rows.append({"formula": s.formula, "phase": s.phase, "initial_mol": n0, "final_mol": n1,
                         "change_mol": n1 - n0, "activity": self._activity(solver, eq, i),
                         "source": s.source})
        rows.sort(key=lambda r: -r["final_mol"])
        return rows

    def _saturation_warnings(self, solver: _Solver, eq, system) -> list[str]:
        out = []
        if not system.aqueous:
            return out
        for i, s in enumerate(system.species):
            if system.kinds[i] != COND or eq.n[i] > 1e-12:
                continue
            si = self._SI(solver, eq, i)
            if -0.5 < si < 0:
                out.append(f"{s.formula}: раствор близок к насыщению (SI = {si:.2f}); возможна "
                           "кристаллизация при охлаждении или упаривании")
        return out[:5]
