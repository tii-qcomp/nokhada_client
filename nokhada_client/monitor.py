"""
Lab monitor: a small service that runs inside the lab network and tells the
dashboard that the lab is alive and how its electronics are doing.

It only makes outbound requests (``POST /api/v1/status/{qpu}``), so the
dashboard needs no access to the lab network.  Every ``interval`` seconds it
runs its checks and reports, per QPU, a heartbeat plus one line per instrument:
``ok``, ``warning`` or ``fault`` with a short message.  When an instrument is
in fault, or when the monitor itself stops reporting (three missed intervals),
the dashboard sets the fault bit (0x80) of that QPU's status code.

A check is any callable that returns an :class:`Instrument` (or several).  One
generic check ships with the client, :func:`tcp_check` (is ``host:port``
reachable?); anything specific to a lab (firmware versions, temperatures,
clock lock, fridge state) is a function of your own, named in the config::

    # monitor.toml
    name = "lab-b12"
    interval = 60
    qpus = ["qpu186", "qpu187"]            # ids or names; URL and token come from NOKHADA_URL / NOKHADA_TOKEN

    [[check]]
    type = "tcp"
    name = "AWG-1"
    kind = "awg"
    host = "10.0.0.5"
    port = 5025

    [[check]]
    call = "mylab.checks:fridge"           # module:function, called with the keys of `args`
    args = { address = "10.0.0.9" }
    qpus = ["qpu186"]                      # optional: report it only for these QPUs

Run it with ``python -m nokhada_client.monitor --config monitor.toml`` (add
``--once`` for a single report, for example from cron).
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import socket
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Union

from nokhada_client import env
from nokhada_client._version import __version__
from nokhada_client.client import Client
from nokhada_client.errors import NokhadaError

logger = logging.getLogger("nokhada_client.monitor")

STATES = ("ok", "warning", "fault")


@dataclass
class Instrument:
    """One line of a report: the state of one instrument."""
    name: str
    state: str = "ok"                       # 'ok' | 'warning' | 'fault'
    kind: str = ""                          # 'awg', 'digitizer', 'cryostat', 'clock', ...
    message: str = ""
    checked_at: Optional[datetime] = None   # default: when the check returned

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValueError(f"state must be one of {', '.join(STATES)}, not {self.state!r}")
        if not self.name:
            raise ValueError("an instrument needs a name")

    def to_json(self) -> dict[str, Any]:
        at = self.checked_at or datetime.now(timezone.utc)
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return {"name": self.name, "state": self.state, "kind": self.kind, "message": self.message[:500],
                "checked_at": at.isoformat()}


Check = Callable[[], Union[Instrument, Iterable[Instrument], None]]


def tcp_check(name: str, host: str, port: int, *, kind: str = "", timeout: float = 3.0) -> Check:
    """A check that opens a TCP connection to ``host:port``: ``ok`` when it connects, ``fault`` otherwise."""
    def check() -> Instrument:
        try:
            with socket.create_connection((host, int(port)), timeout=timeout):
                return Instrument(name, "ok", kind, f"{host}:{port} reachable")
        except OSError as exc:
            return Instrument(name, "fault", kind, f"no reply on {host}:{port}: {exc}")
    check.__name__ = f"tcp_check[{name}]"
    return check


@dataclass
class _Entry:
    check: Check
    qpus: Optional[frozenset[str]] = None    # None = every QPU of the monitor
    label: str = ""


class LabMonitor:
    """
    ``LabMonitor(clients, checks, name="lab-b12", interval=60)``

    *clients*: one :class:`~nokhada_client.Client` per QPU the lab serves (or a single one).
    *checks*: callables returning :class:`Instrument` objects; add more with :meth:`add_check`,
    optionally limited to some of the QPUs.  ``report_once()`` runs the checks and posts one
    report per QPU; ``start()`` does so every ``interval`` seconds on a background thread and
    ``run_forever()`` on the calling one.  A check that raises is reported as a ``warning`` on an
    instrument named after it, so a broken check never silences the heartbeat.
    """

    def __init__(self, clients: Union[Client, Iterable[Client]], checks: Iterable[Check] = (), *,
                 name: Optional[str] = None, interval: float = 60.0) -> None:
        self.clients: list[Client] = [clients] if hasattr(clients, "report_status") else list(clients)
        if not self.clients:
            raise ValueError("a lab monitor needs at least one client")
        if interval <= 0:
            raise ValueError("interval must be positive")
        self.name = name or socket.gethostname()
        self.interval = float(interval)
        self._entries: list[_Entry] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        for check in checks:
            self.add_check(check)

    def add_check(self, check: Check, *, qpus: Optional[Iterable[str]] = None) -> None:
        """Register a check; with *qpus* its instruments are reported only for those QPU ids."""
        self._entries.append(_Entry(check, frozenset(qpus) if qpus is not None else None,
                                    getattr(check, "__name__", "") or type(check).__name__))

    # ── one round ────────────────────────────────────────────────────────
    def run_checks(self) -> list[tuple[Instrument, Optional[frozenset[str]]]]:
        """Run every check once: ``[(instrument, qpus it applies to or None)]``."""
        out: list[tuple[Instrument, Optional[frozenset[str]]]] = []
        for entry in self._entries:
            try:
                result = entry.check()
            except Exception as exc:  # noqa: BLE001 - a failing check is itself a finding
                logger.warning("check %s failed: %s", entry.label, exc)
                result = Instrument(entry.label or "check", "warning", "check", f"check failed: {exc}")
            if result is None:
                continue
            for item in ([result] if isinstance(result, Instrument) else list(result)):
                out.append((item, entry.qpus))
        return out

    def report_once(self) -> dict[str, Any]:
        """Run the checks and report to every QPU.  Returns ``{qpu_id: status dict or the error raised}``;
        one unreachable QPU does not stop the others."""
        found = self.run_checks()
        results: dict[str, Any] = {}
        for client in self.clients:
            mine = [inst for inst, qpus in found if qpus is None or client.qpu_id in qpus]
            try:
                results[client.qpu_id] = client.report_status(self.name, mine, interval_s=self.interval)
            except NokhadaError as exc:
                logger.warning("report for %s failed: %s", client.qpu_id, exc)
                results[client.qpu_id] = exc
        return results

    # ── loop ─────────────────────────────────────────────────────────────
    def run_forever(self) -> None:
        """Report every ``interval`` seconds until :meth:`stop` (or Ctrl-C)."""
        self._stop.clear()
        while not self._stop.is_set():
            self.report_once()
            self._stop.wait(self.interval)

    def start(self) -> "LabMonitor":
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self.run_forever, name="nokhada-lab-monitor", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout: Optional[float] = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def __enter__(self) -> "LabMonitor":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


# ── configuration file ───────────────────────────────────────────────────────

def _load(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text)
    try:
        import tomllib                                   # Python 3.11+
    except ModuleNotFoundError:                          # pragma: no cover - Python 3.10
        try:
            import tomli as tomllib                      # type: ignore[no-redef]
        except ModuleNotFoundError as exc:
            raise SystemExit("reading a .toml config on Python 3.10 needs 'pip install tomli' "
                             "(or use a .json config)") from exc
    return tomllib.loads(text)


def _resolve(dotted: str) -> Callable[..., Any]:
    module, _, attr = dotted.partition(":")
    if not attr:
        module, _, attr = dotted.rpartition(".")
    if not module or not attr:
        raise ValueError(f"check '{dotted}' must look like 'package.module:function'")
    return getattr(importlib.import_module(module), attr)


def check_from_config(spec: Mapping[str, Any]) -> Check:
    """One ``[[check]]`` table: ``type = "tcp"`` (name, host, port, kind, timeout) or ``call = "mod:func"`` with ``args``."""
    if spec.get("type") == "tcp":
        return tcp_check(spec["name"], spec["host"], spec["port"], kind=spec.get("kind", ""),
                         timeout=float(spec.get("timeout", 3.0)))
    if spec.get("call"):
        func, args = _resolve(spec["call"]), dict(spec.get("args") or {})
        check: Check = lambda: func(**args)              # noqa: E731
        check.__name__ = spec.get("name") or spec["call"]    # type: ignore[attr-defined]
        return check
    raise ValueError("a check needs type = \"tcp\" or call = \"module:function\"")


def from_config(config: Mapping[str, Any], *, client_factory: Optional[Callable[..., Client]] = None) -> LabMonitor:
    """A monitor from a parsed config (see the module docstring).  ``url``, ``token`` / ``token_file``
    and ``verify`` default to the ``NOKHADA_*`` environment; the reporting clients do not start a
    telemetry flusher."""
    qpus: Sequence[str] = config.get("qpus") or ([env.qpu()] if env.qpu() else [])
    if not qpus:
        raise ValueError("the config lists no QPU (qpus = [\"...\"]) and NOKHADA_QPU is not set")
    url = config.get("url") or env.url() or ""
    token = config.get("token") or ""
    if not token and config.get("token_file"):
        token = Path(config["token_file"]).expanduser().read_text(encoding="utf-8").splitlines()[0].strip()
    token = token or env.token() or ""
    make = client_factory or Client
    clients = [make(url, token, q, verify=config.get("verify", env.verify()), start=False) for q in qpus]
    monitor = LabMonitor(clients, name=config.get("name"), interval=float(config.get("interval", 60)))
    for spec in config.get("check") or []:
        monitor.add_check(check_from_config(spec), qpus=spec.get("qpus"))
    return monitor


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nokhada_client.monitor",
                                     description="Report a heartbeat and the state of the lab electronics to nokhada.")
    parser.add_argument("--config", required=True, help="monitor.toml or monitor.json")
    parser.add_argument("--once", action="store_true", help="report once and exit (non-zero if a report failed)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    monitor = from_config(_load(Path(args.config)))
    logger.info("lab monitor '%s' (nokhada-client %s): %d QPU(s), %d check(s), every %g s", monitor.name,
                __version__, len(monitor.clients), len(monitor._entries), monitor.interval)
    if args.once:
        results = monitor.report_once()
        for qpu, res in results.items():
            print(f"{qpu}: {res if isinstance(res, Exception) else res.get('status_hex', 'ok')}")
        return 1 if any(isinstance(r, Exception) for r in results.values()) else 0
    try:
        monitor.run_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
