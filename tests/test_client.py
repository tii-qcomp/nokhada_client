import math
from datetime import datetime, timezone

import httpx
import pytest

from nokhada_client import (AuthError, Client, IncompatibleServer, InvalidPayload, NotFound, QueueFull,
                            TelemetryPoint, Unavailable)
from nokhada_client.models import clean_value, flatten, points_from_dict


def test_send_batches_and_stamps_time(client, server):
    client.send("t1", 4.2e-5, element_id="q0", confidence=0.9)
    client.send("qoi.t2", 3e-5, element_id="q1")
    client.send("cfg_sched_repetitions", 1000)                 # chip level
    assert client.pending == 3
    summary = client.flush()
    posts = server.posts()
    assert len(posts) == 2 and [len(p["points"]) for p in posts] == [2, 1]      # batch_size = 2
    first = posts[0]["points"][0]
    assert first["parameter_name"] == "t1" and first["element_id"] == "q0" and first["confidence"] == 0.9
    assert first["time_tag"].endswith("+00:00")
    assert "element_id" not in posts[1]["points"][0]
    assert posts[0]["qpu_id"] == "abc" and "experiment_id" not in posts[0]
    assert server.requests[0]["auth"].startswith("Bearer qpumcp_")
    assert summary.batches == 2 and summary.points == 3 and summary.changed == 3 and summary.updates == [server.update]
    assert client.pending == 0


def test_experiment_id_groups_batches(client, server):
    client.set_experiment("exp-A")
    client.send("t1", 1, element_id="q0")
    client.set_experiment("exp-B")
    client.send("t1", 2, element_id="q0")
    client.flush()
    assert [p.get("experiment_id") for p in server.posts()] == ["exp-A", "exp-B"]


def test_send_dict_and_cleaning(client, server):
    n = client.send_dict({"q0": {"qoi": {"t1": float("nan"), "t2": (1, 2)}}, "name": "chip"})
    assert n == 3
    client.flush()
    pts = {(p.get("element_id", ""), p["parameter_name"]): p["value"] for post in server.posts() for p in post["points"]}
    assert pts[("q0", "qoi.t1")] is None and pts[("q0", "qoi.t2")] == [1, 2] and pts[("", "name")] == "chip"
    assert clean_value(float("inf")) is None and clean_value({"a": (1,)}) == {"a": [1]}
    assert flatten({"a": {"b": {"c": 1}}, "d": 2}) == {"a.b.c": 1, "d": 2}
    one = points_from_dict({"qoi": {"t1": 1}}, element_id="q3")
    assert one == [TelemetryPoint("qoi.t1", 1, "q3")]


def test_explicit_time_tag_is_kept(client, server):
    t = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
    client.send("t1", 1, element_id="q0", time_tag=t)
    client.flush()
    assert server.posts()[0]["points"][0]["time_tag"] == "2026-06-01T12:00:00+00:00"


def test_transient_failures_are_retried(client, server):
    server.fail_with = [503, 429]
    client.send("t1", 1, element_id="q0")
    summary = client.flush()
    assert summary.changed == 1 and not summary.errors
    assert len(_telemetry_posts(server)) == 3                        # 503, 429, then 200


def test_fatal_errors_drop_the_batch_and_raise(client, server):
    seen = []
    client._batcher.on_error = lambda exc, pts: seen.append((type(exc).__name__, len(pts)))
    server.fail_with = [401]
    client.send("t1", 1, element_id="q0")
    with pytest.raises(AuthError):
        client.flush()
    assert seen == [("AuthError", 1)] and client.pending == 0
    server.fail_with = [422]
    client.send("t1", 1, element_id="q0")
    with pytest.raises(InvalidPayload):
        client.flush()
    server.fail_with = [404]
    client.send("t1", 1, element_id="q0")
    with pytest.raises(NotFound):
        client.flush()


def test_unavailable_after_retries_keeps_points_queued(client, server):
    server.fail_with = [500, 500, 500, 500, 500]                       # more than max_retries (3)
    client.send("t1", 1, element_id="q0")
    summary = client.flush(timeout=0.5)
    assert summary.errors and client.pending == 1


def test_queue_full(server):
    c = Client("http://dashboard.test", "tok", "abc", max_queue=2, start=False,
               transport=httpx.MockTransport(server.handler))
    c.send("a", 1)
    c.send("b", 2)
    with pytest.raises(QueueFull):
        c._batcher.add(TelemetryPoint("c", 3), None, block=0.05)
    c.close()


def test_reads(client, server):
    assert client.latest(elements=["q0"], parameters=["t1", "t2"])["count"] == 1
    q = server.requests[-1]["query"]
    assert q == {"element": "q0", "parameter": "t1,t2"}
    client.history("t1", elements=["q0"], bucket="1h", agg="max", since=datetime(2026, 1, 1, tzinfo=timezone.utc))
    q = server.requests[-1]["query"]
    assert q["bucket"] == "1h" and q["agg"] == "max" and q["since"].startswith("2026-01-01")
    assert client.parameters()["count"] == 0 and client.ping()["status"] == "ok"
    assert server.requests[-2]["path"] == "/api/v1/telemetry/abc/parameters"


def test_context_manager_flushes_on_exit(server):
    with Client("http://dashboard.test", "tok", "abc", start=False, transport=httpx.MockTransport(server.handler)) as c:
        c.send("t1", 1, element_id="q0")
    assert len(server.posts()) == 1


def test_from_env(monkeypatch, server):
    monkeypatch.setenv("NOKHADA_URL", "http://dashboard.test")
    monkeypatch.setenv("NOKHADA_TOKEN", "tok")
    monkeypatch.setenv("NOKHADA_QPU", "abc")
    monkeypatch.delenv("NOKHADA_EXPERIMENT", raising=False)                  # no longer read
    c = Client.from_env(start=False, transport=httpx.MockTransport(server.handler))
    assert c.qpu_id == "abc" and c.experiment_id is None
    c.close()
    c = Client.from_env(experiment_id="exp-arg", start=False, transport=httpx.MockTransport(server.handler))
    assert c.experiment_id == "exp-arg"
    c.close()
    with pytest.raises(ValueError):
        Client("", "tok", "abc")


def test_env_token_file_and_verify(monkeypatch, tmp_path, server):
    from nokhada_client import env

    monkeypatch.setenv("NOKHADA_URL", "http://dashboard.test")
    monkeypatch.setenv("NOKHADA_QPU", "abc")
    monkeypatch.delenv("NOKHADA_TOKEN", raising=False)
    monkeypatch.delenv("NOKHADA_TOKEN_FILE", raising=False)
    monkeypatch.setattr(env, "TOKEN_FILES", (str(tmp_path / "missing"),))
    assert env.token() is None and not env.configured()
    token_file = tmp_path / "token"
    token_file.write_text("qpumcp_from_file\nignored\n")
    monkeypatch.setenv("NOKHADA_TOKEN_FILE", str(token_file))
    assert env.token() == "qpumcp_from_file" and env.token_from_file()[1] == str(token_file) and env.configured()
    monkeypatch.delenv("NOKHADA_TOKEN_FILE")
    monkeypatch.setattr(env, "TOKEN_FILES", (str(token_file),))
    assert env.token() == "qpumcp_from_file"
    monkeypatch.setenv("NOKHADA_TOKEN", "qpumcp_from_env")                  # the variable wins
    assert env.token() == "qpumcp_from_env"
    assert env.verify() is True
    monkeypatch.setenv("NOKHADA_VERIFY", "0")
    assert env.verify() is False
    c = Client.from_env(start=False, transport=httpx.MockTransport(server.handler))
    assert c._http._client._transport is not None                            # built; verify went to httpx
    c.close()
    c = Client.from_env(qpu_id="other", start=False, transport=httpx.MockTransport(server.handler))
    assert c.qpu_id == "other"
    c.close()


def test_send_t1_spectroscopy(client, server):
    client.send_t1_spectroscopy("q3", [5.0e9, 5.1e9, 5.2e9], [4e-5, float("nan"), None], operating_f01_hz=5.1e9,
                                method="flux")
    client.flush()
    pt = server.posts()[0]["points"][0]
    assert pt["parameter_name"] == "t1_spectroscopy" and pt["element_id"] == "q3"
    assert pt["value"] == {"frequency_hz": [5.0e9, 5.1e9, 5.2e9], "t1_s": [4e-5, None, None],
                           "operating_f01_hz": 5.1e9, "method": "flux"}
    with pytest.raises(ValueError, match="but t1_s has 1"):
        client.send_t1_spectroscopy("q3", [5.0e9, 5.1e9], [4e-5])


def test_experiment_records(client, server):
    r = client.register_experiment("20260601-120000-000-abc123", "abc/20260601/20260601-120000-000-abc123-t1",
                                   root=r"\\nas\05_records", summary={"note": "x"})
    assert r["created"] is True and r["path"] == "abc/20260601/20260601-120000-000-abc123-t1"
    req = server.requests[-1]
    assert req["path"] == "/api/v1/experiments/" and req["body"]["qpu_id"] == "abc"
    assert req["body"]["location"] == {"path": "abc/20260601/20260601-120000-000-abc123-t1", "root": r"\\nas\05_records"}
    assert req["body"]["summary"] == {"note": "x"} and req["auth"].startswith("Bearer ")
    assert client.experiments(element="q0", limit=5)["count"] == 1
    assert server.requests[-1]["query"] == {"limit": "5", "element": "q0"}
    assert client.experiment("20260601-120000-000-abc123")["manifest"]["name"] == "T1"
    assert server.requests[-1]["path"] == "/api/v1/experiments/abc/20260601-120000-000-abc123"


def _telemetry_posts(server):
    return [r for r in server.requests if r["method"] == "POST"]


def test_version_check_runs_once_and_passes(client, server):
    client.send("t1", 1, element_id="q0")
    client.flush()
    client.latest()
    assert [r["path"] for r in server.requests].count("/health") == 1


def test_older_server_is_refused_before_anything_is_sent(client, server):
    server.health = {"status": "ok", "version": "0.1.3", "storage": "db"}          # no api_version
    client.send("t1", 1, element_id="q0")
    with pytest.raises(IncompatibleServer, match="upgrade the dashboard"):
        client.flush()
    assert not _telemetry_posts(server)
    with pytest.raises(IncompatibleServer):
        client.latest()
    assert [r["path"] for r in server.requests].count("/health") == 1              # the verdict is cached


def test_newer_api_and_min_client_are_refused(client, server):
    server.health = {"status": "ok", "version": "9.0.0", "api_version": 2, "min_client": "0.2.0"}
    with pytest.raises(IncompatibleServer, match="upgrade nokhada-client"):
        client.topology()


def test_min_client_is_enforced(server):
    import httpx
    from nokhada_client import Client
    server.health = {"status": "ok", "version": "1.0.0", "api_version": 1, "min_client": "99.0.0"}
    c = Client("http://dashboard.test", "tok", "abc", start=False, transport=httpx.MockTransport(server.handler))
    with pytest.raises(IncompatibleServer, match=">= 99.0.0"):
        c.topology()
    c.close()
