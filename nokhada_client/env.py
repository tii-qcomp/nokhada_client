"""The ``NOKHADA_*`` environment variables, the one place their names and precedence are defined.

Every Nokhada package (this SDK, ``nokhada_records``, ``scqt_tools``, the lab init scripts)
reads the same variables:

``NOKHADA_URL``         the dashboard, ``http://...`` or ``https://...``
``NOKHADA_TOKEN``       a write-capable personal token (``qpumcp_...``); when unset, the first
                        line of the file ``NOKHADA_TOKEN_FILE`` names, else of
                        ``~/.config/nokhada/token`` or ``~/.nokhada_token`` (the per-user token
                        on a shared JupyterHub, where the spawner forwards no variables)
``NOKHADA_QPU``         the QPU id or name the values belong to
``NOKHADA_VERIFY``      ``0`` / ``false`` disables TLS verification (self-signed lab servers)

Package-specific switches keep the prefix: ``NOKHADA_RECORDS_ROOT`` / ``NOKHADA_RECORDS_TZ`` /
``NOKHADA_RECORDS_CONFIG`` (``nokhada_records``), ``NOKHADA_PUBLISH`` / ``NOKHADA_RECORDS``
(``scqt_tools``), ``NOKHADA_DAT A_DIR`` / ``NOKHADA_CACHE_DIR`` / ``NOKHADA_SETTINGS_FILE`` (the server).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

URL = "NOKHADA_URL"
TOKEN = "NOKHADA_TOKEN"
TOKEN_FILE = "NOKHADA_TOKEN_FILE"
QPU = "NOKHADA_QPU"
VERIFY = "NOKHADA_VERIFY"
TOKEN_FILES = ("~/.config/nokhada/token", "~/.nokhada_token")

_FALSE = {"0", "false", "no", "off"}


def _get(name: str) -> Optional[str]:
    value = os.environ.get(name, "").strip()
    return value or None


def url() -> Optional[str]:
    return _get(URL)


def qpu() -> Optional[str]:
    return _get(QPU)


def verify() -> bool:
    """``False`` only when ``NOKHADA_VERIFY`` says so."""
    return (os.environ.get(VERIFY, "").strip().lower() not in _FALSE)


def token_from_file(files: Optional[tuple[str, ...]] = None) -> tuple[Optional[str], Optional[str]]:
    """The first line of ``$NOKHADA_TOKEN_FILE`` or of the first readable file in ``files``, with its path."""
    for candidate in [os.environ.get(TOKEN_FILE, "").strip(), *(TOKEN_FILES if files is None else files)]:
        if not candidate:
            continue
        path = Path(os.path.expanduser(candidate))
        try:
            lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        except OSError:
            continue
        value = lines[0].strip() if lines else ""
        if value:
            return value, str(path)
    return None, None


def token(files: Optional[tuple[str, ...]] = None) -> Optional[str]:
    """``NOKHADA_TOKEN``, else the token file."""
    return _get(TOKEN) or token_from_file(files)[0]


def configured() -> bool:
    """``NOKHADA_URL`` set and a token available (variable or file)."""
    return url() is not None and token() is not None


__all__ = ["URL", "TOKEN", "TOKEN_FILE", "QPU", "VERIFY", "TOKEN_FILES",
           "url", "qpu", "verify", "token", "token_from_file", "configured"]
