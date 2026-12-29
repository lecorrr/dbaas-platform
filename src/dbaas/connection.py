"""How the platform gets into a PostgreSQL."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import psycopg

from dbaas.core.postgres import PLATFORM_USER


class NoAnswerError(Exception):
    """The database is away, or has no time."""


@dataclass(frozen=True)
class Access:
    address: str
    password: str = field(repr=False)


@asynccontextmanager
async def connect(
    access: Access, database: str, options: str, patience_seconds: float
) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
    """Everything that is said in it has to be over in that time."""
    try:
        async with (
            asyncio.timeout(patience_seconds),
            await psycopg.AsyncConnection.connect(
                host=access.address,
                dbname=database,
                user=PLATFORM_USER,
                password=access.password,
                # The password itself proves which server this is. Nobody in between could take part in that.
                sslmode="require",
                channel_binding="require",
                # Customers may have functions and types of their own, called like those of PostgreSQL.
                options=f"{options} -c search_path=",
                application_name="dbaas",
                autocommit=True,
            ) as connection,
        ):
            yield connection
    except (psycopg.Error, TimeoutError) as error:
        raise NoAnswerError(f"{access.address}: {type(error).__name__} {error}".strip()) from error
