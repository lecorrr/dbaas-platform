"""Reads all tables of a PostgreSQL that nobody else uses, so that they can be compared with those of another one."""

from psycopg import DatabaseError
from psycopg.sql import SQL, Identifier

from dbaas.connection import Access, connect
from dbaas.core.check import Contents, FailedError

# The largest plan has 4 GiB of them.
_PATIENCE_SECONDS = 20 * 60
# What a customer has set for the programs that use the database comes back with it.
_OPTIONS = "-c statement_timeout=0 -c transaction_timeout=0"
# Everything that is in the log. Sequences are ahead of themselves there, and large objects belong to those who made
# them.
_TABLES = """
SELECT nspname, relname
FROM pg_class JOIN pg_namespace ON pg_namespace.oid = relnamespace
WHERE relkind IN ('r', 'm') AND relpersistence = 'p' AND relispopulated
  AND nspname NOT IN ('pg_catalog', 'information_schema')
ORDER BY nspname, relname
"""
# The order of the rows is not always the same, but their sum is.
_ROWS = SQL("SELECT count(*), sum(hashtextextended(textin(record_out(this.*)), 0)::numeric)::text FROM ONLY {} AS this")


async def read(access: Access) -> Contents:
    """Raises NoAnswerError when it is not ready yet, and FailedError when it cannot be read."""
    found = {}
    async with connect(access, "app", _OPTIONS, _PATIENCE_SECONDS) as connection:
        for schema, table in await (await connection.execute(_TABLES)).fetchall():
            try:
                rows = await connection.execute(_ROWS.format(Identifier(schema, table)))
                ((number, checksum),) = await rows.fetchall()
            except DatabaseError as error:
                if connection.closed:
                    raise
                raise FailedError(f"{schema}.{table}: {error.diag.message_primary}") from error
            found[f"{schema}.{table}"] = (number, checksum or "")
    return found
