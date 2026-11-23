"""Scoped environment changes shared by tests."""

from collections.abc import Iterator
from contextlib import contextmanager
import os


@contextmanager
def temporary_env(key: str, value: str) -> Iterator[None]:
    """Set one variable for the scope and restore its previous state."""
    previous = os.environ.get(key)
    os.environ[key] = value
    try:
        yield
    finally:
        # Restoring the whole environment can drop empty inherited values on Windows.
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous
