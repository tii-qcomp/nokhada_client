"""Status calls of the client and the lab monitor."""

from __future__ import annotations

import json
import socket

import httpx
import pytest

from nokhada_client import Client
from nokhada_client.monitor import Instrument, LabMonitor, check_from_config, from_config, main, tcp_check

TOKEN = "qpumcp_abcdef123456_" + "s" * 32


def _status_posts(server):
    return [r for r in server.requests if r["method"] == "POST" and r["path"].startswith("/api/v1/status/")]


def _client(server, qpu="abc"):
    return Client("http://dashboard.test", TOKEN, qpu, start=False, transport=httpx.MockTransport(server.handler),
                  sleep=lambda s: None, max_retries=1)


# ── client ───────────────────────────────────────────────────────────────────

def test_calibration_started_and_finished(client, server):
    client.calibration_started()
    client.calibration_finished()
    client.calibration_finished(ok=False)
    assert [r["body"] for r in _status_posts(server)] == [
        {"calibration": "in_progress"}, {"calibration": "ok"}, {"calibration": "failed"}]
    assert _status_posts(server)[0]["path"] == "/api/v1/status/abc"


def test_report_status_sends_heartbeat_and_instruments(client, server):
    out = client.report_status("lab-1", [Instrument("AWG-1", "fault", "awg", "no reply"),
                                         {"name": "fridge", "state": "ok"}], interval_s=30)
    body = _status_posts(server)[0]["body"]
    assert body["monitor"] == "lab-1" and body["interval_s"] == 30.0 and body["version"]
    assert [(i["name"], i["state"]) for i in body["instruments"]] == [("AWG-1", "fault"), ("fridge", "ok")]
    assert body["instruments"][0]["checked_at"].endswith("+00:00")
    assert out["status_hex"] == "0x81"


def test_heartbeat_alone_sends_no_instrument_list(client, server):
    client.report_status("lab-1")
    assert "instruments" not in _status_posts(server)[0]["body"]


def test_status_reads(client, server):
    assert client.status()["status_code"] == 0x01


def test_instrument_rejects_unknown_state():
    with pytest.raises(ValueError):
        Instrument("AWG-1", "broken")


# ── checks ───────────────────────────────────────────────────────────────────

def test_tcp_check_ok_and_fault():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        assert tcp_check("AWG-1", "127.0.0.1", port, kind="awg")().state == "ok"
    down = tcp_check("AWG-1", "127.0.0.1", port, timeout=0.5)()       # the listener is closed now
    assert down.state == "fault" and "no reply" in down.message


def test_failing_check_becomes_a_warning_and_the_heartbeat_still_goes(server):
    def broken():
        raise RuntimeError("driver not installed")
    monitor = LabMonitor(_client(server), [broken, lambda: Instrument("clock", "ok")], name="lab-1", interval=10)
    monitor.report_once()
    sent = _status_posts(server)[0]["body"]["instruments"]
    assert [(i["name"], i["state"]) for i in sent] == [("broken", "warning"), ("clock", "ok")]
    assert "driver not installed" in sent[0]["message"]


def test_check_may_return_several_instruments_or_none(server):
    monitor = LabMonitor(_client(server), [lambda: [Instrument("a"), Instrument("b", "warning")], lambda: None],
                         name="lab-1")
    monitor.report_once()
    assert [i["name"] for i in _status_posts(server)[0]["body"]["instruments"]] == ["a", "b"]


# ── monitor ──────────────────────────────────────────────────────────────────

def test_one_report_per_qpu_with_per_qpu_checks(server):
    monitor = LabMonitor([_client(server, "abc"), _client(server, "def")], name="lab-1", interval=45)
    monitor.add_check(lambda: Instrument("clock"))
    monitor.add_check(lambda: Instrument("fridge-2", "fault"), qpus=["def"])
    results = monitor.report_once()
    posts = {r["path"].rsplit("/", 1)[-1]: r["body"] for r in _status_posts(server)}
    assert set(results) == set(posts) == {"abc", "def"}
    assert [i["name"] for i in posts["abc"]["instruments"]] == ["clock"]
    assert [i["name"] for i in posts["def"]["instruments"]] == ["clock", "fridge-2"]
    assert posts["abc"]["monitor"] == "lab-1" and posts["abc"]["interval_s"] == 45.0


def test_one_unreachable_qpu_does_not_stop_the_others(server):
    def handler(request):
        if request.url.path == "/api/v1/status/abc":
            return httpx.Response(409, json={"detail": "archived"})
        return server.handler(request)
    make = lambda q: Client("http://dashboard.test", TOKEN, q, start=False,           # noqa: E731
                            transport=httpx.MockTransport(handler), sleep=lambda s: None, max_retries=1)
    results = LabMonitor([make("abc"), make("def")], name="lab-1").report_once()
    assert isinstance(results["abc"], Exception)
    assert results["def"]["status_code"] == 0x01


def test_background_loop_reports_and_stops(server):
    monitor = LabMonitor(_client(server), [lambda: Instrument("clock")], name="lab-1", interval=0.02)
    with monitor:
        for _ in range(200):
            if len(_status_posts(server)) >= 2:
                break
            monitor._stop.wait(0.01)
    assert len(_status_posts(server)) >= 2
    assert monitor._thread is None


# ── configuration ────────────────────────────────────────────────────────────

def fridge(address: str) -> Instrument:
    return Instrument("fridge", "warning", "cryostat", f"{address}: mixing chamber at 18 mK")


def test_check_from_config_call_and_tcp():
    inst = check_from_config({"call": "tests.test_monitor:fridge", "args": {"address": "10.0.0.9"}})()
    assert inst.state == "warning" and inst.message.startswith("10.0.0.9")
    assert check_from_config({"type": "tcp", "name": "AWG-1", "host": "127.0.0.1", "port": 1}).__name__ == "tcp_check[AWG-1]"
    with pytest.raises(ValueError):
        check_from_config({"name": "nothing"})


def test_from_config_builds_clients_and_checks(server):
    made = []

    def factory(url, token, qpu, **kwargs):
        made.append((url, token, qpu, kwargs))
        return _client(server, qpu)

    monitor = from_config({"name": "lab-b12", "interval": 30, "url": "http://dashboard.test", "token": TOKEN,
                           "qpus": ["abc", "def"],
                           "check": [{"call": "tests.test_monitor:fridge", "args": {"address": "x"}, "qpus": ["abc"]}]},
                          client_factory=factory)
    assert [m[2] for m in made] == ["abc", "def"] and made[0][3]["start"] is False
    assert monitor.name == "lab-b12" and monitor.interval == 30.0
    monitor.report_once()
    posts = {r["path"].rsplit("/", 1)[-1]: r["body"] for r in _status_posts(server)}
    assert len(posts["abc"]["instruments"]) == 1 and posts["def"]["instruments"] == []


def test_from_config_needs_a_qpu(monkeypatch):
    monkeypatch.delenv("NOKHADA_QPU", raising=False)
    with pytest.raises(ValueError):
        from_config({"url": "http://dashboard.test", "token": TOKEN})


def test_cli_once(tmp_path, server, monkeypatch, capsys):
    config = tmp_path / "monitor.json"
    config.write_text(json.dumps({"name": "lab-1", "url": "http://dashboard.test", "token": TOKEN, "qpus": ["abc"]}))
    import nokhada_client.monitor as mod
    monkeypatch.setattr(mod, "Client", lambda url, token, qpu, **kw: _client(server, qpu))
    assert main(["--config", str(config), "--once"]) == 0
    assert "abc: 0x01" in capsys.readouterr().out
    assert _status_posts(server)[0]["body"]["monitor"] == "lab-1"
