"""Track an entered goal across changes of policy, including a newly armed entry."""
from dataclasses import replace

from .gauge import GaugeDetector, GaugeReading


class GaugeSession:
    """Capture-thread ownership. Never discard a configured release while awaiting another onset."""

    def __init__(self):
        self.active: GaugeDetector | None = None
        self._closed: tuple[int, GaugeReading] | None = None

    def observe(self, bgr, now: float, generation: int, requested: GaugeDetector | None) -> GaugeReading | None:
        # Preserve loss through frame coalescing, but keep observing a different
        # pending detector. Only a confirmed new onset supersedes that notice.
        if self._closed is not None:
            if self._closed[0] == generation:
                if requested is None or requested.triggered:
                    return self._closed[1]
                reading = requested.observe(bgr, now)
                if not reading.entered:
                    return self._closed[1]
                self._closed = None
                self.active = requested
                return reading
            self._closed = None
        prior = self.active
        if prior is not None and requested is not prior and prior.config.release_on_loss_ms:
            old = prior.observe(bgr, now)
            if old.lost:
                self._closed = generation, old
                self.active = None
                return old
            if requested is None:
                return old
            reading = requested.observe(bgr, now)
            if not reading.entered:
                return replace(old, pending_entry=True)
        else:
            detector = requested if requested is not None else prior
            if detector is None:
                return None
            reading = detector.observe(bgr, now)
            requested = detector
        if reading.lost:
            self._closed = generation, reading
            self.active = None
        else:
            self.active = requested if reading.entered else None
        return reading

    def visible(self, reading: GaugeReading | None) -> bool:
        return bool(self.active and reading and self.active.is_visible(reading))
