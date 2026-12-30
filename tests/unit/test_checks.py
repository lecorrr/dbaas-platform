"""The checks against a Kubernetes in memory. What comes back from a backup is made up here."""

import asyncio
import base64
from contextlib import suppress
from datetime import datetime, timedelta

import pytest
from unit.core.examples import NOON
from unit.fake_kubernetes import FakeKubernetes, KilledError

from dbaas.checks import Checks, Clock, InPod
from dbaas.connection import Access, NoAnswerError
from dbaas.core.check import Contents, FailedError
from dbaas.core.model import Manifest
from dbaas.rounds import Work

SECOND, MINUTE, HOUR = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
ORDERS, CARTS = "orders-0a1b2c3d", "carts-5e6f7a8b"
SEVEN: Contents = {"public.orders": (7, "123")}
EIGHT: Contents = {"public.orders": (8, "124")}
FULL = "0/3 nodes are available: 3 Insufficient memory."


class NeverEndsError(BaseException):
    """Somebody waits for something that will not happen."""


class Site(Clock):
    """A platform with a PostgreSQL and a Redis, each with two backups. Time only passes while somebody waits."""

    def __init__(self) -> None:
        self.time = NOON
        self.kubernetes = FakeKubernetes()
        self.kubernetes.clock = self.now
        self.is_reachable = True
        # What comes back from each base backup of the PostgreSQL. In the first tries nobody answers there.
        self.contents: dict[str, Contents | FailedError] = {"id-of-first": SEVEN, "id-of-second": SEVEN}
        self.tries_without_answer = 0
        # The last words of the pod for the Redis, and how it ends.
        self.words, self.phase = "by-itself 7 abc\nwith-the-log 7 abc\n", "Succeeded"
        self.is_full = False
        # Where each restore of a PostgreSQL was to stop.
        self.targets: list[Manifest] = []
        self._add_archive(ORDERS, "postgresql", "18", "id-of-second")
        self._add_archive(CARTS, "redis", "8", "20261201T090000000000Z-carts-1")
        self.add_base_backup("first", 9)
        self.add_base_backup("second", 10)
        self.checks = self.new_checks()

    def _add_archive(self, name: str, engine: str, version: str, comparable: str) -> None:
        marked = {"timeline": 1, "marked": "2026-12-01T11:59:00Z", "lsn": "0/9000060"}
        ranges = [{"from": "2026-12-01T09:00:00Z", "until": "2026-12-01T11:59:59Z", **marked}]
        self.kubernetes.add_archive(name, {"engine": engine, "version": version, "plan": "small"}, ranges)
        self.kubernetes.get("archives", name)["status"]["comparable"] = comparable

    def add_base_backup(self, name: str, hour: int) -> None:
        self.kubernetes.add_base_backup(name, ORDERS, stopped=f"2026-12-01T{hour:02}:00:00Z")
        self.kubernetes.get("backups", name)["metadata"]["creationTimestamp"] = f"2026-12-01T{hour:02}:00:00Z"
        self.kubernetes.get("backups", name)["status"]["endLSN"] = f"0/{hour:X}000100"

    def new_checks(self) -> Checks:
        return Checks(self.kubernetes.api(), self._read, lambda: self.is_reachable, InPod("the script", "ours:1"), self)

    def now(self) -> datetime:
        return self.time

    async def sleep(self, seconds: float) -> None:
        self.time += timedelta(seconds=seconds)
        if self.time - NOON > 30 * HOUR:
            raise NeverEndsError
        self._go_on()

    def _go_on(self) -> None:
        """What CloudNativePG and the servers do meanwhile."""
        for name in self.kubernetes.names("clusters"):
            cluster = self.kubernetes.get("clusters", name)
            age = self.time - datetime.fromisoformat(cluster["metadata"]["creationTimestamp"])
            if age >= 40 * SECOND and "status" not in cluster:
                cluster["status"] = {"phase": "Cluster in healthy state"}
                self.targets.append(cluster["spec"]["bootstrap"]["recovery"]["recoveryTarget"])
        for name in self.kubernetes.names("pods"):
            pod = self.kubernetes.get("pods", name)
            if self.is_full:
                since = pod["metadata"]["creationTimestamp"]
                full = {"reason": "Unschedulable", "message": FULL, "lastTransitionTime": since}
                placed = {"type": "PodScheduled", "status": "False", **full}
                pod["status"] = {"phase": "Pending", "conditions": [placed]}
            else:
                ended = {"exitCode": 0 if self.phase == "Succeeded" else 1, "message": self.words}
                containers = [{"name": "compare", "state": {"terminated": ended}}]
                pod["status"] = {"phase": self.phase, "containerStatuses": containers}

    async def _read(self, access: Access) -> Contents:
        (cluster,) = self.kubernetes.names("clusters")
        secret = self.kubernetes.get("secrets", f"{cluster}-platform")
        assert access == Access(f"{cluster}-rw.shop.svc", base64.b64decode(secret["data"]["password"]).decode())
        if self.tries_without_answer:
            self.tries_without_answer -= 1
            raise NoAnswerError("the role is not there yet")
        found = self.contents[self.targets[-1]["backupID"]]
        if isinstance(found, FailedError):
            raise found
        return found

    def round(self) -> None:
        async def one_round() -> None:
            async with asyncio.TaskGroup() as tasks:
                self.checks.round(Work(tasks))

        asyncio.run(one_round())

    def check_of(self, archive: str) -> Manifest:
        found: Manifest = self.kubernetes.get("archives", archive)["status"].get("check", {})
        return found

    def leftovers(self) -> set[str]:
        return {name for plural in ("clusters", "pods", "secrets") for name in self.kubernetes.names(plural)}


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.fixture
def orders(site: Site) -> Site:
    """Only the PostgreSQL has something that can be compared."""
    del site.kubernetes.get("archives", CARTS)["status"]["comparable"]
    return site


@pytest.fixture
def carts(site: Site) -> Site:
    """Only the Redis has something that can be compared."""
    del site.kubernetes.get("archives", ORDERS)["status"]["comparable"]
    return site


def test_a_backup_of_a_postgresql_is_restored_by_itself_and_from_the_one_before_it(orders: Site) -> None:
    orders.round()
    # Both stop where the newest one was complete.
    end = {"targetTLI": "latest", "targetLSN": "0/A000100"}
    assert orders.targets == [{"backupID": "id-of-second"} | end, {"backupID": "id-of-first"} | end]
    assert orders.check_of(ORDERS) == {
        "at": "2026-12-01T12:01:20Z",
        "backup": "id-of-second",
        "result": "equal",
        "seconds": 40,
    }
    assert orders.leftovers() == set()


def test_a_backup_of_a_redis_is_read_twice_in_one_pod(carts: Site) -> None:
    carts.round()
    assert carts.check_of(CARTS) == {
        "at": "2026-12-01T12:00:02Z",
        "backup": "20261201T090000000000Z-carts-1",
        "result": "equal",
        "seconds": 2,
    }
    assert carts.leftovers() == set()


def test_one_database_after_the_other_gets_its_turn(site: Site) -> None:
    site.round()
    assert not (site.check_of(ORDERS) and site.check_of(CARTS))
    site.round()
    assert site.check_of(ORDERS)["result"] == site.check_of(CARTS)["result"] == "equal"
    changes = site.kubernetes.changes
    for _ in range(10):
        site.time += 1 * HOUR
        site.round()
    assert site.kubernetes.changes == changes


def test_whoever_takes_the_result_away_gets_the_next_one_at_once(orders: Site) -> None:
    orders.round()
    del orders.kubernetes.get("archives", ORDERS)["status"]["check"]
    orders.round()
    assert orders.check_of(ORDERS)["at"] == "2026-12-01T12:02:40Z"


def test_an_archive_that_nobody_can_read_does_not_hold_the_others_up(orders: Site) -> None:
    """A later version of the platform may know plans that this one has never heard of."""
    orders.kubernetes.get("archives", CARTS)["spec"]["plan"] = "huge"
    orders.round()
    assert orders.check_of(ORDERS)["result"] == "equal"


def test_the_next_backup_is_checked_too(orders: Site) -> None:
    orders.round()
    orders.add_base_backup("third", 11)
    orders.contents["id-of-third"] = SEVEN
    orders.kubernetes.get("archives", ORDERS)["status"]["comparable"] = "id-of-third"
    orders.round()
    assert orders.check_of(ORDERS)["backup"] == "id-of-second"
    orders.time += 1 * HOUR
    orders.round()
    assert orders.check_of(ORDERS)["backup"] == "id-of-third"
    assert [each["backupID"] for each in orders.targets[2:]] == ["id-of-third", "id-of-second"]


def test_a_postgresql_that_is_there_but_lets_nobody_in_yet_is_asked_again(orders: Site) -> None:
    orders.tries_without_answer = 3
    orders.round()
    assert (orders.check_of(ORDERS)["result"], orders.check_of(ORDERS)["seconds"]) == ("equal", 46)


def test_one_that_never_lets_anybody_in_does_not_hold_the_others_up(orders: Site) -> None:
    orders.tries_without_answer = 1000
    orders.round()
    assert orders.time - NOON == 2 * (40 * SECOND + 2 * MINUTE)
    check = orders.check_of(ORDERS)
    assert (check["result"], check["message"]) == ("failed", "second: the role is not there yet")
    assert orders.leftovers() == set()


def test_what_is_different_is_checked_once_more_before_somebody_hears_of_it(orders: Site) -> None:
    orders.contents["id-of-second"] = EIGHT
    orders.round()
    assert len(orders.targets) == 4
    assert orders.check_of(ORDERS)["result"] == "different"
    assert orders.check_of(ORDERS)["message"] == "public.orders: 8 by itself, 7 with the log"
    # In an hour it may be better, and then nothing is left of the old message.
    orders.contents["id-of-second"] = SEVEN
    orders.round()
    assert orders.check_of(ORDERS)["result"] == "different"
    orders.time += 1 * HOUR
    orders.round()
    assert orders.check_of(ORDERS)["result"] == "equal"
    assert "message" not in orders.check_of(ORDERS)


def test_why_a_backup_cannot_be_restored(site: Site) -> None:
    site.contents["id-of-first"] = FailedError("public.orders: invalid page in block 7")
    site.words, site.phase = "Bad file format reading the append only file", "Failed"
    for _ in range(2):
        site.round()
    # Whoever reads that wants to know which one to take away.
    assert site.check_of(ORDERS)["message"] == "first: public.orders: invalid page in block 7"
    assert site.check_of(CARTS)["message"] == "compare: Bad file format reading the append only file"
    assert site.check_of(ORDERS)["result"] == site.check_of(CARTS)["result"] == "failed"
    assert site.leftovers() == set()


def test_nothing_is_said_about_a_backup_while_the_second_site_is_away(site: Site) -> None:
    site.is_reachable = False
    site.round()
    assert site.kubernetes.changes == 0

    async def go_away(seconds: float) -> None:
        site.time += timedelta(seconds=seconds)
        site.is_reachable = False

    site.is_reachable, site.sleep = True, go_away  # type: ignore[method-assign]  # The store hangs from now on.
    for _ in range(2):
        site.round()
        site.is_reachable = True
    assert site.check_of(ORDERS) == site.check_of(CARTS) == {}
    assert site.leftovers() == set()


def test_a_check_that_finds_no_room_is_put_off_for_an_hour(carts: Site) -> None:
    carts.is_full = True
    carts.round()
    assert carts.check_of(CARTS) == {}
    assert carts.leftovers() == set()
    carts.is_full = False
    carts.round()
    assert carts.check_of(CARTS) == {}
    carts.time += 1 * HOUR
    carts.round()
    assert carts.check_of(CARTS)["result"] == "equal"


def test_a_server_that_is_away_with_a_restore_on_it_holds_nobody_else_up(site: Site) -> None:
    site.kubernetes.held = {"pods"}
    for _ in range(2):
        site.round()
    assert site.check_of(ORDERS)["result"] == site.check_of(CARTS)["result"] == "equal"
    (still_there,) = site.leftovers()
    # The next one needs the name.
    site.kubernetes.get("archives", CARTS)["status"]["comparable"] = "20261201T120000000000Z-carts-1"
    site.time += 1 * HOUR
    site.round()
    assert site.leftovers() == {still_there}
    # The server is back, and does what it was told.
    site.kubernetes.held = set()
    site.kubernetes.objects.pop(("pods", "shop", still_there))
    site.time += 1 * HOUR
    site.round()
    assert site.check_of(CARTS)["backup"] == "20261201T120000000000Z-carts-1"
    assert site.leftovers() == set()


def test_what_is_deleted_in_the_middle_of_its_check_leaves_nothing_behind(orders: Site) -> None:
    wait = orders.sleep

    async def lose_it(seconds: float) -> None:
        await wait(seconds)
        if ORDERS in orders.kubernetes.names("archives"):
            orders.kubernetes._delete(("archives", "shop", ORDERS))

    orders.sleep = lose_it  # type: ignore[method-assign]
    orders.round()
    assert orders.leftovers() == set()


def test_whoever_is_killed_after_any_change_is_followed_by_one_that_ends_the_same() -> None:
    def run(kill_after: int | None) -> Site:
        site = Site()

        def die() -> None:
            if site.kubernetes.changes == kill_after:
                # Whoever is dead cannot even clean up.
                site.kubernetes.broken = {"": 0}
                raise KilledError

        site.kubernetes.after_change = die
        for _ in range(5):
            with suppress(KilledError):
                site.round()
            if site.kubernetes.broken:
                site.kubernetes.broken, site.checks = {}, site.new_checks()
            site.time += 1 * HOUR
        return site

    unharmed = run(None)
    assert unharmed.kubernetes.changes >= 8
    for change in range(1, unharmed.kubernetes.changes + 1):
        killed = run(change)
        assert killed.leftovers() == set(), change
        for archive in (ORDERS, CARTS):
            found, expected = killed.check_of(archive), unharmed.check_of(archive)
            assert found | {"at": ""} == expected | {"at": ""}, change
