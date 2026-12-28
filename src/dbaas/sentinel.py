"""Asks a Sentinel who the primary is."""

import asyncio

from dbaas.core.redis import PLATFORM_USER, SENTINEL_PORT

_TIMEOUT_SECONDS = 1.0


async def named_primary(sentinel: str, database: str, password: str) -> str | None:
    """The address of the primary, or None when this sentinel does not say: then its vote is missing."""
    question = f"AUTH {PLATFORM_USER} {password}\r\nSENTINEL GET-MASTER-ADDR-BY-NAME {database}\r\n"
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            reader, writer = await asyncio.open_connection(sentinel, SENTINEL_PORT)
            try:
                writer.write(question.encode())
                # "+OK" for the first command, and a list for the second: its length, the address' length, the address.
                accepted, length, _, address = [(await reader.readline()).decode().strip() for _ in range(4)]
            finally:
                writer.close()
    except (OSError, TimeoutError):
        return None
    return address if (accepted, length) == ("+OK", "*2") else None
