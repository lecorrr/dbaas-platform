"""The two databases that every drill works with, seen by the customer who has ordered them."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from dbaas.core.archive import Archive, NotRestorableError, parse_archive
from dbaas.core.model import Engine, parse_database
from dbaas.kubernetes import KubernetesError, from_kubeconfig
from dbaas.orders import NotReadyError, Order, Orders
from dbaas_lab import roles, servers
from dbaas_lab.customers import SHOP, kubeconfig
from dbaas_lab.shell import LabError, wait_until

# By engine.
DATABASES = {"postgresql": "orders", "redis": "carts"}
_WHERE = f"--namespace={SHOP}"
_RECOVERY_S = 180.0


def as_customer[Answer](work: Callable[[Orders], Awaitable[Answer]]) -> Answer:
    """The customer's own way: with their file, and with no more rights than they have."""
    api, customer = from_kubeconfig(kubeconfig(SHOP))

    async def do() -> Answer:
        async with api:
            return await work(Orders(api, customer))

    try:
        return asyncio.run(do())
    except (KubernetesError, NotReadyError, NotRestorableError) as error:
        raise LabError(str(error)) from error


def order() -> None:
    """If they are not there yet."""

    async def order_missing(orders: Orders) -> None:
        there = {each["metadata"]["name"] for each in await orders.all()}
        for engine, name in DATABASES.items():
            if name not in there:
                await orders.create(Order(name, Engine(engine), version=None, plan="small", highly_available=True))
        for name in DATABASES.values():
            await orders.wait_until_ready(name, lambda _: None)

    as_customer(order_missing)


def wait_until_whole() -> None:
    wait_until(are_whole, "all servers of both databases work", _RECOVERY_S)


def are_whole() -> bool:
    databases = servers.read("databases", _WHERE)["items"]
    phases = {each["metadata"]["name"]: each.get("status", {}).get("phase") for each in databases}
    return all(phases[name] == "Ready" for name in DATABASES.values())


def wait_for_backups() -> None:
    """Until this moment and all that come after it can be restored. A new primary needs a base backup of its own."""
    begun = datetime.now(UTC)

    def have_arrived() -> bool:
        ranges = [archive_of(name).ranges for name in DATABASES.values()]
        return all(each and each[0].last >= begun for each in ranges)

    wait_until(have_arrived, "both can be restored to this moment", 300)


def archive_of(database: str) -> Archive:
    """What the second site has of it."""
    name = parse_database(servers.read("database", database, _WHERE)).archive
    return parse_archive(servers.read("archive", name, _WHERE))


def contents(engine: str, database: str, run: str) -> set[str]:
    """What this drill has written there. All servers have to say the same."""
    found: dict[str, set[str]] = {}

    def agree() -> bool:
        found.update(roles.contents(engine, database, run))
        return len({frozenset(keys) for keys in found.values()}) == 1

    wait_until(agree, f"all servers of {database} have the same data", 30)
    return next(iter(found.values()))
