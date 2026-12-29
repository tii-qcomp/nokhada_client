"""
Qiskit backend built from the dashboard's transpiler target (``GET /api/v1/target/{qpu}``).

The payload lists the native gates (``rz``, ``sx``, ``x``, a symmetric ``cz`` per coupler and /
or a directional ``cx`` per cross-resonance pair, ``measure``, ``reset``) with a duration and an
error per qubit or qubit pair, and T1 / T2 / frequency per qubit.  :func:`build_target` turns it
into a ``qiskit.transpiler.Target``; :class:`NokhadaBackend` wraps that as a ``BackendV2`` so
``generate_preset_pass_manager(backend=...)`` and ``transpile(..., backend=...)`` work.

Compilation only: ``run()`` raises.  Needs ``qiskit>=1.2`` (``pip install nokhada-client[qiskit]``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

try:
    from qiskit.circuit import Delay, Measure, Parameter, Reset
    from qiskit.circuit.library import CXGate, CZGate, RZGate, SXGate, XGate
    from qiskit.providers import BackendV2, Options, QubitProperties
    from qiskit.transpiler import InstructionProperties, Target
except ImportError as exc:                                   # pragma: no cover - exercised without qiskit
    raise ImportError("stack='qiskit' needs Qiskit 1.2 or later: pip install 'nokhada-client[qiskit]'") from exc

from nokhada_client._version import __version__


def _gate(name: str):
    """The Qiskit instruction of a payload gate name (a fresh object per target)."""
    if name == "rz":
        return RZGate(Parameter("theta"))
    simple = {"sx": SXGate, "x": XGate, "cz": CZGate, "cx": CXGate, "measure": Measure, "reset": Reset}
    if name not in simple:
        raise ValueError(f"the dashboard's target names a gate this client does not know: {name!r}")
    return simple[name]()


def build_target(payload: dict) -> Target:
    """``qiskit.transpiler.Target`` from a ``format=qiskit`` target payload.  Durations are in
    seconds; an error the dashboard does not know is left as ``None``."""
    n = int(payload["num_qubits"])
    props = [QubitProperties(t1=p.get("t1"), t2=p.get("t2"), frequency=p.get("frequency"))
             for p in payload.get("qubit_properties") or [{}] * n]
    target = Target(num_qubits=n, qubit_properties=props,
                    description=f"{payload.get('name') or payload.get('qpu_id') or 'QPU'} at {payload.get('snapshot')}")
    for name, entries in (payload.get("instructions") or {}).items():
        if not entries:
            continue
        target.add_instruction(_gate(name), {
            tuple(int(q) for q in e["qubits"]): InstructionProperties(duration=e.get("duration"), error=e.get("error"))
            for e in entries})
    # idling: lets scheduling passes pad a circuit; no error or duration of its own
    target.add_instruction(Delay(Parameter("t")), {(q,): None for q in range(n)})
    return target


class NokhadaBackend(BackendV2):
    """A QPU of the dashboard as a Qiskit backend for the transpiler.

    Beyond ``BackendV2`` it carries where the numbers come from:

    ``snapshot`` / ``snapshot_time``   the calibration state the target was built from
    ``qubit_index``                    ``{"q3": 0, ...}``: element id to Qiskit qubit index
    ``element_of(i)``                  the element id of qubit ``i``
    ``status_code`` / ``status_flags`` the QPU's status when the target was read
    ``payload``                        the dashboard's answer, including ``error_sources``
    """

    def __init__(self, payload: dict) -> None:
        name = str(payload.get("name") or payload.get("qpu_id") or "nokhada")
        when = None
        if payload.get("time_tag"):
            try:
                when = datetime.fromisoformat(str(payload["time_tag"]))
            except ValueError:
                when = None
        super().__init__(provider=None, name=name, description=f"{name} (nokhada, snapshot {payload.get('snapshot')})",
                         online_date=when, backend_version=__version__)
        self.payload = payload
        self.qpu_id: Optional[str] = payload.get("qpu_id")
        self.snapshot: Optional[str] = payload.get("snapshot")
        self.snapshot_time: Optional[datetime] = when
        self.qubit_index: dict[str, int] = {str(k): int(v) for k, v in (payload.get("qubit_index") or {}).items()}
        self._elements = {i: q for q, i in self.qubit_index.items()}
        status = payload.get("status") or {}
        self.status_code: int = int(status.get("status_code") or 0)
        self.status_hex: str = status.get("status_hex") or f"0x{self.status_code:02X}"
        self.status_label: str = status.get("status_label") or ""
        self.status_flags: tuple[str, ...] = tuple(status.get("status_flags") or ())
        self._target = build_target(payload)

    # ── BackendV2 ────────────────────────────────────────────────────────
    @property
    def target(self) -> Target:
        return self._target

    @property
    def max_circuits(self) -> Optional[int]:
        return None

    @classmethod
    def _default_options(cls) -> Options:
        return Options()

    def run(self, run_input: Any, **options: Any):
        raise NotImplementedError("execution is not supported: this backend is for transpilation only")

    # ── nokhada ──────────────────────────────────────────────────────────
    def element_of(self, index: int) -> str:
        """The dashboard element id (``"q3"``) of Qiskit qubit ``index``."""
        return self._elements[int(index)]

    def index_of(self, element: str) -> int:
        """The Qiskit qubit index of a dashboard element id."""
        return self.qubit_index[element]

    def __repr__(self) -> str:
        return (f"<NokhadaBackend {self.name!r} {self.num_qubits} qubits, snapshot {self.snapshot}, "
                f"status {self.status_hex}>")


__all__ = ["NokhadaBackend", "build_target"]
