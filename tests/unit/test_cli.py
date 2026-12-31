import asyncio
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from unit.fake_kubernetes import FakeKubernetes

from dbaas import cli, orders
from dbaas.core.model import archive_name
from dbaas.kubernetes import Kubernetes


@pytest.fixture
def kubernetes(monkeypatch: pytest.MonkeyPatch) -> FakeKubernetes:
    fake = FakeKubernetes()

    def customer_of(kubeconfig: Path) -> tuple[Kubernetes, str]:
        return fake.api(), kubeconfig.name

    monkeypatch.setattr(cli, "from_kubeconfig", customer_of)
    monkeypatch.setenv("KUBECONFIG", "/somewhere/shop")
    return fake


def dbaas(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> None:
    monkeypatch.setattr(sys, "argv", ["dbaas", *arguments])
    cli.main()


def test_create_orders_the_newest_version_and_waits(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def get_ready() -> None:
        database = kubernetes.get("databases", "orders")
        database["status"] = {"phase": "Ready", "message": "3 of 3 servers ready"}

    kubernetes.after_change = get_ready
    dbaas(monkeypatch, "create", "orders", "--engine", "postgresql")
    assert kubernetes.get("databases", "orders")["spec"] == {
        "engine": "postgresql",
        "version": "18",
        "plan": "small",
        "highlyAvailable": True,
    }
    assert "orders: Ready, 3 of 3 servers ready\norders is ready after 0 s" in capsys.readouterr().out


def test_create_takes_everything_that_can_be_chosen(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(orders.Orders, "wait_until_ready", _no_wait)
    dbaas(monkeypatch, "create", "x", "--engine", "postgresql", "--version", "17", "--plan", "medium", "--single")
    spec = kubernetes.get("databases", "x")["spec"]
    assert spec == {"engine": "postgresql", "version": "17", "plan": "medium", "highlyAvailable": False}


async def _no_wait(*_: object) -> float:
    return 0


def test_list_shows_a_database_that_nobody_has_looked_at_yet(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kubernetes.order("carts", "redis", "8")
    kubernetes.order("orders", "postgresql", "18")["status"] = {
        "phase": "Ready",
        "primary": "orders-1",
        "message": "3 of 3 servers ready",
    }
    kubernetes.order("others", "redis", "8", customer="clinic")
    dbaas(monkeypatch, "list")
    assert capsys.readouterr().out.splitlines() == [
        "NAME    ENGINE         PLAN   PHASE  PRIMARY   MESSAGE",
        "carts   redis 8        small",
        "orders  postgresql 18  small  Ready  orders-1  3 of 3 servers ready",
    ]


def test_uri_reads_the_secret_that_the_status_names(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kubernetes.order("carts", "redis", "8")["status"] = {"secret": "carts-app"}
    kubernetes._store("secrets", {"metadata": {"namespace": "shop", "name": "carts-app"}, "stringData": {"uri": "a:b"}})
    dbaas(monkeypatch, "uri", "carts")
    assert capsys.readouterr().out == "a:b\n"


def test_protection_can_be_lifted_and_restored(kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch) -> None:
    kubernetes.order("carts", "redis", "8", deletionProtection=True)
    dbaas(monkeypatch, "unprotect", "carts")
    assert kubernetes.get("databases", "carts")["spec"]["deletionProtection"] is False
    dbaas(monkeypatch, "protect", "carts")
    assert kubernetes.get("databases", "carts")["spec"]["deletionProtection"] is True


def test_delete_waits_until_nothing_is_left(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kubernetes.order("carts", "redis", "8")
    dbaas(monkeypatch, "delete", "carts")
    assert kubernetes.names("databases") == set()
    assert capsys.readouterr().out == "carts is deleted after 0 s. What can be restored of it: dbaas backups\n"


ORDERS = {"engine": "postgresql", "version": "18", "plan": "medium"}
CARTS = {"engine": "redis", "version": "8", "plan": "small"}


def span(begin: str, end: str) -> dict[str, Any]:
    return {"from": f"2026-12-01T{begin}Z", "until": f"2026-12-01T{end}Z"}


def test_backups_shows_what_can_be_restored(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spans = [span("12:00:00", "13:00:01"), span("10:00:00", "11:00:00")]
    kubernetes.add_archive("orders-0a1b2c3d", ORDERS, spans, message="it is deleted")
    kubernetes.add_archive("carts-0a1b2c3d", CARTS, [], message="nothing yet")
    dbaas(monkeypatch, "backups")
    assert capsys.readouterr().out.splitlines() == [
        "ARCHIVE          DATABASE  ENGINE         FROM                  UNTIL                 CHECKED  MESSAGE",
        "carts-0a1b2c3d   carts     redis 8                                                             nothing yet",
        "orders-0a1b2c3d  orders    postgresql 18  2026-12-01T12:00:00Z  2026-12-01T13:00:01Z           it is deleted",
        "orders-0a1b2c3d  orders    postgresql 18  2026-12-01T10:00:00Z  2026-12-01T11:00:00Z",
    ]


def test_backups_shows_whether_the_last_one_was_any_good(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, result in {"good-0a1b2c3d": "equal", "bad-0a1b2c3d": "failed"}.items():
        kubernetes.add_archive(name, CARTS, [span("12:00:00", "13:00:00"), span("10:00:00", "11:00:00")])
        check = {"at": "2026-12-01T12:34:56Z", "backup": "one", "result": result}
        kubernetes.get("archives", name)["status"]["check"] = check
    dbaas(monkeypatch, "backups")
    ends = [line.partition("13:00:00Z")[2].strip() for line in capsys.readouterr().out.splitlines()]
    assert ends == ["", "failed", "", "2026-12-01T12:34:56Z", ""]


@pytest.mark.parametrize("name", ["orders", "orders-0a1b2c3d"])
def test_restore_orders_a_database_like_the_old_one(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    monkeypatch.setattr(orders.Orders, "wait_until_ready", _no_wait)
    kubernetes.add_archive("orders-0a1b2c3d", ORDERS, [span("12:00:00", "13:00:00")])
    # Of another database, and with a plan that only a later version of this program knows.
    kubernetes.add_archive("carts-0a1b2c3d", CARTS | {"plan": "huge"}, [span("12:00:00", "13:00:00")])
    # The same second in Kyiv.
    dbaas(monkeypatch, "restore", name, "--as", "found", "--to", "2026-12-01T14:03:00.7+02:00")
    assert kubernetes.get("databases", "found")["spec"] == {
        **ORDERS,
        "highlyAvailable": True,
        "restoreFrom": {"archive": "orders-0a1b2c3d", "time": "2026-12-01T12:03:00Z"},
    }
    assert "everything of orders-0a1b2c3d until 2026-12-01T12:03:00Z" in capsys.readouterr().out


def test_restore_without_a_time_takes_everything_and_can_do_with_one_server(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(orders.Orders, "wait_until_ready", _no_wait)
    kubernetes.add_archive("carts-0a1b2c3d", CARTS, [span("12:00:00", "13:00:00")])
    dbaas(monkeypatch, "restore", "carts", "--as", "found", "--single")
    spec = kubernetes.get("databases", "found")["spec"]
    assert spec == {**CARTS, "highlyAvailable": False, "restoreFrom": {"archive": "carts-0a1b2c3d"}}
    assert "everything of carts-0a1b2c3d that has arrived" in capsys.readouterr().out


def test_a_moment_that_is_still_on_its_way_can_be_ordered(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(orders.Orders, "wait_until_ready", _no_wait)
    uid = kubernetes.order("carts", "redis", "8")["metadata"]["uid"]
    name = archive_name("carts", uid)
    kubernetes.add_archive(name, CARTS | {"database": "carts"}, [span("12:00:00", "13:00:00")])
    dbaas(monkeypatch, "restore", "carts", "--as", "found", "--to", "2026-12-01T13:00:30Z")
    assert kubernetes.get("databases", "found")["spec"]["restoreFrom"]["archive"] == name


@pytest.mark.parametrize(
    ("time", "message"),
    [
        ("2026-12-01T13:00:30Z", "dbaas: the second site has carts-0a1b2c3d until 2026-12-01T13:00:00Z"),
        ("2026-12-01T11:00:00Z", "dbaas: carts-0a1b2c3d goes back to 2026-12-01T12:00:00Z and no further"),
        (f"{datetime.now(UTC).year + 1}-01-01T00:00:00Z", "is in the future"),
    ],
)
def test_nothing_is_ordered_that_cannot_be_restored(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, time: str, message: str
) -> None:
    kubernetes.add_archive("carts-0a1b2c3d", CARTS, [span("12:00:00", "13:00:00")])
    with pytest.raises(SystemExit) as stopped:
        dbaas(monkeypatch, "restore", "carts", "--as", "found", "--to", time)
    assert message in str(stopped.value.code)
    assert kubernetes.names("databases") == set()


@pytest.mark.parametrize("time", ["2026-12-01T13:00:00", "13:00", "yesterday"])
def test_a_time_says_in_which_zone_it_is(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], time: str
) -> None:
    with pytest.raises(SystemExit):
        dbaas(monkeypatch, "restore", "carts", "--as", "found", "--to", time)
    assert f"{time!r} is no time like 2026-12-31T23:59:59Z or 2026-12-31T23:59:59+02:00" in capsys.readouterr().err


def test_list_says_that_a_database_is_being_deleted(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    going = kubernetes.order("carts", "redis", "8")
    going["metadata"]["deletionTimestamp"] = "2026-12-01T12:00:00Z"
    going["status"] = {"phase": "Ready", "primary": "carts-0", "message": "3 of 3 servers ready"}
    dbaas(monkeypatch, "list")
    assert capsys.readouterr().out.splitlines()[1] == "carts  redis 8  small  Deleting"


@pytest.mark.parametrize(
    ("command", "message"),
    [
        (["uri", "carts"], "dbaas: carts has no address yet"),
        (["uri", "nothing"], "dbaas: no nothing"),
        (["create", "carts", "--engine", "redis"], "dbaas: carts already exists"),
    ],
)
def test_what_goes_wrong_is_one_sentence(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, command: list[str], message: str
) -> None:
    kubernetes.order("carts", "redis", "8")
    with pytest.raises(SystemExit) as stopped:
        dbaas(monkeypatch, *command)
    assert stopped.value.code == message


def test_whoever_stops_waiting_is_told_that_it_goes_on(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def interrupted(*_: object) -> float:
        raise KeyboardInterrupt

    monkeypatch.setattr(orders.Orders, "wait_until_ready", interrupted)
    with pytest.raises(SystemExit) as stopped:
        dbaas(monkeypatch, "create", "carts", "--engine", "redis")
    assert stopped.value.code == "dbaas: interrupted. What you ordered goes on without you: dbaas list"
    assert kubernetes.names("databases") == {"carts"}


def test_without_a_kubeconfig_nobody_is_assumed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("KUBECONFIG", "")
    with pytest.raises(SystemExit):
        dbaas(monkeypatch, "list")
    assert "say who you are" in capsys.readouterr().err


def test_the_version_is_that_of_the_project(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())["project"]
    with pytest.raises(SystemExit):
        dbaas(monkeypatch, "--version")
    assert capsys.readouterr().out == f"dbaas {project['version']}\n"


@pytest.mark.parametrize("status", [0, 500], ids=["silence", "an error"])
@pytest.mark.parametrize("command", [["create", "orders", "--engine", "postgresql"], ["delete", "carts"]], ids=" ".join)
def test_whoever_waits_does_not_notice_that_a_server_of_kubernetes_dies(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch, command: list[str], status: int
) -> None:
    async def until_the_others_are_asked(_: float) -> None:
        kubernetes.broken = {}

    kubernetes.order("carts", "redis", "8")

    def make_ready() -> None:
        for name in kubernetes.names("databases"):
            kubernetes.get("databases", name)["status"] = {"phase": "Ready", "message": "3 of 3 servers ready"}

    kubernetes.after_change = make_ready
    kubernetes.broken = {"GET databases/": status}
    monkeypatch.setattr(asyncio, "sleep", until_the_others_are_asked)
    dbaas(monkeypatch, *command)
    assert kubernetes.broken == {}


def test_whoever_waits_is_told_that_they_may_not_look(
    kubernetes: FakeKubernetes, monkeypatch: pytest.MonkeyPatch
) -> None:
    kubernetes.order("carts", "redis", "8")
    kubernetes.broken = {"GET databases/": 403}
    with pytest.raises(SystemExit) as stopped:
        dbaas(monkeypatch, "delete", "carts")
    assert stopped.value.code == "dbaas: GET databases/ is broken"


def test_a_database_that_takes_too_long_is_not_given_up(kubernetes: FakeKubernetes) -> None:
    kubernetes.order("carts", "redis", "8")
    customer = orders.Orders(kubernetes.api(), "shop")
    with pytest.raises(orders.NotReadyError, match="It goes on without you"):
        asyncio.run(customer.wait_until_ready("carts", print, timeout_s=0.01))
