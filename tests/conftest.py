"""A fake telemetry server behind httpx.MockTransport."""

from __future__ import annotations

import json

import httpx
import pytest

from nokhada_client import Client


def target_payload(n: int = 5, *, cx: bool = False, status_code: int = 0x01, name: str = "qpu-test") -> dict:
    """A ``format=qiskit`` target like the dashboard's: a line of ``n`` qubits q0..q(n-1), a CZ
    per neighbour pair (both directions), or with ``cx`` a directional CX from the lower qubit."""
    ins = {"rz": [], "sx": [], "x": [], "measure": [], "reset": [], "cz": [], "cx": []}
    for i in range(n):
        ins["rz"].append({"qubits": [i], "duration": 0.0, "error": 0.0})
        ins["sx"].append({"qubits": [i], "duration": 2e-8, "error": 1e-3 + i * 1e-4, "error_source": "rb_iso"})
        ins["x"].append({"qubits": [i], "duration": 2e-8, "error": 1e-3 + i * 1e-4, "error_source": "rb_iso"})
        ins["measure"].append({"qubits": [i], "duration": 1e-6, "error": 2e-2, "error_source": "ro_fidelity"})
        ins["reset"].append({"qubits": [i], "duration": 2e-4, "error": None, "error_source": "passive (5 x median T1)"})
    cmap = []
    for i in range(n - 1):
        e = {"duration": 6e-8, "error": 1e-2 + i * 1e-3, "error_source": "cz_irb", "edge": f"q{i}_q{i + 1}"}
        if cx:
            ins["cx"].append({"qubits": [i, i + 1], **e})
            cmap.append([i, i + 1])
        else:
            ins["cz"].append({"qubits": [i, i + 1], **e})
            ins["cz"].append({"qubits": [i + 1, i], **e})
            cmap += [[i, i + 1], [i + 1, i]]
    ins = {k: v for k, v in ins.items() if v}
    flags = [f for bit, f in ((1, "valid"), (2, "stale"), (4, "in_progress"), (8, "required"), (16, "not_maintained"),
                              (32, "archived"), (64, "maintenance"), (128, "fault")) if status_code & bit]
    return {"qpu_id": "abc", "name": name, "snapshot": "dev_2026-06-01_12-00-00_UTC.yaml",
            "time_tag": "2026-06-01T12:00:00+00:00", "format": "qiskit", "num_qubits": n,
            "qubit_index": {f"q{i}": i for i in range(n)}, "basis_gates": list(ins), "coupling_map": cmap,
            "qubit_properties": [{"t1": 4e-5 + i * 1e-6, "t2": 3e-5, "frequency": 5e9 + i * 1e8} for i in range(n)],
            "instructions": ins, "units": {"duration": "s", "t1/t2": "s", "frequency": "Hz"},
            "status": {"status_code": status_code, "status_hex": f"0x{status_code:02X}", "status_flags": flags,
                       "status_label": ", ".join(flags) or "No data"}}


class FakeServer:
    """Records every request; answers like the dashboard.  ``fail_with`` queues status codes to return first."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.fail_with: list[int] = []
        self.update = "dev_2026-06-01_12-00-00_UTC.yaml"
        self.status: dict = {}
        self.instruments: list[dict] = []
        self.target = target_payload()
        self.qpu_rows = [
            {"qpu_id": "abc", "name": "qpu-test", "device_name": "dev", "description": "", "archived": False,
             "status_code": 1, "status_hex": "0x01", "status_flags": ["valid"], "status_label": "Valid",
             "calibrated_at": "2026-06-01T12:00:00+00:00", "tracked_age_hours": 1.0},
            {"qpu_id": "old", "name": "qpu-old", "device_name": "dev0", "description": "", "archived": True,
             "status_code": 0x20, "status_hex": "0x20", "status_flags": ["archived"], "status_label": "Archived",
             "calibrated_at": None, "tracked_age_hours": None}]
        self.health = {"status": "ok", "storage": "db", "version": "0.2.0", "api_version": 1, "min_client": "0.2.0"}

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append({"method": request.method, "path": request.url.path,
                              "query": dict(request.url.params), "body": body,
                              "auth": request.headers.get("Authorization")})
        if request.url.path == "/health":             # the version check: never part of a failure script
            return httpx.Response(200, json=self.health)
        if self.fail_with:
            code = self.fail_with.pop(0)
            return httpx.Response(code, json={"detail": f"fake {code}"}, headers={"Retry-After": "0"} if code == 429 else {})
        if request.url.path == "/api/v1/experiments/" and request.method == "POST":
            return httpx.Response(200, json={"created": True, "experiment_id": body["experiment_id"],
                                             "qpu_id": body["qpu_id"], "path": body["location"]["path"]})
        if request.url.path.startswith("/api/v1/experiments/"):
            tail = request.url.path[len("/api/v1/experiments/"):].split("/")
            if len(tail) == 1:
                return httpx.Response(200, json={"qpu_id": tail[0], "count": 1, "experiments": [{"experiment_id": "20260601-120000-000-abc123"}]})
            return httpx.Response(200, json={"experiment_id": tail[1], "location": {"path": "abc/20260601/x"},
                                             "manifest": {"id": tail[1], "name": "T1"}, "results": None, "updates": []})
        if request.url.path == "/api/v1/status":
            every = request.url.params.get("include_archived") == "true"
            return httpx.Response(200, json=[r for r in self.qpu_rows if every or not r["archived"]])
        if request.url.path.startswith("/api/v1/target/"):
            return httpx.Response(200, json=self.target)
        if request.url.path.startswith("/api/v1/status/"):
            if request.method == "POST":
                self.status.update({k: v for k, v in body.items() if k != "instruments"})
                if "instruments" in body:
                    self.instruments = body["instruments"]
            fault = any(i["state"] == "fault" for i in self.instruments)
            return httpx.Response(200, json={"qpu_id": request.url.path.rsplit("/", 1)[-1],
                                             "status_code": 0x81 if fault else 0x01,
                                             "status_hex": "0x81" if fault else "0x01",
                                             "instruments": self.instruments, **self.status})
        if request.method == "POST":
            pts = body["points"]
            return httpx.Response(200, json={
                "qpu_id": body["qpu_id"], "update": self.update, "time_tag": "2026-06-01T12:00:00+00:00",
                "experiment_id": body.get("experiment_id"), "accepted": len(pts), "changed": len(pts),
                "unchanged": 0, "new_parameters": [], "elements_created": [], "update_created": True})
        if request.url.path.endswith("/latest"):
            return httpx.Response(200, json={"qpu_id": "abc", "count": 1,
                                             "parameters": [{"element_id": "q0", "parameter": "qoi.t1", "value": 4e-5}]})
        if request.url.path.endswith("/history"):
            return httpx.Response(200, json={"series": {"q0": [{"t": "2026-06-01T12:00:00+00:00", "v": 4e-5}]}})
        if request.url.path.endswith("/parameters"):
            return httpx.Response(200, json={"count": 0, "parameters": []})
        return httpx.Response(404, json={"detail": "nope"})

    def posts(self) -> list[dict]:
        return [r["body"] for r in self.requests if r["method"] == "POST"]


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def client(server):
    c = Client("http://dashboard.test", "qpumcp_abcdef123456_" + "s" * 32, "abc", batch_size=2, flush_interval=60,
               start=False, transport=httpx.MockTransport(server.handler), sleep=lambda s: None, max_retries=3)
    yield c
    c.close()
