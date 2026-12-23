"""Movement semantics are independent of which physical controls the task authorizes."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Directions:
    forward: str | None = None
    backward: str | None = None
    left: str | None = None
    right: str | None = None

    @property
    def keys(self):
        return frozenset(k for k in (self.forward, self.backward, self.left, self.right) if k)

    @property
    def opposing(self):
        return tuple((a, b) for a, b in ((self.forward, self.backward), (self.left, self.right)) if a and b and a != b)

    def conflicting(self, controls) -> frozenset[str]:
        active = set(controls)
        blocked = set()
        for a, b in self.opposing:
            if a in active:
                blocked.add(b)
            if b in active:
                blocked.add(a)
        return frozenset(blocked)


STANDARD = Directions('w', 's', 'a', 'd')


def validation_directions(info):
    return info.context['directions'] if info.context and 'directions' in info.context else STANDARD
