"""HTTP transport: one pooled httpx client, bearer auth, typed errors, retry with back-off."""

from __future__ import annotations

import random
import time
from typing import Any, Callable, Optional

import httpx

from nokhada_client.errors import AuthError, InvalidPayload, NotFound, Unavailable

RETRY_STATUSES = {429, 500, 502, 503, 504}


class Http:
    def __init__(self, base_url: str, token: str, *, timeout: float = 10.0, verify=True, max_retries: int = 6,
                 backoff_base: float = 0.5, backoff_max: float = 30.0, user_agent: str = "nokhada-client",
                 transport: Optional[httpx.BaseTransport] = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self._sleep = sleep
        self.attempts = 0                                   # total HTTP attempts (tests / diagnostics)
        options: dict = {}
        if hasattr(httpx, "Limits"):   # Juice OS sets up a pre-release of httpx that removes Limits entirely                     # removed in the httpx 1.0 pre-releases
            options["limits"] = httpx.Limits(max_connections=4, max_keepalive_connections=2)
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"), timeout=timeout, verify=verify, transport=transport,
            headers={"Authorization": f"Bearer {token}", "User-Agent": user_agent, "Accept": "application/json"},
            **options,
        )

    def close(self) -> None:
        self._client.close()

    # ── requests ─────────────────────────────────────────────────────────
    def _raise_for(self, r: httpx.Response) -> None:
        try:
            body = r.json()
        except ValueError:
            body = r.text
        detail = body.get("detail", body) if isinstance(body, dict) else body
        message = f"{r.status_code}: {detail}"
        if r.status_code in (401, 403):
            raise AuthError(message, r.status_code, detail)
        if r.status_code == 404:
            raise NotFound(message, r.status_code, detail)
        if r.status_code in (400, 422):
            raise InvalidPayload(message, r.status_code, detail)
        raise Unavailable(message, r.status_code, detail)

    def request(self, method: str, path: str, *, json: Any = None, params: Optional[dict] = None) -> Any:
        """Send with retries on connection errors and 5xx/429; typed errors otherwise."""
        last: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            self.attempts += 1
            try:
                r = self._client.request(method, path, json=json, params=params)
            except httpx.HTTPError as exc:
                last = Unavailable(f"connection failed: {exc}", 0, str(exc))
            else:
                if r.status_code in RETRY_STATUSES:
                    retry_after = r.headers.get("Retry-After")
                    last = Unavailable(f"{r.status_code}: {r.text[:200]}", r.status_code, r.text[:200])
                    if retry_after and retry_after.isdigit() and attempt < self.max_retries:
                        self._sleep(min(float(retry_after), self.backoff_max))
                        continue
                elif r.is_success:
                    return r.json() if r.content else None
                else:
                    self._raise_for(r)
            if attempt < self.max_retries:
                delay = min(self.backoff_base * (2 ** attempt), self.backoff_max)
                self._sleep(delay * (0.5 + random.random() / 2))
        assert last is not None
        raise last

    def post_json(self, path: str, payload: Any) -> Any:
        return self.request("POST", path, json=payload)

    def get_json(self, path: str, params: Optional[dict] = None) -> Any:
        return self.request("GET", path, params={k: v for k, v in (params or {}).items() if v is not None})
