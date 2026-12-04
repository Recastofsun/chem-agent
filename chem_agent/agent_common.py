"""Общие строительные блоки для :mod:`chem_agent.agent`.

Изначально жили в ``agent.py``; вынесены, чтобы основной модуль содержал только
оркестрацию, а переиспользуемые helpers (фазовый гессинг, обёртка над
решателем равновесия, суммирование энергий по индексам) были доступны и
mixin-модулям, и самому агенту без циклического импорта.
"""
from __future__ import annotations

import math

import numpy as np

from .energy.database import get_db
from .parser.formula import parse_formula
from .thermo.activity import make_gamma_fn
from .thermo.equilibrium import EqProblem, solve
from .thermo.gibbs import R, dGf_T
from .uncertainty.propagation import sigma_sum_corr

LN10 = math.log(10.0)


def _guess_phase(formula: str, aqueous: bool, db, T: float) -> str:
    comp = parse_formula(formula)
    cands = [s for s in db.find(comp) if s.dGf is not None]
    els = comp.as_dict
    if aqueous:
        if len(els) == 1 and comp.charge == 0:
            pass
        elif any(s.phase == "aq" for s in cands) or comp.charge != 0:
            return "aq"
        else:
            from .parser.naming import salt_decomposition
            dec = salt_decomposition(comp.elements)
            if dec:
                solids = [s for s in cands if s.phase == "s"]
                cb, zc, p, ab, za, q = dec
                ions = [db.find_formula(cb + ("+" if zc == 1 else f"+{zc}"), "aq"),
                        db.find_formula(ab + ("-" if za == -1 else f"{za}"), "aq")]
                if solids and all(ions):
                    g_ions = p * ions[0][0].dGf + q * ions[1][0].dGf
                    g_s = min(x.dGf for x in solids)
                    if g_ions - g_s > 11.4:
                        return "s"
                return "aq"
    non_aq = [s for s in cands if s.phase != "aq"]
    if non_aq:
        return min(non_aq, key=lambda s: dGf_T(s, T)[0]).phase
    return "aq" if aqueous else "s"


class _Solver:
    """Wraps building g-vectors and solving for a fixed ChemSystem."""

    def __init__(self, system, T: float, P_bar: float, act_model: str, eps: float | None,
                 fixed_I: float | None, voltage_V: float = 0.0):
        self.system = system
        self.T = T
        self.P_bar = P_bar
        self.voltage_V = voltage_V

        aqueous_species = [s for s in system.species if s.phase == "aq"]
        self.gamma_fn = make_gamma_fn(act_model, T, eps,
                                      species_list=aqueous_species if system.aqueous else None,
                                      db=get_db() if system.aqueous else None) if system.aqueous else None
        self.fixed_I = fixed_I

        g, sig, tdep = [], [], []
        for s in system.species:
            gg, ss, td = dGf_T(s, T)
            g.append(gg)
            sig.append(ss)
            tdep.append(td)

        self.G = np.array(g)
        self.sigma = np.array(sig)
        self.tdep = tdep

    def run(self, dG_shift: np.ndarray | None = None, b: np.ndarray | None = None, warm=None):
        G = self.G if dG_shift is None else self.G + dG_shift

        fixed_lambda = None
        if self.voltage_V > 0 and self.system.charge_col is not None:
            F = 96485.332
            R_gas = 8.31446
            fixed_lambda = {self.system.charge_col: -F * self.voltage_V / (R_gas * self.T)}

        p = EqProblem(A=self.system.A, g=G / (R * self.T), kind=self.system.kinds,
                      b=self.system.b if b is None else b,
                      charges=np.array([s.charge for s in self.system.species], dtype=float),
                      P_bar=self.P_bar, gamma_fn=self.gamma_fn, fixed_I=self.fixed_I,
                      charge_col=self.system.charge_col,
                      warm=None if warm is None else (warm.lam, warm.n, warm.water_kg / 0.018015268, warm.gas_total),
                      fixed_lambda=fixed_lambda)
        return solve(p)


def _species_G(solver: _Solver, idx_coefs: list[tuple[int, float]], G: np.ndarray | None = None):
    G = solver.G if G is None else G
    g = sum(G[i] * c for i, c in idx_coefs)
    sources = [solver.system.species[i].source for i, _ in idx_coefs]
    s = sigma_sum_corr(idx_coefs, solver.sigma, sources)
    h_ok = all(solver.system.species[i].dHf is not None for i, _ in idx_coefs)
    h = sum(solver.system.species[i].dHf * c for i, c in idx_coefs) if h_ok else None
    return g, s, h
