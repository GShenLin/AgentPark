from __future__ import annotations

import pytest

from src.knowledge.text import match_query, tokens
from src.knowledge.vectors import VectorIndex


def test_native_vector_index_crud_publish_compact_and_search(tmp_path):
    idx = VectorIndex(tmp_path, 3)
    idx.put([1, 2, 3], [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [-1.0, 0.0, 0.0]])
    idx.publish([1, 3])

    reader = VectorIndex(tmp_path, 3, readonly=True)
    hits = reader.search([2.0, 0.0, 0.0])
    assert [row["id"] for row in hits] == [1, 3]
    assert hits[0]["_distance"] == pytest.approx(0.0, abs=1e-5)
    assert hits[1]["_distance"] == pytest.approx(2.0, abs=1e-5)

    idx.publish([2])
    assert [row["id"] for row in reader.search([0.0, 1.0, 0.0], limit=1)] == [2]

    # Updating an existing id resets active to False until re-published.
    idx.put([2], [[1.0, 1.0, 0.0]])
    assert 2 not in [row["id"] for row in reader.search([1.0, 1.0, 0.0])]
    idx.publish([2])
    idx.delete([1, 3])
    idx.maintain()
    assert reader.count_rows() == 1
    hit = reader.search([1.0, 1.0, 0.0])[0]
    assert hit["id"] == 2
    assert hit["_distance"] == pytest.approx(0.0, abs=1e-5)


def test_native_vector_index_validation_and_dimension_rebinding(tmp_path):
    idx = VectorIndex(tmp_path, 2)
    with pytest.raises(ValueError):
        idx.put([1, 2], [[1.0, 0.0], [1.0, 0.0, 0.0]])
    assert idx.count_rows() == 0

    with pytest.raises(ValueError):
        idx.put([1, 2], [[1.0, 0.0]])
    assert idx.count_rows() == 0

    VectorIndex.bind_empty_dimensions(tmp_path, 3)
    with pytest.raises(ValueError):
        idx.put([1], [[1.0, 0.0]])

    idx3 = VectorIndex(tmp_path, 3)
    idx3.put([1], [[1.0, 0.0, 0.0]])
    with pytest.raises(ValueError, match="已有向量"):
        VectorIndex.bind_empty_dimensions(tmp_path, 2)
    with pytest.raises(ValueError):
        idx3.put([2], [[float("nan"), 0.0, 0.0]])
    assert idx3.count_rows() == 1


def test_native_vector_index_protects_legacy_lance_and_readonly_missing(tmp_path):
    missing_dir = tmp_path / "missing"
    missing_dir.mkdir()
    with pytest.raises(FileNotFoundError):
        VectorIndex(missing_dir, 4, readonly=True)
    assert not (missing_dir / "vectors.apvec").exists()
    assert not (missing_dir / "vectors.lock").exists()

    legacy_dir = tmp_path / "legacy"
    (legacy_dir / "vectors" / "chunks.lance").mkdir(parents=True)
    with pytest.raises(ValueError, match="LanceDB"):
        VectorIndex(legacy_dir, 4)


def test_native_chinese_tokenizer_search_mode():
    segmented = tokens("中华人民共和国 Windows安装包体积优化 AgentPark2026")
    parts = segmented.split()
    assert "中华" in parts or "中华人民共和国" in parts
    assert "windows" in parts
    assert "agentpark2026" in parts
    query = match_query("性能优化 Rust 向量检索")
    assert '"rust"' in query
    assert " OR " in query
