"""Looks after what the second site has of each database, and says what can be restored from it."""

import asyncio
import logging
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from dbaas.core.archive import KIND, Archive, new_archive, parse_archive, status_of
from dbaas.core.model import (
    API_VERSION,
    DATABASE_LABEL,
    Engine,
    Manifest,
    archive_name,
    parse_database,
    password_in,
)
from dbaas.core.postgres import CLUSTER_API_VERSION
from dbaas.core.postgres_log import (
    ARCHIVE_LABEL,
    BaseBackup,
    LogState,
    Mark,
    extended,
    is_base_backup_due,
    is_mark_due,
    kept,
    last_archived,
    new_base_backup,
    parse_base_backup,
    trouble,
    useless,
)
from dbaas.kubernetes import Kubernetes
from dbaas.marks import Access, NoAnswerError
from dbaas.rounds import Work

log = logging.getLogger("dbaas.archives")

# A file of the log is on its way for a minute or two. These are the marks of a quarter of an hour.
_REMEMBERED = 100

type Look = Callable[[Access], Awaitable[LogState]]
type Leave = Callable[[Access], Awaitable[Mark]]


@dataclass(frozen=True)
class _Database:
    order: Manifest
    cluster: Manifest


class Archives:
    def __init__(
        self,
        api: Kubernetes,
        look: Look,
        leave: Leave,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._api = api
        self._look = look
        self._leave = leave
        self._now = now
        # By customer and archive. Whoever starts anew leaves a new one.
        self._marks: defaultdict[tuple[str, str], deque[Mark]] = defaultdict(lambda: deque(maxlen=_REMEMBERED))

    async def round(self, work: Work) -> None:
        databases, archives, clusters, base_backups = await asyncio.gather(
            self._api.list(API_VERSION, "Database"),
            self._api.list(API_VERSION, KIND),
            self._api.list(CLUSTER_API_VERSION, "Cluster", labels=DATABASE_LABEL),
            self._api.list(CLUSTER_API_VERSION, "Backup", labels=ARCHIVE_LABEL),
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
        database = parse_database(order)
        if database.engine is Engine.POSTGRESQL:
            await self._api.create(new_archive(database))

    async def _look_after(
        self, manifest: Manifest, backup_manifests: Sequence[Manifest], database: _Database | None
    ) -> None:
        """The database is None when it was deleted."""
        base_backups = [parse_base_backup(each) for each in backup_manifests]
        archive = kept(parse_archive(manifest), base_backups)
        for each in useless(base_backups, self._now()):
            await self._api.delete(CLUSTER_API_VERSION, "Backup", archive.customer, each.name)
        if database:
            archive = await self._follow(archive, base_backups, database)
            message = trouble(archive, base_backups, self._now())
        elif any(each.first for each in base_backups):
            message = "its database is deleted"
        else:
            await self._api.delete(API_VERSION, KIND, archive.customer, archive.name)
            log.info("%s/%s: nothing is left to be restored", archive.customer, archive.name)
            return
        status = status_of(archive, message)
        if status != manifest.get("status", {}):
            await self._api.replace_status(manifest | {"status": status})

    async def _follow(self, archive: Archive, base_backups: Sequence[BaseBackup], database: _Database) -> Archive:
        """What can be restored by now. On the way it leaves a mark and orders a base backup, if they are due."""
        parsed = parse_database(database.order)
        secret = await self._api.get("v1", "Secret", parsed.customer, parsed.platform_secret)
        access = Access(parsed.address, password_in(secret))
        marks = self._marks[archive.customer, archive.name]
        try:
            state = await self._look(access)
            if is_mark_due(marks, base_backups, state):
                marks.append(await self._leave(access))
        except NoAnswerError as error:
            # It is new, or a failover is going on. If that lasts, the archive says how far behind it is.
            log.info("%s/%s: %s", archive.customer, archive.name, error)
            return archive
        since = database.cluster.get("status", {}).get("currentPrimaryTimestamp")
        if since and is_base_backup_due(base_backups, marks[-1].file, datetime.fromisoformat(since), self._now()):
            await self._api.create(new_base_backup(archive, self._now()))
            log.info("%s/%s: a base backup is ordered", archive.customer, archive.name)
        mark = last_archived(marks, state)
        return extended(archive, base_backups, mark, state) if mark else archive
