import asyncio
import copy
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import httpx
import pytest
from unit.fake_kubernetes import KilledError
from unit.operator_on_fakes import NOON, Platform

from dbaas import disaster_recovery
from dbaas.core.model import Manifest, archive_name
from dbaas.disaster_recovery import Failure

SPAN = {"from": "2026-12-01T11:00:00Z", "until": "2026-12-01T12:00:00Z", "timeline": 1}


class NeverEndsError(BaseException):
    """Not an Exception, because whoever is tested may go on after one."""


class Shop(Platform):
    """It has a database of each kind. Time passes only while somebody waits."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__()
        self._passwords = 0
        self.news: list[str] = []
        self.lost: set[str] = set()
        # What happens in the next moments, beside what always happens.
        self.script: list[Callable[[], None]] = []
        # After how many changes of its own the recovery is killed, and how many it has made.
        self.kill_after: int | None = None
        self.changes = 0
        monkeypatch.setattr(asyncio, "sleep", self.moment)
        monkeypatch.setattr(time, "monotonic", self.seconds)
        self.kubernetes.order("orders", "postgresql", "18", plan="medium", deletionProtection=True)
        self.kubernetes.order("carts", "redis", "8", deletionProtection=True)

        async def until_all_are_ready() -> None:
            while self.phases() != {"orders": "Ready", "carts": "Ready"}:
                await self.moment(1)

        asyncio.run(until_all_are_ready())
        for name, engine, version, plan in (("orders", "postgresql", "18", "medium"), ("carts", "redis", "8", "small")):
            made_from = {"engine": engine, "version": version, "plan": plan}
            self.kubernetes.add_archive(self.archive(name), made_from, [SPAN])
        self.kubernetes.add_base_backup("one", self.archive("orders"), stopped="2026-12-01T10:59:59Z")

    def seconds(self) -> float:
        return self.now.timestamp()

    async def moment(self, _: float) -> None:
        self.now += timedelta(seconds=1)
        if self.now > NOON + timedelta(minutes=5):
            raise NeverEndsError(self.statuses())
        if self.script:
            self.script.pop(0)()
        for name in self.kubernetes.names("clusters"):
            self._do_what_cloudnative_pg_does(name)
        if "carts" in self.kubernetes.names("statefulsets") and not self.is_lost("carts"):
            self.start_redis()
        # The operator is a program of its own. It goes on when the other one is killed.
        with ThreadPoolExecutor() as pool:
            pool.submit(self.round).result()

    def _do_what_cloudnative_pg_does(self, name: str) -> None:
        """It makes a password if there is none, and leaves one alone that is not its own."""
        cluster = self.kubernetes.get("clusters", name)
        if f"{name}-app" not in self.kubernetes.names("secrets"):
            self._passwords += 1
            owner = {"kind": "Cluster", "name": name, "uid": cluster["metadata"]["uid"]}
            metadata = {"namespace": "shop", "name": f"{name}-app", "ownerReferences": [owner]}
            secret = {"metadata": metadata, "stringData": {"password": f"password-{self._passwords}"}}
            self.kubernetes._store("secrets", secret)
        if not self.is_lost(name):
            self.start_postgres()

    def lose_all_servers(self) -> list[Manifest]:
        """And then Kubernetes knows again what there was."""
        self.lost = {self.uid(name) for name in ("orders", "carts")}
        for name in self.kubernetes.names("pods"):
            del self.kubernetes.objects["pods", "shop", name]
        return disaster_recovery.orders_in(
            self.kubernetes.get("databases", name) for name in self.kubernetes.names("databases")
        )

    def bring_back(self, lost: list[Manifest]) -> list[Failure]:
        api = self.kubernetes.api()
        send = api._send

        async def send_and_die(method: str, path: str, **request: Any) -> httpx.Response:
            if self.changes == self.kill_after:
                raise KilledError
            response = await send(method, path, **request)
            self.changes += method != "GET"
            return response

        api._send = send_and_die  # type: ignore[method-assign]
        return asyncio.run(disaster_recovery.bring_back_all(api, lost, self.news.append))

    def uid(self, database: str) -> str:
        uid: str = self.kubernetes.get("databases", database)["metadata"]["uid"]
        return uid

    def is_lost(self, database: str) -> bool:
        return self.uid(database) in self.lost

    def archive(self, database: str) -> str:
        return archive_name(database, self.uid(database))

    def statuses(self) -> dict[str, Manifest]:
        databases = [(name, self.kubernetes.get("databases", name)) for name in self.kubernetes.names("databases")]
        return {name: database.get("status", {}) for name, database in databases}

    def phases(self) -> dict[str, str]:
        return {name: status.get("phase", "") for name, status in self.statuses().items()}

    def passwords(self) -> dict[str, str]:
        return {
            name: self.kubernetes.get("secrets", name)["data"]["password"] for name in self.kubernetes.names("secrets")
        }

    def owners(self) -> dict[str, list[str]]:
        return {
            name: [owner["uid"] for owner in self.kubernetes.get("secrets", name)["metadata"]["ownerReferences"]]
            for name in self.kubernetes.names("secrets")
        }


@pytest.fixture
def shop(monkeypatch: pytest.MonkeyPatch) -> Shop:
    return Shop(monkeypatch)


def test_a_customer_gets_back_what_was_there_and_has_nothing_to_change(shop: Shop) -> None:
    passwords, archives = shop.passwords(), {name: shop.archive(name) for name in ("orders", "carts")}
    ordered = {name: copy.deepcopy(shop.kubernetes.get("databases", name)["spec"]) for name in archives}
    assert set(passwords) == {"orders-app", "orders-platform", "carts-app", "carts-platform"}
    lost = shop.lose_all_servers()
    assert shop.bring_back(lost) == []
    assert shop.phases() == {"orders": "Ready", "carts": "Ready"}
    assert shop.passwords() == passwords
    for name, archive in archives.items():
        assert shop.archive(name) != archive
        spec = shop.kubernetes.get("databases", name)["spec"]
        assert spec == ordered[name] | {"restoreFrom": {"archive": archive}}
        # When this database is deleted some day, its passwords go with it.
        assert shop.owners()[f"{name}-app"] == shop.owners()[f"{name}-platform"] == [shop.uid(name)]
    assert "shop/orders: Ready, 3 of 3 servers ready" in shop.news
    assert "shop/orders is ready after 2 s" in shop.news


def test_whoever_is_killed_after_any_change_is_followed_by_one_that_ends_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(kill_after: int | None) -> tuple[Shop, dict[str, str]]:
        shop = Shop(monkeypatch)
        passwords, lost = shop.passwords(), shop.lose_all_servers()
        shop.kill_after = kill_after
        try:
            hopeless = shop.bring_back(lost)
        except KilledError:
            shop.kill_after = None
            hopeless = shop.bring_back(lost)
        assert hopeless == []
        return shop, passwords

    unharmed, _ = run(None)
    assert unharmed.changes == 2 * len(["a Secret", "another", "protection", "delete", "order", "a Secret", "another"])
    for change in range(1, unharmed.changes + 1):
        killed, passwords = run(change)
        assert killed.phases() == {"orders": "Ready", "carts": "Ready"}, change
        assert killed.passwords() == passwords, change
        assert killed.owners() == {
            f"{name}-{of}": [killed.uid(name)] for name in ("orders", "carts") for of in ("app", "platform")
        }, change


def test_one_that_cannot_come_back_stays_as_it_is_and_holds_up_no_other(shop: Shop) -> None:
    old, archive, passwords = shop.uid("carts"), shop.archive("carts"), shop.passwords()
    shop.kubernetes.get("archives", archive)["status"]["ranges"] = []
    lost = shop.lose_all_servers()
    reason = f"it was so new that nobody knew of a backup yet; what there is lies at the second site as {archive}"
    assert shop.bring_back(lost) == [Failure("shop/carts", reason, is_final=True)]
    assert shop.uid("carts") == old
    assert shop.owners()["carts-app"] == [old]
    assert shop.phases()["orders"] == "Ready"
    del shop.kubernetes.objects["archives", "shop", archive]
    assert shop.bring_back(lost) == [Failure("shop/carts", reason, is_final=True)]
    assert shop.passwords() == passwords


def test_one_that_was_just_restored_is_restored_once_more_and_somebody_hears_of_it(shop: Shop) -> None:
    """It may have been in use for some minutes, and nobody knows of a backup from that time."""
    old, archive = shop.uid("orders"), shop.archive("orders")
    origin = {"archive": "older-0a1b2c3d", "time": "2026-12-01T11:30:00Z"}
    shop.kubernetes.add_archive("older-0a1b2c3d", {"engine": "postgresql", "version": "18", "plan": "medium"}, [SPAN])
    shop.kubernetes.add_base_backup("one", "older-0a1b2c3d", stopped="2026-12-01T11:00:00Z")
    shop.kubernetes.get("databases", "orders")["spec"]["restoreFrom"] = origin
    shop.kubernetes.get("archives", archive)["status"]["ranges"] = []
    reason = (
        "it is as it was when it began, because nobody knew of a backup of its own yet; "
        f"what came later lies at the second site as {archive}"
    )
    assert shop.bring_back(shop.lose_all_servers()) == [Failure("shop/orders", reason, is_final=True)]
    assert shop.uid("orders") != old
    assert shop.kubernetes.get("databases", "orders")["spec"]["restoreFrom"] == origin
    assert shop.phases() == {"orders": "Ready", "carts": "Ready"}


def test_only_one_that_was_to_stay_is_brought_back(shop: Shop) -> None:
    shop.kubernetes.get("databases", "carts")["metadata"]["deletionTimestamp"] = "2026-12-01T12:00:00Z"
    assert [each["metadata"]["name"] for each in shop.lose_all_servers()] == ["orders"]


def test_the_name_of_a_lost_database_may_have_been_given_away(shop: Shop) -> None:
    """While the one who brings it back was off."""
    archive, lost = shop.archive("carts"), shop.lose_all_servers()
    shop.kubernetes.get("databases", "carts")["spec"]["deletionProtection"] = False
    shop.kubernetes._delete(("databases", "shop", "carts"))
    shop.kubernetes.order("carts", "redis", "8")
    theirs = shop.uid("carts")
    reason = f"there is another database of this name now, and {archive} has what the old one had"
    assert shop.bring_back(lost) == [Failure("shop/carts", reason, is_final=True)]
    assert shop.uid("carts") == theirs
    assert shop.phases()["orders"] == "Ready"


@pytest.mark.parametrize("seconds", [1, 50])
def test_whoever_had_as_many_as_allowed_gets_all_of_them_back(shop: Shop, seconds: int) -> None:
    """The old one still counts for a moment after it is gone."""
    lost = shop.lose_all_servers()
    shop.kubernetes.broken = {"POST databases": 403}
    shop.script = [lambda: None] * seconds + [shop.kubernetes.broken.clear]
    assert shop.bring_back(lost) == []


@pytest.mark.parametrize(("status", "seconds"), [(403, 60), (500, 0)])
def test_when_kubernetes_refuses_an_order_somebody_can_try_again_later(shop: Shop, status: int, seconds: int) -> None:
    passwords, lost, begun = shop.passwords(), shop.lose_all_servers(), shop.now
    shop.kubernetes.broken = {"POST databases": status}
    assert sorted(shop.bring_back(lost), key=lambda each: each.database) == [
        Failure("shop/carts", "POST databases is broken", is_final=False),
        Failure("shop/orders", "POST databases is broken", is_final=False),
    ]
    assert shop.now - begun == timedelta(seconds=2 * seconds)
    shop.kubernetes.broken = {}
    assert shop.bring_back(lost) == []
    assert shop.passwords() == passwords


def test_nobody_waits_for_a_database_without_end(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(disaster_recovery, "_READY_AFTER_S", 30)
    monkeypatch.setattr(shop, "is_lost", lambda database: database == "carts")
    lost = shop.lose_all_servers()
    assert shop.bring_back(lost) == [
        Failure("shop/carts", "carts is not ready after 30 s. It goes on without you: dbaas list", is_final=False)
    ]
    assert shop.phases() == {"orders": "Ready", "carts": "Creating"}


def test_an_order_that_this_version_does_not_know_stays(shop: Shop) -> None:
    shop.kubernetes.get("databases", "carts")["spec"]["version"] = "9"
    (failure,) = shop.bring_back(shop.lose_all_servers())
    assert failure.database == "shop/carts"
    assert "does not know" in failure.reason
    assert failure.is_final
