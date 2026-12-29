"""Data types and value helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional


def clean_value(value: Any) -> Any:
    """JSON-safe form of a value: NaN/Inf -> None, numpy scalars/arrays -> Python, tuples -> lists."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    item = getattr(value, "item", None)                    # numpy scalar
    if callable(item) and not hasattr(value, "__len__"):
        try:
            return clean_value(item())
        except (TypeError, ValueError):
            pass
    tolist = getattr(value, "tolist", None)                # numpy array
    if callable(tolist):
        try:
            return clean_value(tolist())
        except (TypeError, ValueError):
            pass
    if isinstance(value, Mapping):
        return {str(k): clean_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [clean_value(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def flatten(nested: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    """``{"qoi": {"t1": 1}}`` -> ``{"qoi.t1": 1}`` (empty mappings vanish)."""
    out: dict[str, Any] = {}
    for key, value in nested.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, Mapping):
            out.update(flatten(value, path))
        else:
            out[path] = value
    return out


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class TelemetryPoint:
    parameter_name: str
    value: Any
    element_id: str = ""                      # 'q0', 'q1_q0'; '' = chip level
    confidence: Optional[float] = None
    time_tag: Optional[datetime] = None       # stamped at enqueue time when None
    element_kind: Optional[str] = None        # qubit | edge | feedline | chip (only for a new element)

    def to_json(self) -> dict:
        d: dict[str, Any] = {"parameter_name": self.parameter_name, "value": clean_value(self.value)}
        if self.element_id:
            d["element_id"] = self.element_id
        if self.confidence is not None:
            d["confidence"] = float(self.confidence)
        if self.time_tag is not None:
            tt = self.time_tag if self.time_tag.tzinfo else self.time_tag.replace(tzinfo=timezone.utc)
            d["time_tag"] = tt.isoformat()
        if self.element_kind:
            d["element_kind"] = self.element_kind
        return d


def points_from_dict(data: Mapping[str, Any], *, element_id: Optional[str] = None,
                     time_tag: Optional[datetime] = None) -> list[TelemetryPoint]:
    """
    Points from a nested mapping.  With *element_id* the whole mapping belongs to that
    element; without it the top-level keys are element ids (``{"q0": {"qoi": {...}}}``) and
    non-mapping top-level values are chip-level parameters.
    """
    points: list[TelemetryPoint] = []
    if element_id is not None:
        for name, value in flatten(data).items():
            points.append(TelemetryPoint(name, value, element_id, time_tag=time_tag))
        return points
    for key, value in data.items():
        if isinstance(value, Mapping):
            for name, v in flatten(value).items():
                points.append(TelemetryPoint(name, v, str(key), time_tag=time_tag))
        else:
            points.append(TelemetryPoint(str(key), value, "", time_tag=time_tag))
    return points


@dataclass
class IngestSummary:
    """What a flush achieved, accumulated over every batch it sent."""
    batches: int = 0
    points: int = 0
    changed: int = 0
    unchanged: int = 0
    updates: list[str] = field(default_factory=list)          # ids of the server-side updates the batches joined
    new_parameters: list[str] = field(default_factory=list)
    elements_created: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def add(self, response: Mapping[str, Any]) -> None:
        self.batches += 1
        self.points += int(response.get("accepted", 0))
        self.changed += int(response.get("changed", 0))
        self.unchanged += int(response.get("unchanged", 0))
        update = response.get("update")
        if update and update not in self.updates:
            self.updates.append(update)
        for key, target in (("new_parameters", self.new_parameters), ("elements_created", self.elements_created)):
            for item in response.get(key) or []:
                if item not in target:
                    target.append(item)

    def merge(self, other: "IngestSummary") -> None:
        self.batches += other.batches
        self.points += other.points
        self.changed += other.changed
        self.unchanged += other.unchanged
        for s in other.updates:
            if s not in self.updates:
                self.updates.append(s)
        for p in other.new_parameters:
            if p not in self.new_parameters:
                self.new_parameters.append(p)
        for e in other.elements_created:
            if e not in self.elements_created:
                self.elements_created.append(e)
        self.errors.extend(other.errors)


def iter_points(items: Iterable[Any]) -> Iterable[TelemetryPoint]:
    for item in items:
        if isinstance(item, TelemetryPoint):
            yield item
        elif isinstance(item, Mapping):
            yield TelemetryPoint(**item)
        else:
            raise TypeError(f"not a TelemetryPoint: {item!r}")
