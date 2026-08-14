"""Single process-wide lock for shared mutable webserver state.

``@exclusive`` only marks a route callback. ``ExclusivePlugin`` takes the lock
around the fully-wrapped callback so ``bottle-sqlite`` can still see ``dbcon``
on the original function signature.
"""

from __future__ import annotations

import threading
from typing import Callable, TypeVar

F = TypeVar("F", bound=Callable)

STATE_LOCK = threading.RLock()
_MARK = "_x6100_exclusive"


def exclusive(fn: F) -> F:
    """Mark a handler so ExclusivePlugin serializes it under STATE_LOCK."""
    setattr(fn, _MARK, True)
    return fn


class ExclusivePlugin:
    """Bottle plugin: hold STATE_LOCK for callbacks marked with @exclusive."""

    name = "exclusive"
    api = 2

    def apply(self, callback, route):
        if not getattr(route.callback, _MARK, False):
            return callback

        def wrapper(*args, **kwargs):
            with STATE_LOCK:
                return callback(*args, **kwargs)

        return wrapper
