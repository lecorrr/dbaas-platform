"""Asks a PostgreSQL about its log, and leaves marks in it."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import psycopg

from dbaas.core.postgres import PLATFORM_USER
from dbaas.core.postgres_log import LogState, Mark, silence

# For everything that is said in one connection.
_PATIENCE_SECONDS = 5
# With "local" a mark does not wait for the replicas. Without any it would wait for ever.
_OPTIONS = "-c synchronous_commit=local -c statement_timeout=2000 -c search_path="

# The time comes first: what is said about the transactions is about this moment or a later one.
_TRANSACTIONS = "SELECT statement_timestamp(), pg_catalog.pg_current_snapshot()::text"
# Other things are archived, too. After a base backup it is a note about that, beside the file that it is about.
_LOG_STATE = """
SELECT statement_timestamp(), pg_catalog.pg_current_snapshot()::text,
       coalesce(substring(last_archived_wal FROM '^([0-9A-F]{24})(?:[.][0-9A-F]{8}[.]backup)?$'), ''),
       pg_catalog.pg_walfile_name(pg_catalog.pg_current_wal_lsn())
FROM pg_catalog.pg_stat_archiver
"""
_MARK = """
SELECT statement_timestamp(), pg_catalog.pg_current_xact_id()::text,
       pg_catalog.pg_logical_emit_message(true, 'dbaas', '')::text
"""
# Of the present moment. The mark cannot be in a later one.
_FILE = "SELECT pg_catalog.pg_walfile_name(pg_catalog.pg_current_wal_lsn())"


class NoAnswerError(Exception):
    """The database is away, or has no time."""


@dataclass(frozen=True)
class Access:
    address: str
    password: str = field(repr=False)


async def look(access: Access) -> LogState:
    async with _connection(access) as connection:
        return LogState(*await _ask(connection, _LOG_STATE))


async def leave(access: Access) -> Mark:
    async with _connection(access) as connection:
        _, before = await _ask(connection, _TRANSACTIONS)
        at, number, lsn = await _ask(connection, _MARK)
        (file,) = await _ask(connection, _FILE)
    return Mark(at, lsn, file, silence(before, int(number)))


async def order_checkpoint(access: Access) -> None:
    """Afterwards PostgreSQL looks whether a file of its log has been open for too long.

    Its checkpoint goes on when nobody waits for it any more.
    """
    async with _connection(access) as connection:
        await connection.execute("CHECKPOINT")


@asynccontextmanager
async def _connection(access: Access) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
    try:
        async with (
            asyncio.timeout(_PATIENCE_SECONDS),
            await psycopg.AsyncConnection.connect(
                host=access.address,
                dbname="postgres",
                user=PLATFORM_USER,
                password=access.password,
                # The password itself proves which server this is. Nobody in between could take part in that.
                sslmode="require",
                channel_binding="require",
                options=_OPTIONS,
                application_name="dbaas",
                autocommit=True,
            ) as connection,
        ):
            yield connection
    except (psycopg.Error, TimeoutError) as error:
        raise NoAnswerError(f"{access.address}: {type(error).__name__} {error}".strip()) from error


async def _ask(connection: psycopg.AsyncConnection[Any], question: str) -> Any:
    return await (await connection.execute(question)).fetchone()
