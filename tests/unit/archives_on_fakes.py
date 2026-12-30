"""What looks after the archives, with a Kubernetes, databases and a second site that are not there."""

import asyncio
from datetime import UTC, datetime, timedelta

from unit.fake_kubernetes import FakeKubernetes, KilledError

from dbaas.archives import Archives
from dbaas.connection import Access, NoAnswerError
from dbaas.core.archive import Range
from dbaas.core.model import DATABASE_LABEL, Manifest, archive_name
from dbaas.core.postgres_log import LogState, Mark, silence
from dbaas.core.redis_log import Report
from dbaas.rounds import Work

NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)
SECONDS, MINUTES, HOURS, DAYS = (timedelta(**{unit: 1}) for unit in ("seconds", "minutes", "hours", "days"))


class Primary:
    """A PostgreSQL whose log goes to the second site, one file after the other."""

    def __init__(self, site: "Site") -> None:
        self._site = site
        self.answers = True
        self.timeline = 1
        self.file = 5
        self.is_empty = True
        # Files that are closed and have not been sent, and the last one that has.
        self.waiting: list[str] = []
        self.archived = self.name(4)
        self.last_transaction = 700
        self.marks = 0
        self.has_replicas = True
        # After how many seconds it closes a file, and with 0 it throws its log away. The operator decides that.
        self.closes_after = 60
        self.opened = NOON
        # It has just started, and has not looked at the clock since.
        self.overlooks_the_minute = False
        self.checkpoints = 0
        # Its last checkpoint, and the file that it is in. A replica begins a base backup there. As long as nobody
        # writes, no other one comes.
        self.checkpoint, self.checkpoint_at = self.name(5), NOON
        self.has_changed = False

    def name(self, file: int) -> str:
        return f"{self.timeline:08X}00000000{file:08X}"

    def write(self) -> None:
        self.last_transaction += 1
        self.has_changed = True
        self._use_file()

    def _use_file(self) -> None:
        if self.is_empty:
            self.is_empty, self.opened = False, self._site.now

    def write_much(self, files: int) -> None:
        """So much that this many files are full."""
        for _ in range(files):
            self.write()
            self.close()

    def close(self) -> None:
        self.waiting.append(self.name(self.file))
        self.file, self.is_empty = self.file + 1, True

    def send(self) -> None:
        """What happens to a file after a minute, if there is anything in it."""
        is_time = self.closes_after and self._site.now - self.opened >= self.closes_after * SECONDS
        if is_time and not self.is_empty and not self.overlooks_the_minute:
            self.close()
        while self.waiting and (self._site.takes_files or not self.closes_after):
            sent = self.waiting.pop(0)
            self.archived = "" if sent.endswith(".history") else sent
            if self.closes_after:
                self._site.log[sent] = self._site.now

    def move(self) -> None:
        """Another server is the primary now. What the former one had not sent is not its business."""
        self.timeline += 1
        self.waiting, self.is_empty, self.opened = [f"{self.timeline:08X}.history"], True, self._site.now

    async def look(self, access: Access) -> LogState:
        self._let_in(access)
        present = self.last_transaction + 1
        return LogState(
            at=self._site.now,
            transactions=f"{present}:{present}:",
            archived=self.archived,
            present=self.name(self.file),
            waiting=len(self.waiting),
            closes_after=self.closes_after,
            replicated=f"0/{self.file:X}000070" if self.has_replicas else "",
            checkpoint=self.checkpoint_at,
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
        self.make_checkpoint()
        self.overlooks_the_minute = False
        self.send()

    def make_checkpoint(self) -> None:
        """It is in the log, too, and so it can be all that there is in a file."""
        self.checkpoint, self.checkpoint_at = self.name(self.file), self._site.now
        self.has_changed = False
        self._use_file()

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
        self._add("clusters", "orders", {"status": self._led_by("orders-1", since=NOON)})
        for number in (1, 2, 3):
            self._add("pods", f"orders-{number}", {"spec": {"initContainers": [{"name": "plugin-barman-cloud"}]}})
        # The second site: whether it answers, whether it takes anything, and since when it has which file of the log.
        self.is_reachable = True
        self.is_full = False
        self.operator_sleeps = False
        self.log: dict[str, datetime] = {}
        self.primary = Primary(self)
        # What the archivers of a Redis say. The others do not answer.
        self.reports: dict[str, Report] = {}
        self.archives = self.new_archives()

    def _add(self, plural: str, name: str, content: Manifest) -> None:
        metadata = {"namespace": "shop", "name": name, "labels": {DATABASE_LABEL: "orders"}}
        self.kubernetes._store(plural, {"metadata": metadata, **content})

    @property
    def takes_files(self) -> bool:
        return self.is_reachable and not self.is_full

    def new_archives(self) -> Archives:
        return Archives(self.kubernetes.api(), self.primary, self._ask, lambda: self.is_reachable, lambda: self.now)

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
            if not self.operator_sleeps:
                self.carry_out()
            if self.primary.has_changed and (self.now - NOON) % (5 * MINUTES) < step:
                self.primary.make_checkpoint()
            self.log = {file: sent for file, sent in self.log.items() if self.now - sent <= 9 * DAYS}
            self.primary.send()
            self.judge_delivery()
            self.finish_base_backups()

    def carry_out(self) -> None:
        """What the operator does when it sees what the archive says."""
        order = self.kubernetes.objects.get(("databases", "shop", "orders"))
        if order:
            status = self.status_of(archive_name("orders", order["metadata"]["uid"]))
            self.primary.closes_after = {"waits": 3600, "given up": 0}.get(status.get("delivery", ""), 60)

    def move_primary(self) -> None:
        self.primary.move()
        self.kubernetes.get("clusters", "orders")["status"] = self._led_by("orders-2", since=self.now)

    @staticmethod
    def _led_by(server: str, since: datetime) -> Manifest:
        return {"currentPrimary": server, "currentPrimaryTimestamp": since.isoformat()}

    def judge_delivery(self) -> None:
        """What CloudNativePG says about it."""
        cluster = self.kubernetes.objects.get(("clusters", "shop", "orders"))
        if cluster is None:
            return
        works = "False" if self.primary.waiting else "True"
        before = {each["status"]: each for each in cluster["status"].get("conditions", [])}
        new = {"type": "ContinuousArchiving", "status": works, "lastTransitionTime": f"{self.now:%Y-%m-%dT%H:%M:%SZ}"}
        cluster["status"]["conditions"] = [before.get(works, new)]

    def finish_base_backups(self) -> None:
        for name in self.kubernetes.names("backups"):
            backup = self.kubernetes.get("backups", name)
            if "status" in backup:
                continue
            if not self.takes_files:
                backup["status"] = {"phase": "failed", "error": "no space"}
                continue
            if backup["spec"]["target"] == "primary":
                self.primary.make_checkpoint()
            backup["status"] = {
                "phase": "completed",
                "stoppedAt": f"{self.now:%Y-%m-%dT%H:%M:%SZ}",
                "backupId": name,
                "beginWal": self.primary.checkpoint,
                "endLSN": f"0/{self.primary.file:X}000050",
            }

    @property
    def status(self) -> Manifest:
        return self.status_of("orders-0a1b2c3d")

    def status_of(self, archive: str) -> Manifest:
        status: Manifest = self.kubernetes.get("archives", archive).get("status", {})
        return status

    def range(self, number: int = 0) -> tuple[datetime, datetime]:
        one = self.status["ranges"][number]
        return datetime.fromisoformat(one["from"]), datetime.fromisoformat(one["until"])

    def missing(self) -> set[str]:
        """Files of the log that the archive counts on, and that the second site does not have."""
        needed = set()
        for span in self.status.get("ranges", []):
            last = int(span["lsn"].removeprefix("0/"), 16) >> 24
            for name in self.kubernetes.names("backups"):
                status = self.kubernetes.get("backups", name)["status"]
                if status["phase"] != "completed" or int(status["beginWal"][:8], 16) != span["timeline"]:
                    continue
                complete = datetime.fromisoformat(status["stoppedAt"]) + 1 * SECONDS
                if datetime.fromisoformat(span["from"]) <= complete <= datetime.fromisoformat(span["until"]):
                    first = int(status["beginWal"][8:], 16)
                    needed |= {f"{status['beginWal'][:8]}{file:016X}" for file in range(first, last + 1)}
        return needed - self.log.keys()
