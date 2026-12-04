"""Оркестратор: validation -> strategy -> equilibrium -> analysis -> uncertainty -> report.

Тяжёлые методы (равновесие, продукты, уравнения, электролиз, кинетика) вынесены
в mixin-модули ``agent_*`` и в :mod:`chem_agent.cell`; здесь — только高点ка
оркестрация: ``Agent.predict`` -> ``_run`` (сборка запроса, выбор стратегии,
склейка результата) и ``_base_result`` (каркас ответа).
"""
from __future__ import annotations

import copy
import platform
import time
from typing import Any

import numpy as np  # noqa: F401  (используется в _run через _Solver/массивы)

from . import __version__, pipeline, synthesis
from .agent_common import LN10, _Solver, _guess_phase, _species_G  # noqa: F401  (реэкспорт для обратной совместимости)
from .agent_electrolysis import _ElectrolysisMixin
from .agent_equations import _EquationsMixin
from .agent_equilibrium import _EquilibriumMixin
from .agent_kinetics import _KineticsMixin
from .agent_products import _ProductsMixin
from .agent_result import Result
from .conditions import atmosphere as atm_mod
from .conditions import ph as ph_mod
from .conditions import solvent as solv_mod
from .conditions.pressure import atm_to_bar
from .energy.database import get_db
from .energy.resolver import EnergyResolver
from .parser.formula import parse_formula
from .parser.validator import validate, ValidationError
from .search.hypotheses import build_system
from .search.ranker import KIND_RU, analyze
from .search.rules import Reagent, RuleContext, evaluate
from .thermo.activity import validity_warning
from .thermo.gibbs import R, T0  # noqa: F401  (используется в _run и реэкспортируется)
from .utils.hashing import deterministic_uuid, sha256_of

STAGE_RU = {"dissociation": "диссоциация", "ionic": "ионная стадия", "complexation": "комплексообразование",
            "association": "ассоциация"}
SYNTH_RU = {"photochemical": "фотохимический", "sonochemical": "сонохимический",
            "hydrothermal": "гидротермальный", "mechanochemical": "механохимический",
            "sol_gel": "золь-гель"}


class Agent(_EquilibriumMixin, _ProductsMixin, _EquationsMixin, _ElectrolysisMixin, _KineticsMixin):
    """Главный класс прогноза химического поведения системы."""

    P_OPEN_DRY = 1e-6  # бар: открытая сухая система, газообразные продукты уходят

    def __init__(self, config: str | dict | None = None, offline: bool = True, db_path: str | None = None):
        from .config import load_config
        self.config = load_config(config)
        if offline:
            from .utils import offline_guard
            offline_guard.enable()
        self.db = get_db(db_path or self.config.get("db_path"))

    # public API ---------------------------------------------------------------
    def predict(self, reagents=None, conditions=None, known_energies=None, constraints=None,
                options=None, request: dict | None = None) -> Result:
        if request is None:
            request = {}

        raw = {
            "reagents": request.get("reagents") or reagents or [],
            "conditions": request.get("conditions") or conditions or {},
            "known_energies": request.get("known_energies") or known_energies or {},
            "constraints": request.get("constraints") or constraints or {},
            "options": request.get("options") or options or {}
        }
        if "cell" in request:
            raw["cell"] = request["cell"]

        from .utils.hashing import deterministic_uuid, sha256_of

        inp_hash = sha256_of(raw)
        reaction_id = deterministic_uuid(inp_hash)

        try:
            req, warnings = validate(raw)
        except ValidationError as e:
            return Result({"status": "error", "message": str(e), "reaction_id": reaction_id})

        if req.get("mode") == "cell":
            return Result(self._run_cell(req, warnings))

        opts = {**self.config.get("options", {}), **raw["options"]}
        raw["options"] = opts
        out = self._run(copy.deepcopy(raw))
        zone = (out.get("synthesis") or {}).get("zone")
        if zone and out.get("status") not in ("error", "unknown"):
            zraw = synthesis.zone_request(raw, zone)  # горячие точки метода синтеза (W-06, W-08)
            if zraw is not None:
                hot = self._run(zraw)
                if hot.get("status") not in ("error", "unknown"):
                    out = synthesis.merge_zone(out, hot, zone)
        return Result(out)

    def _run_cell(self, req: dict, warnings: list[str]) -> dict:
        """Двухкамерная электрохимическая ячейка.

        Делегирует в :func:`chem_agent.cell.run_cell`; реализация вынесена из
        ``agent.py`` чтобы основной модуль содержал только оркестрацию.
        """
        from .cell import run_cell
        return run_cell(self, req, warnings)

    # core ------------------------------------------------------------------------
    def _run(self, raw: dict) -> dict:
        t_start = time.perf_counter()
        req, warnings = validate(raw)

        req["conditions"] = req.get("conditions") or {}
        req["options"] = req.get("options") or {}
        req["constraints"] = req.get("constraints") or {}
        req["known_energies"] = req.get("known_energies") or {}
        req["reagents"] = req.get("reagents") or []

        cond, opts, cons = req["conditions"], req["options"], req["constraints"]
        input_hash = sha256_of({k: raw.get(k) for k in ("reagents", "conditions", "known_energies",
                                                        "constraints", "options") if k != "options"} |
                               {"options": {k: v for k, v in (raw.get("options") or {}).items()
                                            if k not in ("output_dir", "output_formats", "theme")}})
        reaction_id = deterministic_uuid(input_hash)
        T = cond["temperature_K"]
        P_bar = atm_to_bar(cond["pressure_atm"])
        aqueous = cond["solvent"]["name"] == "water"
        explanation: list[dict] = []
        methods: list[str] = []

        for r in req["reagents"]:
            if r["phase"] is None:
                r["phase"] = _guess_phase(r["formula"], aqueous, self.db, T)
                warnings.append(f"{r['formula']}: фаза не задана, принята '{r['phase']}'")
        water_kg, water_note = solv_mod.water_kg(cond, req["reagents"], T) if aqueous else (0.0, "")
        reagents = [Reagent(r["formula"], parse_formula(r["formula"]), r["moles"], r["phase"])
                    for r in req["reagents"] if not (aqueous and parse_formula(r["formula"]).key ==
                                                     parse_formula("H2O").key)]
        if not reagents:
            raise ValueError("После учета воды не осталось реагентов")
        explanation.append({"step": "Парсинг и валидация",
                            "text": "Реагенты: " + ", ".join(f"{r.formula} ({r.phase}) {r.moles:g} моль" for r in reagents)
                                    + (f". Вода: {water_kg:.4g} кг ({water_note})" if aqueous else ". Без растворителя")})

        ph = cond.get("pH") or {}
        titration = None
        if aqueous and ph.get("initial") is not None and not ph.get("buffered"):
            tr = ph_mod.titrant_for_initial_pH(ph["initial"], water_kg)
            if tr:
                reagents.append(Reagent(tr[0], parse_formula(tr[0]), tr[1], "aq"))
                warnings.append(f"Начальный pH {ph['initial']} задан добавкой {tr[1]:.3g} моль {tr[0]} к растворителю до смешивания реагентов")
        if aqueous and ph.get("initial") is not None and ph.get("buffered"):
            titration = float(ph["initial"])
            for f in ("HCl", "NaOH"):
                reagents.append(Reagent(f, parse_formula(f), 1e-12, "aq"))
            warnings.append(f"Буферный режим: pH поддерживается равным {titration} добавкой HCl/NaOH (pH-стат)")

        gases, atm_notes = atm_mod.gas_amounts(cond, T, bool(opts.get("include_atmosphere", True)))
        warnings.extend(atm_notes)

        electrolysis = cond.get("electrolysis") or {}
        voltage_V = float(electrolysis.get("voltage_V", 0.0)) if electrolysis.get("enabled") else 0.0
        if voltage_V > 0:
            warnings.append(f"Включен электролиз: приложено напряжение {voltage_V} В.")

        synth = synthesis.analyze(cond.get("method"), reagents, T, cond)
        if synth:
            warnings.extend(synth["notes"])
        is_open = (cond.get("atmosphere") or {}).get("mode") in ("open", "fixed")
        ctx = RuleContext(T=T, aqueous=aqueous, reagents=reagents, volume_L=float(cond["volume_L"]),
                          atmosphere_species=[parse_formula(f) for f in gases], open_system=is_open,
                          voltage_V=voltage_V,
                          catalyst=bool((cond.get("catalyst") or {}).get("formula")),
                          initiated=bool(synth and synth.get("initiated")))
        rules = evaluate(ctx, set(opts.get("disabled_rules") or []))

        resolver = EnergyResolver.from_request(self.db, req.get("known_energies"), req["reagents"],
                                               opts["energy_source"])
        all_species = resolver.apply(self.db.species, aqueous)
        warnings.extend(resolver.warnings)

        system = build_system(all_species, reagents, T=T, P_bar=P_bar, aqueous=aqueous, water_kg=water_kg,
                              rules=rules, atmosphere=gases, forbidden_products=cons.get("forbidden_products"),
                              allowed_products=synthesis.sol_gel.allowed_keys(synth),
                              extra_forbidden_keys=synthesis.sol_gel.forbidden_keys(synth, all_species))
        explanation.append({"step": "Сбор энергий",
                            "text": f"Кандидатов в продукты: {len(system.species)} частиц из локальной базы "
                                    f"({self.db.meta.get('species_count')} всего). Исключено: " +
                                    (", ".join(f"{k} - {v}" for k, v in system.excluded.items()) or "ничего")})
        base = self._base_result(req, reaction_id, input_hash, warnings, resolver, system, T, P_bar)
        if system.unknown_reagents:
            base["status"] = "unknown"
            base["message"] = ("неизвестно: нет термодинамических данных для " + ", ".join(system.unknown_reagents) +
                               ". Задайте их через known_energies.")
            base["warnings"].append(base["message"])
            base["metadata"]["compute_time_s"] = round(time.perf_counter() - t_start, 3)
            return base
        if voltage_V > 0 and aqueous:  # W-15: электролиз - последовательные полуреакции, не равновесие
            return self._electrolysis(base, reagents, water_kg, T, voltage_V, electrolysis, explanation, t_start)
        if system.inert:
            warnings.append("Не участвуют в реакции (кинетика): " + ", ".join(r.formula for r in system.inert))

        eps = solv_mod.dielectric(cond["solvent"], T) if aqueous else None
        fixed_I = cond["solvent"].get("ionic_strength_M") if aqueous else None

        atm = cond.get("atmosphere") or {}
        is_open = atm.get("mode") in ("open", "fixed")
        if voltage_V > 0:
            is_open = True
        if atm.get("headspace_L", 0) > 100.0:
            is_open = True

        P_bar_solver = self.P_OPEN_DRY if is_open and (not gases or not aqueous) else P_bar

        solver = _Solver(system, T, P_bar_solver, opts["activity_model"], eps, fixed_I, voltage_V=voltage_V)
        if P_bar_solver < 1e-3:
            self._no_sublimation(solver, warnings)
        self._self_equilibrated_initial(solver, system)
        methods += ["Gibbs minimization (dual barrier + Newton)", "CRC Handbook", "NBS-1982"]
        if aqueous:
            act_names = {
                "ideal": "ideal",
                "debye_huckel": "Debye-Huckel (extended)",
                "davies": "Davies",
                "pitzer": "Pitzer (Harvie-Moller-Weare 1984)",
                "sit": "SIT (Specific Ion Interaction)"
            }
            methods.append(act_names.get(opts["activity_model"], opts["activity_model"]))
        if any(s.source.startswith("user") for s in system.species):
            methods.append("user energies")
        if synth and synth.get("initiated"):
            methods.append("Photochemical initiation (photolysis threshold hc/λ)")

        pipe = pipeline.run(solver, lambda warm: self._equilibrium(solver, titration, warm), opts["pipeline_mode"])
        base["pipeline"] = pipe.report
        if pipe.status == "unknown":
            base["status"] = "unknown"
            base["message"] = ("неизвестно: равновесие не найдено ни прямым расчетом, ни по этапам Pipeline"
                               + (f" ({pipe.error})" if pipe.error else ""))
            base["warnings"].append(base["message"])
            base["metadata"]["compute_time_s"] = round(time.perf_counter() - t_start, 3)
            return base
        eq, b_used = pipe.eq, pipe.b_used
        if b_used is not None:
            self._register_titrant(solver, system, b_used, titration, eq, warnings)
        if pipe.report.get("fallback") == "warm_restart":
            warnings.append("Полный расчет равновесия не сошелся с нуля: повторен от состава этапов Pipeline")
        n = eq.n
        for m in eq.messages:
            warnings.append(m)

        if rules.no_reaction:  # правило gas_mix_no_igniter (rules.yaml)
            warnings.append("Смесь газов при T < 700 K без катализатора не реагирует самопроизвольно(нужна искра, пламя или освещение): реакция считается не идущей")
        an = analyze(system, n)
        if rules.no_reaction:
            an.reaction_occurred = False
            an.products = []
        products = self._products(solver, an, eq, cons)
        equations, main_eq = self._equations(solver, system, an, T)
        ionic = self._ionic_equation(system, an)
        if an.reaction_occurred and main_eq is None:
            if voltage_V > 0:
                warnings.append("Электролиз: уравнение не сбалансировано из-за параллельных процессов, но продукты определены.")
            else:
                warnings.append("Не удалось подобрать коэффициенты уравнения (возможно, параллельные реакции). Смотрите таблицу продуктов")
        if main_eq and main_eq.get("parallel_reactions"):
            warnings.append("Идут параллельные реакции: уравнение описывает только основную; полный итог - в таблице равновесного состава")
        reliability: list[str] = []
        if not eq.converged:
            if not an.reaction_occurred and eq.residual < 1e-2:
                warnings.append(f"Расчет равновесия имеет небольшую невязку ({eq.residual:.1e}), но реакция не идет.")
            elif voltage_V > 0:
                if an.reaction_occurred:
                    warnings.append("Электролиз: расчет имеет высокую невязку из-за экстремальных сдвигов энергий, но продукты определены.")
                else:
                    reliability.append("расчет не сошелся (возможно, напряжение слишком высокое для данной модели)")
            else:
                reliability.append("расчет равновесия не сошелся с нужной точностью (невязка баланса "
                                   f"{eq.residual:.1e})")
        if aqueous:
            limits = {"ideal": 0.1, "debye_huckel": 0.5, "davies": 1.0, "sit": 6.0, "pitzer": 20.0}
            max_I = limits.get(opts["activity_model"], 1.0)
            if eq.ionic_strength > max_I:
                reliability.append(f"ионная сила {eq.ionic_strength:.1f} моль/кг: модель '{opts['activity_model']}' не применима (лимит {max_I} М)")
        if synth and synth.get("water_state") == "supercritical":
            reliability.append("сверхкритическая вода: модели жидкой воды не применимы")
        if aqueous and "минус объем" in water_note and water_kg <= 0.05 * float(cond["volume_L"]) * 1.001:
            reliability.append("растворенные вещества занимают почти весь объем: оценка массы воды не работает, "
                               "задайте conditions.water_kg")
        if abs(T - T0) > 10:
            no_t = sorted({s.formula for i, s in enumerate(system.species)
                           if not solver.tdep[i] and (eq.n[i] > 1e-6 or system.initial[i] > 0)})
            if no_t:
                warnings.append("Нет ΔfH, зависимость от температуры не учтена для: " + ", ".join(no_t[:10]))
        explanation.append({"step": "Генерация гипотез и равновесие",
                            "text": f"Минимизация энергии Гиббса при T = {T:.2f} K, P = {P_bar:.4g} бар. "
                                    f"Итераций: {eq.iterations}, невязка баланса масс {eq.residual:.1e}."})
        for rf in rules.fired:
            explanation.append({"step": f"Правило: {rf['title']}", "text": rf["why"], "rule": rf["id"]})
        if opts["pipeline_mode"] == "detailed":
            explanation.extend(pipeline.explain(pipe.report))
            for e in equations:
                for st in e.get("stages") or []:
                    explanation.append({"step": f"Стадия уравнения ({STAGE_RU.get(st['stage'], st['stage'])})",
                                        "text": st["equation"]})

        if synth:
            explanation.append({"step": f"Метод синтеза: {SYNTH_RU.get(synth['method'], synth['method'])}",
                                "text": "; ".join(synth["notes"])})
            if synth.get("initiated") and not an.reaction_occurred:
                warnings.append("Фотолиз идет, но равновесие не сдвигается: продукты эндергоничны и рекомбинируют "
                                "в темноте. Фотостационарное состояние равновесная модель не описывает")
        if not an.reaction_occurred:
            explanation.append({"step": "Вывод", "text": "Состав после смешивания совпадает с исходным: "
                                "реакция термодинамически не выгодна или запрещена кинетическими правилами."})
        else:
            if products:
                explanation.append({"step": "Вывод", "text": "Основной продукт: " + products[0]["formula"] +
                                    f" ({KIND_RU.get(products[0]['kind'], '')}), {products[0]['moles']:.4g} моль"})
        if aqueous:
            w = validity_warning(opts["activity_model"], eq.ionic_strength)
            if w:
                warnings.append(w)
            if T >= 373.15 * (P_bar / 1.01325) ** 0.03 and P_bar <= 1.1:
                warnings.append("T выше температуры кипения воды при данном давлении: испарение не моделируется "
                                "(считается закрытый сосуд с жидкой водой)")
        warnings.extend(self._saturation_warnings(solver, eq, system))

        kinetics = self._kinetics(opts, cond, system, an, main_eq, eq, T) if opts.get("include_kinetics") else None

        unc = None
        confidence = None
        if opts.get("include_uncertainty") and opts["uncertainty_method"] != "none":
            unc = self._ensemble(solver, system, an, main_eq, opts, titration, eq)
            confidence = unc["confidence"]
            methods.append("Monte Carlo ensemble" if opts["uncertainty_method"] == "ensemble" else "bootstrap (uniform)")
        if main_eq is not None:
            main_eq["confidence"] = confidence if confidence is not None else None
        tscan = self._temperature_scan(solver, main_eq, T, cond, system, opts, titration, all_species, reagents,
                                       gases, rules, P_bar, water_kg)

        status = "ok" if an.reaction_occurred else "no_reaction"
        message = None if an.reaction_occurred else "Реакция не идет при заданных условиях"
        if reliability:
            status = "unreliable"
            message = "Результат ненадежен: " + "; ".join(reliability)
            warnings.insert(0, message)
        base.update({
            "status": status,
            "message": message,
            "balanced_equations": equations,
            "ionic_equation": ionic,
            "products": products,
            "final_composition": self._composition(solver, eq),
            "kinetics": kinetics,
            "uncertainty": unc,
            "thermo": tscan,
            "explanation": explanation,
            "rules_fired": rules.fired,
            "synthesis": synth,
        })
        summary_data = {
            "main_product": products[0]["formula"] if products else None,
            "main_product_kind": products[0]["kind"] if products else None,
            "delta_G_kJ_mol": main_eq["delta_G_kJ_mol"] if main_eq else None,
            "delta_G_uncertainty": main_eq["delta_G_uncertainty"] if main_eq else None,
            # W-35: posterior_probability
            "posterior_probability": unc.get("posterior_probability") if unc else None,
            "confidence": confidence,  # alias
            "reaction_occurred": an.reaction_occurred,
            "pH": self._pH(solver, eq),
            "ionic_strength_M": eq.ionic_strength if aqueous else None,
        }

        if unc:
            if unc.get("delta_G") and unc["delta_G"].get("credible_interval_95") is not None:
                summary_data["delta_G_95_CI"] = unc["delta_G"]["credible_interval_95"]
            if unc.get("delta_G_analytical_95_CI") is not None:
                summary_data["delta_G_analytical_95_CI"] = unc["delta_G_analytical_95_CI"]
            if unc.get("pH") and unc["pH"].get("credible_interval_95") is not None:
                summary_data["pH_95_CI"] = unc["pH"]["credible_interval_95"]
            if unc.get("products") and len(unc["products"]) > 0 and unc["products"][0].get("credible_interval_95") is not None:
                summary_data["main_product_moles_95_CI"] = unc["products"][0]["credible_interval_95"]

        base["summary"] = summary_data
        if opts.get("separation"):  # W-13: разделение равновесного состава
            from .separation import separate
            base["separation"] = separate(base, opts["separation"], self.db)
        base["metadata"]["methods_used"] = sorted(set(methods), key=methods.index)
        base["metadata"]["compute_time_s"] = round(time.perf_counter() - t_start, 3)
        return base

    # ----------------------------------------------------------------------------------
    def _base_result(self, req, reaction_id, input_hash, warnings, resolver, system, T, P_bar) -> dict:
        return {
            "reaction_id": reaction_id,
            "input_hash": input_hash,
            "status": None,
            "message": None,
            "input": {"reagents": req["reagents"], "conditions": req["conditions"],
                      "known_energies": req.get("known_energies") or {}, "constraints": req["constraints"]},
            "options": req["options"],
            "balanced_equations": [],
            "ionic_equation": None,
            "products": [],
            "kinetics": None,
            "warnings": warnings,
            "energy_chain": resolver.chain_status(),
            "system": {"T_K": T, "P_bar": P_bar, "aqueous": system.aqueous, "water_mol": system.water_mol,
                       "components": system.components, "n_species": len(system.species),
                       "inert_reagents": [r.formula for r in system.inert]},
            "metadata": {
                "compute_time_s": None, "methods_used": [], "version": __version__, "offline": True,
                "platform": platform.platform(), "python": platform.python_version(),
                "database": {k: v for k, v in self.db.meta.items()}, "random_seed": req["options"]["random_seed"],
            },
        }


def predict(request: dict, **kw) -> Result:
    return Agent(**kw).predict(request=request)
