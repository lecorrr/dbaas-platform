"""Makes every order true, and keeps it true.

Once a second it looks at all customers, databases and pods, and does whatever is missing. It remembers nothing that it
could not find out again, so it can be stopped anywhere, and two of them can work at the same time.
"""

import asyncio
import logging
import secrets
import signal
from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib.resources import files
from pathlib import Path
from typing import Any

import httpx

from dbaas import exporter, kubernetes, sentinel
from dbaas.core import customer, postgres, redis
from dbaas.core.model import (
    API_VERSION,
    CUSTOMER_LABEL,
    DATABASE_LABEL,
    Database,
    Engine,
    InvalidDatabaseError,
    Manifest,
    Pod,
    Role,
    parse_database,
    parse_pod,
)
from dbaas.core.state import judge, majority, role_changes, was_created
from dbaas.kubernetes import ConflictError, Kubernetes, KubernetesError

log = logging.getLogger("dbaas.operator")

_ROUND_SECONDS = 1.0
# How often everything is written again although no order has changed: somebody may have deleted or edited a part.
_REPAIR_AFTER = timedelta(seconds=30)
# Kubernetes restarts an operator that has not finished a round for longer than its liveness probe allows.
_ALIVE = Path("/tmp/alive")  # noqa: S108 (a file system of its own, in a container)

type AskSentinel = Callable[[str, str, str], Awaitable[str | None]]
type AskPrimary = Callable[[str], Awaitable[set[str] | None]]


@dataclass(frozen=True)
class RedisAccess:
    addresses: Sequence[str]
    password: str


class Operator:
    def __init__(
        self,
        api: Kubernetes,
        ask_sentinel: AskSentinel,
        ask_primary: AskPrimary,
        pod_scripts: Mapping[str, str],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._api = api
        self._ask_sentinel = ask_sentinel
        self._ask_primary = ask_primary
        self._pod_scripts = pod_scripts
        self._now = now
        # What is being worked on. A database that takes long keeps only itself waiting.
        self._busy: set[str] = set()
        # When which state of an order was carried out last.
        self._applied: dict[str, tuple[int, datetime]] = {}
        self._redis: dict[str, RedisAccess] = {}

    async def run(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            while True:
                try:
                    await self.round(tasks)
                    await asyncio.to_thread(_ALIVE.touch)
                except KubernetesError as error:
                    log.warning("cannot see the databases: %s", error)
                await asyncio.sleep(_ROUND_SECONDS)

    async def round(self, tasks: asyncio.TaskGroup) -> None:
        namespaces, databases, pods, clusters = await asyncio.gather(
            self._api.list("v1", "Namespace", labels=CUSTOMER_LABEL),
            self._api.list(API_VERSION, "Database"),
            self._api.list("v1", "Pod", labels=DATABASE_LABEL),
            self._api.list(postgres.CLUSTER_API_VERSION, "Cluster", labels=DATABASE_LABEL),
        )
        # Nothing is read here that could be wrong with a single database: a mistake in this function stops everything.
        pods_of = defaultdict(list)
        for pod in pods:
            pods_of[pod["metadata"]["namespace"], pod["metadata"]["labels"][DATABASE_LABEL]].append(pod)
        cluster_of = {(each["metadata"]["namespace"], each["metadata"]["name"]): each for each in clusters}
        customers = {each["metadata"]["name"] for each in namespaces if "deletionTimestamp" not in each["metadata"]}
        for name in customers:
            self._start(tasks, name, self._look_after_customer, name)
        for each in databases:
            namespace, name = each["metadata"]["namespace"], each["metadata"]["name"]
            if namespace in customers and "deletionTimestamp" not in each["metadata"]:
                parts = (pods_of[namespace, name], cluster_of.get((namespace, name), {}))
                self._start(tasks, f"{namespace}/{name}", self._look_after, each, *parts)
        self._forget_all_but(customers | {each["metadata"]["uid"] for each in databases})

    def _start[*Ts](
        self, tasks: asyncio.TaskGroup, what: str, work: Callable[[*Ts], Coroutine[Any, Any, None]], *args: *Ts
    ) -> None:
        if what not in self._busy:
            self._busy.add(what)
            tasks.create_task(self._finish(what, work(*args)))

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

    def _forget_all_but(self, known: Set[str]) -> None:
        self._applied = {what: when for what, when in self._applied.items() if what in known}
        self._redis = {uid: access for uid, access in self._redis.items() if uid in known}

    def _is_due(self, what: str, generation: int) -> bool:
        if what not in self._applied:
            return True
        applied_generation, at = self._applied[what]
        return applied_generation != generation or self._now() - at >= _REPAIR_AFTER

    async def _look_after_customer(self, name: str) -> None:
        if not self._is_due(name, 0):
            return
        await self._api.merge("v1", "Namespace", "", name, {"metadata": {"labels": customer.NAMESPACE_LABELS}})
        await self._apply(customer.boundaries(name))
        quota = await self._api.apply(customer.quota(name))
        if customer.is_too_early(quota):
            # The next round makes a new one.
            await self._api.delete("v1", "ResourceQuota", name, quota["metadata"]["name"])
        elif "used" in quota.get("status", {}):
            self._applied[name] = (0, self._now())

    async def _look_after(self, manifest: Manifest, pod_manifests: Sequence[Manifest], cluster: Manifest) -> None:
        database, before = parse_database(manifest), manifest.get("status", {})
        pods = [parse_pod(pod) for pod in pod_manifests]
        if database.uid in self._redis and (was_created(before) or any(pod.ready for pod in pods)):
            # Before anything that can fail: a failover does not wait for a repair. But the sentinels of a new database
            # name its primary before that has started, and nobody may write to it earlier than that.
            await self._point_to_primary(database, pods, self._redis[database.uid])
        unfinished = ""
        if database.engine is Engine.POSTGRESQL:
            pods, unfinished = await self._look_into_postgres(pods, cluster)
        status = judge(database, pods, before, self._now(), unfinished)
        if status != before:
            await self._api.replace_status(manifest | {"status": status})
            log.info("%s/%s: %s, %s", database.customer, database.name, status["phase"], status["message"])
        if self._is_due(database.uid, database.generation):
            await self._carry_out(database, is_new=not was_created(before))
            self._applied[database.uid] = (database.generation, self._now())

    async def _carry_out(self, database: Database, *, is_new: bool) -> None:
        await self._apply(customer.access_to_password(database))
        if database.engine is Engine.POSTGRESQL:
            await self._apply([postgres.cluster(database)])
            return
        if is_new:
            # And never later. The servers of a database that works would not know another password.
            theirs, ours = secrets.token_hex(24), secrets.token_hex(24)
            await self._create_once(redis.secrets(database, customer_password=theirs, platform_password=ours))
        platform_secret = await self._api.get("v1", "Secret", database.customer, redis.platform_secret(database))
        services = await self._apply(redis.server_services(database))
        addresses = [service["spec"]["clusterIP"] for service in services]
        self._redis[database.uid] = RedisAccess(addresses, redis.password_in(platform_secret))
        await self._apply(redis.customer_services(database))
        await self._apply(redis.workload(database, addresses, self._pod_scripts))

    async def _look_into_postgres(self, pods: list[Pod], cluster: Manifest) -> tuple[list[Pod], str]:
        """Pods that are ready are not a database that is. Here is what else there is to know."""
        unfinished = postgres.unfinished(cluster)
        primary = next((pod for pod in pods if pod.ready and pod.role is Role.PRIMARY), None)
        if primary is None:
            return pods, unfinished
        followers = await self._ask_primary(primary.address)
        if followers is None:
            return pods, unfinished or "the primary does not say who follows it"
        return postgres.mark_lost(pods, followers), unfinished

    async def _point_to_primary(self, database: Database, pods: Sequence[Pod], access: RedisAccess) -> None:
        servers = redis.servers(database)
        if database.highly_available:
            votes = [self._ask_sentinel(address, database.name, access.password) for address in access.addresses]
            address = majority(await asyncio.gather(*votes))
            if address not in access.addresses:
                # Without a majority nobody knows, and the customer's address stays where it is.
                return
            primary = servers[access.addresses.index(address)]
        else:
            primary = servers[0]
        for pod, role in role_changes(pods, primary):
            if role is Role.PRIMARY:
                # Before the first customer can reach it, and so before the first write.
                await self._create_once([redis.initialised_mark(database)])
                log.info("%s/%s: %s is the primary", database.customer, database.name, pod.name)
            await self._api.set_role(database, pod, role)

    async def _apply(self, manifests: Sequence[Manifest]) -> list[Manifest]:
        return [await self._api.apply(manifest) for manifest in manifests]

    async def _create_once(self, manifests: Sequence[Manifest]) -> None:
        for manifest in manifests:
            try:
                await self._api.create(manifest)
            except ConflictError:
                continue


def pod_scripts() -> dict[str, str]:
    """The scripts that start Redis and Sentinel, by file name."""
    folder = files("dbaas").joinpath("pod")
    return {each.name: each.read_text() for each in folder.iterdir() if each.name.endswith(".sh")}


async def _serve() -> None:
    async with kubernetes.from_inside() as api, httpx.AsyncClient(timeout=3) as http:
        operator = Operator(api, sentinel.named_primary, partial(exporter.followers, http), pod_scripts())
        running = asyncio.ensure_future(operator.run())
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, running.cancel)
        try:
            await running
        except asyncio.CancelledError:
            log.info("stopped")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    log.info("dbaas operator started")
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
