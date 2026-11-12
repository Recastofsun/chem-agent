"""Dynamic electrochemical cell modeling (time-stepped Faraday law)."""
import numpy as np
from typing import Any
from .thermo.constrained_lagrange import solve_kkt
from .electrochem.kinetics import select_dominant_reaction
from .electrochem.membrane import Membrane, update_chambers
from .parser.formula import parse_formula
from .search.rules import Reagent, RuleContext, evaluate
from .energy.resolver import EnergyResolver
from .search.hypotheses import build_system
from .thermo.gibbs import dGf_T, R

def run_cell(agent: Any, req: dict, warnings: list[str]) -> dict

        """
    Dynamic simulation of electrochemical cell with time stepping.
    
    Args:
    agent: Agent instance (for db access)
        req: Validated request dict
        warnings: Warning list to append to
        
    Returns:
        Result dict with cell_result and dynamics
        from .thermo.constrained_lagrange import solve_kkt
        from .electrochem.kinetics import select_dominant_reaction
        from .electrochem.membrane import Membrane, update_chambers
        
        cell = req["cell"]
        T = 298.15
        if req.get("conditions") and req["conditions"].get("temperature_K"):
            T = float(req["conditions"]["temperature_K"])
    """
        from .thermo.constrained_lagrange import solve_kkt
        from .electrochem.kinetics import select_dominant_reaction
        from .electrochem.membrane import Membrane, update_chambers
        
        cell = req["cell"]
        T = 298.15
        if req.get("conditions") and req["conditions"].get("temperature_K"):
            T = float(req["conditions"]["temperature_K"])

        circuit = cell.get("external_circuit", {})
        U = circuit.get("voltage_V", 2.0)
        duration_s = circuit.get("duration_s", 3600)
        mode = circuit.get("mode", "potentiostatic")
        current_density = circuit.get("current_density_A_m2", 100.0)
        F_CONST = 96485.332
        area = cell.get("membrane", {}).get("area_m2", 0.01)

        # Маппинг типов мембран
        type_map = {
            "CEM": "cation_exchange",
            "AEM": "anion_exchange",
            "BPM": "bipolar",
            "non_selective": "porous",
        }
        membrane = Membrane(
            type=type_map.get(cell.get("membrane", {}).get("type", "CEM"), "cation_exchange"),
            area_m2=area,
            thickness_m=cell.get("membrane", {}).get("thickness_m", 1e-4),
            permselectivity=cell.get("membrane", {}).get("permselectivity", 0.95),
        )

        # Адаптивный временной шаг
        dt = min(120.0, max(10.0, duration_s / 50.0))
        history = []
        history_stride = max(1, int(10.0 / dt))

        # Кэш систем
        system_cache = {}

        # Начальные моли
        moles_anode = {r["formula"]: r["moles"] for r in cell["anode"]["solution"]["species"]}
        moles_cathode = {r["formula"]: r["moles"] for r in cell["cathode"]["solution"]["species"]}
        vol_anode = cell["anode"]["solution"].get("volume_L", 1.0)
        vol_cathode = cell["cathode"]["solution"].get("volume_L", 1.0)

        def solve_chamber(side_name: str, side_potential: float, current_moles: dict, volume_L: float):
            """Рассчитывает равновесие, выбирает реакцию и применяет Фарадей на один шаг."""
            from .parser.formula import parse_formula
            from .search.rules import Reagent
            from .search.rules import RuleContext, evaluate
            from .energy.resolver import EnergyResolver
            from .search.hypotheses import build_system
            from .thermo.gibbs import dGf_T
            from .thermo.activity import make_gamma_fn
            
            def get_phase(formula: str) -> str:
                """Определяет фазу вида: газ, твердое тело или раствор."""
                if formula in ("Cl2", "H2", "O2"):
                    return "g"
                if formula in ("Cu", "Zn", "Fe", "Ag", "Au", "Pt"):
                    return "s"
                # Проверяем в базе данных
                sp_db = agent.db.find_formula(formula)
                if sp_db:
                    return sp_db[0].phase
                return "aq"
                
            reagents_list = [
                Reagent(f, parse_formula(f), m, get_phase(f))
                for f, m in current_moles.items() if m > 1e-9
                ]
                
            ctx = RuleContext(T=T, aqueous=True, reagents=reagents_list, volume_L=volume_L,
                                voltage_V=abs(side_potential))
            rules = evaluate(ctx, set())
            resolver = EnergyResolver.from_request(agent.db, {}, [
                {"formula": f, "moles": m, "phase": get_phase(f)} for f, m in current_moles.items()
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
                return None, False, None, None, {}

            g0_init = np.array([dGf_T(s, T)[0] / (R * T) for s in sys_chamber.species])
            charges_init = np.array([s.charge for s in sys_chamber.species])

            n_eq_init, _, ok_init = solve_kkt(
                sys_chamber.A, sys_chamber.b, g0_init, charges_init,
                phi=0.0, T=T, kinds=sys_chamber.kinds,
                charge_col=sys_chamber.charge_col, gamma_fn=None, max_iter=50
            )
            if n_eq_init is None:
                return None, False, None, None, {}

            concentrations = {s.formula: float(n_eq_init[i]) / volume_L
                            for i, s in enumerate(sys_chamber.species) if float(n_eq_init[i]) > 1e-9}

            dominant = select_dominant_reaction(
                agent.db, U=abs(side_potential), concentrations=concentrations, T=T, side=side_name
            )
            if dominant is None:
                return n_eq_init, ok_init, sys_chamber, None, concentrations

            # Добавляем продукты, если их нет в системе
            for p_formula in [dominant["ox"], dominant["red"]]:
                p_key = parse_formula(p_formula).key
                rules.forbid_new.discard(p_key)
                if p_formula not in [s.formula for s in sys_chamber.species]:
                    sp_db = agent.db.find_formula(p_formula)
                    phase = sp_db[0].phase if sp_db else ("g" if p_formula in ("H2", "O2", "Cl2") else "aq")
                    reagents_list.append(Reagent(p_formula, parse_formula(p_formula), 0.0, phase))

            # Добавляем OH⁻/H⁺/H2O для реакций разложения воды
            if side_name == "cathode" and dominant["red"] == "H2":
                for extra in ["OH-", "H2O"]:
                    if extra not in [s.formula for s in sys_chamber.species]:
                        sp_db = agent.db.find_formula(extra)
                        phase = sp_db[0].phase if sp_db else ("l" if extra == "H2O" else "aq")
                        reagents_list.append(Reagent(extra, parse_formula(extra), 0.0, phase))
            if side_name == "anode" and dominant["ox"] == "O2":
                for extra in ["H+", "H2O"]:
                    if extra not in [s.formula for s in sys_chamber.species]:
                        sp_db = agent.db.find_formula(extra)
                        phase = sp_db[0].phase if sp_db else ("l" if extra == "H2O" else "aq")
                        reagents_list.append(Reagent(extra, parse_formula(extra), 0.0, phase))

            # Пересобираем систему, если добавили новые виды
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
                return None, False, sys_chamber, dominant, concentrations

                    # НЕ вызываем solve_kkt после добавления продуктов!
                    # Применяем закон Фарадея к n_eq_init (равновесие до электрохимии)
            n_final = n_eq_init.copy()
            ox_idx = next((i for i, s in enumerate(sys_chamber.species) if s.formula == dominant["ox"]), None)
            red_idx = next((i for i, s in enumerate(sys_chamber.species) if s.formula == dominant["red"]), None)
            h2o_idx = next((i for i, s in enumerate(sys_chamber.species)
                if s.formula == "H2O" and s.phase == "l"), None)
            oh_idx = next((i for i, s in enumerate(sys_chamber.species)
                if s.formula == "OH-" and s.phase == "aq"), None)
            h_idx = next((i for i, s in enumerate(sys_chamber.species)
                if s.formula == "H+" and s.phase == "aq"), None)

            n_e = dominant["n"]
            xi = max_electrons_per_step / n_e

            if side_name == "anode" and red_idx is not None:
                max_xi = float(n_eq_init[red_idx])
                xi = min(xi, max_xi)
                n_final[red_idx] = max(0, n_final[red_idx] - xi)
                if ox_idx is not None:
                    n_final[ox_idx] += xi
                if dominant["ox"] == "O2":
                    if h_idx is not None:
                        n_final[h_idx] += 4 * xi
                    if h2o_idx is not None:
                        n_final[h2o_idx] -= 2 * xi

            elif side_name == "cathode":
                if dominant["red"] == "H2":
                    if h2o_idx is not None:
                        xi = min(xi, n_final[h2o_idx] / 2.0)
                    if red_idx is not None:
                        n_final[red_idx] += xi
                    if oh_idx is not None:
                        n_final[oh_idx] += 2 * xi
                    if h2o_idx is not None:
                        n_final[h2o_idx] -= 2 * xi
                elif ox_idx is not None:
                    max_xi = float(n_eq_init[ox_idx])
                    xi = min(xi, max_xi)
                    n_final[ox_idx] = max(0, n_final[ox_idx] - xi)
                    if red_idx is not None:
                        n_final[red_idx] += xi

            sys_chamber.initial = n_eq_init
            return n_final, True, sys_chamber, dominant, concentrations

        t = 0.0
        step = 0
        total_electrons = 0.0
        last_dominant_an = None
        last_dominant_cat = None
        dt_adaptive = dt

        while t < duration_s:
            current_dt = min(dt_adaptive, duration_s - t)

            if mode == "galvanostatic":
                I = current_density * area
                max_electrons_per_step = (I * current_dt) / F_CONST
            else:
                I = 100 * area
                max_electrons_per_step = (I * current_dt) / F_CONST

            # Анод: потенциал = 0 В (условно), Катод: потенциал = U В
            n_anode, ok_anode, sys_anode, dom_an, _ = solve_chamber(
                "anode", -U, moles_anode, vol_anode)
            n_cathode, ok_cathode, sys_cathode, dom_cat, _ = solve_chamber(
                "cathode", U, moles_cathode, vol_cathode)

            if not ok_anode or not ok_cathode:
                warnings.append(f"Равновесие не достигнуто на шаге t={t:.1f} с. Остановка.")
                break

            if dom_an is not None:
                last_dominant_an = dom_an
            if dom_cat is not None:
                last_dominant_cat = dom_cat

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

            total_electrons += max_electrons_per_step

            # Мембранный транспорт моделирует только миграцию ионов.
            # Газы (Cl2, H2, O2) и твёрдые фазы (Cu) не мигрируют через мембрану,
            # поэтому их не включаем в словари концентраций для update_chambers.
            conc_an_m3 = {}
            for f, m in moles_anode.items():
                if m <= 1e-9:
                    continue
                sp_db = agent.db.find_formula(f)
                phase = sp_db[0].phase if sp_db else "aq"
                if phase in ("g", "s"):
                    continue
                conc_an_m3[f] = (m / vol_anode) * 1000

            conc_cat_m3 = {}
            for f, m in moles_cathode.items():
                if m <= 1e-9:
                    continue
                sp_db = agent.db.find_formula(f)
                phase = sp_db[0].phase if sp_db else "aq"
                if phase in ("g", "s"):
                    continue
                conc_cat_m3[f] = (m / vol_cathode) * 1000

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

            for f, new_conc in new_conc_an_m3.items():
                sp_db = agent.db.find_formula(f)
                phase = sp_db[0].phase if sp_db else "aq"
                if phase in ("g", "s"):
                    continue  # Не трогаем газы и твёрдые фазы
                moles_anode[f] = max(0.0, new_conc * vol_anode / 1000)
                
            for f, new_conc in new_conc_cat_m3.items():
                sp_db = agent.db.find_formula(f)
                phase = sp_db[0].phase if sp_db else "aq"
                if phase in ("g", "s"):
                    continue
                moles_cathode[f] = max(0.0, new_conc * vol_cathode / 1000)

            # Адаптивный шаг
            if step > 1 and len(history) >= 2:
                prev = history[-2]
                curr = history[-1]
                delta_an = sum(abs(curr["anode_moles"].get(f, 0) - prev["anode_moles"].get(f, 0))
                            for f in set(list(curr["anode_moles"].keys()) + list(prev["anode_moles"].keys())))
                delta_cat = sum(abs(curr["cathode_moles"].get(f, 0) - prev["cathode_moles"].get(f, 0))
                                for f in set(list(curr["cathode_moles"].keys()) + list(prev["cathode_moles"].keys())))
                total_moles = sum(moles_anode.values()) + sum(moles_cathode.values())
                if total_moles > 1e-9:
                    rel_change = (delta_an + delta_cat) / total_moles
                    if rel_change < 1e-3:
                        dt_adaptive = min(dt_adaptive * 1.5, duration_s / 10.0)
                    elif rel_change > 0.01:
                        dt_adaptive = max(dt_adaptive * 0.7, 1.0)

            step += 1
            if step % history_stride == 0 or t + current_dt >= duration_s:
                history.append({
                    "t_s": round(t + current_dt, 1),
                    "I_A": round(I, 4),
                    "anode_dominant": (last_dominant_an["ox"] + "->" + last_dominant_an["red"])
                                    if last_dominant_an else "none",
                    "cathode_dominant": (last_dominant_cat["ox"] + "->" + last_dominant_cat["red"])
                                        if last_dominant_cat else "none",
                    "anode_moles": {f: round(m, 6) for f, m in moles_anode.items() if m > 1e-6},
                    "cathode_moles": {f: round(m, 6) for f, m in moles_cathode.items() if m > 1e-6},
                    "transferred_ions": {f: round(n, 6) for f, n in ion_transfers.items() if abs(n) > 1e-6}
                })

            t += current_dt

        def summarize(moles_dict):
            out = []
            for f, m in moles_dict.items():
                if m > 1e-6:
                    try:
                        comp = parse_formula(f)
                        mm = comp.molar_mass()
                    except Exception:
                        mm = 0.0
                    sp_db = agent.db.find_formula(f)
                    phase = sp_db[0].phase if sp_db else "aq"
                    out.append({
                        "formula": f,
                        "phase": phase,
                        "moles": float(m),
                        "mass_g": float(m * mm)
                    })
            out.sort(key=lambda x: -x["moles"])
            return {"converged": True, "species": out}

        return {
            "status": "ok",
            "mode": "cell_dynamic",
            "cell_result": {
                "anode": summarize(moles_anode),
                "cathode": summarize(moles_cathode),
            },
            "dynamics": {
                "total_duration_s": duration_s,
                "total_electrons_mol": round(total_electrons, 4),
                "time_steps": len(history),
                "profile": history
            },
            "warnings": warnings,
        }
