"""
Qibo / Qibocal connector.

Qibocal routines update the platform's parameters (``Platform.update`` /
``qibocal.auto.execute``).  Wrap the routine in the connector: it snapshots the
platform state before and after and sends the difference, using the Qibocal
report id (or anything else) as ``experiment_id``::

    with QiboConnector(client, platform, experiment_id=report_id):
        execute(...)

State sources, tried in order:

* qibolab >= 0.2: ``platform.parameters`` (a pydantic model) — every section is
  flattened; the key of a ``single_qubit``/``two_qubit``/``native_gates`` style
  mapping is the element (``"0"`` -> ``q0``, ``"0-1"`` -> ``q0_q1``);
* qibolab 0.1: ``platform.qubits[q].characterization`` (or the qubit's public
  attributes) and ``platform.pairs``;
* a plain mapping ``{qubit: {...}}``.
"""

from __future__ import annotations

from typing import Any, Mapping

from cal_dashboard_client.connector import Connector, State
from cal_dashboard_client.models import flatten

_PAIR_SECTIONS = {"two_qubit", "pairs", "qubit_pairs", "couplers"}


def element_id(key: Any) -> str:
    """``0`` -> ``q0``; ``"q0"`` stays; ``(0, 1)`` / ``"0-1"`` -> ``q0_q1``."""
    if isinstance(key, (tuple, list)):
        return "_".join(element_id(k) for k in key)
    text = str(key)
    if "-" in text:
        return "_".join(element_id(k) for k in text.split("-"))
    return f"q{text}" if text.isdigit() else text


def _public_attrs(obj: Any) -> dict:
    if isinstance(obj, Mapping):
        return dict(obj)
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if hasattr(obj, "__dict__"):
        return {k: v for k, v in vars(obj).items() if not k.startswith("_")}
    return {}


class QiboConnector(Connector):
    def __init__(self, client, platform: Any, *, experiment_id=None, sections: Any = None) -> None:
        super().__init__(client, experiment_id=experiment_id)
        self.platform = platform
        self.sections = set(sections) if sections else None

    def _from_parameters(self, params: Any) -> State:
        data = _public_attrs(params)
        state: State = {}
        for section, body in data.items():
            if self.sections and section not in self.sections:
                continue
            if isinstance(body, Mapping) and body and all(isinstance(v, Mapping) for v in body.values()):
                for key, sub in body.items():
                    for name, value in flatten(sub).items():
                        state[(element_id(key), f"{section}.{name}")] = value
            elif isinstance(body, Mapping):
                for name, value in flatten(body).items():
                    state[("", f"{section}.{name}")] = value
            else:
                state[("", str(section))] = body
        return state

    def _from_qubits(self) -> State:
        state: State = {}
        for key, qubit in (getattr(self.platform, "qubits", None) or {}).items():
            char = getattr(qubit, "characterization", None)
            body = _public_attrs(char if char is not None else qubit)
            for name, value in flatten(body).items():
                state[(element_id(key), name)] = value
        for key, pair in (getattr(self.platform, "pairs", None) or {}).items():
            for name, value in flatten(_public_attrs(pair)).items():
                state[(element_id(key), name)] = value
        return state

    def snapshot(self) -> State:
        params = getattr(self.platform, "parameters", None)
        if params is not None:
            return self._from_parameters(params)
        if isinstance(self.platform, Mapping):
            return self._from_parameters(self.platform)
        return self._from_qubits()
