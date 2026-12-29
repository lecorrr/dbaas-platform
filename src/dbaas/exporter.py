"""Asks a PostgreSQL primary who follows it. The answer is among the numbers that it publishes for monitoring."""

import re

import httpx

_PORT = 9187
# How far a server is behind with writing the log to its disk. One that has connected and gets nothing has no number.
_FOLLOWER = re.compile(
    r'^cnpg_pg_stat_replication_flush_diff_bytes\{.*application_name="([^"]+)".*\} (?!NaN)', re.MULTILINE
)
# Otherwise some numbers are missing, or old. That happens when the customer's programs hold all connections.
_COMPLETE = re.compile(r"^cnpg_last_error 0$", re.MULTILINE)
# After every change of the cluster it begins anew, and some answers come before it has counted anything.
_NOT_COUNTED_YET = re.compile(r"^cnpg_last_update_timestamp 0$", re.MULTILINE)


async def followers(http: httpx.AsyncClient, primary: str) -> set[str] | None:
    """The names of the servers that receive its log, or None when it does not say."""
    try:
        numbers = await _numbers(http, primary)
        if _NOT_COUNTED_YET.search(numbers):
            numbers = await _numbers(http, primary)
    except httpx.HTTPError:
        return None
    if _NOT_COUNTED_YET.search(numbers) or not _COMPLETE.search(numbers):
        return None
    return set(_FOLLOWER.findall(numbers))


async def _numbers(http: httpx.AsyncClient, primary: str) -> str:
    answer = await http.get(f"http://{primary}:{_PORT}/metrics")
    answer.raise_for_status()
    return answer.text
