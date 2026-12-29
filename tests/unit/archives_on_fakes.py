"""What looks after the archives, with a Kubernetes, databases and a second site that are not there."""

import asyncio
from datetime import UTC, datetime, timedelta

from unit.fake_kubernetes import FakeKubernetes, KilledError

from dbaas.archives import Archives
from dbaas.connection import Access, NoAnswerError
from dbaas.core.archive import Range
from dbaas.core.model import DATABASE_LABEL, Manifest
from dbaas.core.postgres_log import LogState, Mark, silence
from dbaas.core.redis_log import Report
from dbaas.rounds import Work

NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)
SECONDS, MINUTES, HOURS, DAYS = (timedelta(**{unit: 1}) for unit in ("seconds", "minutes", "hours", "days"))


class Primary:
    """A PostgreSQL that sends its log to the second site, one file after the other."""

    def __init__(self, site: "Site") -> None:
        self._site = site
        self.answers = True
        self.timeline = 1
        self.file = 5
        self.is_empty = True
        self.archived = 4
        self.last_transaction = 700
        self.marks = 0
        # It has just started, and has not looked at the clock since.
        self.overlooks_the_minute = False
        self.checkpoints = 0

    def name(self, file: int) -> str:
        return f"{self.timeline:08X}00000000{file:08X}"

    def write(self) -> None:
        self.last_transaction += 1
        self.is_empty = False

    def send(self) -> None:
        """What happens to a file after a minute, if there is anything in it."""
        if not self.is_empty and not self.overlooks_the_minute:
            self.archived, self.file, self.is_empty = self.file, self.file + 1, True

    async def look(self, access: Access) -> LogState:
        self._let_in(access)
        present = self.last_transaction + 1
        return LogState(
            at=self._site.now,
            transactions=f"{present}:{present}:",
            archived=self.name(self.archived),
            present=self.name(self.file),
            waiting=0,
            closes_after=60,
        )

    async def leave(self, access: Access) -> Mark:
        self._let_in(access)
        before = f"{self.last_transaction + 1}:{self.last_transaction + 1}:"
        self.write()
        self.marks += 1
        quiet = silence(before, self.last_transaction)
        return Mark(self._site.now, f"0/{self.file:X}000060", self.name(self.file), quiet)

    async def order_checkpoint(self, access: Access) -> None:
        self._let_in(access)
        self.checkpoints += 1
        self.overlooks_the_minute = False
        self.send()

    def _let_in(self, access: Access) -> None:
        assert access == Access("orders-rw.shop.svc", "ours")
        if not self.answers:
            raise NoAnswerError("nobody there")


class Site:
    def __init__(self) -> None:
        self.now = NOON
        self.kubernetes = FakeKubernetes()
        self.kubernetes.clock = lambda: self.now
        self.kubernetes.order("orders", "postgresql", "18")
        self.kubernetes.get("databases", "orders")["metadata"]["uid"] = "0a1b2c3d-4e5f"
        self._add("secrets", "orders-platform", {"stringData": {"password": "ours"}})
        self._add("clusters", "orders", {"status": {"currentPrimaryTimestamp": f"{NOON.isoformat()}"}})
        self.primary = Primary(self)
        # What the archivers of a Redis say. The others do not answer.
        self.reports: dict[str, Report] = {}
        self.archives = self.new_archives()

    def _add(self, plural: str, name: str, content: Manifest) -> None:
        metadata = {"namespace": "shop", "name": name, "labels": {DATABASE_LABEL: "orders"}}
        self.kubernetes._store(plural, {"metadata": metadata, **content})

    def new_archives(self) -> Archives:
        return Archives(self.kubernetes.api(), self.primary, self._ask, lambda: self.now)

    async def _ask(self, archiver: str) -> Report | None:
        assert archiver in {f"carts-{number}.shop.svc:8080" for number in range(3)}
        return self.reports.get(archiver)

    def deliver(self, server: int, first: timedelta, last: timedelta) -> None:
        """The archiver of this server has sent everything of that time, counted from noon."""
        session = Range(NOON + first, NOON + last, bases=(NOON + first,))
        before = self.reports.get(f"carts-{server}.shop.svc:8080", Report((), ""))
        self.reports[f"carts-{server}.shop.svc:8080"] = Report((*before.sessions, session), "")

    def round(self) -> None:
        async def one_round() -> None:
            async with asyncio.TaskGroup() as tasks:
                await self.archives.round(Work(tasks))

        try:
            asyncio.run(one_round())
        except* KilledError:
            self.archives = self.new_archives()

    def pass_time(self, time: timedelta, *, busy: bool = False, step: timedelta = 10 * SECONDS) -> None:
        for _ in range(time // step):
            self.now += step
            if busy:
                self.primary.write()
            self.round()
            if (self.now - NOON) % MINUTES < step:
                self.primary.send()
            self._finish_base_backups()

    def _finish_base_backups(self) -> None:
        for name in self.kubernetes.names("backups"):
            status = {"phase": "completed", "stoppedAt": f"{self.now:%Y-%m-%dT%H:%M:%SZ}", "backupId": name}
            place = {"beginWal": self.primary.name(self.primary.file), "endLSN": f"0/{self.primary.file:X}000050"}
            self.kubernetes.get("backups", name).setdefault("status", status | place)

    @property
    def status(self) -> Manifest:
        return self.status_of("orders-0a1b2c3d")

    def status_of(self, archive: str) -> Manifest:
        status: Manifest = self.kubernetes.get("archives", archive).get("status", {})
        return status

    def range(self, number: int = 0) -> tuple[datetime, datetime]:
        one = self.status["ranges"][number]
        return datetime.fromisoformat(one["from"]), datetime.fromisoformat(one["until"])
