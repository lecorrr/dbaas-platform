"""Restores every new backup, by itself and from the one before it, and compares. `core/check.py` says why.

It does one after the other, for the whole platform. They are in nobody's way then, and they are not in a hurry.
"""

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from dbaas.connection import Access, NoAnswerError
from dbaas.core import check, postgres, postgres_log, postgres_restore, redis_check
from dbaas.core.archive import KIND, Archive, Check, Result, fields_of, parse_archive
from dbaas.core.check import Contents, FailedError, PostponedError, Restored
from dbaas.core.model import API_VERSION, Engine, Manifest
from dbaas.kubernetes import Kubernetes, NotFoundError
from dbaas.rounds import Work

log = logging.getLogger("dbaas.checks")

_LOOK_AGAIN_SECONDS = 2
_GONE_WITHIN = timedelta(minutes=2)
# CloudNativePG says that a PostgreSQL is ready a little before our role in it has its new password.
_LETS_US_IN_WITHIN = timedelta(minutes=2)
# What a backup is restored into.
_KINDS = {Engine.POSTGRESQL: (postgres.CLUSTER_API_VERSION, "Cluster"), Engine.REDIS: ("v1", "Pod")}


class Clock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


@dataclass(frozen=True)
class InPod:
    """What runs in the pod for a Redis and comes from us."""

    script: str
    archiver_image: str


class Checks:
    def __init__(
        self,
        api: Kubernetes,
        read_postgres: Callable[[Access], Awaitable[Contents]],
        is_reachable: Callable[[], bool],
        in_pod: InPod,
        clock: Clock,
    ) -> None:
        """`is_reachable` says whether the second site answers."""
        self._api = api
        self._read_postgres = read_postgres
        self._is_reachable = is_reachable
        self._in_pod = in_pod
        self._clock = clock
        # Somebody may have been killed in the middle of one.
        self._is_clean = False
        # When there was a check last that came to nothing, by the uid of the archive.
        self._tried: dict[str, datetime] = {}

    def round(self, work: Work) -> None:
        work.start("a check", self._do_next)

    async def _do_next(self) -> None:
        if not self._is_reachable():
            return
        manifests = {each["metadata"]["uid"]: each for each in await self._api.list(API_VERSION, KIND)}
        archives = _readable(manifests.values())
        if not self._is_clean:
            for each in archives:
                await self._remove(each)
            self._is_clean = True
        self._tried = {uid: at for uid, at in self._tried.items() if uid in manifests}
        archive = check.next_one(archives, self._tried, self._clock.now())
        if archive is None:
            return
        self._tried[archive.uid] = self._clock.now()
        try:
            found = await self._check(archive)
        except PostponedError as error:
            log.info("%s/%s: no check: %s", archive.customer, archive.name, error)
            return
        # An empty field takes away what the last check has left there.
        fields = {"message": None, "seconds": None} | fields_of(found)
        await self._api.merge_status(manifests[archive.uid], {"check": fields})
        # From now on the archive itself says when that was. Whoever deletes it from there gets the next check at once.
        del self._tried[archive.uid]

    async def _check(self, archive: Archive) -> Check:
        """What is wrong at the first time may be a server that has just died. So it is done once more."""
        found = await self._compare(archive)
        if found.result is not Result.EQUAL:
            found = await self._compare(archive)
        return found

    async def _compare(self, archive: Archive) -> Check:
        compare = self._compare_redis if archive.engine is Engine.REDIS else self._compare_postgres
        try:
            found = check.judge(archive, *await compare(archive), self._clock.now())
        except FailedError as error:
            found = Check(self._clock.now(), archive.comparable, Result.FAILED, str(error))
        level = logging.INFO if found.result is Result.EQUAL else logging.WARNING
        words = f"{found.result}, {found.message or f'after {found.seconds} s'}"
        log.log(level, "%s/%s: the check of %s: %s", archive.customer, archive.name, found.backup, words)
        return found

    async def _compare_redis(self, archive: Archive) -> tuple[Restored, Restored]:
        began = self._clock.now()
        scratch = redis_check.scratch(archive, self._in_pod.archiver_image, self._in_pod.script)
        async with self._made_for_now(archive, scratch):
            while True:
                pods = await self._pods(archive, began)
                if not pods:
                    raise PostponedError("its pod is gone")
                if pods[0]["status"]["phase"] == "Succeeded":
                    by_itself, with_the_log = redis_check.contents_in(pods[0])
                    seconds = self._seconds_since(began)
                    return Restored(by_itself, seconds), Restored(with_the_log, seconds)
                await self._clock.sleep(_LOOK_AGAIN_SECONDS)

    async def _compare_postgres(self, archive: Archive) -> tuple[Restored, Restored]:
        base_backups = await self._api.list(
            postgres.CLUSTER_API_VERSION,
            "Backup",
            labels=f"{postgres_log.ARCHIVE_LABEL}={archive.name}",
            namespace=archive.customer,
        )
        pair = postgres_log.comparable(archive, [postgres_log.parse_base_backup(each) for each in base_backups])
        if pair is None:
            raise PostponedError("its base backups are gone")
        former, latest = pair
        found = []
        for each in (latest, former):
            try:
                found.append(await self._restore(archive, each, latest))
            except FailedError as error:
                raise FailedError(f"{each.name}: {error}") from error
        by_itself, with_the_log = found
        return by_itself, with_the_log

    async def _restore(
        self, archive: Archive, begins_with: postgres_log.BaseBackup, until: postgres_log.BaseBackup
    ) -> Restored:
        began, database = self._clock.now(), postgres_restore.scratch_database(archive)
        scratch = postgres_restore.scratch(archive, begins_with, until)
        async with self._made_for_now(archive, scratch) as created:
            password = secrets.token_hex(24)
            await self._api.create(postgres_restore.scratch_secret(archive, created, password))
            while True:
                await self._pods(archive, began)
                cluster = await self._api.get(*_KINDS[archive.engine], database.customer, database.name)
                if not postgres.unfinished(cluster):
                    break
                await self._clock.sleep(_LOOK_AGAIN_SECONDS)
            contents = await self._read(archive, began, Access(database.address, password))
            return Restored(contents, self._seconds_since(began))

    async def _read(self, archive: Archive, began: datetime, access: Access) -> Contents:
        ready = self._clock.now()
        while True:
            await self._pods(archive, began)
            try:
                return await self._read_postgres(access)
            except NoAnswerError as error:
                # Customers can shut their own database. All others wait for the end of this check.
                if self._clock.now() - ready >= _LETS_US_IN_WITHIN:
                    raise FailedError(str(error)) from error
            await self._clock.sleep(_LOOK_AGAIN_SECONDS)

    async def _pods(self, archive: Archive, began: datetime) -> list[Manifest]:
        """Raises an error if waiting for them is of no use."""
        if not self._is_reachable():
            raise PostponedError("the second site is away")
        label = f"{check.CHECK_LABEL}={archive.name}"
        pods = await self._api.list("v1", "Pod", labels=label, namespace=archive.customer)
        check.look_at(pods, began, self._clock.now())
        return pods

    def _seconds_since(self, began: datetime) -> int:
        return round((self._clock.now() - began).total_seconds())

    @asynccontextmanager
    async def _made_for_now(self, archive: Archive, scratch: Manifest) -> AsyncIterator[Manifest]:
        """Leaves nothing of it behind."""
        self._is_clean = False
        try:
            yield await self._api.create(scratch)
        finally:
            await self._remove(archive)
            self._is_clean = True

    async def _remove(self, archive: Archive) -> None:
        """Waits until all of it is gone, because the next one has the same name."""
        metadata, began = check.scratch_metadata(archive), self._clock.now()
        what = (*_KINDS[archive.engine], metadata["namespace"], metadata["name"])
        with suppress(NotFoundError):
            await self._api.delete(*what)
            while self._clock.now() - began < _GONE_WITHIN:
                await self._api.get(*what)
                await self._clock.sleep(_LOOK_AGAIN_SECONDS)
            # Its server is away. The archives of others do not wait for that one.
            log.warning("%s/%s is still there", metadata["namespace"], metadata["name"])


def _readable(manifests: Iterable[Manifest]) -> list[Archive]:
    """Leaves out those that this version does not understand. What looks after the archives says which ones."""
    archives = []
    for each in manifests:
        with suppress(KeyError, ValueError):
            archives.append(parse_archive(each))
    return archives
