"""
A QPU as a compilation target for a circuit framework.

    import nokhada_client
    from qiskit import QuantumCircuit
    from qiskit.transpiler import generate_preset_pass_manager

    backend = nokhada_client.backend("qpu186", stack="qiskit")
    pm = generate_preset_pass_manager(backend=backend, optimization_level=2)
    isa_circuit = pm.run(circuit)

``backend()`` reads the QPU's transpiler target from the dashboard (native gates with their
durations and errors per qubit and per coupler, the coupling map, T1 / T2 / frequency per
qubit) at its newest snapshot, or at the snapshot or time given, and wraps it for the stack.
The backend is for compilation only: it cannot run circuits.

``backends()`` lists the QPUs the token can read, each with its status code.

The connection comes from the ``NOKHADA_URL`` / ``NOKHADA_TOKEN`` environment (see
:mod:`nokhada_client.env`) unless ``url`` / ``token`` or a ready ``client`` is passed.
``stack="qiskit"`` needs ``pip install nokhada-client[qiskit]``.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Sequence, Union

from nokhada_client import env
from nokhada_client.client import Client
from nokhada_client.errors import NokhadaError

STACKS = ("qiskit",)

# status bits of the dashboard (QPU Calibration Status code, extended)
VALID, STALE, IN_PROGRESS, REQUIRED, NOT_MAINTAINED, ARCHIVED, MAINTENANCE, FAULT = (
    0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80)
_WARN = (
    (STALE, "its calibration is stale"),
    (REQUIRED, "it needs calibration"),
    (IN_PROGRESS, "a calibration run is in progress, so its values are about to change"),
    (NOT_MAINTAINED, "it is not maintained"),
    (MAINTENANCE, "it is in a maintenance window"),
    (FAULT, "its electronics report a fault or the lab monitor is silent"),
)


class ArchivedQPU(NokhadaError):
    """The QPU is archived: it takes no new data and is not offered as a target."""


class StatusWarning(UserWarning):
    """The QPU can be compiled for, but its status says the result may not match the device."""


@dataclass(frozen=True)
class BackendInfo:
    """One row of :func:`backends`."""
    qpu_id: str
    name: str
    device_name: str = ""
    description: str = ""
    status_code: int = 0
    status_hex: str = "0x00"
    status_label: str = ""
    status_flags: tuple[str, ...] = ()
    archived: bool = False
    calibrated_at: Optional[str] = None
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def usable(self) -> bool:
        """Valid calibration and nothing that makes the numbers doubtful."""
        return bool(self.status_code & VALID) and not self.status_code & (
            STALE | REQUIRED | NOT_MAINTAINED | ARCHIVED | MAINTENANCE | FAULT)

    def __str__(self) -> str:
        return f"{self.name} ({self.qpu_id}): {self.status_label} {self.status_hex}"


def _client_for(qpu: Optional[str], client: Optional[Client], url: Optional[str], token: Optional[str],
                verify: Optional[bool]) -> tuple[Client, bool]:
    """(client, whether this module made it and must close it)."""
    if client is not None:
        return client, False
    base, tok = url or env.url(), token or env.token()
    if not base or not tok:
        raise NokhadaError("no dashboard connection: set NOKHADA_URL and NOKHADA_TOKEN (or a token file), "
                           "or pass url= and token=, or client=")
    name = qpu or env.qpu()
    if not name:
        raise NokhadaError("no QPU named: pass its id or name, or set NOKHADA_QPU")
    return Client(base, tok, name, verify=env.verify() if verify is None else verify, start=False), True


def check_status(name: str, status: Optional[dict]) -> None:
    """Raise :class:`ArchivedQPU` for an archived QPU; warn (:class:`StatusWarning`) for a stale,
    uncalibrated, unmaintained, in-maintenance or faulty one."""
    code = int((status or {}).get("status_code") or 0)
    if code & ARCHIVED:
        raise ArchivedQPU(f"{name} is archived; restore it in the dashboard to use it")
    reasons = [text for bit, text in _WARN if code & bit]
    if not code & VALID and not code & (REQUIRED | IN_PROGRESS) and status is not None:
        reasons.insert(0, "its calibration is not valid")
    if reasons:
        warnings.warn(f"{name} (status {(status or {}).get('status_hex', hex(code))}): " + "; ".join(reasons)
                      + ". The target reflects the stored values.", StatusWarning, stacklevel=3)


def backend(qpu: Optional[str] = None, stack: str = "qiskit", snapshot: Union[str, datetime, None] = None, *,
            qubits: Optional[Sequence[str]] = None, client: Optional[Client] = None, url: Optional[str] = None,
            token: Optional[str] = None, verify: Optional[bool] = None) -> Any:
    """The QPU as a backend of ``stack`` (``"qiskit"``: a ``BackendV2`` for the transpiler).

    ``qpu`` is its id or name (default ``NOKHADA_QPU``).  ``snapshot`` selects the calibration
    state: ``None`` for the newest, a snapshot name, or a ``datetime`` for the state at that time.
    ``qubits`` limits the target to some qubits (ids such as ``"q3"``).  An archived QPU raises
    :class:`ArchivedQPU`; a stale, unmaintained or in-maintenance one gives a :class:`StatusWarning`."""
    if stack not in STACKS:
        raise ValueError(f"stack must be one of {', '.join(STACKS)}, not {stack!r}")
    c, mine = _client_for(qpu, client, url, token, verify)
    try:
        if isinstance(snapshot, datetime):
            at = snapshot if snapshot.tzinfo else snapshot.replace(tzinfo=timezone.utc)
            payload = c.target(format="qiskit", at=at, qubits=qubits, qpu=qpu)
        else:
            payload = c.target(format="qiskit", snapshot=snapshot, qubits=qubits, qpu=qpu)
    finally:
        if mine:
            c.close()
    check_status(payload.get("name") or qpu or c.qpu_id, payload.get("status"))
    from nokhada_client.targets.qiskit import NokhadaBackend       # qiskit is imported only here
    return NokhadaBackend(payload)


def backends(*, include_archived: bool = False, client: Optional[Client] = None, url: Optional[str] = None,
             token: Optional[str] = None, verify: Optional[bool] = None) -> list[BackendInfo]:
    """The QPUs this token can read, with their status: ``[BackendInfo(qpu_id, name, status_code, ...)]``.
    Pass a row's ``name`` or ``qpu_id`` to :func:`backend`."""
    c, mine = _client_for(env.qpu() or "-", client, url, token, verify)
    try:
        rows = c.qpus(include_archived=include_archived)
    finally:
        if mine:
            c.close()
    return [BackendInfo(qpu_id=r["qpu_id"], name=r.get("name", r["qpu_id"]), device_name=r.get("device_name", ""),
                        description=r.get("description", ""), status_code=int(r.get("status_code") or 0),
                        status_hex=r.get("status_hex", "0x00"), status_label=r.get("status_label", ""),
                        status_flags=tuple(r.get("status_flags") or ()), archived=bool(r.get("archived")),
                        calibrated_at=r.get("calibrated_at"), raw=r) for r in rows]


__all__ = ["backend", "backends", "BackendInfo", "ArchivedQPU", "StatusWarning", "check_status", "STACKS"]
