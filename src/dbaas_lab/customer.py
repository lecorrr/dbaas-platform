"""A customer's program: writes without a pause, and notes for every write what the database said about it.

It runs in a pod of the customer. Its output is the evidence of a drill: what is confirmed there has to be in the
database afterwards, whatever happened meanwhile.

    URI=postgresql://... python -m dbaas_lab.customer postgresql RUN
"""

import itertools
import json
import os
import secrets
import signal
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Protocol

import psycopg
import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

# Two servers have it.
CONFIRMED = "confirmed"
# One server has it. Only Redis says this.
OK = "ok"
# An error, or no answer. The write may be there or not.
FAILED = "failed"

_PAUSE_SECONDS = 0.05
# A server that is gone does not say so. Without these a program waits for it for many minutes.
_TIMEOUT_SECONDS = 2


class Store(Protocol):
    def write(self, run: str, key: str) -> str: ...

    def disconnect(self) -> None: ...


class Postgres:
    def __init__(self, uri: str) -> None:
        self._uri = uri
        self._connection: psycopg.Connection[tuple[Any, ...]] | None = None

    def write(self, run: str, key: str) -> str:
        """The answer to the commit is the confirmation: the primary does not give it before a second server has it."""
        with _time_limit():
            self._connected().execute("INSERT INTO writes (run, key) VALUES (%s, %s)", [run, key])
        return CONFIRMED

    def disconnect(self) -> None:
        if self._connection:
            self._connection.close()
        self._connection = None

    def _connected(self) -> psycopg.Connection[tuple[Any, ...]]:
        if self._connection is None:
            self._connection = psycopg.connect(
                self._uri,
                autocommit=True,
                connect_timeout=_TIMEOUT_SECONDS,
                # For a write that never arrived, and for an answer that never comes.
                tcp_user_timeout=_TIMEOUT_SECONDS * 1000,
                keepalives_idle=1,
                keepalives_interval=1,
                keepalives_count=_TIMEOUT_SECONDS,
            )
            self._connection.execute("CREATE TABLE IF NOT EXISTS writes (run text, key text, PRIMARY KEY (run, key))")
        return self._connection


class Redis:
    def __init__(self, uri: str) -> None:
        self._uri = uri
        self._client: redis.Redis | None = None

    def write(self, run: str, key: str) -> str:
        client = self._connected()
        client.set(f"{run}:{key}", "written")
        try:
            return CONFIRMED if client.wait(1, 1000) else OK
        except redis.RedisError:
            self.disconnect()
            return OK

    def disconnect(self) -> None:
        if self._client:
            self._client.close()
        self._client = None

    def _connected(self) -> redis.Redis:
        if self._client is None:
            self._client = redis.Redis.from_url(
                self._uri,
                socket_connect_timeout=_TIMEOUT_SECONDS,
                socket_timeout=_TIMEOUT_SECONDS,
                # WAIT speaks about the writes of its own connection. On a new one it knows of none and says yes at
                # once. So SET and WAIT share one connection, and nothing is sent again behind our back.
                single_connection_client=True,
                retry=Retry(NoBackoff(), 0),
                decode_responses=True,
            )
        return self._client


STORES: dict[str, Callable[[str], Store]] = {"postgresql": Postgres, "redis": Redis}


@contextmanager
def _time_limit() -> Iterator[None]:
    """For PostgreSQL. A server that hangs may keep its connections alive, and psycopg would wait as long as it does."""

    def give_up(*_: object) -> None:
        raise TimeoutError(f"no answer after {_TIMEOUT_SECONDS} s")

    signal.signal(signal.SIGALRM, give_up)
    signal.alarm(_TIMEOUT_SECONDS)
    try:
        yield
    finally:
        signal.alarm(0)


def _write_for_ever(store: Store, run: str) -> None:
    # A program that starts again does not write the same keys again.
    start = secrets.token_hex(4)
    for number in itertools.count():
        note = {"key": f"{start}-{number}"}
        try:
            note["answer"] = store.write(run, note["key"])
        except (psycopg.Error, redis.RedisError, OSError) as error:
            note |= {"answer": FAILED, "error": f"{type(error).__name__}: {error}"[:200]}
            store.disconnect()
        print(json.dumps(note | {"at": time.time()}), flush=True)
        time.sleep(_PAUSE_SECONDS)


def main() -> None:
    _, engine, run = sys.argv
    _write_for_ever(STORES[engine](os.environ["URI"]), run)


if __name__ == "__main__":
    main()
