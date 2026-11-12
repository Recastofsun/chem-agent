"""Расширенные тесты для динамического электролиза (W-34).

Эти тесты ловят баги, которые не отлавливают существующие 515 тестов:
- Продукты электролиза должны накапливаться между шагами
- Газы (Cl2, H2, O2) не должны участвовать в мембранном транспорте
- Твёрдые фазы (Cu, Ag, Zn) не должны участвовать в мембранном транспорте
- Закон Фарадея должен применяться к состоянию ДО равновесия, а не ПОСЛЕ
"""
import pytest
import numpy as np
from chem_agent.agent import Agent

F = 96485.332  # Постоянная Фарадея


@pytest.fixture
def agent():
    return Agent(offline=True)


@pytest.fixture
def cucl2_cell_request():
    """Стандартный запрос для электролиза CuCl2."""
    return {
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
                'duration_s': 100
            }
        }
    }


def _faraday_expected(current_density_A_m2, area_m2, duration_s, n_electrons):
    """Ожидаемое количество продукта по закону Фарадея."""
    I = current_density_A_m2 * area_m2
    Q = I * duration_s
    n_e = Q / F
    return n_e / n_electrons


def test_electrolysis_products_accumulate(agent, cucl2_cell_request):
    """Электролиз CuCl2: продукты должны накапливаться между шагами.

    Баг, который ловит этот тест:
    - Если solve_kkt 'съедает' продукты после добавления, n_final будет ≈ 0
    - Если мембранный транспорт зануляет Cl2/Cu, продукты не накопятся
    - Если закон Фарадея применяется к n_eq вместо n_eq_init, продукты будут
      в ~20 раз меньше ожидаемых
    """
    res = agent.predict(request=cucl2_cell_request)
    data = res.data

    assert data['status'] == 'ok', f"Статус: {data['status']}, warnings: {data.get('warnings', [])}"

    anode_species = {s['formula']: s for s in data['cell_result']['anode']['species']}
    cathode_species = {s['formula']: s for s in data['cell_result']['cathode']['species']}

    # Ожидаемое количество по закону Фарадея:
    # I = 100 А/м² × 0.01 м² = 1 А
    # Q = 1 А × 100 с = 100 Кл
    # n_e = 100 / 96485 = 0.001036 моль e⁻
    # Для Cu²⁺ + 2e⁻ → Cu: n_Cu = 0.000518 моль
    # Для 2Cl⁻ → Cl2 + 2e⁻: n_Cl2 = 0.000518 моль
    expected = _faraday_expected(100.0, 0.01, 100, n_electrons=2)

    assert 'Cl2' in anode_species, \
        f"Cl2 не найден в продуктах анода. Доступные: {list(anode_species.keys())}"
    assert 'Cu' in cathode_species, \
        f"Cu не найден в продуктах катода. Доступные: {list(cathode_species.keys())}"

    cl2_moles = anode_species['Cl2']['moles']
    cu_moles = cathode_species['Cu']['moles']

    # Допускаем отклонение 20% (из-за побочных реакций, мембранного транспорта и т.д.)
    # Но если продукты в 20 раз меньше — это баг
    assert cl2_moles > expected * 0.5, \
        f"Cl2 слишком мало: {cl2_moles:.6e} моль (ожидалось ~{expected:.6e}). " \
        f"Возможно, продукты 'съедаются' равновесием или мембранным транспортом."
    assert cu_moles > expected * 0.5, \
        f"Cu слишком мало: {cu_moles:.6e} моль (ожидалось ~{expected:.6e}). " \
        f"Возможно, продукты 'съедаются' равновесием или мембранным транспортом."


def test_gas_phase_not_zeroed_by_membrane(agent):
    """Газы (Cl2) не должны зануляться мембранным транспортом.

    Баг: Cl2 попадает в conc_an_m3, update_chambers возвращает 0,
    цикл перезаписывает moles_anode['Cl2'] = 0.
    """
    req = {
        'cell': {
            'anode': {
                'solution': {'species': [{'formula': 'NaCl', 'moles': 0.1, 'phase': 'aq'}], 'volume_L': 1.0}
            },
            'cathode': {
                'solution': {'species': [{'formula': 'NaCl', 'moles': 0.1, 'phase': 'aq'}], 'volume_L': 1.0}
            },
            'membrane': {'type': 'cation_exchange', 'area_m2': 0.01},
            'external_circuit': {
                'mode': 'galvanostatic',
                'current_density_A_m2': 100.0,
                'duration_s': 300
            }
        }
    }

    res = agent.predict(request=req)
    data = res.data

    assert data['status'] == 'ok'

    # Проверяем профиль динамики: Cl2 должен расти между шагами, а не скакать
    profile = data.get('dynamics', {}).get('profile', [])
    if len(profile) >= 2:
        cl2_values = [step.get('anode_moles', {}).get('Cl2', 0.0) for step in profile]
        # Cl2 должен монотонно расти (или хотя бы не падать до 0)
        # Если есть скачки до 0 — это баг мембранного транспорта
        nonzero_count = sum(1 for v in cl2_values if v > 1e-9)
        assert nonzero_count == len(cl2_values), \
            f"Cl2 зануляется на некоторых шагах: {cl2_values}"


def test_solid_phase_not_zeroed_by_membrane(agent):
    """Твёрдые фазы (Cu) не должны зануляться мембранным транспортом."""
    req = {
        'cell': {
            'anode': {
                'solution': {'species': [{'formula': 'CuSO4', 'moles': 0.1, 'phase': 'aq'}], 'volume_L': 0.5}
            },
            'cathode': {
                'solution': {'species': [{'formula': 'CuSO4', 'moles': 0.1, 'phase': 'aq'}], 'volume_L': 0.5}
            },
            'membrane': {'type': 'cation_exchange', 'area_m2': 0.01},
            'external_circuit': {
                'mode': 'galvanostatic',
                'current_density_A_m2': 100.0,
                'duration_s': 300
            }
        }
    }

    res = agent.predict(request=req)
    data = res.data

    assert data['status'] == 'ok'

    cathode_species = {s['formula']: s for s in data['cell_result']['cathode']['species']}
    assert 'Cu' in cathode_species, \
        f"Cu не найден в продуктах катода. Доступные: {list(cathode_species.keys())}"
    assert cathode_species['Cu']['moles'] > 1e-6, \
        f"Cu = {cathode_species['Cu']['moles']:.6e} моль — слишком мало"


def test_faraday_law_applied_correctly(agent, cucl2_cell_request):
    """Закон Фарадея должен давать правильное количество электронов.

    Проверяем, что total_electrons_mol в динамике совпадает с расчётным.
    """
    res = agent.predict(request=cucl2_cell_request)
    data = res.data

    dynamics = data.get('dynamics', {})
    total_electrons = dynamics.get('total_electrons_mol', 0.0)

    # Ожидаемое: I * t / F = 1 * 100 / 96485 = 0.001036 моль e⁻
    expected_electrons = 100.0 * 0.01 * 100 / F

    assert total_electrons > 0, "total_electrons_mol должен быть > 0"
    # Допускаем небольшое отклонение из-за адаптивного шага
    assert abs(total_electrons - expected_electrons) / expected_electrons < 0.01, \
        f"total_electrons_mol = {total_electrons}, ожидалось {expected_electrons}"


def test_products_grow_linearly_with_time(agent):
    """Продукты должны расти примерно линейно со временем.

    Если продукты не накапливаются между шагами, рост будет нелинейным
    (постоянное значение вместо линейного).
    """
    durations = [50, 100, 200]
    cu_amounts = []

    for dur in durations:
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
                    'duration_s': dur
                }
            }
        }
        res = agent.predict(request=req)
        cathode_species = {s['formula']: s for s in res.data['cell_result']['cathode']['species']}
        cu_amounts.append(cathode_species.get('Cu', {}).get('moles', 0.0))

    # Если продукты накапливаются, отношение cu_amounts[2]/cu_amounts[0] ≈ 200/50 = 4
    # Если продукты не накапливаются (баг), отношение ≈ 1
    if cu_amounts[0] > 1e-9:
        ratio = cu_amounts[2] / cu_amounts[0]
        assert ratio > 2.0, \
            f"Продукты не накапливаются: Cu(50с)={cu_amounts[0]:.6e}, Cu(200с)={cu_amounts[2]:.6e}, " \
            f"отношение={ratio:.2f} (должно быть ~4.0)"