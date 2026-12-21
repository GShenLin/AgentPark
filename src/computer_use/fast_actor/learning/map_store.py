"""Persist visual landmarks without treating a historical location as a current view."""
from collections import OrderedDict

from ...realtime.policy import Box, Contract
from ..spatial import MapFeatures
from .archive import write_record
from .detector_store import Matrix


class Surface(Contract):
    marker: Matrix
    destination: Matrix | None
    points: Matrix
    descriptors: Matrix
    area: Box
    signature: Matrix
    landmarks: list[tuple[str, Matrix]]
    visits: list[tuple[str | None, Matrix]]
    destination_label: str | None

    @classmethod
    def capture(cls, model):
        return cls(marker=Matrix.encode(model.marker), area=model.area,
                   destination=Matrix.encode(model.destination) if model.destination is not None else None,
                   points=Matrix.encode(model.points), descriptors=Matrix.encode(model.descriptors),
                   signature=Matrix.encode(model.signature), destination_label=model.destination_label,
                   landmarks=[(k, Matrix.encode(v)) for k, v in model.landmarks],
                   visits=[(k, Matrix.encode(v)) for k, v in model.visits])

    def restore(self):
        return MapFeatures(self.marker.decode(), self.destination.decode() if self.destination else None,
                           self.points.decode(), self.descriptors.decode(), self.area, self.signature.decode(),
                           tuple((k, v.decode()) for k, v in self.landmarks),
                           tuple((k, v.decode()) for k, v in self.visits), self.destination_label)


class MapStore(Contract):
    surfaces: dict[str, Surface]

    @classmethod
    def load(cls, path, maps):
        if not path.exists():
            return []
        saved = cls.model_validate_json(path.read_bytes())
        maps.restore(OrderedDict((k, v.restore()) for k, v in saved.surfaces.items()))
        return list(saved.surfaces)

    @classmethod
    def save(cls, path, maps):
        surfaces = maps.snapshot()
        if surfaces:
            write_record(path, cls(surfaces={k: Surface.capture(v) for k, v in surfaces.items()}))
