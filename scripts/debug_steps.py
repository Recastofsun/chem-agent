"""Шаг 1: проверяем, накапливаются ли продукты между шагами."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from chem_agent.agent import Agent
import json

agent = Agent(offline=True)

# Патчим _run_cell для вывода на каждом шаге
original_run_cell = agent._run_cell

def debug_run_cell(req, warnings):
    from chem_agent.thermo.constrained_lagrange import solve_kkt
    from chem_agent.electrochem.kinetics import select_dominant_reaction
    from chem_agent.electrochem.membrane import Membrane, update_chambers
    from chem_agent.parser.formula import parse_formula
    from chem_agent.search.rules import Reagent, RuleContext, evaluate
    from chem_agent.energy.resolver import EnergyResolver
    from chem_agent.search.hypotheses import build_system
    from chem_agent.thermo.gibbs import dGf_T, R
    import numpy as np
    
    cell = req["cell"]
    T = 298.15
    circuit = cell.get("external_circuit", {})
    U = circuit.get("voltage_V", 2.0)
    duration_s = circuit.get("duration_s", 3600)
    mode = circuit.get("mode", "galvanostatic")
    current_density = circuit.get("current_density_A_m2", 100.0)
    F_CONST = 96485.332
    area = cell.get("membrane", {}).get("area_m2", 0.01)
    
    membrane = Membrane(
        type="cation_exchange",
        area_m2=area,
        thickness_m=1e-4,
        permselectivity=0.95,
    )
    
    dt = 10.0
    history = []
    system_cache = {}
    
    moles_anode = {r["formula"]: r["moles"] for r in cell["anode"]["solution"]["species"]}
    moles_cathode = {r["formula"]: r["moles"] for r in cell["cathode"]["solution"]["species"]}
    vol_anode = cell["anode"]["solution"].get("volume_L", 0.5)
    vol_cathode = cell["cathode"]["solution"].get("volume_L", 0.5)
    
    print(f"{'='*70}")
    print(f"НАЧАЛО: moles_anode = {moles_anode}")
    print(f"НАЧАЛО: moles_cathode = {moles_cathode}")
    print(f"{'='*70}")
    
    def solve_chamber_debug(side_name, side_potential, current_moles, volume_L):
        reagents_list = [
            Reagent(f, parse_formula(f), m, "aq")
            for f, m in current_moles.items() if m > 1e-9
        ]
        
        ctx = RuleContext(T=T, aqueous=True, reagents=reagents_list, volume_L=volume_L, voltage_V=abs(side_potential))
        rules = evaluate(ctx, set())
        resolver = EnergyResolver.from_request(agent.db, {}, [
            {"formula": f, "moles": m, "phase": "aq"} for f, m in current_moles.items()
        ], "auto")
        all_species = resolver.apply(agent.db.species, True)
        
        formulas_key = frozenset(current_moles.keys())
        if formulas_key not in system_cache:
            system_cache[formulas_key] = build_system(
                all_species, reagents_list, T=T, P_bar=1.0, aqueous=True,
                water_kg=volume_L, rules=rules
            )
        sys_chamber = system_cache[formulas_key]
        
        if not sys_chamber.species:
            return None, False, None, None
        
        g0_init = np.array([dGf_T(s, T)[0] / (R * T) for s in sys_chamber.species])
        charges_init = np.array([s.charge for s in sys_chamber.species])
        
        n_eq_init, _, ok_init = solve_kkt(
            sys_chamber.A, sys_chamber.b, g0_init, charges_init,
            phi=0.0, T=T, kinds=sys_chamber.kinds,
            charge_col=sys_chamber.charge_col, gamma_fn=None, max_iter=50
        )
        
        if n_eq_init is None:
            return None, False, None, None
        
        concentrations = {s.formula: float(n_eq_init[i]) / volume_L
                        for i, s in enumerate(sys_chamber.species) if float(n_eq_init[i]) > 1e-9}
        
        dominant = select_dominant_reaction(
            agent.db, U=abs(side_potential), concentrations=concentrations, T=T, side=side_name
        )
        
        if dominant is None:
            return n_eq_init, True, sys_chamber, None
        
        # Добавляем продукты
        for p_formula in [dominant["ox"], dominant["red"]]:
            p_key = parse_formula(p_formula).key
            rules.forbid_new.discard(p_key)
            if p_formula not in [s.formula for s in sys_chamber.species]:
                sp_db = agent.db.find_formula(p_formula)
                phase = sp_db[0].phase if sp_db else ("g" if p_formula in ("H2", "O2", "Cl2") else "aq")
                reagents_list.append(Reagent(p_formula, parse_formula(p_formula), 0.0, phase))
        
        new_formulas_key = frozenset(r.formula for r in reagents_list)
        if new_formulas_key not in system_cache:
            system_cache[new_formulas_key] = build_system(
                all_species, reagents_list, T=T, P_bar=1.0, aqueous=True,
                water_kg=volume_L, rules=rules
            )
        sys_chamber = system_cache[new_formulas_key]
        
        g0 = np.array([dGf_T(s, T)[0] / (R * T) for s in sys_chamber.species])
        charges = np.array([s.charge for s in sys_chamber.species])
        
        n_eq, lam, ok = solve_kkt(
            sys_chamber.A, sys_chamber.b, g0, charges,
            phi=0.0, T=T, kinds=sys_chamber.kinds,
            charge_col=sys_chamber.charge_col, gamma_fn=None, max_iter=50
        )
        
        if n_eq is None:
            return None, False, sys_chamber, dominant
        
        n_final = np.zeros(len(sys_chamber.species))
        for i, s in enumerate(sys_chamber.species):
            n_final[i] = current_moles.get(s.formula, 0.0)

        ox_idx = next((i for i, s in enumerate(sys_chamber.species) if s.formula == dominant["ox"]), None)
        red_idx = next((i for i, s in enumerate(sys_chamber.species) if s.formula == dominant["red"]), None)
        
        n_e = dominant["n"]
        xi = max_electrons_per_step / n_e
        
        if side_name == "anode" and red_idx is not None:
            max_xi = float(n_eq[red_idx])
            xi = min(xi, max_xi)
            n_final[red_idx] = max(0, n_final[red_idx] - xi)
            if ox_idx is not None:
                n_final[ox_idx] += xi
        elif side_name == "cathode" and ox_idx is not None:
            max_xi = float(n_eq[ox_idx])
            xi = min(xi, max_xi)
            n_final[ox_idx] = max(0, n_final[ox_idx] - xi)
            if red_idx is not None:
                n_final[red_idx] += xi
        
        return n_final, True, sys_chamber, dominant
    
    t = 0.0
    step = 0
    dt_adaptive = dt
    
    while t < duration_s:
        current_dt = min(dt_adaptive, duration_s - t)
        I = current_density * area
        max_electrons_per_step = (I * current_dt) / F_CONST
        
        n_anode, ok_anode, sys_anode, dom_an = solve_chamber_debug(
            "anode", -U, moles_anode, vol_anode)
        n_cathode, ok_cathode, sys_cathode, dom_cat = solve_chamber_debug(
            "cathode", U, moles_cathode, vol_cathode)
        
        # Сохранение после solve_chamber
        if n_anode is not None and sys_anode is not None:
            for i, s in enumerate(sys_anode.species):
                val = float(n_anode[i])
                if val > 1e-9:
                    moles_anode[s.formula] = max(moles_anode.get(s.formula, 0.0), val)
        
        if n_cathode is not None and sys_cathode is not None:
            for i, s in enumerate(sys_cathode.species):
                val = float(n_cathode[i])
                if val > 1e-9:
                    moles_cathode[s.formula] = max(moles_cathode.get(s.formula, 0.0), val)
        
        # Мембранный транспорт
        conc_an_m3 = {f: (m / vol_anode) * 1000 for f, m in moles_anode.items() if m > 1e-9}
        conc_cat_m3 = {f: (m / vol_cathode) * 1000 for f, m in moles_cathode.items() if m > 1e-9}
        
        charges_dict = {}
        for f in set(conc_an_m3.keys()) | set(conc_cat_m3.keys()):
            try:
                comp = parse_formula(f)
                charges_dict[f] = comp.charge
            except Exception:
                charges_dict[f] = 0
        
        delta_phi = -U - U
        
        new_conc_an_m3, new_conc_cat_m3, ion_transfers = update_chambers(
            conc_an_m3, conc_cat_m3, charges_dict, delta_phi, T, membrane, current_dt,
            vol_anode * 1e-3, vol_cathode * 1e-3
        )
        
        for f in list(moles_anode.keys()):
            moles_anode[f] = max(0.0, new_conc_an_m3.get(f, 0.0) * vol_anode / 1000)
        for f in list(moles_cathode.keys()):
            moles_cathode[f] = max(0.0, new_conc_cat_m3.get(f, 0.0) * vol_cathode / 1000)
        
        # Вывод на каждом шаге
        cl2_an = moles_anode.get("Cl2", 0.0)
        cu_cat = moles_cathode.get("Cu", 0.0)
        print(f"Шаг {step+1:3d} (t={t+current_dt:6.1f}с): "
              f"Cl2_анод={cl2_an:.6e}  Cu_катод={cu_cat:.6e}  "
              f"Cl-_анод={moles_anode.get('Cl-', 0.0):.6f}  Cu+2_катод={moles_cathode.get('Cu+2', 0.0):.6f}")
        
        step += 1
        t += current_dt
        if step >= 20:  # Ограничим вывод первыми 20 шагами
            print(f"\n... (остальные {int(duration_s/dt) - 20} шагов пропускаем)")
            break
    
    print(f"\n{'='*70}")
    print(f"ФИНАЛ: Cl2_анод = {moles_anode.get('Cl2', 0.0):.6e}")
    print(f"ФИНАЛ: Cu_катод = {moles_cathode.get('Cu', 0.0):.6e}")
    print(f"ОЖИДАЛОСЬ: ~{0.0187:.4f}")
    print(f"{'='*70}")
    
    return {"status": "ok"}

agent._run_cell = debug_run_cell

req = {
    'cell': {
        'anode': {
            'solution': {'species': [{'formula': 'CuCl2', 'moles': 0.1, 'phase': 'aq'}], 'volume_L': 0.5}
        },
        'cathode': {
            'solution': {'species': [{'formula': 'CuCl2', 'moles': 0.1, 'phase': 'aq'}], 'volume_L': 0.5}
        },
        'membrane': {'type': 'cation_exchange', 'area_m2': 0.01},
        'external_circuit': {
            'mode': 'galvanostatic',
            'current_density_A_m2': 100.0,
            'duration_s': 3600
        }
    }
}

res = agent.predict(request=req)