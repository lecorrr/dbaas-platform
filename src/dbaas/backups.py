"""Looks after the backups. The databases work without it, and a failover does not wait for it."""

import asyncio
import os
from functools import partial
from importlib.resources import files
from itertools import count
from pathlib import Path

import httpx

from dbaas import contents, door, kubernetes, marks, reports, rounds
from dbaas.archives import Archives
from dbaas.checks import Checks, Clock, InPod
from dbaas.door import Door
from dbaas.rounds import Work

# deploy/platform/backups.yaml puts it there.
_AUTHORITY = Path("/second-site/ca.crt")
# The door is looked at in every round, and the archives in every tenth.
_SELDOM = 10


async def _serve() -> None:
    async with kubernetes.from_inside() as api, httpx.AsyncClient(timeout=3) as http:
        to_second_site = Door(api, partial(door.ask, _AUTHORITY))
        archives = Archives(api, marks, partial(reports.ask, http), lambda: to_second_site.is_open)
        in_pod = InPod(files("dbaas").joinpath("check.sh").read_text(), os.environ["ARCHIVER_IMAGE"])
        checks = Checks(api, contents.read, lambda: to_second_site.is_open, in_pod, Clock())
        number = count()

        async def one_round(work: Work) -> None:
            work.start("the door", to_second_site.look)
            if next(number) % _SELDOM == 0:
                await archives.round(work)
                checks.round(work)

        await rounds.repeat(one_round)


def main() -> None:
    rounds.begin_log("backups")
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
