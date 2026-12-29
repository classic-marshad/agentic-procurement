"""Write-flag lookup with a thread-local override.

The dashboard process job authorizes one phase at a time (posting, preview or
send) for its own thread only. Other requests keep seeing the .env values.
"""
import os
import threading
from contextlib import contextmanager

_local = threading.local()


def get(name, default=None):
    values = getattr(_local, 'values', None)
    if values and name in values:
        return values[name]
    return os.getenv(name, default)


@contextmanager
def override(values):
    previous = getattr(_local, 'values', None)
    _local.values = {**(previous or {}), **values}
    try:
        yield
    finally:
        _local.values = previous
