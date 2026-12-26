"""Choosing the backend that submits and follows jobs.

    get(name=None, site=None)   the backend to use
    names()                     every backend Ferret knows (built in + installed plug-ins)
    for_run(run_id)             the backend that knows a run (for status / cancel of earlier runs)

Which one: `name` (the --backend option) > $FERRET_BACKEND > the site profile's `backend:` > globusiri.

Built in: globusiri (GlobusIRI: IRI API + Globus HTTPS/Transfer) and globuscompute (a placeholder,
not implemented yet). Other packages can add backends through the entry-point group
"ferret.backends" (name = "module:Class", the class a subclass of ferret.backends.base.Backend).
A plug-in named like a built-in backend (globusiri, globuscompute) is ignored: the built-in wins, so
an installed package cannot replace the backend that holds the person's tokens.
"""
from __future__ import annotations

import importlib

from ..env import get as setting
from .base import Backend, BackendError, BackendUnavailable

DEFAULT = "globusiri"
BUILT_IN = {
    "globusiri": "ferret.backends.globusiri:GlobusIRIBackend",
    "globuscompute": "ferret.backends.globuscompute:GlobusComputeBackend",
}
_cache: dict[str, Backend] = {}


def _plugins() -> dict[str, str]:
    """Backends other packages register (entry points, group "ferret.backends")."""
    try:
        from importlib.metadata import entry_points
        return {ep.name: ep.value for ep in entry_points(group="ferret.backends")}
    except Exception:
        return {}


def names() -> list[str]:
    return sorted({**_plugins(), **BUILT_IN})


def chosen_name(name: str | None = None, site: dict | None = None) -> str:
    return (name or setting("BACKEND") or (site or {}).get("backend") or DEFAULT).strip().lower()


def get(name: str | None = None, site: dict | None = None) -> Backend:
    """The backend instance (one per name and process)."""
    key = chosen_name(name, site)
    if key in _cache:
        return _cache[key]
    target = {**_plugins(), **BUILT_IN}.get(key)
    if not target:
        raise BackendError(f"unknown backend {key!r} (known: {', '.join(names())}); "
                           "set --backend, $FERRET_BACKEND or the site profile's backend:")
    module, _, cls = target.partition(":")
    _cache[key] = getattr(importlib.import_module(module), cls)()
    return _cache[key]


def for_run(run_id: str) -> Backend:
    """The chosen backend when one is chosen (--backend / $FERRET_BACKEND); otherwise the first usable
    backend that knows the run on this machine, else the default."""
    if setting("BACKEND"):
        return get()
    for key in [DEFAULT] + [n for n in names() if n != DEFAULT]:
        try:
            b = get(key)
        except Exception:
            continue
        if b.available()[0] and b.run_state(run_id):
            return b
    return get()


__all__ = ["Backend", "BackendError", "BackendUnavailable", "DEFAULT", "chosen_name", "for_run", "get", "names"]
