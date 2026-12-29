"""Looks after the backups. The databases work without it, and a failover does not wait for it."""

import asyncio
from functools import partial
from pathlib import Path

from dbaas import door, kubernetes, rounds
from dbaas.door import Door
from dbaas.rounds import Work

# deploy/platform/backups.yaml puts it there.
_AUTHORITY = Path("/second-site/ca.crt")


async def _serve() -> None:
    async with kubernetes.from_inside() as api:
        to_second_site = Door(api, partial(door.ask, _AUTHORITY))

        async def one_round(work: Work) -> None:
            work.start("the door", to_second_site.look)

        await rounds.repeat(one_round)


def main() -> None:
    rounds.begin_log("backups")
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
