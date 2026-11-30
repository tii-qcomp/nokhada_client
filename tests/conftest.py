"""A fake telemetry server behind httpx.MockTransport."""

from __future__ import annotations

import json

import httpx
import pytest

from cal_dashboard_client import Client


class FakeServer:
    """Records every request; answers like the dashboard.  ``fail_with`` queues status codes to return first."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.fail_with: list[int] = []
        self.snapshot = "dev_2026-06-01_12-00-00_UTC.yaml"

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append({"method": request.method, "path": request.url.path,
                              "query": dict(request.url.params), "body": body,
                              "auth": request.headers.get("Authorization")})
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
        if request.method == "POST":
            pts = body["points"]
            return httpx.Response(200, json={
                "qpu_id": body["qpu_id"], "snapshot": self.snapshot, "time_tag": "2026-06-01T12:00:00+00:00",
                "experiment_id": body.get("experiment_id"), "accepted": len(pts), "changed": len(pts),
                "unchanged": 0, "new_parameters": [], "elements_created": [], "snapshot_created": True})
        if request.url.path.endswith("/latest"):
            return httpx.Response(200, json={"qpu_id": "abc", "count": 1,
                                             "parameters": [{"element_id": "q0", "parameter": "qoi.t1", "value": 4e-5}]})
        if request.url.path.endswith("/history"):
            return httpx.Response(200, json={"series": {"q0": [{"t": "2026-06-01T12:00:00+00:00", "v": 4e-5}]}})
        if request.url.path.endswith("/parameters"):
            return httpx.Response(200, json={"count": 0, "parameters": []})
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "storage": "db"})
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
