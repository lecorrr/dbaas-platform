"""Loses what no other server has either, and counts what the second site brings back."""

import asyncio
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any

from dbaas.orders import Orders
from dbaas_lab import databases, roles, servers, snapshots, writers
from dbaas_lab.customer import CONFIRMED
from dbaas_lab.customers import SHOP
from dbaas_lab.databases import DATABASES
from dbaas_lab.rebuild import rebuild
from dbaas_lab.shell import LabError, run, wait_until
from dbaas_lab.verdict import Restored, restored

# In front of the names of the databases that a drill orders beside the two.
_NEW = "drill-"
# A minute after the last one PostgreSQL ends the next piece of its log, and only then sends it. This is just before.
_WORST_MOMENT_AFTER_S = 55
# That minute and the way to the second site, and with Redis five seconds and the way.
MAY_MISS_S = {"postgresql": 70.0, "redis": 15.0}


@dataclass(frozen=True)
class Loss:
    text: str
    # By engine, what came back.
    carry_out: Callable[[Callable[[str], None]], dict[str, Restored]]


def _delete_data(say: Callable[[str], None]) -> dict[str, Restored]:
    """The customers ask for what was there a second before, and meanwhile they go on writing into the old databases."""
    # A drill that failed has left them for whoever wants to look.
    databases.as_customer(_delete_new_ones)
    databases.wait_for_backups()
    this_run = secrets.token_hex(4)
    crew = writers.everywhere(this_run)
    with writers.at_work(crew):
        writers.wait_until_steady(crew, since=time.time())
        time.sleep(15)
        # Everything that was confirmed before this second has to come back, and what they ask for is the one before.
        lost_at = int(time.time())
        moment = datetime.fromtimestamp(lost_at - 1, UTC)
        roles.psql(roles.primary("orders"), "DROP TABLE writes")
        delete_keys = "for _, key in ipairs(redis.call('KEYS', ARGV[1])) do redis.call('DEL', key) end"
        roles.redis_cli(roles.primary("carts"), "EVAL", delete_keys, "0", f"{this_run}:*")
        say(f"deleted; both are ordered as they were at {moment:%H:%M:%S} UTC")
        ready_at = databases.as_customer(partial(_restore, moment=moment))
        say("both are there, beside the old ones")
        writers.wait_until_steady(crew, since=time.time())
        noted = writers.notes(crew)
    results = {}
    for engine, name in DATABASES.items():
        found = databases.contents(engine, _NEW + name, this_run)
        # An answer takes less than five seconds.
        if found & {note.key for note in noted[engine] if note.at > lost_at + 5}:
            raise LabError(f"{_NEW}{name} has writes from after {moment:%H:%M:%S} UTC")
        before = [note for note in noted[engine] if note.at < lost_at]
        results[engine] = restored(before, found, lost_at=lost_at, back_at=ready_at[engine], may_miss_s=0)
    databases.as_customer(_delete_new_ones)
    return results


async def _restore(orders: Orders, moment: datetime) -> dict[str, float]:
    """Both at once. Returns when each of them was ready."""

    async def one(name: str) -> float:
        await orders.restore(name, _NEW + name, moment, highly_available=True)
        await orders.wait_until_ready(_NEW + name, lambda _: None, timeout_s=900)
        return time.time()

    return dict(zip(DATABASES, await asyncio.gather(*map(one, DATABASES.values())), strict=True))


async def _delete_new_ones(orders: Orders) -> None:
    for each in await orders.all():
        name = each["metadata"]["name"]
        if name in {_NEW + old for old in DATABASES.values()}:
            await orders.set_protection(name, protected=False)
            await orders.delete(name)


def _lose_all_servers(say: Callable[[str], None]) -> dict[str, Restored]:
    databases.wait_for_backups()
    # The programs below are not in it. Otherwise they would write again before anybody has counted.
    copy = snapshots.make()
    passwords = _passwords()
    this_run = secrets.token_hex(4)
    crew = writers.everywhere(this_run)
    with writers.at_work(crew):
        writers.wait_until_steady(crew, since=time.time())
        say(f"{len(crew)} customers write")
        _wait_for_the_worst_moment()
        run(["docker", "kill", *map(servers.container, servers.NAMES)])
        lost_at = time.time()
        say("all servers are off")
        before = writers.last_notes(crew)
        servers.lose()
        say("and their disks are deleted")
    rebuild(copy)
    say("rebuilt")
    if _passwords() != passwords:
        raise LabError("the customers would have to change the passwords in their programs")
    with writers.at_work(crew):
        writers.wait_until_steady(crew, since=time.time())
        after = writers.notes(crew)
    return {
        engine: restored(
            before[engine],
            databases.contents(engine, name, this_run),
            lost_at=lost_at,
            back_at=min(note.at for note in after[engine] if note.answer == CONFIRMED),
            may_miss_s=MAY_MISS_S[engine],
        )
        for engine, name in DATABASES.items()
    }


def _passwords() -> list[Any]:
    return [servers.read("secret", f"{name}-app", f"--namespace={SHOP}")["data"] for name in DATABASES.values()]


def _wait_for_the_worst_moment() -> None:
    """When most of PostgreSQL's log is not at the second site yet. Redis sends its own every five seconds."""

    def last_piece() -> str:
        return roles.psql(roles.primary("orders"), "SELECT last_archived_wal FROM pg_stat_archiver")

    before = last_piece()
    wait_until(lambda: last_piece() != before, "PostgreSQL has sent a piece of its log", 180)
    time.sleep(_WORST_MOMENT_AFTER_S)


LOSSES = {
    "data-deleted": Loss(
        "Somebody deletes a table and thousands of keys by mistake, and both databases are ordered as they were a "
        "second before",
        _delete_data,
    ),
    "all-servers-lost": Loss(
        "All three servers are lost with their disks, and three new ones get what the second site has",
        _lose_all_servers,
    ),
}
