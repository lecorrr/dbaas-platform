import asyncio
from datetime import UTC, datetime, timedelta

import pytest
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
        return LogState(self._site.now, f"{present}:{present}:", self.name(self.archived), self.name(self.file))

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


@pytest.fixture
def site() -> Site:
    return Site()


def test_a_minute_after_its_creation_a_database_gets_a_base_backup_and_can_be_restored_since(site: Site) -> None:
    site.round()
    assert site.kubernetes.names("archives") == {"orders-0a1b2c3d"}
    site.pass_time(50 * SECONDS)
    assert site.kubernetes.names("backups") == set()
    assert site.status == {"message": "nothing can be restored yet"}
    site.pass_time(10 * SECONDS)
    assert site.kubernetes.names("backups") == {"orders-0a1b2c3d-261201120100"}
    site.pass_time(3 * MINUTES)
    first, last = site.range()
    assert first == NOON + 61 * SECONDS
    assert last >= site.now - 11 * SECONDS
    assert "message" not in site.status


def test_the_second_base_backup_can_be_compared_with_the_first_one(site: Site) -> None:
    site.pass_time(9 * MINUTES)
    assert "comparable" not in site.status
    site.pass_time(5 * MINUTES)
    _, second = sorted(site.kubernetes.names("backups"))
    assert site.status["comparable"] == second


def test_nothing_is_written_for_a_database_that_nobody_uses(site: Site) -> None:
    # It has two base backups by then.
    site.pass_time(15 * MINUTES)
    marks, files = site.primary.marks, site.primary.archived
    site.pass_time(3 * HOURS, step=1 * MINUTES)
    assert (site.primary.marks, site.primary.archived) == (marks, files)
    assert site.range()[1] >= site.now - 61 * SECONDS


def test_what_is_written_can_be_restored_after_a_minute(site: Site) -> None:
    site.pass_time(10 * MINUTES, busy=True)
    assert site.now - site.range()[1] <= 80 * SECONDS


def test_what_could_be_restored_before_somebody_wrote_still_can(site: Site) -> None:
    site.pass_time(15 * MINUTES)
    site.pass_time(3 * HOURS, step=1 * MINUTES)
    before = site.range()[1]
    site.primary.write()
    for _ in range(12):
        site.pass_time(10 * SECONDS)
        assert site.range()[1] >= before
        assert "message" not in site.status


def test_a_postgresql_that_was_restarted_is_reminded_to_close_its_files(site: Site) -> None:
    """By itself it would think of that after five minutes. If the site is lost meanwhile, so are they."""
    site.pass_time(3 * MINUTES, busy=True)
    assert site.primary.checkpoints == 0
    site.primary.overlooks_the_minute = True
    for _ in range(4 * 6):
        site.pass_time(10 * SECONDS, busy=True)
        assert site.now - site.range()[1] < 2 * MINUTES
    assert site.primary.checkpoints == 1


def test_an_archive_that_gets_nothing_any_more_says_so(site: Site) -> None:
    site.pass_time(5 * MINUTES)
    site.primary.answers = False
    site.pass_time(5 * MINUTES + 20 * SECONDS)
    assert site.status["message"] == "nothing has arrived since then"
    site.primary.answers = True
    site.pass_time(1 * MINUTES)
    assert "message" not in site.status


def test_a_failover_begins_a_new_range_with_a_base_backup_of_the_new_primary(site: Site) -> None:
    site.pass_time(10 * MINUTES, busy=True)
    old = site.range()
    site.primary.timeline = 2
    since = site.now + 10 * SECONDS
    site.kubernetes.get("clusters", "orders")["status"] = {"currentPrimaryTimestamp": since.isoformat()}
    site.pass_time(1 * MINUTES, busy=True)
    assert len(site.kubernetes.names("backups")) == 1
    site.pass_time(4 * MINUTES, busy=True)
    assert len(site.kubernetes.names("backups")) == 2
    assert site.range(1) == old
    assert old[1] < since < site.range(0)[0] < site.range(0)[1]


def test_a_deleted_database_can_be_restored_for_eight_days(site: Site) -> None:
    site.pass_time(1 * DAYS + 1 * HOURS, step=10 * MINUTES)
    assert len(site.kubernetes.names("backups")) == 3
    site.kubernetes.objects.pop(("databases", "shop", "orders"))
    site.kubernetes.objects.pop(("clusters", "shop", "orders"))
    deleted = site.now
    site.pass_time(7 * DAYS + 23 * HOURS, step=1 * HOURS)
    assert site.status["message"] == "its database is deleted"
    first, last = site.range()
    # The first base backup is gone by now, and with it the first day.
    assert NOON + 1 * DAYS < first < last <= deleted
    assert len(site.kubernetes.names("backups")) == 1
    site.pass_time(2 * HOURS, step=1 * HOURS)
    assert site.kubernetes.names("backups") == set()
    assert site.kubernetes.names("archives") == set()


def test_the_next_database_of_the_same_name_has_an_archive_of_its_own(site: Site) -> None:
    site.pass_time(5 * MINUTES)
    old = site.range()
    site.kubernetes.get("databases", "orders")["metadata"]["uid"] = "99999999-4e5f"
    site.pass_time(5 * MINUTES)
    assert site.kubernetes.names("archives") == {"orders-0a1b2c3d", "orders-99999999"}
    assert (site.range(), site.status["message"]) == (old, "its database is deleted")


def test_a_base_backup_that_fails_is_tried_again_after_five_minutes(site: Site) -> None:
    site.pass_time(50 * SECONDS)
    site.now += 10 * SECONDS
    site.round()
    (name,) = site.kubernetes.names("backups")
    site.kubernetes.get("backups", name)["status"] = {"phase": "failed", "error": "no space"}
    site.pass_time(4 * MINUTES + 50 * SECONDS)
    assert site.kubernetes.names("backups") == {name}
    assert site.status["message"] == "the last base backup failed: no space"
    site.pass_time(4 * MINUTES)
    assert len(site.kubernetes.names("backups")) == 1
    assert site.kubernetes.names("backups") != {name}
    assert site.range()[0] > NOON + 6 * MINUTES


def test_whoever_is_killed_after_any_change_is_followed_by_one_that_ends_the_same() -> None:
    def run(kill_after: int | None) -> Site:
        site = Site()

        def die() -> None:
            if site.kubernetes.changes == kill_after:
                raise KilledError

        site.kubernetes.after_change = die
        site.pass_time(5 * MINUTES)
        return site

    unharmed = run(None)
    assert unharmed.kubernetes.changes > 20
    for change in range(1, unharmed.kubernetes.changes + 1):
        killed = run(change)
        for plural in ("archives", "backups"):
            assert killed.kubernetes.names(plural) == unharmed.kubernetes.names(plural), change
        first, last = killed.range()
        assert first == unharmed.range()[0], change
        # The next one waits until its own first mark has arrived.
        assert killed.now - last <= 80 * SECONDS, change


@pytest.fixture
def carts(site: Site) -> str:
    """The name of the archive of a Redis database."""
    site.kubernetes.order("carts", "redis", "8")
    site.kubernetes.get("databases", "carts")["metadata"]["uid"] = "5e6f7a8b-4e5f"
    site.pass_time(10 * SECONDS)
    return "carts-5e6f7a8b"


def test_of_a_redis_can_be_restored_what_its_archivers_have_delivered(site: Site, carts: str) -> None:
    site.pass_time(10 * SECONDS)
    assert site.status_of(carts) == {"message": "nothing can be restored yet"}
    site.deliver(0, 10 * SECONDS, 1 * MINUTES)
    # The new primary after a failover.
    site.deliver(2, 80 * SECONDS, 2 * MINUTES)
    site.pass_time(10 * SECONDS)
    times = ("2026-12-01T12:01:20Z", "2026-12-01T12:02:00Z"), ("2026-12-01T12:00:10Z", "2026-12-01T12:01:00Z")
    ranges = [{"from": first, "until": last, "bases": [first]} for first, last in times]
    assert site.status_of(carts) == {"ranges": ranges}


def test_a_deleted_redis_can_be_restored_for_eight_days_after_its_last_base(site: Site, carts: str) -> None:
    site.deliver(0, 10 * SECONDS, 1 * MINUTES)
    site.pass_time(10 * SECONDS)
    before = site.status_of(carts)
    site.kubernetes.objects.pop(("databases", "shop", "carts"))
    site.pass_time(8 * DAYS - 1 * HOURS, step=1 * HOURS)
    assert site.status_of(carts) == before | {"message": "its database is deleted"}
    site.pass_time(1 * HOURS, step=1 * HOURS)
    assert carts not in site.kubernetes.names("archives")
