"""Looks after the backups. The databases work without it, and a failover does not wait for it."""

import asyncio
from functools import partial
from itertools import count
from pathlib import Path

import httpx

from dbaas import door, kubernetes, marks, reports, rounds
from dbaas.archives import Archives
from dbaas.door import Door
from dbaas.rounds import Work

# deploy/platform/backups.yaml puts it there.
_AUTHORITY = Path("/second-site/ca.crt")
# The door is looked at in every round, and the archives in every tenth.
_SELDOM = 10


async def _serve() -> None:
    async with kubernetes.from_inside() as api, httpx.AsyncClient(timeout=3) as http:
        to_second_site = Door(api, partial(door.ask, _AUTHORITY))
        archives, number = Archives(api, marks.look, marks.leave, partial(reports.ask, http)), count()

        async def one_round(work: Work) -> None:
            work.start("the door", to_second_site.look)
            if next(number) % _SELDOM == 0:
                await archives.round(work)

        await rounds.repeat(one_round)


def main() -> None:
    rounds.begin_log("backups")
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
