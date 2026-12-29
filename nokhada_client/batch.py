"""Thread-safe batching queue with a background flusher."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Callable, Deque, Optional

from nokhada_client.errors import (AuthError, IncompatibleServer, InvalidPayload, NokhadaError, NotFound,
                                   QueueFull, Unavailable)

FATAL = (AuthError, NotFound, InvalidPayload, IncompatibleServer)
from nokhada_client.models import IngestSummary, TelemetryPoint

logger = logging.getLogger("nokhada_client")

Sender = Callable[[Optional[str], list[TelemetryPoint]], dict]      # (experiment_id, points) -> server response


class Batcher:
    """
    Points are enqueued with the experiment id that was active at the time; the
    flusher sends them in batches of ``batch_size`` (one request per experiment
    id present in a batch) when the batch is full or ``flush_interval`` elapsed.

    Transient failures (``Unavailable``, after the transport's own retries) put
    the batch back at the front of the queue and pause the flusher briefly; fatal
    answers (``AuthError``, ``NotFound``, ``InvalidPayload``) drop the batch,
    record the error and call ``on_error``.  ``flush()`` drains synchronously and
    re-raises the last fatal error so a script notices a bad token.
    """

    def __init__(self, send: Sender, *, batch_size: int = 500, flush_interval: float = 5.0, max_queue: int = 50_000,
                 on_error: Optional[Callable[[Exception, list[TelemetryPoint]], None]] = None,
                 pause_after_failure: float = 2.0) -> None:
        self._send = send
        self.batch_size = max(1, batch_size)
        self.flush_interval = flush_interval
        self.max_queue = max_queue
        self.on_error = on_error
        self.pause_after_failure = pause_after_failure
        self._queue: Deque[tuple[Optional[str], TelemetryPoint]] = deque()
        self._cv = threading.Condition()
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_error: Optional[NokhadaError] = None
        self.dropped = 0

    # ── queue ────────────────────────────────────────────────────────────
    def __len__(self) -> int:
        with self._cv:
            return len(self._queue)

    def add(self, point: TelemetryPoint, experiment_id: Optional[str], *, block: float = 1.0) -> None:
        with self._cv:
            if len(self._queue) >= self.max_queue:
                self._cv.wait_for(lambda: len(self._queue) < self.max_queue, timeout=block)
                if len(self._queue) >= self.max_queue:
                    raise QueueFull(f"{self.max_queue} points waiting and the server is not keeping up")
            self._queue.append((experiment_id, point))
            if len(self._queue) >= self.batch_size:
                self._cv.notify_all()

    def _take(self, limit: int) -> list[tuple[Optional[str], TelemetryPoint]]:
        with self._cv:
            items = [self._queue.popleft() for _ in range(min(limit, len(self._queue)))]
            self._cv.notify_all()
            return items

    def _requeue(self, items: list[tuple[Optional[str], TelemetryPoint]]) -> None:
        with self._cv:
            self._queue.extendleft(reversed(items))

    # ── sending ──────────────────────────────────────────────────────────
    def _send_batch(self, summary: IngestSummary) -> bool:
        """Send one batch; False when nothing was sent or the attempt failed transiently."""
        items = self._take(self.batch_size)
        if not items:
            return False
        groups: dict[Optional[str], list[TelemetryPoint]] = {}
        for exp, point in items:
            groups.setdefault(exp, []).append(point)
        remaining = list(items)
        for exp, points in groups.items():
            try:
                response = self._send(exp, points)
            except Unavailable as exc:
                self.last_error = exc
                summary.errors.append(str(exc))
                self._requeue([it for it in remaining])
                logger.warning("telemetry batch deferred: %s", exc)
                return False
            except FATAL as exc:
                self.last_error = exc
                self.dropped += len(points)
                summary.errors.append(str(exc))
                logger.error("telemetry batch dropped (%d points): %s", len(points), exc)
                if self.on_error:
                    self.on_error(exc, points)
            else:
                summary.add(response or {})
            remaining = [it for it in remaining if it[0] != exp]
        return True

    def flush(self, timeout: Optional[float] = 30.0, *, raise_errors: bool = True) -> IngestSummary:
        """Send everything queued, synchronously; raises the last fatal error when *raise_errors*."""
        summary = IngestSummary()
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._send_lock:
            self.last_error = None
            while len(self):
                if deadline is not None and time.monotonic() > deadline:
                    summary.errors.append("flush timed out")
                    break
                if not self._send_batch(summary):
                    if deadline is not None and time.monotonic() + self.pause_after_failure > deadline:
                        break
                    time.sleep(min(self.pause_after_failure, 0.5))
        if raise_errors and isinstance(self.last_error, FATAL):
            raise self.last_error
        return summary

    # ── background thread ────────────────────────────────────────────────
    def _loop(self) -> None:
        while not self._stop.is_set():
            with self._cv:
                self._cv.wait_for(lambda: self._stop.is_set() or len(self._queue) >= self.batch_size,
                                  timeout=self.flush_interval)
            if self._stop.is_set():
                break
            if len(self):
                with self._send_lock:
                    ok = self._send_batch(IngestSummary())
                if not ok and len(self):
                    self._stop.wait(self.pause_after_failure)

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="nokhada-flusher", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
