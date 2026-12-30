import copy
from datetime import timedelta
from typing import Any

import pytest
from unit.fake_kubernetes import KilledError
from unit.operator_on_fakes import Platform


@pytest.fixture
def platform() -> Platform:
    return Platform()


def add_archive(platform: Platform, name: str, engine: str, version: str, *, until: str) -> None:
    """One that begins at noon."""
    span = {"from": "2026-12-01T12:00:00Z", "until": until, "timeline": 1}
    platform.kubernetes.add_archive(name, {"engine": engine, "version": version, "plan": "small"}, [span])


def test_a_postgresql_begins_with_what_the_order_names(platform: Platform) -> None:
    add_archive(platform, "old-0a1b2c3d", "postgresql", "18", until="2026-12-01T12:05:00Z")
    platform.kubernetes.add_base_backup("one", "old-0a1b2c3d", stopped="2026-12-01T11:59:59Z")
    platform.kubernetes.add_base_backup("not-its", "another-0a1b2c3d", stopped="2026-12-01T12:01:00Z")
    origin = {"archive": "old-0a1b2c3d", "time": "2026-12-01T12:03:00Z"}
    platform.kubernetes.order("orders", "postgresql", "18", restoreFrom=origin)
    platform.round()
    recovery = platform.kubernetes.get("clusters", "orders")["spec"]["bootstrap"]["recovery"]
    assert recovery["recoveryTarget"] == {
        "backupID": "id-of-one",
        "targetTLI": "latest",
        "targetTime": "2026-12-01 12:03:00.999999+00",
    }


def test_what_it_began_with_stays_in_its_description_although_the_archive_goes(platform: Platform) -> None:
    add_archive(platform, "old-0a1b2c3d", "postgresql", "18", until="2026-12-01T12:05:00Z")
    platform.kubernetes.add_base_backup("one", "old-0a1b2c3d", stopped="2026-12-01T11:59:59Z")
    platform.kubernetes.order("orders", "postgresql", "18", restoreFrom={"archive": "old-0a1b2c3d"})
    platform.round()
    before = copy.deepcopy(platform.kubernetes.get("clusters", "orders")["spec"])
    assert before["externalClusters"][0]["plugin"]["parameters"]["serverName"] == "old-0a1b2c3d"
    del platform.kubernetes.objects["archives", "shop", "old-0a1b2c3d"]
    platform.start_postgres()
    for operator in (platform.operator, platform.another_operator()):
        platform.now += timedelta(minutes=1)
        platform.round(operator)
    assert platform.kubernetes.get("clusters", "orders")["spec"] == before
    assert platform.status("orders")["phase"] == "Ready"


@pytest.mark.parametrize(("engine", "version"), [("postgresql", "18"), ("redis", "8")])
def test_an_order_waits_until_the_second_site_has_that_moment(platform: Platform, engine: str, version: str) -> None:
    add_archive(platform, "old-0a1b2c3d", engine, version, until="2026-12-01T12:05:00Z")
    platform.kubernetes.add_base_backup("one", "old-0a1b2c3d", stopped="2026-12-01T11:59:59Z")
    origin = {"archive": "old-0a1b2c3d", "time": "2026-12-01T12:05:07Z"}
    platform.kubernetes.order("new", engine, version, restoreFrom=origin)
    platform.round()
    assert platform.status("new")["phase"] == "Creating"
    assert platform.status("new")["message"] == (
        "0 of 3 servers ready; the second site has old-0a1b2c3d until 2026-12-01T12:05:00Z"
    )
    assert not platform.kubernetes.names("clusters") | platform.kubernetes.names("statefulsets")
    platform.kubernetes.get("archives", "old-0a1b2c3d")["status"]["ranges"][0]["until"] = "2026-12-01T12:06:00Z"
    platform.round()
    assert platform.kubernetes.names("clusters") | platform.kubernetes.names("statefulsets") == {"new"}
    assert "until" not in platform.status("new")["message"]


def test_nobody_restores_what_belongs_to_another_customer(platform: Platform) -> None:
    platform.kubernetes.add_customer("clinic")
    add_archive(platform, "old-0a1b2c3d", "redis", "8", until="2026-12-01T12:05:00Z")
    platform.kubernetes.order("new", "redis", "8", customer="clinic", restoreFrom={"archive": "old-0a1b2c3d"})
    platform.round()
    assert platform.kubernetes.names("statefulsets", "clinic") == set()
    status = platform.kubernetes.get("databases", "new", "clinic")["status"]
    assert status["message"] == "0 of 3 servers ready; there is no archive old-0a1b2c3d"


def test_a_restored_redis_does_not_need_the_archive_any_more(platform: Platform) -> None:
    add_archive(platform, "old-0a1b2c3d", "redis", "8", until="2026-12-01T12:05:00Z")
    platform.kubernetes.order("carts", "redis", "8", restoreFrom={"archive": "old-0a1b2c3d"})
    platform.round()
    platform.start_redis()
    platform.round()
    platform.round()
    assert platform.status("carts")["phase"] == "Ready"
    del platform.kubernetes.objects["archives", "shop", "old-0a1b2c3d"]
    platform.now += timedelta(minutes=1)
    platform.round()
    assert platform.status("carts")["message"] == "3 of 3 servers ready"


GIVEN_UP = {"phase": "Cluster is unrecoverable and needs manual intervention"}
RESTORED: dict[str, Any] = {"restoreFrom": {"archive": "old-0a1b2c3d"}}


def with_origin(platform: Platform) -> Platform:
    add_archive(platform, "old-0a1b2c3d", "postgresql", "18", until="2026-12-01T12:05:00Z")
    platform.kubernetes.add_base_backup("one", "old-0a1b2c3d", stopped="2026-12-01T11:59:59Z")
    return platform


@pytest.mark.parametrize("origin", [{}, RESTORED], ids=["empty", "restored"])
def test_a_first_server_that_cannot_be_made_is_tried_again(platform: Platform, origin: dict[str, Any]) -> None:
    with_origin(platform).kubernetes.order("orders", "postgresql", "18", **origin)
    platform.round()
    first = platform.kubernetes.get("clusters", "orders")
    first["status"] = GIVEN_UP
    platform.kubernetes.held = {"clusters"}
    platform.round()
    why = "it begins anew, because its first server could not be made"
    assert platform.status("orders")["message"] == f"0 of 3 servers ready; {why}"
    platform.round()
    assert platform.status("orders")["message"] == (
        f"0 of 3 servers ready; its servers and disks are being deleted; {why}"
    )
    changes = platform.kubernetes.changes
    platform.round()
    assert platform.kubernetes.changes == changes
    del platform.kubernetes.objects["clusters", "shop", "orders"]
    platform.round()
    platform.round()
    second = platform.kubernetes.get("clusters", "orders")
    assert (second["spec"], second["metadata"]["annotations"]) == (first["spec"], first["metadata"]["annotations"])
    assert platform.status("orders")["message"] == f"0 of 3 servers ready; not begun; {why}"
    platform.start_postgres()
    platform.round()
    platform.round()
    assert platform.status("orders")["message"] == "3 of 3 servers ready"


def test_a_database_that_was_ready_once_is_never_thrown_away(platform: Platform) -> None:
    with_origin(platform).kubernetes.order("orders", "postgresql", "18", **RESTORED)
    platform.round()
    notes = platform.kubernetes.get("clusters", "orders")["metadata"]["annotations"]
    platform.start_postgres()
    platform.round()
    platform.round()
    assert platform.status("orders")["phase"] == "Ready"
    # One of two operators was asleep, and has described it once more as if it were new. Then everything breaks down.
    cluster = platform.kubernetes.get("clusters", "orders")
    cluster["metadata"]["annotations"], cluster["status"] = notes, GIVEN_UP
    for name in platform.kubernetes.names("pods"):
        del platform.kubernetes.objects["pods", "shop", name]
    for _ in range(3):
        platform.round()
    assert platform.kubernetes.get("clusters", "orders")["metadata"]["uid"] == cluster["metadata"]["uid"]
    assert platform.status("orders")["phase"] == "Unavailable"


def test_an_operator_killed_after_any_change_begins_anew_all_the_same() -> None:
    def run(kill_after: int | None) -> Platform:
        platform = with_origin(Platform())
        platform.kubernetes.order("orders", "postgresql", "18", **RESTORED)

        def die() -> None:
            if platform.kubernetes.changes == kill_after:
                raise KilledError

        platform.kubernetes.after_change = die
        tries: list[str] = []
        for _ in range(12):
            if "orders" in platform.kubernetes.names("clusters"):
                cluster = platform.kubernetes.get("clusters", "orders")
                tries += {cluster["metadata"]["uid"]} - set(tries)
                if len(tries) == 1:
                    cluster["status"] = GIVEN_UP
                else:
                    platform.start_postgres()
            try:
                platform.round()
            except* KilledError:
                platform.operator = platform.another_operator()
        assert len(tries) == 2
        return platform

    unharmed = run(None)
    assert unharmed.status("orders")["message"] == "3 of 3 servers ready"
    for change in range(1, unharmed.kubernetes.changes + 1):
        assert run(change).status("orders") == unharmed.status("orders"), change
