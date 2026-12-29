"""nokhada_client.backend(qpu, stack="qiskit"): the dashboard's target as a Qiskit backend."""

from __future__ import annotations

import warnings
from datetime import datetime, timezone

import pytest

pytest.importorskip("qiskit")

from qiskit import QuantumCircuit, transpile                              # noqa: E402
from qiskit.circuit.library import QFT                                    # noqa: E402
from qiskit.quantum_info import Operator                                  # noqa: E402
from qiskit.transpiler import generate_preset_pass_manager                # noqa: E402

import nokhada_client                                                     # noqa: E402
from nokhada_client import ArchivedQPU, StatusWarning                     # noqa: E402
from nokhada_client.targets.qiskit import NokhadaBackend, build_target    # noqa: E402
from tests.conftest import target_payload                                 # noqa: E402

NATIVE = {"rz", "sx", "x", "cz", "cx", "measure", "reset", "delay", "barrier"}


def bell() -> QuantumCircuit:
    qc = QuantumCircuit(2)
    qc.h(0)
    qc.cx(0, 1)
    return qc


def ghz(n: int = 4) -> QuantumCircuit:
    qc = QuantumCircuit(n)
    qc.h(0)
    for i in range(1, n):
        qc.cx(0, i)                      # a star: needs routing on a line
    return qc


def qft(n: int = 3) -> QuantumCircuit:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # QFT the class is deprecated in Qiskit 2; it exists in 1.2 too
        return QFT(n).decompose()


def equivalent(original: QuantumCircuit, compiled: QuantumCircuit) -> bool:
    """Same unitary once the compiled circuit's layout and final permutation are undone (the
    original is widened to the device's qubit count; the extra qubits stay idle)."""
    wide = QuantumCircuit(compiled.num_qubits)
    wide.compose(original, qubits=range(original.num_qubits), inplace=True)
    return Operator.from_circuit(compiled).equiv(Operator(wide))


# ── payload → Target ─────────────────────────────────────────────────────
def test_target_has_gates_durations_and_errors():
    t = build_target(target_payload(4))
    assert t.num_qubits == 4
    assert set(t.operation_names) == {"rz", "sx", "x", "cz", "measure", "reset", "delay"}
    assert t["sx"][(2,)].duration == 2e-8 and t["sx"][(2,)].error == pytest.approx(1.2e-3)
    assert t["rz"][(0,)].duration == 0.0 and t["rz"][(0,)].error == 0.0
    assert t["cz"][(1, 2)].duration == 6e-8 and t["cz"][(1, 2)].error == pytest.approx(1.1e-2)
    assert t["measure"][(3,)].error == 2e-2
    assert t["reset"][(0,)].error is None and t["reset"][(0,)].duration == 2e-4     # unknown stays unknown
    assert t.qubit_properties[1].t1 == pytest.approx(4.1e-5) and t.qubit_properties[1].frequency == 5.1e9
    assert set(t.build_coupling_map().get_edges()) == {(0, 1), (1, 0), (1, 2), (2, 1), (2, 3), (3, 2)}


def test_cross_resonance_pairs_keep_their_direction():
    t = build_target(target_payload(3, cx=True))
    assert "cx" in t.operation_names and "cz" not in t.operation_names
    assert set(t["cx"]) == {(0, 1), (1, 2)}
    assert set(t.build_coupling_map().get_edges()) == {(0, 1), (1, 2)}


def test_unknown_gate_is_refused():
    p = target_payload(2)
    p["instructions"]["iswap"] = [{"qubits": [0, 1], "duration": 1e-8, "error": 0.01}]
    with pytest.raises(ValueError, match="iswap"):
        build_target(p)


# ── backend() ────────────────────────────────────────────────────────────
def test_backend_reads_the_target_and_says_where_it_came_from(client, server):
    b = nokhada_client.backend(client=client)
    assert isinstance(b, NokhadaBackend)
    assert b.name == "qpu-test" and b.num_qubits == 5 and b.qpu_id == "abc"
    assert b.snapshot == "dev_2026-06-01_12-00-00_UTC.yaml"
    assert b.snapshot_time == datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
    assert b.qubit_index["q3"] == 3 and b.element_of(3) == "q3" and b.index_of("q0") == 0
    assert b.status_code == 1 and b.status_hex == "0x01" and b.status_flags == ("valid",)
    assert "status 0x01" in repr(b)
    req = [r for r in server.requests if r["path"].startswith("/api/v1/target/")][-1]
    assert req["path"] == "/api/v1/target/abc" and req["query"] == {"format": "qiskit"}
    assert client.pending == 0                         # a client that was passed in stays open
    client.send("qoi.t1", 4e-5, element_id="q0")


def test_backend_selects_qpu_snapshot_time_and_qubits(client, server):
    nokhada_client.backend("qpu186", snapshot="dev_2026-05-01.yaml", qubits=["q0", "q1"], client=client)
    req = server.requests[-1]
    assert req["path"] == "/api/v1/target/qpu186"
    assert req["query"] == {"format": "qiskit", "snapshot": "dev_2026-05-01.yaml", "qubits": "q0,q1"}
    nokhada_client.backend(snapshot=datetime(2026, 5, 1, 8, 30), client=client)       # naive: taken as UTC
    assert server.requests[-1]["query"] == {"format": "qiskit", "at": "2026-05-01T08:30:00+00:00"}


def test_backend_needs_a_known_stack_and_a_connection(client, monkeypatch):
    with pytest.raises(ValueError, match="stack"):
        nokhada_client.backend(client=client, stack="cirq")
    for var in ("NOKHADA_URL", "NOKHADA_TOKEN", "NOKHADA_QPU"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("nokhada_client.env.token", lambda *a, **k: None)
    with pytest.raises(nokhada_client.NokhadaError, match="NOKHADA_URL"):
        nokhada_client.backend("qpu186")


def test_backend_cannot_run_circuits(client):
    with pytest.raises(NotImplementedError, match="execution is not supported"):
        nokhada_client.backend(client=client).run(bell())


def test_valid_qpu_gives_no_warning(client):
    with warnings.catch_warnings():
        warnings.simplefilter("error", StatusWarning)
        nokhada_client.backend(client=client)


@pytest.mark.parametrize("code, text", [(0x03, "stale"), (0x11, "not maintained"), (0x41, "maintenance window"),
                                        (0x08, "needs calibration"), (0x81, "fault"), (0x05, "in progress")])
def test_doubtful_status_warns_but_still_builds(client, server, code, text):
    server.target = target_payload(3, status_code=code)
    with pytest.warns(StatusWarning, match=text):
        b = nokhada_client.backend(client=client)
    assert b.num_qubits == 3 and b.status_code == code


def test_archived_qpu_is_refused(client, server):
    server.target = target_payload(3, status_code=0x21)
    with pytest.raises(ArchivedQPU, match="archived"):
        nokhada_client.backend(client=client)


# ── backends() ───────────────────────────────────────────────────────────
def test_backends_lists_qpus_with_status(client, server):
    rows = nokhada_client.backends(client=client)
    assert [r.name for r in rows] == ["qpu-test"]
    assert rows[0].qpu_id == "abc" and rows[0].status_code == 1 and rows[0].usable
    assert str(rows[0]) == "qpu-test (abc): Valid 0x01"
    every = nokhada_client.backends(client=client, include_archived=True)
    assert [r.name for r in every] == ["qpu-test", "qpu-old"]
    assert every[1].archived and not every[1].usable
    assert server.requests[-1]["query"] == {"include_archived": "true"}


# ── transpilation ────────────────────────────────────────────────────────
@pytest.mark.parametrize("level", [0, 1, 2, 3])
@pytest.mark.parametrize("make", [bell, ghz, qft], ids=["bell", "ghz", "qft"])
@pytest.mark.parametrize("cx", [False, True], ids=["cz", "cx"])
def test_transpiled_circuits_are_native_and_equivalent(client, server, level, make, cx):
    server.target = target_payload(5, cx=cx)
    backend = nokhada_client.backend(client=client)
    circuit = make()
    isa = generate_preset_pass_manager(backend=backend, optimization_level=level, seed_transpiler=7).run(circuit)
    assert set(isa.count_ops()) <= NATIVE
    allowed = set(backend.target["cx" if cx else "cz"])
    for inst in isa.data:
        if inst.operation.num_qubits == 2:
            assert inst.operation.name == ("cx" if cx else "cz")
            assert tuple(isa.find_bit(q).index for q in inst.qubits) in allowed
    assert equivalent(circuit, isa)


def test_transpile_function_and_measurements(client):
    backend = nokhada_client.backend(client=client)
    qc = ghz(3)
    qc.measure_all()
    isa = transpile(qc, backend=backend, optimization_level=2, seed_transpiler=3)
    assert set(isa.count_ops()) <= NATIVE and isa.count_ops()["measure"] == 3
    assert isa.num_qubits == backend.num_qubits
