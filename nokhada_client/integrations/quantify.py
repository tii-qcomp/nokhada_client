"""
Quantify (quantify-scheduler / quantify-core) connector.

A ``QuantumDevice`` holds elements (``BasicTransmonElement``) and edges whose
calibration lives in QCoDeS submodules (``clock_freqs``, ``rxy``, ``measure``,
``reset``, ...) of QCoDeS parameters.  The connector:

* ``snapshot()``: reads every parameter's cached value (no instrument I/O) as
  ``(element, "<submodule>.<parameter>")`` — the same names the YAML exports use;
* ``hooks=True``: wraps each parameter's ``set`` so an update made during a
  calibration routine is streamed immediately (``uninstall()`` restores them);
* ``experiment_id``: the MeasurementControl's current dataset TUID when one can
  be found, else ``quantify.data.handling.get_latest_tuid()``;
* ``telemetry_parameters()``: a component (element or edge) that defines this
  method names its own parameters.  It returns ``("<name>", parameter)`` pairs
  and replaces the default walk for that component.  scqt_tools'
  ``CrossResonanceEdge`` uses it to report its direct pulse parameters as
  ``cnot.<name>``, the way its YAML export and the dashboard dictionary name
  them.  Without it, direct parameters are unprefixed and private ones
  (leading underscore) are skipped.

Everything is duck-typed, so the connector also works with light stand-ins.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

from nokhada_client.connector import Connector, State


def _component_names(device: Any, method: str) -> list[str]:
    getter = getattr(device, method, None)
    if getter is None:
        return []
    names = getter() if callable(getter) else getter
    return [str(n) for n in (names or [])]


def _get_component(device: Any, kind: str, name: str) -> Any:
    getter = getattr(device, "get_element" if kind == "element" else "get_edge", None)
    return getter(name) if callable(getter) else None


def _cached(param: Any) -> Any:
    cache = getattr(param, "cache", None)
    if cache is not None and hasattr(cache, "get"):
        try:
            return cache.get(get_if_invalid=False)
        except TypeError:
            return cache.get()
    try:
        return param()
    except Exception:
        return None


def _parameters(component: Any) -> Iterable[tuple[str, Any]]:
    """``("<submodule>.<param>", parameter)`` for every parameter of a component (direct ones unprefixed).

    A component with a ``telemetry_parameters()`` method names its own parameters instead.
    """
    own = getattr(component, "telemetry_parameters", None)
    if callable(own):
        for pname, param in own():
            yield str(pname), param
        return
    for pname, param in (getattr(component, "parameters", None) or {}).items():
        if pname == "IDN" or str(pname).startswith("_"):
            continue
        yield str(pname), param
    for sname, sub in (getattr(component, "submodules", None) or {}).items():
        for pname, param in (getattr(sub, "parameters", None) or {}).items():
            yield f"{sname}.{pname}", param


class QuantifyConnector(Connector):
    def __init__(self, client, quantum_device: Any, *, measurement_control: Any = None, hooks: bool = True,
                 tuid_provider: Optional[Callable[[], Optional[str]]] = None, experiment_id=None,
                 skip_parameters: Iterable[str] = ("name",)) -> None:
        super().__init__(client, experiment_id=experiment_id or self._tuid)
        self.device = quantum_device
        self.mc = measurement_control
        self.tuid_provider = tuid_provider
        self.skip = set(skip_parameters)
        self._originals: list[tuple[Any, Any]] = []
        if hooks:
            self.install()

    # ── experiment id ────────────────────────────────────────────────────
    def _tuid(self) -> Optional[str]:
        if self.tuid_provider is not None:
            return self.tuid_provider()
        for attr in ("_dataset", "dataset"):
            ds = getattr(self.mc, attr, None)
            tuid = getattr(ds, "tuid", None) or (ds.attrs.get("tuid") if hasattr(ds, "attrs") else None)
            if tuid:
                return str(tuid)
        try:
            from quantify.data.handling import get_latest_tuid  # type: ignore  # noqa: PLC0415
            return str(get_latest_tuid())
        except Exception:
            return None

    # ── state ────────────────────────────────────────────────────────────
    def components(self) -> list[tuple[str, Any]]:
        out = []
        for name in _component_names(self.device, "elements"):
            comp = _get_component(self.device, "element", name)
            if comp is not None:
                out.append((name, comp))
        for name in _component_names(self.device, "edges"):
            comp = _get_component(self.device, "edge", name)
            if comp is not None:
                out.append((name, comp))
        return out

    def snapshot(self) -> State:
        state: State = {}
        for element, comp in self.components():
            for pname, param in _parameters(comp):
                if pname in self.skip:
                    continue
                state[(element, pname)] = _cached(param)
        return state

    # ── live hooks ───────────────────────────────────────────────────────
    def install(self) -> None:
        """Stream every ``parameter.set(value)`` as it happens."""
        if self._originals:
            return
        for element, comp in self.components():
            for pname, param in _parameters(comp):
                if pname in self.skip or not hasattr(param, "set"):
                    continue
                original = param.set
                connector = self

                def hooked(*args, _orig=original, _element=element, _name=pname, **kwargs):
                    # forward everything: scqt parameters take extra keywords, e.g. ``param(value, tuid=...)``
                    result = _orig(*args, **kwargs)
                    value = args[0] if args else kwargs.get("value")
                    exp = connector.current_experiment()
                    if exp is not None:
                        connector.client.set_experiment(exp)
                    connector.client.send(_name, value, element_id=_element)
                    return result

                try:
                    param.set = hooked
                    self._originals.append((param, original))
                except AttributeError:          # read-only parameter object
                    continue

    def uninstall(self) -> None:
        for param, original in self._originals:
            try:
                param.set = original
            except AttributeError:
                pass
        self._originals.clear()

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            super().__exit__(exc_type, exc, tb)
        finally:
            self.uninstall()
