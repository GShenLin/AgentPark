import inspect

_OBJECT_GETATTR = object.__getattribute__
_OBJECT_SETATTR = object.__setattr__


class ServiceHost:
    def _iter_service_targets(self) -> tuple[object, ...]:
        return ()

    def _iter_forward_targets(self) -> tuple[object, ...]:
        return tuple(target for target in self._iter_service_targets() if target is not None)

    def __getattr__(self, name: str):
        targets = self._iter_forward_targets()
        try:
            cache = _OBJECT_GETATTR(self, "_service_forward_cache")
        except AttributeError:
            cache = {}
            _OBJECT_SETATTR(self, "_service_forward_cache", cache)
        cached_target = cache.get(name)
        if cached_target is not None and cached_target in targets:
            return getattr(cached_target, name)
        for target in targets:
            try:
                inspect.getattr_static(target, name)
            except AttributeError:
                continue
            cache[name] = target
            return getattr(target, name)
        raise AttributeError(f"{type(self).__name__!s} has no attribute {name!r}")


class HostBoundService:
    def __init__(self, host: object) -> None:
        _OBJECT_SETATTR(self, "_host", host)

    def __getattribute__(self, name: str):
        if name.startswith("__") or name in {"_host", "host", "core"}:
            return _OBJECT_GETATTR(self, name)
        host = _OBJECT_GETATTR(self, "_host")
        host_dict = _OBJECT_GETATTR(host, "__dict__")
        if name in host_dict:
            return host_dict[name]
        try:
            return _OBJECT_GETATTR(self, name)
        except AttributeError:
            return getattr(host, name)

    @property
    def host(self) -> object:
        return _OBJECT_GETATTR(self, "_host")

    @property
    def core(self) -> object:
        host = self.host
        if hasattr(host, "core"):
            return getattr(host, "core")
        return getattr(host, "_core")

    def __getattr__(self, name: str):
        return getattr(self.host, name)

    def __setattr__(self, name: str, value) -> None:
        if name.startswith("_"):
            _OBJECT_SETATTR(self, name, value)
            return
        setattr(self.host, name, value)


__all__ = ["HostBoundService", "ServiceHost"]
