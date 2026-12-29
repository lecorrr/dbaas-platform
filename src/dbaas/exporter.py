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


async def followers(http: httpx.AsyncClient, primary: str) -> set[str] | None:
    """The names of the servers that receive its log, or None when it does not say."""
    try:
        answer = await http.get(f"http://{primary}:{_PORT}/metrics")
        answer.raise_for_status()
    except httpx.HTTPError:
        return None
    return set(_FOLLOWER.findall(answer.text)) if _COMPLETE.search(answer.text) else None
