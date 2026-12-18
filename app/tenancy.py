from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar

# Owner (user id) on whose behalf adapter calls are currently executing. Used by adapter
# callbacks that cannot receive the owner explicitly (e.g. Samsung TV credential persistence).
current_owner_id: ContextVar[str | None] = ContextVar("current_owner_id", default=None)


@contextlib.contextmanager
def owner_context(owner_id: str) -> Iterator[None]:
    token = current_owner_id.set(owner_id)
    try:
        yield
    finally:
        current_owner_id.reset(token)
