"""Shared read-only Graph primitives for local backup commands."""
from __future__ import annotations

import base64
import json
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

from m365ctl.common.graph import GraphClient


def refreshable_token(acquire: Callable[[], str]) -> Callable[[], str]:
    lock = Lock()
    token = ""
    expires = 0.0

    def get() -> str:
        nonlocal token, expires
        with lock:
            if time.time() + 120 >= expires:
                token = acquire()
                try:
                    body = token.split(".")[1]
                    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
                    expires = float(claims["exp"])
                except (IndexError, KeyError, ValueError, TypeError):
                    expires = time.time() + 300
            return token

    return get


def pages(
    graph: GraphClient, endpoint: str, *, params: dict | None = None, headers: dict | None = None,
) -> Iterator[dict[str, Any]]:
    page = graph.get(endpoint, params=params, headers=headers)
    seen: set[str] = set()
    while True:
        if not isinstance(page.get("value"), list):
            raise ValueError("Microsoft Graph did not return a collection")
        yield page
        link = page.get("@odata.nextLink")
        if not link:
            return
        parts = urlsplit(link)
        if (
            parts.scheme != "https" or parts.netloc != "graph.microsoft.com"
            or not parts.path.startswith("/v1.0/") or link in seen
        ):
            raise ValueError("Unexpected Microsoft Graph continuation URL")
        seen.add(link)
        page = graph.get_absolute(link, headers=headers)



@contextmanager
def archive_lock(path: Path) -> Iterator[None]:
    """Allow one writer per local archive."""
    with path.open("a+b") as stream:
        try:
            if sys.platform == "win32":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError("Another process is writing this archive") from error
        yield
