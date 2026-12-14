"""Automatic copies and ordinary creation share persisted grid occupancy."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def placement_api(tmp_path, monkeypatch):
    from src import workspace_settings
    from src.runtime_events import event_config_store
    from src.node_storage import runtime_paths
    from src.web_backend.facade import WebBackendFacade

    monkeypatch.setattr(runtime_paths, '_get_runtime_root', lambda: str(tmp_path))
    monkeypatch.setattr(event_config_store, 'event_config_path', lambda: str(tmp_path / 'events.json'))
    monkeypatch.setattr(workspace_settings, 'load_workspace_settings', lambda: {
        'boardLayout': {'gridCellWidth': 400, 'gridCellHeight': 500, 'nodeWidth': 320, 'nodeHeight': 360},
    })
    facade = WebBackendFacade()
    monkeypatch.setattr(facade.core.graph_runtime, '_ensure_graph_runner', lambda _graph_id: None)
    monkeypatch.setattr(facade.core.graph_runtime, '_wake_graph_runner', lambda _graph_id: None)
    return TestClient(facade.build())


def create(client, node_id, ui=None, graph_id='placement'):
    response = client.post('/api/nodes/instances', json={
        'node_id': node_id, 'type_id': 'append_node', 'graph_id': graph_id,
        **({'ui': ui} if ui is not None else {}),
    })
    assert response.status_code == 200, response.text
    return response.json()


def clone(client, source, target, **options):
    response = client.post(f'/api/nodes/instances/{source}/clone?graph_id=placement', json={
        'new_node_id': target, **options,
    })
    assert response.status_code == 200, response.text
    return response.json()


def test_repeated_copies_stay_on_source_row_without_cumulative_offset(placement_api):
    create(placement_api, 'source', {'grid_x': 2, 'grid_y': 3})
    copies = [clone(placement_api, 'source', f'copy{i}')['ui'] for i in range(5)]
    assert copies == [
        {'grid_x': x, 'grid_y': 3, 'width': 320, 'height': 360} for x in range(3, 8)
    ]
    # A different source must not inherit a global copy counter.
    create(placement_api, 'other', {'grid_x': 0, 'grid_y': 7})
    assert clone(placement_api, 'other', 'other-copy')['ui']['grid_x'] == 1
    assert clone(placement_api, 'copy4', 'copy-of-copy')['ui'] == {
        'grid_x': 8, 'grid_y': 3, 'width': 320, 'height': 360,
    }


def test_copy_uses_current_source_position_and_reuses_a_freed_gap(placement_api):
    source = create(placement_api, 'source', {'grid_x': 1, 'grid_y': 2})
    first = clone(placement_api, 'source', 'first')
    clone(placement_api, 'source', 'second')
    from src.node_storage.node_config_service import node_config_service
    node_config_service.update(first['config_path'], lambda cfg: cfg.update(ui={'grid_x': 20, 'grid_y': 2}))
    assert clone(placement_api, 'source', 'third')['ui']['grid_x'] == 2
    node_config_service.update(source['config_path'], lambda cfg: cfg.update(ui={'grid_x': 9, 'grid_y': 5}))
    assert clone(placement_api, 'source', 'after-move')['ui'] == {
        'grid_x': 10, 'grid_y': 5, 'width': 320, 'height': 360,
    }


def test_large_copy_checks_full_rectangle_and_private_obstacles(placement_api):
    source = create(placement_api, 'source', {'grid_x': 2, 'grid_y': 3, 'width': 650, 'height': 600})
    obstacle = create(placement_api, 'obstacle', {'grid_x': 5, 'grid_y': 4})
    from src.node_storage.node_config_service import node_config_service
    node_config_service.update(obstacle['config_path'], lambda cfg: cfg.update(private=True))
    copied = clone(placement_api, 'source', 'copy')
    assert copied['ui'] == {'grid_x': 6, 'grid_y': 3, 'width': 650, 'height': 600}
    assert node_config_service.read_strict(source['config_path'])['ui']['grid_x'] == 2
    assert node_config_service.read_strict(copied['config_path'])['ui'] == copied['ui']


def test_concurrent_copies_reserve_distinct_positions(placement_api):
    create(placement_api, 'source', {'grid_x': 1, 'grid_y': 4, 'width': 650, 'height': 600})
    with ThreadPoolExecutor(max_workers=4) as executor:
        copies = list(executor.map(lambda i: clone(placement_api, 'source', f'copy{i}')['ui'], range(8)))
    assert sorted(ui['grid_x'] for ui in copies) == list(range(3, 19, 2))
    assert {ui['grid_y'] for ui in copies} == {4}


def test_explicit_paste_anchor_keeps_nearest_free_placement(placement_api):
    create(placement_api, 'source', {'grid_x': 2, 'grid_y': 3})
    assert clone(placement_api, 'source', 'copy', ui={'grid_x': 0, 'grid_y': 0})['ui'] == {
        'grid_x': 0, 'grid_y': 0, 'width': 320, 'height': 360,
    }


def test_cross_graph_copy_without_anchor_uses_target_graph_occupancy(placement_api):
    create(placement_api, 'source', {'grid_x': 20, 'grid_y': 3})
    create(placement_api, 'existing', graph_id='target')
    assert clone(placement_api, 'source', 'copy', target_graph_id='target')['ui'] == {
        'grid_x': 1, 'grid_y': 0, 'width': 320, 'height': 360,
    }


def test_copy_without_anchor_repairs_missing_source_ui_before_placement(placement_api):
    source = create(placement_api, 'source')
    import json
    path = Path(source['config_path'])
    payload = json.loads(path.read_text(encoding='utf-8'))
    payload.pop('ui')
    path.write_text(json.dumps(payload), encoding='utf-8')
    assert clone(placement_api, 'source', 'copy')['ui'] == {
        'grid_x': 1, 'grid_y': 0, 'width': 320, 'height': 360,
    }
