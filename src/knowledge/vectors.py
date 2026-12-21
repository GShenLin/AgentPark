"""Persistent local vector index backed by native Rust binary storage + SIMD/Rayon cosine search."""
from __future__ import annotations

from pathlib import Path
from typing import Iterable, Sequence

from src.runtime_environment import is_android_runtime

if is_android_runtime():
    from .vectors_sqlite import SQLiteVectorIndex as VectorIndex
else:
    from src.native import _agentpark_native as _native

    class VectorIndex:
        @staticmethod
        def bind_empty_dimensions(directory: Path, dimensions: int) -> None:
            """Only update an empty index; never discard previously written vectors."""
            _native.NativeVectorIndex.bind_empty_dimensions(str(directory), int(dimensions))

        def __init__(self, directory: Path, dimensions: int, *, readonly: bool = False) -> None:
            self._inner = _native.NativeVectorIndex(str(directory), int(dimensions), bool(readonly))

        def put(self, ids: Iterable[int], vectors: Iterable[Sequence[float]]) -> None:
            id_list = [int(key) for key in ids]
            vec_list = [[float(v) for v in vec] for vec in vectors]
            self._inner.put(id_list, vec_list)

        def delete(self, ids: Iterable[int]) -> None:
            id_list = [int(key) for key in ids]
            if id_list:
                self._inner.delete(id_list)

        def search(self, vector: Sequence[float], limit: int = 150) -> list[dict[str, object]]:
            hits = self._inner.search([float(v) for v in vector], int(limit))
            return [{"id": key, "_distance": dist} for key, dist in hits]

        def publish(self, ids: Iterable[int]) -> None:
            id_list = [int(key) for key in ids]
            if id_list:
                self._inner.publish(id_list)

        def maintain(self) -> None:
            self._inner.maintain()

        def count_rows(self) -> int:
            return int(self._inner.count_rows())
