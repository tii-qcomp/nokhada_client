"""The client: batched uploads plus the read endpoints."""

from __future__ import annotations

import atexit
import threading
import weakref
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Optional

from nokhada_client import env
from nokhada_client._http import Http
from nokhada_client._version import __version__
from nokhada_client.batch import Batcher
from nokhada_client.models import IngestSummary, TelemetryPoint, iter_points, points_from_dict, utcnow

TELEMETRY = "/api/v1/telemetry"
EXPERIMENTS = "/api/v1/experiments"


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt is not None else None


def _csv(values: Optional[Iterable[str]]) -> Optional[str]:
    if values is None:
        return None
    return ",".join(values) if not isinstance(values, str) else values


class Client:
    """
    ``Client(base_url, token, qpu_id)``: queue values with ``send``/``send_dict``,
    they are posted in batches; ``flush()`` sends the rest.  Use it as a context
    manager so the last batch goes out when the block ends.

    Every value is stamped with the time it was enqueued unless a ``time_tag`` is
    given, so a batch that has to be re-sent lands at the same instant (the
    server deduplicates on it).
    """

    def __init__(self, base_url: str, token: str, qpu_id: str, *, experiment_id: Optional[str] = None,
                 batch_size: int = 500, flush_interval: float = 5.0, max_queue: int = 50_000,
                 timeout: float = 10.0, max_retries: int = 6, verify=True,
                 on_error: Optional[Callable[[Exception, list[TelemetryPoint]], None]] = None,
                 start: bool = True, transport=None, sleep=None) -> None:
        if not base_url or not token or not qpu_id:
            raise ValueError("base_url, token and qpu_id are required")
        http_kwargs: dict[str, Any] = {"timeout": timeout, "verify": verify, "max_retries": max_retries,
                                       "user_agent": f"nokhada-client/{__version__}", "transport": transport}
        if sleep is not None:
            http_kwargs["sleep"] = sleep
        self.base_url = base_url.rstrip("/")
        self.qpu_id = qpu_id
        self._http = Http(self.base_url, token, **http_kwargs)
        self._experiment_id = experiment_id
        self._exp_lock = threading.Lock()
        self._batcher = Batcher(self._post_batch, batch_size=batch_size, flush_interval=flush_interval,
                                max_queue=max_queue, on_error=on_error)
        self._closed = False
        if start:
            self._batcher.start()
        ref = weakref.ref(self)
        atexit.register(lambda: (lambda c: c and c._atexit())(ref()))

    @classmethod
    def from_env(cls, **kwargs) -> "Client":
        """A client from the ``NOKHADA_*`` variables (see :mod:`nokhada_client.env`).

        ``NOKHADA_URL``, ``NOKHADA_TOKEN`` (or the user's token file), ``NOKHADA_QPU`` and
        ``NOKHADA_VERIFY``; ``kwargs`` override them and go to the constructor (``qpu_id=``
        names the QPU explicitly, ``experiment_id=`` tags the values; without it the values
        carry no experiment unless a connector or ``set_experiment`` supplies one).
        """
        return cls(env.url() or "", env.token() or "", kwargs.pop("qpu_id", None) or env.qpu() or "",
                   verify=kwargs.pop("verify", env.verify()), **kwargs)

    # ── experiment ───────────────────────────────────────────────────────
    @property
    def experiment_id(self) -> Optional[str]:
        return self._experiment_id

    def set_experiment(self, experiment_id: Optional[str]) -> None:
        """Applies to values enqueued from now on; earlier ones keep theirs."""
        with self._exp_lock:
            self._experiment_id = experiment_id

    # ── writing ──────────────────────────────────────────────────────────
    def send(self, parameter_name: str, value: Any, *, element_id: str = "", confidence: Optional[float] = None,
             time_tag: Optional[datetime] = None, element_kind: Optional[str] = None) -> None:
        self.send_many([TelemetryPoint(parameter_name, value, element_id, confidence, time_tag, element_kind)])

    def send_many(self, points: Iterable[Any]) -> None:
        with self._exp_lock:
            exp = self._experiment_id
        now = utcnow()
        for p in iter_points(points):
            if p.time_tag is None:
                p = TelemetryPoint(p.parameter_name, p.value, p.element_id, p.confidence, now, p.element_kind)
            self._batcher.add(p, exp)

    def send_dict(self, data: Mapping[str, Any], *, element_id: Optional[str] = None,
                  time_tag: Optional[datetime] = None) -> int:
        """Nested mapping -> points (``{"q0": {"qoi": {"t1": ...}}}`` or, with *element_id*, one element's dict)."""
        points = points_from_dict(data, element_id=element_id, time_tag=time_tag)
        self.send_many(points)
        return len(points)

    def send_t1_spectroscopy(self, element_id: str, frequency_hz: Iterable[float], t1_s: Iterable[Optional[float]], *,
                             t1_err_s: Optional[Iterable[Optional[float]]] = None,
                             operating_f01_hz: Optional[float] = None, method: Optional[str] = None,
                             time_tag: Optional[datetime] = None) -> None:
        """One qubit's T1-vs-frequency sweep (frequencies in Hz, T1 in seconds, None or NaN for a
        point without a fit), stored as the ``t1_spectroscopy`` measurement record that the
        dashboard's TLS scan analyses.  ``operating_f01_hz`` defaults to the qubit's f01 on the
        dashboard; ``method`` is free text such as ``"flux"`` or ``"ac_stark"``."""
        f = [float(x) for x in frequency_hz]
        t = [None if v is None else float(v) for v in t1_s]
        if len(f) != len(t):
            raise ValueError(f"frequency_hz has {len(f)} points but t1_s has {len(t)}")
        value: dict[str, Any] = {"frequency_hz": f, "t1_s": t}
        if t1_err_s is not None:
            e = [None if v is None else float(v) for v in t1_err_s]
            if len(e) != len(f):
                raise ValueError("t1_err_s must be as long as frequency_hz")
            value["t1_err_s"] = e
        if operating_f01_hz is not None:
            value["operating_f01_hz"] = float(operating_f01_hz)
        if method:
            value["method"] = str(method)
        self.send("t1_spectroscopy", value, element_id=element_id, time_tag=time_tag)

    def _post_batch(self, experiment_id: Optional[str], points: list[TelemetryPoint]) -> dict:
        payload: dict[str, Any] = {"qpu_id": self.qpu_id, "points": [p.to_json() for p in points]}
        if experiment_id:
            payload["experiment_id"] = experiment_id
        return self._http.post_json(f"{TELEMETRY}/", payload) or {}

    def flush(self, timeout: Optional[float] = 30.0) -> IngestSummary:
        """Send everything queued and return what the server did; raises on a fatal error (bad token, ...)."""
        return self._batcher.flush(timeout)

    @property
    def pending(self) -> int:
        return len(self._batcher)

    # ── reading ──────────────────────────────────────────────────────────
    def latest(self, *, elements: Optional[Iterable[str]] = None, parameters: Optional[Iterable[str]] = None,
               as_of: Optional[datetime] = None, nested: bool = False) -> dict:
        return self._http.get_json(f"{TELEMETRY}/{self.qpu_id}/latest", {
            "element": _csv(elements), "parameter": _csv(parameters), "as_of": _iso(as_of),
            "nested": "1" if nested else None})

    def history(self, parameter: str, *, elements: Optional[Iterable[str]] = None, since: Optional[datetime] = None,
                until: Optional[datetime] = None, limit: int = 1000, bucket: Optional[str] = None,
                agg: str = "last", order: str = "asc") -> dict:
        return self._http.get_json(f"{TELEMETRY}/{self.qpu_id}/history", {
            "parameter": parameter, "element": _csv(elements), "since": _iso(since), "until": _iso(until),
            "limit": limit, "bucket": bucket, "agg": agg if bucket else None, "order": order})

    def topology(self) -> dict:
        """The QPU's reference topology: ``{defined, source, revision, qubits, edges, feedlines}``."""
        return self._http.get_json(f"{TELEMETRY}/{self.qpu_id}/topology")

    def parameters(self, *, all_qpus: bool = False) -> dict:
        path = f"{TELEMETRY}/parameters" if all_qpus else f"{TELEMETRY}/{self.qpu_id}/parameters"
        return self._http.get_json(path)

    def ping(self) -> dict:
        return self._http.get_json("/health")

    # ── experiment records (nokhada_records) ─────────────────────────────────
    def register_experiment(self, experiment_id: str, path: str, *, root: Optional[str] = None,
                            summary: Optional[dict] = None) -> dict:
        """Register an experiment record written under the dashboard's records root.

        *path* is the record directory relative to that root (``<qpu>/<YYYYMMDD>/<id>-<slug>``);
        the record's ``manifest.json`` must carry this id and this QPU.  Returns
        ``{created, experiment_id, qpu_id, path}``; registering twice refreshes the entry."""
        body: dict[str, Any] = {"qpu_id": self.qpu_id, "experiment_id": experiment_id, "location": {"path": path}}
        if root:
            body["location"]["root"] = root
        if summary:
            body["summary"] = summary
        return self._http.post_json(f"{EXPERIMENTS}/", body)

    def experiments(self, *, limit: int = 50, before: Optional[datetime] = None, status: Optional[str] = None,
                    element: Optional[str] = None, parameter: Optional[str] = None, q: Optional[str] = None) -> dict:
        """Registered experiment records of the QPU, newest first (``{qpu_id, count, experiments: [...]}``)."""
        return self._http.get_json(f"{EXPERIMENTS}/{self.qpu_id}", {
            "limit": limit, "before": _iso(before), "status": status, "element": element, "parameter": parameter, "q": q})

    def experiment(self, experiment_id: str) -> dict:
        """One record: ``{experiment_id, location, manifest, results, updates, files_url}``."""
        return self._http.get_json(f"{EXPERIMENTS}/{self.qpu_id}/{experiment_id}")

    # ── lifecycle ────────────────────────────────────────────────────────
    def close(self, timeout: Optional[float] = 30.0) -> IngestSummary:
        """Flush what is left, stop the flusher and close the connection pool."""
        if self._closed:
            return IngestSummary()
        try:
            summary = self._batcher.flush(timeout)
        finally:
            self._batcher.stop()
            self._http.close()
            self._closed = True
        return summary

    def _atexit(self) -> None:
        if not self._closed and self.pending:
            try:
                self.close(timeout=2.0)
            except Exception:                 # interpreter shutdown: best effort only
                pass

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
