"""Connector base class: snapshot a framework's calibration state, send only what changed."""

from __future__ import annotations

from typing import Any, Callable, Mapping, Optional, Union

from cal_dashboard_client.client import Client
from cal_dashboard_client.models import IngestSummary, TelemetryPoint, clean_value, flatten

State = dict[tuple[str, str], Any]            # (element_id, parameter_name) -> value


class Connector:
    """
    Subclasses implement ``snapshot()``.  ``mark()`` records a baseline; ``flush()``
    sends the difference between the baseline and a fresh snapshot, then makes the
    fresh snapshot the new baseline.  As a context manager: baseline on enter,
    flush on exit.  ``experiment_id`` may be a string or a callable evaluated at
    flush time (e.g. the current dataset id).
    """

    def __init__(self, client: Client, *, experiment_id: Union[str, Callable[[], Optional[str]], None] = None) -> None:
        self.client = client
        self._experiment = experiment_id
        self._baseline: Optional[State] = None

    # ── to implement ─────────────────────────────────────────────────────
    def snapshot(self) -> State:
        raise NotImplementedError

    # ── helpers ──────────────────────────────────────────────────────────
    @staticmethod
    def flatten(nested: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
        return flatten(nested, prefix)

    def current_experiment(self) -> Optional[str]:
        exp = self._experiment
        if callable(exp):
            try:
                exp = exp()
            except Exception:
                exp = None
        return exp or self.client.experiment_id

    @staticmethod
    def diff(before: Optional[State], after: State) -> list[TelemetryPoint]:
        """Points for every key that is new or whose (cleaned) value differs."""
        before = before or {}
        out: list[TelemetryPoint] = []
        for key, value in after.items():
            new = clean_value(value)
            if key in before and clean_value(before[key]) == new:
                continue
            element, name = key
            out.append(TelemetryPoint(name, new, element))
        return out

    # ── protocol ─────────────────────────────────────────────────────────
    def mark(self) -> None:
        self._baseline = self.snapshot()

    def pending_points(self) -> list[TelemetryPoint]:
        return self.diff(self._baseline, self.snapshot())

    def flush(self) -> IngestSummary:
        after = self.snapshot()
        points = self.diff(self._baseline, after)
        self._baseline = after
        exp = self.current_experiment()
        if exp is not None:
            self.client.set_experiment(exp)
        if points:
            self.client.send_many(points)
        return self.client.flush()

    def __enter__(self) -> "Connector":
        self.mark()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.flush()


class DictConnector(Connector):
    """A connector over any callable that returns ``{element_id: nested dict}`` (chip-level scalars allowed)."""

    def __init__(self, client: Client, getter: Callable[[], Mapping[str, Any]], **kw) -> None:
        super().__init__(client, **kw)
        self._getter = getter

    def snapshot(self) -> State:
        state: State = {}
        for element, body in self._getter().items():
            if isinstance(body, Mapping):
                for name, value in flatten(body).items():
                    state[(str(element), name)] = value
            else:
                state[("", str(element))] = body
        return state
