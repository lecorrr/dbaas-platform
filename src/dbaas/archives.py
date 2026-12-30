"""Looks after what the second site has of each database, and says what can be restored from it."""

import asyncio
import logging
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from dbaas.connection import Access, NoAnswerError
from dbaas.core import check, delivery, postgres, postgres_log, redis_log
from dbaas.core.archive import KIND, Archive, Delivery, new_archive, parse_archive, status_of
from dbaas.core.model import (
    API_VERSION,
    DATABASE_LABEL,
    Engine,
    Manifest,
    archive_name,
    parse_database,
    password_in,
)
from dbaas.core.postgres_log import ARCHIVE_LABEL, BaseBackup, LogState, Mark
from dbaas.core.redis import archivers
from dbaas.core.redis_log import Report
from dbaas.kubernetes import Kubernetes
from dbaas.rounds import Work

log = logging.getLogger("dbaas.archives")

# A file of the log is on its way for a minute or two. These are the marks of a quarter of an hour.
_REMEMBERED = 100

type Ask = Callable[[str], Awaitable[Report | None]]


class PostgresLog(Protocol):
    """What the platform can do with the log of a PostgreSQL. The module `marks` does it."""

    async def look(self, access: Access) -> LogState: ...

    async def leave(self, access: Access) -> Mark: ...

    async def order_checkpoint(self, access: Access) -> None: ...


@dataclass(frozen=True)
class _Database:
    order: Manifest
    cluster: Manifest


class Archives:
    def __init__(
        self,
        api: Kubernetes,
        log: PostgresLog,
        ask: Ask,
        is_reachable: Callable[[], bool],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """`ask` asks an archiver of a Redis. `is_reachable` says whether the second site is there."""
        self._api = api
        self._log = log
        self._ask = ask
        self._is_reachable = is_reachable
        self._now = now
        # By customer and archive. Whoever starts anew leaves a new one.
        self._marks: defaultdict[tuple[str, str], deque[Mark]] = defaultdict(lambda: deque(maxlen=_REMEMBERED))

    async def round(self, work: Work) -> None:
        databases, archives, clusters, base_backups = await asyncio.gather(
            self._api.list(API_VERSION, "Database"),
            self._api.list(API_VERSION, KIND),
            self._api.list(postgres.CLUSTER_API_VERSION, "Cluster", labels=DATABASE_LABEL),
            self._api.list(postgres.CLUSTER_API_VERSION, "Backup", labels=ARCHIVE_LABEL),
        )
        orders = {}
        for each in databases:
            metadata = each["metadata"]
            if "deletionTimestamp" not in metadata:
                orders[metadata["namespace"], archive_name(metadata["name"], metadata["uid"])] = each
        cluster_of = {(each["metadata"]["namespace"], each["metadata"]["name"]): each for each in clusters}
        backups_of = defaultdict(list)
        for each in base_backups:
            metadata = each["metadata"]
            backups_of[metadata["namespace"], metadata["labels"][ARCHIVE_LABEL]].append(each)
        there = {(each["metadata"]["namespace"], each["metadata"]["name"]): each for each in archives}
        for key in orders.keys() - there.keys():
            work.start("/".join(key), self._begin, orders[key])
        for key, archive in there.items():
            cluster = cluster_of.get((key[0], archive["spec"]["database"]), {})
            database = _Database(orders[key], cluster) if key in orders else None
            work.start("/".join(key), self._look_after, archive, backups_of[key], database)
        for key in self._marks.keys() - orders.keys():
            del self._marks[key]

    async def _begin(self, order: Manifest) -> None:
        await self._api.create(new_archive(parse_database(order)))

    async def _look_after(
        self, manifest: Manifest, backup_manifests: Sequence[Manifest], database: _Database | None
    ) -> None:
        """The database is None when it was deleted."""
        archive, order = parse_archive(manifest), None
        if archive.engine is Engine.REDIS:
            reports = await self._reports(database) if database else []
            archive = redis_log.kept(redis_log.extended(archive, reports), self._now())
            message = redis_log.trouble(archive, reports, self._now())
        else:
            base_backups = [postgres_log.parse_base_backup(each) for each in backup_manifests]
            for each in postgres_log.useless(base_backups, self._now()):
                await self._api.delete(postgres.CLUSTER_API_VERSION, "Backup", archive.customer, each.name)
            archive = postgres_log.kept(archive, base_backups)
            if database:
                archive, order = await self._follow(archive, base_backups, database)
            pair = postgres_log.comparable(archive, base_backups)
            archive = replace(archive, comparable=pair[1].id if pair else "")
            message = postgres_log.trouble(archive, base_backups, self._now())
        if database is None and not archive.ranges:
            await self._api.delete(API_VERSION, KIND, archive.customer, archive.name)
            log.info("%s/%s: nothing is left to be restored", archive.customer, archive.name)
            return
        about_checks = check.trouble(archive, self._now(), grows=database is not None)
        messages = [message if database else "its database is deleted", about_checks]
        status = status_of(archive, "; ".join(filter(None, messages)))
        if status != manifest.get("status", {}):
            await self._api.replace_status(manifest | {"status": status})
        if database and order:
            await self._order_base_backup(order, database.cluster)

    async def _order_base_backup(self, order: Manifest, cluster: Manifest) -> None:
        metadata = order["metadata"]
        primary = await self._api.get("v1", "Pod", metadata["namespace"], cluster["status"]["currentPrimary"])
        if postgres.has_sender(primary):
            await self._api.create(order)
            log.info("%s/%s: the base backup is ordered", metadata["namespace"], metadata["name"])

    async def _reports(self, database: _Database) -> list[Report]:
        reports = await asyncio.gather(*(self._ask(each) for each in archivers(parse_database(database.order))))
        return [each for each in reports if each]

    async def _follow(
        self, archive: Archive, base_backups: Sequence[BaseBackup], database: _Database
    ) -> tuple[Archive, Manifest | None]:
        """A PostgreSQL. This returns the order for a base backup, too, if one is due. On the way it leaves a mark."""
        if not database.cluster or postgres.is_new(database.cluster):
            # It may have to begin anew, and then it sends something else under the same names.
            return archive, None
        parsed = parse_database(database.order)
        secret = await self._api.get("v1", "Secret", parsed.customer, parsed.platform_secret)
        access = Access(parsed.address, password_in(secret))
        marks = self._marks[archive.customer, archive.name]
        try:
            state = await self._log.look(access)
            archive = self._decide(archive, state, database.cluster)
            if archive.delivery in {Delivery.GIVEN_UP, Delivery.RESUMES}:
                # What is written now gets nowhere.
                return archive, None
            if postgres_log.is_mark_due(marks, base_backups, state):
                marks.append(await self._log.leave(access))
            order = self._next_base_backup(archive, base_backups, database.cluster, state)
            # The next look orders it. By then the replicas have heard of the new checkpoint.
            is_too_early = order is not None and postgres_log.is_checkpoint_old(state)
            if is_too_early or postgres_log.is_file_overdue(marks, state):
                await self._log.order_checkpoint(access)
        except NoAnswerError as error:
            # It is new, or a failover is going on. If that lasts, the archive says how far behind it is.
            log.info("%s/%s: %s", archive.customer, archive.name, error)
            return archive, None
        mark = postgres_log.last_archived(marks, state)
        if mark:
            archive = postgres_log.extended(archive, base_backups, mark, state)
        return archive, None if is_too_early else order

    def _decide(self, before: Archive, state: LogState, cluster: Manifest) -> Archive:
        fails_since = postgres.log_fails_since(cluster)
        archive = delivery.decide(before, state, fails_since, is_there=self._is_reachable())
        if archive.delivery is not before.delivery:
            log.warning("%s/%s: the delivery of the log: %s", archive.customer, archive.name, archive.delivery)
        return archive

    def _next_base_backup(
        self, archive: Archive, base_backups: Sequence[BaseBackup], cluster: Manifest, state: LogState
    ) -> Manifest | None:
        since = cluster.get("status", {}).get("currentPrimaryTimestamp")
        if archive.delivery is not Delivery.WORKS or not since:
            return None
        primary_since = datetime.fromisoformat(since)
        return postgres_log.next_base_backup(archive, base_backups, state.present, primary_since, self._now())
