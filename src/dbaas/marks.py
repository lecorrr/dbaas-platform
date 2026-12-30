"""Asks a PostgreSQL about its log, and leaves marks in it."""

from collections.abc import Collection
from typing import Any

import psycopg

from dbaas.connection import Access, connect
from dbaas.core.postgres_log import LogState, Mark, silence

# For everything that is said in one connection.
_PATIENCE_SECONDS = 5
# With "local" a mark does not wait for the replicas. Without any it would wait for ever.
_OPTIONS = "-c synchronous_commit=local -c statement_timeout=2000"

# The time comes first: what is said about the transactions is about this moment or a later one.
_TRANSACTIONS = "SELECT statement_timestamp(), pg_catalog.pg_current_snapshot()::text"
# Other things are archived, too. After a base backup it is a note about that, beside the file that it is about.
_LOG_STATE = """
SELECT statement_timestamp(), pg_catalog.pg_current_snapshot()::text,
       coalesce(substring(last_archived_wal FROM '^([0-9A-F]{24})(?:[.][0-9A-F]{8}[.]backup)?$'), ''),
       pg_catalog.pg_walfile_name(pg_catalog.pg_current_wal_lsn()),
       (SELECT count(*) FROM pg_catalog.pg_ls_archive_statusdir() WHERE name LIKE '%.ready'),
       (SELECT setting::int FROM pg_catalog.pg_settings WHERE name = 'archive_timeout'),
       CASE pg_catalog.current_setting('synchronous_standby_names')
           WHEN '' THEN pg_catalog.pg_current_wal_flush_lsn()::text
           ELSE (SELECT coalesce(max(flush_lsn)::text, '') FROM pg_catalog.pg_stat_replication
                 WHERE sync_state IN ('sync', 'quorum'))
       END,
       (SELECT checkpoint_time FROM pg_catalog.pg_control_checkpoint())
FROM pg_catalog.pg_stat_archiver
"""
_MARK = """
SELECT statement_timestamp(), pg_catalog.pg_current_xact_id()::text,
       pg_catalog.pg_logical_emit_message(true, 'dbaas', '')::text
"""
# Of the present moment. The mark cannot be in a later one.
_FILE = "SELECT pg_catalog.pg_walfile_name(pg_catalog.pg_current_wal_lsn())"


async def look(access: Access) -> LogState:
    async with connect(access, "postgres", _OPTIONS, _PATIENCE_SECONDS) as connection:
        return LogState(*await _ask(connection, _LOG_STATE))


async def leave(access: Access) -> Mark:
    async with connect(access, "postgres", _OPTIONS, _PATIENCE_SECONDS) as connection:
        _, before = await _ask(connection, _TRANSACTIONS)
        at, number, lsn = await _ask(connection, _MARK)
        (file,) = await _ask(connection, _FILE)
    return Mark(at, lsn, file, silence(before, int(number)))


async def files(access: Access) -> Collection[str]:
    """The names of the files of its log that it has itself."""
    async with connect(access, "postgres", _OPTIONS, _PATIENCE_SECONDS) as connection:
        rows = await connection.execute("SELECT name FROM pg_catalog.pg_ls_waldir()")
        return {name for (name,) in await rows.fetchall()}


async def order_checkpoint(access: Access) -> None:
    """Afterwards PostgreSQL looks whether a file of its log has been open for too long.

    Its checkpoint goes on when nobody waits for it any more.
    """
    async with connect(access, "postgres", _OPTIONS, _PATIENCE_SECONDS) as connection:
        await connection.execute("CHECKPOINT")


async def _ask(connection: psycopg.AsyncConnection[Any], question: str) -> Any:
    return await (await connection.execute(question)).fetchone()
