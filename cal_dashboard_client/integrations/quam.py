"""
QUA / QUAM (Quantum Machines) connector.

QUAM machines are trees of components (dataclass-like ``QuamBase`` objects).
The connector observes attribute writes on every component of the tree
(``quam.qubits["q0"].xy.operations["x180"].amplitude = 0.21``) in a dirty cache
and flushes it to the telemetry API when ``machine.save()`` is called — or
whenever ``flush()`` is called::

    conn = QuamConnector(client, machine)      # installs the observers
    ...
    machine.save()                             # flushes the dirty cache first
    conn.uninstall()

Element and parameter names come from the component's reference path
(``#/qubits/q0/xy/operations/x180/amplitude`` -> element ``q0``, parameter
``xy.operations.x180.amplitude``; ``#/qubit_pairs/q0-q1/...`` -> ``q0_q1``).
"""

from __future__ import annotations

import threading
from typing import Any, Optional

from cal_dashboard_client.connector import Connector, State
from cal_dashboard_client.models import TelemetryPoint, clean_value

_COLLECTIONS = {"qubits", "qubit_pairs", "couplers", "resonators", "elements"}
_BASE_NAMES = ("QuamBase", "QuamComponent", "QuamRoot")


def _find_base(obj: Any) -> type:
    for cls in type(obj).__mro__:
        if cls.__name__ in _BASE_NAMES:
            return cls
    return type(obj)


def parse_reference(ref: Optional[str], attr: str) -> tuple[str, str]:
    """``("#/qubits/q0/xy", "amplitude")`` -> ``("q0", "xy.amplitude")``."""
    parts = [p for p in (ref or "").lstrip("#").strip("/").split("/") if p]
    element = ""
    if parts and parts[0] in _COLLECTIONS and len(parts) >= 2:
        element = parts[1].replace("-", "_")
        parts = parts[2:]
    elif parts and parts[0] in _COLLECTIONS:
        parts = parts[1:]
    return element, ".".join(parts + [attr]) if parts else attr


class QuamConnector(Connector):
    def __init__(self, client, machine: Any, *, experiment_id=None, base_class: Optional[type] = None,
                 install: bool = True) -> None:
        super().__init__(client, experiment_id=experiment_id)
        self.machine = machine
        self.base = base_class or _find_base(machine)
        self._dirty: dict[tuple[str, str], Any] = {}
        self._lock = threading.Lock()
        self._suspended = False               # True while machine.save() runs: its own writes are not telemetry
        self._orig_setattr = None
        self._orig_save = None
        if install:
            self.install()

    # ── observers ────────────────────────────────────────────────────────
    def _record(self, component: Any, attr: str, value: Any) -> None:
        if self._suspended:
            return
        get_ref = getattr(component, "get_reference", None)
        try:
            ref = get_ref() if callable(get_ref) else None
        except Exception:
            ref = None
        if ref is None:
            ref = getattr(component, "_reference", None) or f"#/{type(component).__name__.lower()}"
        element, name = parse_reference(ref, attr)
        with self._lock:
            self._dirty[(element, name)] = value

    def install(self) -> None:
        if self._orig_setattr is not None:
            return
        base = self.base
        original = base.__setattr__
        connector = self

        def observed(component, attr, value):
            original(component, attr, value)
            if not attr.startswith("_") and not callable(value) and not hasattr(value, "get_reference"):
                connector._record(component, attr, value)

        base.__setattr__ = observed
        self._orig_setattr = original
        save = getattr(self.machine, "save", None)
        if callable(save):
            self._orig_save = save

            def saving(*args, **kwargs):
                connector._suspended = True
                try:
                    result = save(*args, **kwargs)
                finally:
                    connector._suspended = False
                connector.flush()
                return result

            try:
                object.__setattr__(self.machine, "save", saving)
            except (AttributeError, TypeError):
                self._orig_save = None

    def uninstall(self) -> None:
        if self._orig_setattr is not None:
            self.base.__setattr__ = self._orig_setattr
            self._orig_setattr = None
        if self._orig_save is not None:
            try:
                object.__delattr__(self.machine, "save")
            except AttributeError:
                pass
            self._orig_save = None

    # ── protocol ─────────────────────────────────────────────────────────
    def snapshot(self) -> State:
        with self._lock:
            return dict(self._dirty)

    def pending_points(self) -> list[TelemetryPoint]:
        with self._lock:
            return [TelemetryPoint(name, clean_value(v), element) for (element, name), v in self._dirty.items()]

    def flush(self):
        points = self.pending_points()
        with self._lock:
            self._dirty.clear()
        exp = self.current_experiment()
        if exp is not None:
            self.client.set_experiment(exp)
        if points:
            self.client.send_many(points)
        return self.client.flush()

    def mark(self) -> None:
        with self._lock:
            self._dirty.clear()

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self.flush()
        finally:
            self.uninstall()
