"""Disaster recovery: all servers and disks are gone, and from a copy Kubernetes knows again what there was.

Every database is ordered once more under its old name. It begins with all that the second site has of it, and keeps its
passwords. So its customer has nothing to change, and the programs go on when it is ready.
"""

import asyncio
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass

from dbaas.core import archive
from dbaas.core.archive import NotRestorableError
from dbaas.core.model import API_VERSION, Database, InvalidDatabaseError, Manifest, parse_database, part_of
from dbaas.kubernetes import ConflictError, Kubernetes, KubernetesError, NotFoundError
from dbaas.orders import NotReadyError, Orders

_KIND = "Database"
# Kubernetes counts anew in the first seconds after a database is gone.
_COUNTED_AFTER_S = 60
_FORBIDDEN = 403
_READY_AFTER_S = 1800


class NameTakenError(Exception):
    """Somebody has ordered another database of this name meanwhile."""


@dataclass(frozen=True)
class Failure:
    """A database that is not back, or not with everything."""

    database: str
    reason: str
    # Then it does not help to try again, and a person has to decide what becomes of it.
    is_final: bool


def orders_in(databases: Iterable[Manifest]) -> list[Manifest]:
    """What was ordered. Whoever brings a database back keeps this first, because on the way it is nowhere else."""
    return [
        {
            "metadata": {key: each["metadata"][key] for key in ("namespace", "name", "uid", "generation")},
            "spec": each["spec"],
        }
        for each in databases
        if "deletionTimestamp" not in each["metadata"]
    ]


async def bring_back_all(api: Kubernetes, lost: Sequence[Manifest], tell: Callable[[str], None]) -> list[Failure]:
    """All at the same time, and one that does not come back holds up no other."""
    results = await asyncio.gather(*(_try_to_bring_back(api, order, tell) for order in lost))
    return [each for each in results if each]


async def _try_to_bring_back(api: Kubernetes, order: Manifest, tell: Callable[[str], None]) -> Failure | None:
    name = f"{order['metadata']['namespace']}/{order['metadata']['name']}"
    try:
        old = parse_database(order)
        spec = await _with_its_data(api, old, order["spec"])
        seconds = await _bring_back(api, old, spec, lambda news: tell(f"{name}: {news}"))
    except (InvalidDatabaseError, NameTakenError, NotRestorableError) as error:
        return Failure(name, str(error), is_final=True)
    except (KubernetesError, NotReadyError) as error:
        return Failure(name, str(error), is_final=False)
    tell(f"{name} is ready after {seconds:.0f} s")
    if spec == order["spec"]:
        reason = "it is as it was when it began, because nobody knew of a backup of its own yet"
        return Failure(name, f"{reason}; what came later lies at the second site as {old.archive}", is_final=True)
    return None


async def _bring_back(api: Kubernetes, old: Database, spec: Manifest, tell: Callable[[str], None]) -> float:
    """Can be stopped anywhere and called again. What is done already is not done twice."""
    orders = Orders(api, old.customer)
    current = await _find(api, old)
    if current and current["metadata"]["uid"] == old.uid:
        # Whatever belongs to a database goes with it. So for a moment the passwords belong to nobody.
        await _give_passwords(api, old, None)
        await orders.set_protection(old.name, protected=False)
        await orders.delete(old.name)
        current = None
    current = current or await _order(api, old, spec)
    if current["spec"].get("restoreFrom") != spec["restoreFrom"]:
        raise NameTakenError(f"there is another database of this name now, and {old.archive} has what the old one had")
    await _give_passwords(api, old, current)
    return await orders.wait_until_ready(old.name, tell, _READY_AFTER_S)


async def _with_its_data(api: Kubernetes, old: Database, spec: Manifest) -> Manifest:
    """What to order. If it was restored a few minutes ago, there may be nothing but what it was restored from."""
    ranges: Sequence[archive.Range] = []
    with suppress(NotFoundError):
        manifest = await api.get(API_VERSION, archive.KIND, old.customer, old.archive)
        ranges = archive.parse_archive(manifest).ranges
    if ranges:
        return spec | {"restoreFrom": {"archive": old.archive}}
    if old.origin is None:
        raise NotRestorableError(
            f"it was so new that nobody knew of a backup yet; what there is lies at the second site as {old.archive}"
        )
    return spec


async def _find(api: Kubernetes, old: Database) -> Manifest | None:
    with suppress(NotFoundError):
        return await api.get(API_VERSION, _KIND, old.customer, old.name)
    return None


async def _give_passwords(api: Kubernetes, old: Database, heir: Manifest | None) -> None:
    owners = None
    if heir:
        owners = part_of(parse_database(heir), "v1", "Secret", old.secret)["metadata"]["ownerReferences"]
    for name in (old.secret, old.platform_secret):
        with suppress(NotFoundError):
            await api.merge("v1", "Secret", old.customer, name, {"metadata": {"ownerReferences": owners}})


async def _order(api: Kubernetes, old: Database, spec: Manifest) -> Manifest:
    metadata = {"namespace": old.customer, "name": old.name}
    manifest = {"apiVersion": API_VERSION, "kind": _KIND, "metadata": metadata, "spec": spec}
    for _ in range(_COUNTED_AFTER_S):
        try:
            return await api.create(manifest)
        except ConflictError:
            return await api.get(API_VERSION, _KIND, old.customer, old.name)
        except KubernetesError as error:
            if error.status != _FORBIDDEN:
                raise
            # The customer may have as many as they had, but the old one still counts.
            refusal = error
        await asyncio.sleep(1)
    raise refusal
