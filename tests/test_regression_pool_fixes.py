"""Регрессионная защита фиксов волны 7 декабря (pool_1000): сульфиды/балансировщик.

Контекст: фикс W-37 (HS- исключение при сильном анионе) однажды откатывался и
всплыл только через неделю падением pool_1000 (см. DEVLOG 7-8 декабря 2026).
Эти тесты обязаны краснеть при откате любого из фиксов:

* Группа B + W-37 — ранкер `chem_agent/search/ranker.py`, блок `_STRONG_ANIONS`:
  HS-/SH- не строит соли при сильнокислотном анионе (SO4-2, Cl-, ...).
  Симптом отката: побочные NaHS/KHS/Fe(HS)2, main = Mn(OH)2 вместо MnS.
* Группа A — Sn(0) + соль Cu(II): main = Cu (Sn останавливается на II),
  Cu2S не образуется (см. test_sulfate_not_reduced_with_cu2 в test_pool_1000.py).
* Группа C — G117: ZnS стабилен (dGf -201.3 кДж/моль), растворение слабое,
  main = Zn+2 — осознанное решение (disputed, reason в pool_disputed_1000.json).
* Группа C — r11: SnCl4 и FeCl2 стехиометрически равноправны, выбран SnCl4
  (kind=molecule_aq, score 2.2 > salt_solution 2.0) — осознанное решение (disputed).

Условия реакций скопированы дословно из data/pool_1000.json.
"""
import json

import pytest

from chem_agent.utils.paths import PROJECT_DIR

OPTS = {"include_uncertainty": False, "include_kinetics": False}


def _p(agent, reagents, **cond):
    return agent.predict(reagents=[{"formula": f, "moles": m, "phase": ph} for f, m, ph in reagents],
                         conditions=cond, options=OPTS).data


def _pool_rx(rid):
    """Реакция из pool_1000.json с оригинальными reagents/conditions."""
    pool = json.loads((PROJECT_DIR / "data" / "pool_1000.json").read_text(encoding="utf-8"))
    rx = next(r for r in pool if r["id"] == rid)
    return rx["reagents"], rx["conditions"]


def _run_pool_rx(agent, rid):
    reagents, conditions = _pool_rx(rid)
    return agent.predict(reagents=reagents, conditions=conditions, options=OPTS).data


# ----------------------------------------------------------------------------
# Группа B + W-37: Mn-сульфиды и сульфидные минералы в кислой среде (ранкер)
# ----------------------------------------------------------------------------

@pytest.mark.parametrize("rid, salt", [
    ("P221", "Na2SO4"),  # MnSO4 + Na2S  -> MnS↓ + Na2SO4
    ("P222", "K2SO4"),   # MnSO4 + K2S   -> MnS↓ + K2SO4
    ("P229", "NaCl"),    # MnCl2 + Na2S  -> MnS↓ + 2 NaCl
    ("P230", "KCl"),     # MnCl2 + K2S   -> MnS↓ + 2 KCl
])
def test_mn_sulfide_precipitation(agent, rid, salt):
    """Группа B (7 декабря): ранкер обязан осаждать MnS, а не Mn(OH)2.

    Откат блока _STRONG_ANIONS в ranker.py (HS- исключение) даёт main=Mn(OH)2
    и побочные соли NaHS/KHS — тест краснеет.
    """
    d = _run_pool_rx(agent, rid)
    forms = {p["formula"] for p in d["products"]}
    assert d["summary"]["main_product"] == "MnS", rid
    assert salt in forms, rid
    assert not forms & {"NaHS", "KHS", "Fe(HS)2"}, rid


@pytest.mark.parametrize("rid, salt", [
    ("G114", "FeSO4"),  # FeS  + H2SO4 -> H2S↑ + FeSO4
    ("G120", "MnSO4"),  # MnS  + H2SO4 -> H2S↑ + MnSO4
    ("G126", "K2SO4"),  # K2S  + H2SO4 -> H2S↑ + K2SO4
])
def test_sulfide_mineral_acid_releases_h2s(agent, rid, salt):
    """W-37 (восстановлен 7 декабря): сульфид + сильная кислота -> H2S↑ + сульфат.

    Откат даёт побочные Fe(HS)2/KHS и «дикие» коэффициенты в уравнении.
    """
    d = _run_pool_rx(agent, rid)
    forms = {p["formula"] for p in d["products"]}
    assert d["summary"]["main_product"] == "H2S", rid
    assert salt in forms, rid
    assert not forms & {"NaHS", "KHS", "Fe(HS)2", "Mn(HS)2"}, rid


# ----------------------------------------------------------------------------
# Группа A: Sn(0) + соль Cu(II) -> Cu (Sn останавливается на II)
# ----------------------------------------------------------------------------

@pytest.mark.parametrize("rid", ["R135", "R136", "R140"])
def test_sn_displaces_copper(agent, rid):
    """Группа A (7 декабря): Sn + CuSO4/CuCl2 -> main = Cu.

    Откат (правило sn_aqueous_stops_at_ii / sulfate_inert) даёт Cu2S или
    пропадающий Cu — тест краснеет.
    """
    d = _run_pool_rx(agent, rid)
    forms = {p["formula"] for p in d["products"]}
    assert d["summary"]["main_product"] == "Cu", rid
    assert "Cu2S" not in forms, rid


# ----------------------------------------------------------------------------
# Группа C: осознанные решения из disputed-листа, зашитые в ядро
# ----------------------------------------------------------------------------

def test_zns_strong_acid_weak_dissolution(agent):
    """G117 (disputed): ZnS стабилен, ΔG растворения ~ -8 кДж — main = Zn+2.

    Пин осознанного решения: газовая фаза H2S не активируется для
    слабо-выгодных реакций. Если кто-то «починит» ZnS и main станет ZnSO4 —
    это изменение модели, а не баг-фикс: пусть проходит через disputed заново.
    """
    d = _run_pool_rx(agent, "G117")
    assert d["summary"]["main_product"] == "Zn+2"


def test_ferric_tin_main_product_choice(agent):
    """r11 (disputed): SnCl4 и FeCl2 равноправны, главный продукт — SnCl4.

    Пин выбора балансовщика: kind=molecule_aq (score 2.2) побеждает
    salt_solution (score 2.0). Смена порядка = смена решения = красный тест.
    """
    d = _run_pool_rx(agent, "r11")
    assert d["summary"]["main_product"] == "SnCl4"
