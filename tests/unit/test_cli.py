import asyncio
import sys
import tomllib
from pathlib import Path

import pytest
from unit.fake_kubernetes import FakeKubernetes

from dbaas import cli, orders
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
    assert capsys.readouterr().out == "carts is deleted after 0 s\n"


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
    kubernetes.after_change = lambda: kubernetes.get("databases", "orders").update(
        status={"phase": "Ready", "message": "3 of 3 servers ready"}
    )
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
