"""Per-test ownership of SQLite fixtures for the standalone BetTracker suites."""
import sqlite3
from contextlib import ExitStack, closing
from contextvars import ContextVar
from functools import wraps

_databases = ContextVar("bettracker_test_databases")


def with_databases(test):
    """Close all databases, including those allocated by nested fixture helpers."""
    @wraps(test)
    def run():
        with ExitStack() as stack:
            token = _databases.set(stack)
            try:
                return test()
            finally:
                _databases.reset(token)

    return run


def memory_db(**kwargs):
    return _databases.get().enter_context(closing(sqlite3.connect(":memory:", **kwargs)))
