"""Connector base and the three reference adapters, exercised with small fakes."""

from cal_dashboard_client import DictConnector
from cal_dashboard_client.integrations.qibo import QiboConnector, element_id
from cal_dashboard_client.integrations.quam import QuamConnector, parse_reference
from cal_dashboard_client.integrations.quantify import QuantifyConnector


def _sent(server):
    return {(p.get("element_id", ""), p["parameter_name"]): p["value"] for post in server.posts() for p in post["points"]}


# ── DictConnector ────────────────────────────────────────────────────────────

def test_dict_connector_sends_only_changes(client, server):
    state = {"q0": {"qoi": {"t1": 1e-5, "t2": 2e-5}}, "q1": {"qoi": {"t1": 3e-5}}, "name": "chip"}
    with DictConnector(client, lambda: state, experiment_id="run-1") as conn:
        state["q0"]["qoi"]["t1"] = 1.5e-5                    # changed
        state["q1"]["qoi"]["t3"] = 9e-5                      # new
    assert _sent(server) == {("q0", "qoi.t1"): 1.5e-5, ("q1", "qoi.t3"): 9e-5}
    assert all(p["experiment_id"] == "run-1" for p in server.posts())
    server.requests.clear()
    conn.flush()                                             # nothing changed since the last flush
    assert server.posts() == []


# ── Quantify ─────────────────────────────────────────────────────────────────

class _Cache:
    def __init__(self, v):
        self.v = v

    def get(self, get_if_invalid=True):
        return self.v


class _Param:
    def __init__(self, v):
        self.cache = _Cache(v)

    def set(self, v):
        self.cache.v = v

    def __call__(self):
        return self.cache.v


class _Module:
    def __init__(self, **params):
        self.parameters = {k: _Param(v) for k, v in params.items()}


class _Element:
    def __init__(self, **subs):
        self.parameters = {"name": _Param("x")}
        self.submodules = {k: _Module(**v) for k, v in subs.items()}


class _Device:
    def __init__(self):
        self._els = {"q0": _Element(clock_freqs={"f01": 5.0e9}, rxy={"amp180": 0.3}),
                     "q1": _Element(clock_freqs={"f01": 5.1e9}, rxy={"amp180": 0.25})}
        self._edges = {"q0_q1": _Element(cz={"amp": 0.5})}

    def elements(self):
        return list(self._els)

    def edges(self):
        return list(self._edges)

    def get_element(self, n):
        return self._els[n]

    def get_edge(self, n):
        return self._edges[n]


class _MC:
    class _DS:
        tuid = "20260601-120000-123-abcdef"

    _dataset = _DS()


def test_quantify_connector_snapshot_hooks_and_tuid(client, server):
    dev = _Device()
    with QuantifyConnector(client, dev, measurement_control=_MC()) as conn:
        snap = conn.snapshot()
        assert snap[("q0", "clock_freqs.f01")] == 5.0e9 and snap[("q0_q1", "cz.amp")] == 0.5 and ("q0", "name") not in snap
        dev.get_element("q0").submodules["rxy"].parameters["amp180"].set(0.31)      # hooked: streamed at once
        conn.client.flush()
        assert _sent(server) == {("q0", "rxy.amp180"): 0.31}
        assert server.posts()[0]["experiment_id"] == "20260601-120000-123-abcdef"
        dev.get_element("q1").submodules["clock_freqs"].parameters["f01"].cache.v = 5.2e9   # silent change: caught by the diff at exit
    sent = _sent(server)
    assert sent[("q1", "clock_freqs.f01")] == 5.2e9 and len(sent) == 2
    assert conn._originals == []                                             # hooks removed on exit
    dev.get_element("q0").submodules["rxy"].parameters["amp180"].set(0.4)
    assert len(server.posts()) == 2                                          # no longer streamed


# ── Qibo ─────────────────────────────────────────────────────────────────────

class _Params:
    def __init__(self):
        self.data = {"single_qubit": {"0": {"T1": 1e-5, "drive_frequency": 5e9}, "1": {"T1": 2e-5}},
                     "two_qubit": {"0-1": {"cz_fidelity": 0.98}}, "settings": {"nshots": 1000}}

    def model_dump(self, mode="json"):
        return self.data


class _Platform:
    def __init__(self):
        self.parameters = _Params()


def test_qibo_connector_flattens_sections(client, server):
    platform = _Platform()
    assert element_id(0) == "q0" and element_id("0-1") == "q0_q1" and element_id("q7") == "q7"
    with QiboConnector(client, platform, experiment_id="report-42"):
        platform.parameters.data["single_qubit"]["0"]["T1"] = 1.2e-5
        platform.parameters.data["settings"]["nshots"] = 2000
    sent = _sent(server)
    assert sent == {("q0", "single_qubit.T1"): 1.2e-5, ("", "settings.nshots"): 2000}
    assert server.posts()[0]["experiment_id"] == "report-42"


class _LegacyQubit:
    def __init__(self, t1):
        self.characterization = {"T1": t1, "readout_frequency": 7e9}


class _LegacyPlatform:
    def __init__(self):
        self.qubits = {0: _LegacyQubit(1e-5), 1: _LegacyQubit(2e-5)}
        self.pairs = {(0, 1): {"cz_fidelity": 0.97}}


def test_qibo_connector_legacy_platform(client, server):
    platform = _LegacyPlatform()
    conn = QiboConnector(client, platform)
    snap = conn.snapshot()
    assert snap[("q0", "T1")] == 1e-5 and snap[("q0_q1", "cz_fidelity")] == 0.97


# ── QUAM ─────────────────────────────────────────────────────────────────────

class QuamBase:
    def get_reference(self):
        return self._ref

    def __init__(self, ref):
        object.__setattr__(self, "_ref", ref)


class _Op(QuamBase):
    def __init__(self, ref):
        super().__init__(ref)
        self.amplitude = 0.2
        self.length = 40


class _XY(QuamBase):
    def __init__(self, ref):
        super().__init__(ref)
        self.operations = {"x180": _Op(ref + "/operations/x180")}


class _Qubit(QuamBase):
    def __init__(self, ref):
        super().__init__(ref)
        self.xy = _XY(ref + "/xy")
        self.f_01 = 5e9


class _Machine(QuamBase):
    def __init__(self):
        super().__init__("#")
        self.qubits = {"q0": _Qubit("#/qubits/q0"), "q1": _Qubit("#/qubits/q1")}
        self.saved = 0

    def save(self):
        self.saved += 1
        return "saved"


def test_quam_connector_dirty_cache_flushes_on_save(client, server):
    machine = _Machine()
    conn = QuamConnector(client, machine, experiment_id="quam-run")
    assert parse_reference("#/qubits/q0/xy/operations/x180", "amplitude") == ("q0", "xy.operations.x180.amplitude")
    assert parse_reference("#/qubit_pairs/q0-q1", "cz_amplitude") == ("q0_q1", "cz_amplitude")
    assert parse_reference("#", "octave") == ("", "octave")
    machine.qubits["q0"].xy.operations["x180"].amplitude = 0.21
    machine.qubits["q1"].f_01 = 5.1e9
    assert server.posts() == []                                             # nothing sent until save()
    assert machine.save() == "saved" and machine.saved == 1
    assert _sent(server) == {("q0", "xy.operations.x180.amplitude"): 0.21, ("q1", "f_01"): 5.1e9}
    assert server.posts()[0]["experiment_id"] == "quam-run"
    conn.uninstall()
    machine.qubits["q0"].f_01 = 1.0
    assert conn.pending_points() == []                                       # observers removed
    assert machine.save() == "saved" and len(server.posts()) == 1
