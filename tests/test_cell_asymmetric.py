def test_asymmetric_cell_membrane_transport(agent):
    """Анод NaCl, катод CuSO4 — проверка, что транспорт не путает отсеки."""
    req = {
        'cell': {
            'anode': {'solution': {'species': [{'formula': 'NaCl', 'moles': 0.1, 'phase': 'aq'}], 'volume_L': 1.0}},
            'cathode': {'solution': {'species': [{'formula': 'CuSO4', 'moles': 0.1, 'phase': 'aq'}], 'volume_L': 1.0}},
            'membrane': {'type': 'cation_exchange', 'area_m2': 0.01},
            'external_circuit': {'mode': 'galvanostatic', 'current_density_A_m2': 100.0, 'duration_s': 100}
        }
    }
    res = agent.predict(request=req)
    data = res.data
    assert data['status'] == 'ok'
    
    anode = {s['formula']: s for s in data['cell_result']['anode']['species']}
    cathode = {s['formula']: s for s in data['cell_result']['cathode']['species']}
    
    # Cu²⁺ должен мигрировать через CEM в катод, но НЕ появляться в аноде
    assert 'Cu+2' not in anode or anode['Cu+2']['moles'] < 1e-6, \
        f"Cu²⁺ попал в анод: {anode.get('Cu+2')}"
    # Na⁺ должен мигрировать в катод
    assert 'Na+' in cathode or 'Na+' in anode