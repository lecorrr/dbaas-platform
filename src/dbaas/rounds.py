"""How the programs of the platform work: once a second they look at everything, and do many things at the same time."""

import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

from dbaas.core.model import InvalidDatabaseError
from dbaas.kubernetes import ConflictError, KubernetesError

log = logging.getLogger("dbaas")

_ROUND_SECONDS = 1.0
# Kubernetes restarts a program that has not finished a round for longer than its liveness probe allows.
_ALIVE = Path("/tmp/alive")  # noqa: S108 (a file system of its own, in a container)


class Work:
    """What is being worked on. Something that takes long keeps only itself waiting."""

    def __init__(self, tasks: asyncio.TaskGroup) -> None:
        self._tasks = tasks
        self._busy: set[str] = set()

    def start[*Ts](self, what: str, work: Callable[[*Ts], Coroutine[Any, Any, None]], *args: *Ts) -> None:
        """Does nothing if the same thing is still being worked on since an earlier round."""
        if what not in self._busy:
            self._busy.add(what)
            self._tasks.create_task(self._finish(what, work(*args)))

    async def _finish(self, what: str, work: Coroutine[Any, Any, None]) -> None:
        try:
            await work
        except ConflictError as error:
            # Somebody was faster, most likely the other operator. The next round sees what it did.
            log.info("%s: %s", what, error)
        except (KubernetesError, InvalidDatabaseError) as error:
            log.warning("%s: %s", what, error)
        except Exception:
            # One database that nobody thought of must not take the failover away from all others.
            log.exception("%s: a bug", what)
        finally:
            self._busy.discard(what)


async def repeat(one_round: Callable[[Work], Awaitable[None]]) -> None:
    """Until Kubernetes says that it is enough."""
    running = asyncio.ensure_future(_repeat(one_round))
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, running.cancel)
    try:
        await running
    except asyncio.CancelledError:
        log.info("stopped")


async def _repeat(one_round: Callable[[Work], Awaitable[None]]) -> None:
    async with asyncio.TaskGroup() as tasks:
        work = Work(tasks)
        while True:
            try:
                await one_round(work)
                await asyncio.to_thread(_ALIVE.touch)
            except KubernetesError as error:
                log.warning("cannot see the databases: %s", error)
            await asyncio.sleep(_ROUND_SECONDS)


def begin_log(program: str) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    log.info("dbaas %s started", program)
