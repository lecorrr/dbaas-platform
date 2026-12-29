"""Asks an archiver, which runs beside a Redis, what it has delivered."""

import httpx

from dbaas.core.redis_log import Report, parse_report


async def ask(http: httpx.AsyncClient, archiver: str) -> Report | None:
    """None when it does not say. Then its server is away, or it is stuck itself, and Kubernetes starts it anew."""
    try:
        answer = await http.get(f"http://{archiver}/")
        answer.raise_for_status()
    except httpx.HTTPError:
        return None
    return parse_report(answer.json())
