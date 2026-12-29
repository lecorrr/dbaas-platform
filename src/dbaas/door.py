"""Shuts the way to the second site while nobody answers there.

A store that is off refuses a connection, and that does no harm. One that hangs keeps everybody waiting who asks it, and
PostgreSQL asks it before it stops: a planned move of a primary took more than 90 seconds then. So the way leads through
a Service of Kubernetes, and while the store is silent, that refuses everybody at once.
"""

import asyncio
import logging
import ssl
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx

from dbaas.core.model import Manifest
from dbaas.kubernetes import Kubernetes

log = logging.getLogger("dbaas.door")

# deploy/platform/second-site.yaml has it, with the address of the store.
SLICE = ("discovery.k8s.io/v1", "EndpointSlice", "dbaas-system", "second-site")
# How long the store may take for an answer.
_PATIENCE_SECONDS = 2
# How long it has to answer without a break before the way is open again.
_PROVEN_AFTER_SECONDS = 10


class NoAnswerError(Exception):
    """The store is off, hangs, or is not the one that we know."""


class Door:
    def __init__(
        self, api: Kubernetes, ask: Callable[[str], Awaitable[None]], now: Callable[[], float] = time.monotonic
    ) -> None:
        self._api = api
        self._ask = ask
        self._now = now
        self._answers_since: float | None = None
        # When somebody has looked last.
        self.is_open = False

    async def look(self) -> None:
        endpoints = await self._api.get(*SLICE)
        (endpoint,), (port,) = endpoints["endpoints"], endpoints["ports"]
        self.is_open = endpoint["conditions"]["ready"]
        try:
            await self._ask(f"https://{endpoint['addresses'][0]}:{port['port']}")
        except NoAnswerError as error:
            self._answers_since = None
            if self.is_open:
                await self._turn(endpoints, is_open=False)
                log.warning("the way to the second site is shut: %s", error)
            return
        if self._answers_since is None:
            self._answers_since = self._now()
        if not self.is_open and self._now() - self._answers_since >= _PROVEN_AFTER_SECONDS:
            await self._turn(endpoints, is_open=True)
            log.info("the way to the second site is open again")

    async def _turn(self, endpoints: Manifest, *, is_open: bool) -> None:
        (endpoint,) = endpoints["endpoints"]
        change = {
            "metadata": {"resourceVersion": endpoints["metadata"]["resourceVersion"]},
            "endpoints": [endpoint | {"conditions": {"ready": is_open}}],
        }
        await self._api.merge(*SLICE, change)
        self.is_open = is_open


async def ask(authority: Path, url: str) -> None:
    """Any answer will do. That the store tells a stranger nothing is one, too."""
    try:
        async with asyncio.timeout(_PATIENCE_SECONDS):
            context = ssl.create_default_context(cafile=str(authority))
            async with httpx.AsyncClient(verify=context) as http:
                await http.get(url)
    except TimeoutError as error:
        raise NoAnswerError(f"no answer within {_PATIENCE_SECONDS} s from {url}") from error
    except httpx.HTTPError as error:
        raise NoAnswerError(f"{type(error).__name__} from {url}: {error}") from error
