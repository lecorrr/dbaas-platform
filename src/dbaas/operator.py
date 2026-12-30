"""Makes every order true, and keeps it true.

In each round it looks at all customers, databases and pods, and does whatever is missing. It remembers nothing that it
could not find out again, so it can be stopped anywhere, and two of them can work at the same time.
"""

import asyncio
import logging
import os
import secrets
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib.resources import files

import httpx

from dbaas import exporter, kubernetes, marks, rounds, sentinel
from dbaas.connection import Access, NoAnswerError
from dbaas.core import archive, customer, postgres, postgres_restore, redis
from dbaas.core.archive import Delivery, NotRestorableError
from dbaas.core.model import (
    API_VERSION,
    CUSTOMER_LABEL,
    DATABASE_LABEL,
    Database,
    Engine,
    Manifest,
    Origin,
    Pod,
    Role,
    archive_name,
    parse_database,
    parse_pod,
    password_in,
)
from dbaas.core.postgres import Beginning
from dbaas.core.postgres_log import ARCHIVE_LABEL, parse_base_backup
from dbaas.core.state import Phase, Progress, judge, majority, role_changes, was_created
from dbaas.kubernetes import ConflictError, Kubernetes, NotFoundError
from dbaas.rounds import Work

log = logging.getLogger("dbaas.operator")

# How often everything is written again although no order has changed: somebody may have deleted or edited a part.
_REPAIR_AFTER = timedelta(seconds=30)


@dataclass(frozen=True)
class Questions:
    """What the operator asks the servers of a database. The modules `sentinel`, `exporter` and `marks` do that."""

    # A sentinel, for a database, with a password: the address of the primary.
    named_primary: Callable[[str, str, str], Awaitable[str | None]]
    # The primary of a PostgreSQL.
    followers: Callable[[str], Awaitable[set[str] | None]]
    log_files: Callable[[Access], Awaitable[Collection[str]]]


@dataclass(frozen=True)
class InPods:
    """What runs in the pods of a Redis and comes from us."""

    # By file name.
    scripts: Mapping[str, str]
    archiver_image: str


@dataclass(frozen=True)
class RedisAccess:
    addresses: Sequence[str]
    password: str


class Operator:
    def __init__(
        self,
        api: Kubernetes,
        ask: Questions,
        in_pods: InPods,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._api = api
        self._ask = ask
        self._in_pods = in_pods
        self._now = now
        # What was carried out last, and when.
        self._applied: dict[str, tuple[object, datetime]] = {}
        self._redis: dict[str, RedisAccess] = {}

    async def round(self, work: Work) -> None:
        namespaces, databases, pods, clusters = await asyncio.gather(
            self._api.list("v1", "Namespace", labels=CUSTOMER_LABEL),
            self._api.list(API_VERSION, "Database"),
            self._api.list("v1", "Pod", labels=DATABASE_LABEL),
            self._api.list(postgres.CLUSTER_API_VERSION, "Cluster", labels=DATABASE_LABEL),
        )
        # Not together with the clusters, but after them. `_describe` says why.
        archives = await self._api.list(API_VERSION, archive.KIND)
        # Nothing is read here that could be wrong with a single database: a mistake in this function stops everything.
        pods_of = defaultdict(list)
        for pod in pods:
            pods_of[pod["metadata"]["namespace"], pod["metadata"]["labels"][DATABASE_LABEL]].append(pod)
        cluster_of = {(each["metadata"]["namespace"], each["metadata"]["name"]): each for each in clusters}
        archive_of = {(each["metadata"]["namespace"], each["metadata"]["name"]): each for each in archives}
        customers = {each["metadata"]["name"] for each in namespaces if "deletionTimestamp" not in each["metadata"]}
        for name in customers:
            work.start(name, self._look_after_customer, name)
        for each in databases:
            namespace, name = each["metadata"]["namespace"], each["metadata"]["name"]
            if namespace in customers and "deletionTimestamp" not in each["metadata"]:
                cluster = cluster_of.get((namespace, name), {})
                its_archive = archive_of.get((namespace, archive_name(name, each["metadata"]["uid"])))
                work.start(
                    f"{namespace}/{name}", self._look_after, each, pods_of[namespace, name], cluster, its_archive
                )
        self._forget_all_but(customers | {each["metadata"]["uid"] for each in databases})

    def _forget_all_but(self, known: Set[str]) -> None:
        self._applied = {what: when for what, when in self._applied.items() if what in known}
        self._redis = {uid: access for uid, access in self._redis.items() if uid in known}

    def _is_due(self, what: str, state: object) -> bool:
        if what not in self._applied:
            return True
        applied, at = self._applied[what]
        return applied != state or self._now() - at >= _REPAIR_AFTER

    async def _look_after_customer(self, name: str) -> None:
        if not self._is_due(name, None):
            return
        await self._api.merge("v1", "Namespace", "", name, {"metadata": {"labels": customer.NAMESPACE_LABELS}})
        await self._apply([*customer.boundaries(name), postgres.patience(name), *postgres.object_stores(name)])
        quota = await self._api.apply(customer.quota(name))
        if customer.is_too_early(quota):
            # The next round makes a new one.
            await self._api.delete("v1", "ResourceQuota", name, quota["metadata"]["name"])
        elif "used" in quota.get("status", {}):
            self._applied[name] = (None, self._now())

    async def _look_after(
        self, manifest: Manifest, pod_manifests: Sequence[Manifest], cluster: Manifest, its_archive: Manifest | None
    ) -> None:
        database, before = parse_database(manifest), manifest.get("status", {})
        pods = [parse_pod(pod) for pod in pod_manifests]
        if database.uid in self._redis and (was_created(before) or any(pod.ready for pod in pods)):
            # Before anything that can fail: a failover does not wait for a repair. But the sentinels of a new database
            # name its primary before that has started, and nobody may write to it earlier than that.
            await self._point_to_primary(database, pods, self._redis[database.uid])
        unfinished, failure, beginning = "", "", None
        if database.engine is Engine.POSTGRESQL:
            pods, unfinished = await self._look_into_postgres(pods, cluster)
        try:
            beginning = await self._beginning(database, pods, cluster, is_new=not was_created(before))
            if cluster and beginning.is_new:
                doubt = "not known yet whether it has everything" if beginning.must_read else "not handed over yet"
                unfinished = unfinished or f"it is {doubt}"
                beginning, failure = await self._examine(database, pods, cluster, beginning)
        except NotRestorableError as error:
            unfinished = str(error)
        status = judge(database, pods, before, self._now(), Progress(unfinished, failure))
        if status != before:
            await self._api.replace_status(manifest | {"status": status})
            log.info("%s/%s: %s, %s", database.customer, database.name, status["phase"], status["message"])
        if failure:
            # When nothing is left of it, it is made once more.
            await self._api.delete_unchanged(cluster)
            self._applied.pop(database.uid, None)
            return
        delivery = archive.parse_archive(its_archive).delivery if its_archive else Delivery.WORKS
        order = (database.generation, delivery, beginning)
        if beginning is not None and self._is_due(database.uid, order):
            await self._apply(customer.access_to_password(database))
            outdated = None
            if database.engine is Engine.POSTGRESQL:
                # CloudNativePG replaces its servers itself.
                await self._describe(database, beginning, delivery, cluster)
            else:
                outdated = await self._carry_out(database, pods, is_new=not was_created(before))
            self._applied[database.uid] = (order, self._now())
            if outdated and status["phase"] == Phase.READY:
                await self._api.evict(database, outdated)
                log.info("%s/%s: %s is replaced", database.customer, database.name, outdated.name)

    async def _beginning(
        self, database: Database, pods: Sequence[Pod], cluster: Manifest, *, is_new: bool
    ) -> Beginning:
        """What the first server of a PostgreSQL begins with. Raises NotRestorableError as long as there is nothing.

        The first server of a Redis finds that out by itself. Before there is one, this waits until the second site has
        that moment, and afterwards it does not matter any more whether the archive still offers it.
        """
        if "deletionTimestamp" in cluster.get("metadata", {}):
            raise NotRestorableError("its servers and disks are being deleted")
        if cluster:
            beginning = postgres.beginning_of(cluster)
            # One of us that was asleep may have described it once more as if it were new.
            return beginning if is_new else _settled(beginning)
        if database.engine is Engine.POSTGRESQL and not is_new:
            raise NotRestorableError(f"its servers and disks are gone, and {database.archive} has what was on them")
        has_begun = database.engine is Engine.REDIS and pods
        if database.origin and is_new and not has_begun:
            return await self._beginning_at(database, database.origin)
        return postgres.EMPTY

    async def _beginning_at(self, database: Database, origin: Origin) -> Beginning:
        try:
            manifest = await self._api.get(API_VERSION, archive.KIND, database.customer, origin.archive)
        except NotFoundError as error:
            raise NotRestorableError(f"there is no archive {origin.archive}") from error
        found = archive.parse_archive(manifest)
        archive.require_same_kind(found, database)
        if database.engine is Engine.REDIS:
            archive.range_with(found, origin.moment)
            return postgres.EMPTY
        label = f"{ARCHIVE_LABEL}={found.name}"
        backups = await self._api.list(
            postgres.CLUSTER_API_VERSION, "Backup", labels=label, namespace=database.customer
        )
        return postgres_restore.beginning(found, [parse_base_backup(each) for each in backups], origin.moment)

    async def _examine(
        self, database: Database, pods: Sequence[Pod], cluster: Manifest, beginning: Beginning
    ) -> tuple[Beginning, str]:
        """Whether the first server of a new PostgreSQL has everything that it shall begin with.

        Returns how to describe the database from now on, and why it has to begin anew, if it has to.
        """
        primary = _primary(pods)
        if primary is None:
            return beginning, "its first server could not be made" if postgres.has_failed(cluster) else ""
        if beginning.must_read:
            if primary.name != postgres.first_server(database):
                return beginning, "another server took over before it was known whether it has everything"
            secret = await self._api.get("v1", "Secret", database.customer, database.platform_secret)
            try:
                files = await self._ask.log_files(Access(primary.address, password_in(secret)))
            except NoAnswerError:
                return beginning, ""
            missing = postgres_restore.missing(files, beginning.must_read)
            if missing:
                return beginning, f"the second site did not deliver the end of its log (files missing: {missing})"
        return _settled(beginning), ""

    async def _describe(self, database: Database, beginning: Beginning, delivery: Delivery, cluster: Manifest) -> None:
        """Tells CloudNativePG what to run.

        Two of us work at the same time, and one may have been asleep. If it carried out an old decision after the other
        one has carried out the next, log would be thrown away that the archive counts on. So this fails with
        ConflictError if the cluster has changed since it was read, and the decision was read after that.
        """
        await self._create_once([postgres.platform_secret(database, secrets.token_hex(24))])
        description = postgres.cluster(database, beginning, delivery)
        if cluster:
            description["metadata"]["resourceVersion"] = cluster["metadata"]["resourceVersion"]
        await self._api.apply(description)

    async def _carry_out(self, database: Database, pods: Sequence[Pod], *, is_new: bool) -> Pod | None:
        """For a Redis. Returns a server that has to be replaced, if there is one."""
        if is_new:
            # And never later. The servers of a database that works would not know another password.
            theirs, ours = secrets.token_hex(24), secrets.token_hex(24)
            await self._create_once(redis.secrets(database, customer_password=theirs, platform_password=ours))
        platform_secret = await self._api.get("v1", "Secret", database.customer, database.platform_secret)
        services = await self._apply(redis.server_services(database))
        addresses = [service["spec"]["clusterIP"] for service in services]
        self._redis[database.uid] = RedisAccess(addresses, password_in(platform_secret))
        await self._apply(redis.customer_services(database))
        workload = redis.workload(database, addresses, self._in_pods.scripts, self._in_pods.archiver_image)
        *_, stateful_set = await self._apply(workload)
        return redis.next_to_replace(stateful_set, pods)

    async def _look_into_postgres(self, pods: list[Pod], cluster: Manifest) -> tuple[list[Pod], str]:
        """Pods that are ready are not a database that is. Here is what else there is to know."""
        unfinished = postgres.unfinished(cluster)
        primary = _primary(pods)
        if primary is None:
            return pods, unfinished
        followers = await self._ask.followers(primary.address)
        if followers is None:
            return pods, unfinished or "the primary does not say who follows it"
        return postgres.mark_lost(pods, followers), unfinished

    async def _point_to_primary(self, database: Database, pods: Sequence[Pod], access: RedisAccess) -> None:
        servers = redis.servers(database)
        if database.highly_available:
            votes = [self._ask.named_primary(each, database.name, access.password) for each in access.addresses]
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


def _primary(pods: Sequence[Pod]) -> Pod | None:
    return next((pod for pod in pods if pod.ready and pod.role is Role.PRIMARY), None)


def _settled(beginning: Beginning) -> Beginning:
    return Beginning(beginning.parts, is_new=False)


def pod_scripts() -> dict[str, str]:
    """The scripts that start Redis and Sentinel, by file name."""
    folder = files("dbaas").joinpath("pod")
    return {each.name: each.read_text() for each in folder.iterdir() if each.name.endswith(".sh")}


async def _serve() -> None:
    async with kubernetes.from_inside() as api, httpx.AsyncClient(timeout=3) as http:
        in_pods = InPods(pod_scripts(), os.environ["ARCHIVER_IMAGE"])
        ask = Questions(sentinel.named_primary, partial(exporter.followers, http), marks.files)
        operator = Operator(api, ask, in_pods)
        await rounds.repeat(operator.round)


def main() -> None:
    rounds.begin_log("operator")
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
