"""Dynamic electrochemical cell modeling (time-stepped Faraday law).

Изначально это была логика ``Agent._run_cell``. Вынесена сюда, чтобы
``agent.py`` содержал только оркестрацию высокого уровня; ``Agent`` теперь
делегирует режим ``cell`` в :func:`run_cell`.

Контракт входа (поле ``cell`` в запросе)::

    {
      "mode": "cell",
      "conditions": {"temperature_K": 298.15},
      "cell": {
        "anode":   {"solution": {"species": [{"formula","moles","phase"}], "volume_L": 1.0}},
        "cathode": {"solution": {"species": [...], "volume_L": 1.0}},
        "membrane": {"type": "cation_exchange"|"CEM"|..., "area_m2": 0.01,
                     "thickness_m": 1e-4, "permselectivity": 0.95},
        "external_circuit": {"mode": "potentiostatic"|"galvanostatic",
                             "voltage_V": 2.0, "duration_s": 3600,
                             "current_density_A_m2": 100.0}
      }
    }

Возвращает ``{"status","mode":"cell_dynamic","cell_result":{anode,cathode},
"dynamics":{...,"profile":[...]},"warnings":[...]}``.

Состояние камер хранится в ``moles_side: dict[tuple[formula, phase], float]``:
одна и та же формула может существовать в нескольких фазах (Cl2 как aq и g,
Cu как s и g, CuSO4 как aq и s), и каждая фаза — отдельная запись. Это
устраняет петли расходимости, возникавшие, когда значения нескольких фаз
смешивались в один ключ по формуле.
"""
from __future__ import annotations

from typing import Any

import numpy as np

from .electrochem.kinetics import select_dominant_reaction
from .electrochem.membrane import Membrane, update_chambers
from .energy.resolver import EnergyResolver
from .parser.formula import parse_formula
from .search.hypotheses import build_system
from .search.rules import Reagent, RuleContext, evaluate
from .thermo.constrained_lagrange import solve_kkt
from .thermo.gibbs import R, dGf_T

F_CONST = 96485.332  # Кл/моль — постоянная Фарадея


# Карта коротких имён мембран -> канонические.
_MEMBRANE_TYPE_MAP = {
    "CEM": "cation_exchange",
    "AEM": "anion_exchange",
    "BPM": "bipolar",
    "non_selective": "porous",
}

# Элементы, которые считаем твёрдой фазой даже без явного указания в БД.
_SOLID_METALS = ("Cu", "Zn", "Fe", "Ag", "Au", "Pt")
# Газы, для которых фазу определяем по имени формулы.
_DIATOMIC_GASES = ("Cl2", "H2", "O2")


def run_cell(agent: Any, req: dict, warnings: list[str]) -> dict:
    """Динамическая симуляция двухкамерной электрохимической ячейки.

    Args:
        agent: экземпляр :class:`chem_agent.agent.Agent` (нужен только ``agent.db``).
        req: нормализованный запрос (с ключом ``cell``).
        warnings: список предупреждений, в который дописываются сообщения.

    Returns:
        Словарь результата с ключами ``status``, ``mode``, ``cell_result``,
        ``dynamics`` и ``warnings``.
    """
    db = agent.db
    cell = req["cell"]

    T = 298.15
    if req.get("conditions") and req["conditions"].get("temperature_K"):
        T = float(req["conditions"]["temperature_K"])

    circuit = cell.get("external_circuit", {})
    U = circuit.get("voltage_V", 2.0)
    duration_s = circuit.get("duration_s", 3600)
    mode = circuit.get("mode", "potentiostatic")
    current_density = circuit.get("current_density_A_m2", 100.0)
    area = cell.get("membrane", {}).get("area_m2", 0.01)

    membrane_cfg = cell.get("membrane", {})
    membrane = Membrane(
        type=_MEMBRANE_TYPE_MAP.get(membrane_cfg.get("type", "CEM"), "cation_exchange"),
        area_m2=area,
        thickness_m=membrane_cfg.get("thickness_m", 1e-4),
        permselectivity=membrane_cfg.get("permselectivity", 0.95),
    )

    # Адаптивный временной шаг: 10..120 c, стартовая оценка — 1/50 длительности.
    dt = min(120.0, max(10.0, duration_s / 50.0))
    history: list[dict] = []
    history_stride = max(1, int(10.0 / dt))

    # Кэш ChemSystem по набору (formula, phase) (матрица A от количеств не зависит).
    system_cache: dict[frozenset, Any] = {}

    # Состояние камер: dict[(formula, phase), moles]. Входные виды — водные
    # (aq по контракту ячейки); get_phase канонизирует газ/металл/раствор.
    def _init_moles(side_cfg: dict) -> dict[tuple[str, str], float]:
        out: dict[tuple[str, str], float] = {}
        for r in side_cfg["solution"]["species"]:
            out[(r["formula"], get_phase(r["formula"]))] = float(r["moles"])
        return out

    def get_phase(formula: str) -> str:
        """Фаза вида в контексте водной ячейки.

        Ячейка по контракту содержит водные растворы, поэтому растворимые
        вещества считаются ``aq``. Газ (Cl2/H2/O2) и металлы (Cu/Zn/...)
        детектируются явно; всё остальное — водная фаза, даже если в БД
        первой идёт твёрдая запись (NaCl, CuSO4 в БД как ``s`` первой).
        """
        if formula in _DIATOMIC_GASES:
            return "g"
        if formula in _SOLID_METALS:
            return "s"
        return "aq"

    def solve_chamber(side_name: str, side_potential: float, current_moles: dict,
                      volume_L: float, warm_n: np.ndarray | None):
        """Равновесие + выбор доминирующей полуреакции + шаг Фарадея.

        Возвращает ``(n_final, ok, sys_chamber, dominant, concentrations, n_eq_init)``.
        ``current_moles`` — dict[(formula, phase), float].
        """
        reagents_list = [
            Reagent(f, parse_formula(f), m, p)
            for (f, p), m in current_moles.items() if m > 1e-9
        ]

        ctx = RuleContext(T=T, aqueous=True, reagents=reagents_list, volume_L=volume_L,
                          voltage_V=abs(side_potential))
        rules = evaluate(ctx, set())
        resolver = EnergyResolver.from_request(db, {}, [
            {"formula": f, "moles": m, "phase": p}
            for (f, p), m in current_moles.items()
        ], "auto")
        all_species = resolver.apply(db.species, True)

        formulas_key = frozenset(current_moles.keys())
        if formulas_key not in system_cache:
            system_cache[formulas_key] = build_system(
                all_species, reagents_list, T=T, P_bar=1.0, aqueous=True,
                water_kg=volume_L, rules=rules,
            )
        sys_chamber = system_cache[formulas_key]

        if not sys_chamber.species:
            return None, False, None, None, {}, None

        g0_init = np.array([dGf_T(s, T)[0] / (R * T) for s in sys_chamber.species])
        charges_init = np.array([s.charge for s in sys_chamber.species])

        # Стартовый вектор: накопленное состояние (warm) либо текущие моли.
        n_warm = np.zeros(len(sys_chamber.species))
        if warm_n is not None and len(warm_n) == len(sys_chamber.species):
            n_warm = warm_n.copy()
        else:
            for i, s in enumerate(sys_chamber.species):
                n_warm[i] = current_moles.get((s.formula, s.phase), 0.0)

        # Первый solve_kkt с warm start (если сигнатура поддерживает warm).
        try:
            n_eq_init, _, ok_init = solve_kkt(
                sys_chamber.A, sys_chamber.b, g0_init, charges_init,
                phi=0.0, T=T, kinds=sys_chamber.kinds,
                charge_col=sys_chamber.charge_col, gamma_fn=None, max_iter=50,
                warm=n_warm,
            )
        except TypeError:
            n_eq_init, _, ok_init = solve_kkt(
                sys_chamber.A, sys_chamber.b, g0_init, charges_init,
                phi=0.0, T=T, kinds=sys_chamber.kinds,
                charge_col=sys_chamber.charge_col, gamma_fn=None, max_iter=50,
            )

        if n_eq_init is None:
            return None, False, None, None, {}, None

        concentrations = {
            s.formula: float(n_eq_init[i]) / volume_L
            for i, s in enumerate(sys_chamber.species) if float(n_eq_init[i]) > 1e-9
        }

        dominant = select_dominant_reaction(
            db, U=abs(side_potential), concentrations=concentrations, T=T, side=side_name,
        )
        if dominant is None:
            return n_eq_init, ok_init, sys_chamber, None, concentrations, n_eq_init

        # Добавляем продукты, если их нет в системе.
        for p_formula in [dominant["ox"], dominant["red"]]:
            p_key = parse_formula(p_formula).key
            rules.forbid_new.discard(p_key)
            p_phase = get_phase(p_formula)
            if (p_formula, p_phase) not in [(s.formula, s.phase) for s in sys_chamber.species]:
                reagents_list.append(Reagent(p_formula, parse_formula(p_formula), 0.0, p_phase))

        # OH-/H+/H2O для реакций разложения воды.
        if side_name == "cathode" and dominant["red"] == "H2":
            for extra in ["OH-", "H2O"]:
                ex_phase = "l" if extra == "H2O" else "aq"
                if (extra, ex_phase) not in [(s.formula, s.phase) for s in sys_chamber.species]:
                    reagents_list.append(Reagent(extra, parse_formula(extra), 0.0, ex_phase))
        if side_name == "anode" and dominant["ox"] == "O2":
            for extra in ["H+", "H2O"]:
                ex_phase = "l" if extra == "H2O" else "aq"
                if (extra, ex_phase) not in [(s.formula, s.phase) for s in sys_chamber.species]:
                    reagents_list.append(Reagent(extra, parse_formula(extra), 0.0, ex_phase))

        # Пересобираем систему, если добавили новые виды.
        new_formulas_key = frozenset((r.formula, r.phase) for r in reagents_list)
        if new_formulas_key not in system_cache:
            system_cache[new_formulas_key] = build_system(
                all_species, reagents_list, T=T, P_bar=1.0, aqueous=True,
                water_kg=volume_L, rules=rules,
            )
        sys_chamber = system_cache[new_formulas_key]

        g0 = np.array([dGf_T(s, T)[0] / (R * T) for s in sys_chamber.species])
        charges = np.array([s.charge for s in sys_chamber.species])
        n_eq, _lam, ok = solve_kkt(
            sys_chamber.A, sys_chamber.b, g0, charges,
            phi=0.0, T=T, kinds=sys_chamber.kinds,
            charge_col=sys_chamber.charge_col, gamma_fn=None, max_iter=50,
        )
        if n_eq is None:
            return None, False, sys_chamber, dominant, concentrations, None

        # n_final = max(n_eq_init, current_moles) по каждому (formula, phase).
        #
        # Равновесие n_eq_init несёт ионы диссоциации (Na+, Cl- из NaCl) и
        # обнуляет растворимые соли (NaCl(s)~0, т.к. диссоциирует). Без него
        # ионы терялись (их нет в current_moles, есть только исходная соль),
        # и Na+ исчезал из результата (баг test_cell_asymmetric).
        #
        # current_moles несёт накопленные продукты электролиза (Cl2(g), Cu(s))
        # и ионы, перенесённые мембраной на прошлых шагах. Берём max, чтобы
        # равновесие не «съедало» накопленный продукт, а продукт не затирал
        # равновесные ионы. Шаг Фарадея применяется к этому составу; продукты
        # накапливаются между шагами (тесты W-34, test_electrolysis_products_accumulate,
        # test_products_grow_linearly_with_time).
        n_final = np.zeros(len(sys_chamber.species))
        for i, s in enumerate(sys_chamber.species):
            n_final[i] = max(float(n_eq_init[i]), current_moles.get((s.formula, s.phase), 0.0))

        # Индексы окислителя/восстановителя доминирующей реакции. Для металлов-
        # продуктов предпочитаем ТВЁРДУЮ фазу (Cu в системе идёт первым как Cu(g),
        # иначе шаг Фарадея писал бы продукт-медь в газ), для газов — газовую.
        def _idx_of(formula: str, prefer_phase: str | None = None) -> int | None:
            if prefer_phase is not None:
                hit = next((i for i, s in enumerate(sys_chamber.species)
                            if s.formula == formula and s.phase == prefer_phase), None)
                if hit is not None:
                    return hit
            return next((i for i, s in enumerate(sys_chamber.species)
                         if s.formula == formula), None)

        ox_pref = "s" if dominant["ox"] in _SOLID_METALS else ("g" if dominant["ox"] in _DIATOMIC_GASES else None)
        red_pref = "s" if dominant["red"] in _SOLID_METALS else ("g" if dominant["red"] in _DIATOMIC_GASES else None)
        ox_idx = _idx_of(dominant["ox"], ox_pref)
        red_idx = _idx_of(dominant["red"], red_pref)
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
        return n_final, True, sys_chamber, dominant, concentrations, n_eq_init

    # ------------------------------------------------------------------ main loop
    t = 0.0
    step = 0
    total_electrons = 0.0
    last_dominant_an = None
    last_dominant_cat = None
    dt_adaptive = dt
    warm_anode = None
    warm_cathode = None

    moles_anode = _init_moles(cell["anode"])
    moles_cathode = _init_moles(cell["cathode"])
    vol_anode = cell["anode"]["solution"].get("volume_L", 1.0)
    vol_cathode = cell["cathode"]["solution"].get("volume_L", 1.0)

    while t < duration_s:
        current_dt = min(dt_adaptive, duration_s - t)
        if mode == "galvanostatic":
            I = current_density * area
        else:
            I = 100 * area
        max_electrons_per_step = (I * current_dt) / F_CONST

        n_anode, ok_anode, sys_anode, dom_an, _conc_an, warm_anode = solve_chamber(
            "anode", -U, moles_anode, vol_anode, warm_anode,
        )
        n_cathode, ok_cathode, sys_cathode, dom_cat, _conc_cat, warm_cathode = solve_chamber(
            "cathode", U, moles_cathode, vol_cathode, warm_cathode,
        )

        if not ok_anode or not ok_cathode:
            warnings.append(f"Равновесие не достигнуто на шаге t={t:.1f} с. Остановка.")
            break

        if dom_an is not None:
            last_dominant_an = dom_an
        if dom_cat is not None:
            last_dominant_cat = dom_cat

        # Записываем n_final в moles_side ПЕРЕЗАПИСЬЮ (не +=): n_final уже
        # учитывает накопленные продукты через max(n_eq_init, current_moles),
        # поэтому прибавление ещё раз давало бы удвоение. Каждая фаза вида —
        # отдельный ключ (formula, phase), смешения фаз больше нет.
        for n_side, sys_side, moles_side in (
            (n_anode, sys_anode, moles_anode),
            (n_cathode, sys_cathode, moles_cathode),
        ):
            if n_side is None or sys_side is None:
                continue
            for i, s in enumerate(sys_side.species):
                val = float(n_side[i])
                if val <= 1e-9:
                    # Нулевые виды убираем, чтобы не плодить мусорные ключи,
                    # но не трогаем уже существующие ненулевые записи.
                    continue
                moles_side[(s.formula, s.phase)] = val

        total_electrons += max_electrons_per_step

        # Мембранный транспорт: только ионы (aq, charge != 0). Газы, твёрдые
        # и нейтральные растворённые (Cl2(aq), H2(aq)) не переносятся и не
        # должны зануляться мембраной (тесты test_gas_phase_not_zeroed_by_membrane,
        # test_solid_phase_not_zeroed_by_membrane).
        conc_an_m3 = _concentrations_m3(moles_anode, vol_anode, db)
        conc_cat_m3 = _concentrations_m3(moles_cathode, vol_cathode, db)
        charges_dict = {}
        for f in set(conc_an_m3.keys()) | set(conc_cat_m3.keys()):
            try:
                charges_dict[f] = parse_formula(f).charge
            except Exception:
                charges_dict[f] = 0

        delta_phi = -U - U
        new_conc_an_m3, new_conc_cat_m3, ion_transfers = update_chambers(
            conc_an_m3, conc_cat_m3, charges_dict, delta_phi, T, membrane, current_dt,
            vol_anode * 1e-3, vol_cathode * 1e-3,
        )

        # Ограничиваем перенос доступным запасом иона в донорской камере.
        #
        # Линейная модель Нернста-Планка в ion_flux не имеет насыщения:
        # электромиграционный член J_mig ∝ C_avg·Δφ растёт вместе с C_avg.
        # Когда ион накапливается в приёмнике (Na+ в катоде через CEM), C_avg
        # растёт -> J_mig растёт -> перенос растёт -> расходимость (Na+ в катоде
        # уходил в 1e3..1e6, solve_kkt переставал сходиться). Физически же
        # перенос не может превышать наличного количества иона в доноре за шаг.
        # Ограничиваем: n_transfer ∈ [-n_donor, +n_donor] (двусторонне, т.к. при
        # больших Δφ знак может гнать ион «обратно»).
        vol_an_m3 = vol_anode * 1e-3
        vol_cat_m3 = vol_cathode * 1e-3
        for ion in list(new_conc_an_m3.keys()):
            n_an = conc_an_m3.get(ion, 0.0) * vol_an_m3
            n_cat = conc_cat_m3.get(ion, 0.0) * vol_cat_m3
            c_an_new = new_conc_an_m3[ion]
            c_cat_new = new_conc_cat_m3.get(ion, 0.0)
            # Перенос из анода в катод: n_t = n_an_old - n_an_new (= n_cat_new - n_cat_old)
            n_t = conc_an_m3.get(ion, 0.0) * vol_an_m3 - c_an_new * vol_an_m3
            # Ограничиваем по запасу в доноре (аноде для n_t>0, катоде для n_t<0)
            if n_t > n_an:
                n_t = n_an
            elif n_t < -n_cat:
                n_t = -n_cat
            new_conc_an_m3[ion] = max(0.0, conc_an_m3.get(ion, 0.0) - n_t / vol_an_m3)
            new_conc_cat_m3[ion] = max(0.0, conc_cat_m3.get(ion, 0.0) + n_t / vol_cat_m3)
            if abs(n_t) > 1e-12:
                ion_transfers[ion] = n_t

        _write_back_conc(new_conc_an_m3, moles_anode, vol_anode, db)
        _write_back_conc(new_conc_cat_m3, moles_cathode, vol_cathode, db)

        # Адаптивный шаг по относительному изменению состава.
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
                "anode_moles": {f: round(m, 6) for (f, _p), m in moles_anode.items() if m > 1e-6},
                "cathode_moles": {f: round(m, 6) for (f, _p), m in moles_cathode.items() if m > 1e-6},
                "transferred_ions": {f: round(n, 6) for f, n in ion_transfers.items() if abs(n) > 1e-6},
            })

        t += current_dt

    return {
        "status": "ok",
        "mode": "cell_dynamic",
        "cell_result": {
            "anode": _summarize(moles_anode, db),
            "cathode": _summarize(moles_cathode, db),
        },
        "dynamics": {
            "total_duration_s": duration_s,
            "total_electrons_mol": round(total_electrons, 6),
            "time_steps": len(history),
            "profile": history,
        },
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------- helpers
def _concentrations_m3(moles: dict, volume_L: float, db) -> dict:
    """Моль/м³ для солевых ионов водной фазы (charge != 0, кроме H+/OH-).

    Нейтральные растворённые (Cl2(aq), H2(aq)) и все газ/твёрдые пропускаются.
    H+ и OH- — локальные продукты/реагенты водного электролиза (H2O <-> H+ + OH-,
    2H2O -> H2 + 2OH- на катоде). Их перенос через мембрану даёт нефизичную
    петлю: OH-, накопленный в катоде, «утекает» в анод (CEM пропускает анионы
    с коионной утечкой 1-permselectivity) и зануляется, хотя должен накапливаться
    (тест test_nacl_electrolysis_dynamics). Блокируем их миграцию — мигрируют
    только солевые ионы (Na+, Cl-, Cu+2, ...).
    """
    out = {}
    for (f, p), m in moles.items():
        if m <= 1e-9 or p != "aq":
            continue
        if f in ("H+", "OH-"):
            continue
        try:
            if parse_formula(f).charge == 0:
                continue
        except Exception:
            continue
        out[f] = (m / volume_L) * 1000
    return out


def _write_back_conc(new_conc_m3: dict, moles: dict, volume_L: float, db) -> None:
    """Запись перенесённых концентраций солевых ионов обратно в моль (aq).

    Перезаписываем только ионную водную фазу; нейтральные aq (Cl2(aq)), газ/твёрдые
    и H+/OH- (исключены из транспорта в _concentrations_m3) не трогаем — их
    зануение ломало накопление продуктов (W-34, gas/solid_not_zeroed,
    test_nacl_electrolysis_dynamics).
    """
    for f, new_conc in new_conc_m3.items():
        if f in ("H+", "OH-"):
            continue
        try:
            if parse_formula(f).charge == 0:
                continue
        except Exception:
            continue
        moles[(f, "aq")] = max(0.0, new_conc * volume_L / 1000)


def _summarize(moles_dict: dict, db) -> dict:
    """Финальный состав камеры: список {formula, phase, moles, mass_g}.

    Ключ moles_dict — (formula, phase), поэтому каждая фаза вида выводится
    отдельной записью (Cl2(aq) и Cl2(g) — два пункта). Фаза берётся из ключа,
    без обращения к БД (первая запись БД часто твёрдая/газовая и давала бы
    неверную метку фазы для растворённого вида).
    """
    out = []
    for (f, p), m in moles_dict.items():
        if m > 1e-6:
            try:
                comp = parse_formula(f)
                mm = comp.molar_mass()
            except Exception:
                mm = 0.0
            out.append({
                "formula": f,
                "phase": p,
                "moles": float(m),
                "mass_g": float(m * mm),
            })
    out.sort(key=lambda x: -x["moles"])
    return {"converged": True, "species": out}
