import re
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from dbaas.core.model import Manifest
from dbaas.disaster_recovery import Failure
from dbaas_lab import rebuild, second_site, servers, snapshots
from dbaas_lab.shell import LabError
from dbaas_lab.snapshots import Snapshot


class KilledError(BaseException):
    """The process is gone. Not an Exception, so nobody takes it for a call that has failed."""


class Lab:
    """Three servers that know what they are told, and refuse what the real ones refuse."""

    def __init__(self) -> None:
        # What each copy knows. The first one is the newest.
        self.copies = {"at-noon.zip": ["orders", "carts"], "older.zip": ["orders"]}
        self.has_second_site = True
        self.disks: set[str] = set()
        self.nodes: set[str] = set()
        # Members of the cluster that the copy tells of. Their disks are gone, and with them their passwords.
        self.strangers: set[str] = set()
        # The server that Kubernetes on all the others has to wait for, because it leads them.
        self.leader: str | None = None
        self.waited_s = 0
        self.databases: list[str] = []
        self.is_installed = False
        self.failures: list[Failure] = []
        # What was brought back since the servers were lost for the last time.
        self.back: list[str] = []
        self.changes = 0
        self.kill_after: int | None = None

    def _change(self) -> None:
        self.changes += 1
        if self.changes == self.kill_after:
            raise KilledError

    def lose(self) -> None:
        self.disks, self.nodes, self.strangers = set(), set(), set()
        self.databases, self.back, self.is_installed = [], [], False
        self._change()

    def load(self, name: str) -> None:
        assert self.disks == set(), "K3s resets no cluster on a disk that has one"
        self.disks, self.strangers, self.leader = {"server1"}, {"server2", "server3"}, "server3"
        self.databases = self.copies[name]
        self._change()

    def run(self, command: list[str]) -> str:
        assert command == ["docker", "compose", "up", "--detach", "server1"]
        # The copy says that all three are fine.
        self.nodes = {"server1"} | self.strangers
        self._change()
        return ""

    def start(self) -> None:
        if self.strangers:
            raise LabError("node password rejected")
        self.disks = self.nodes = set(servers.NAMES)
        self._change()

    def kubectl(self, *arguments: str) -> str:
        if arguments[:2] == ("create", "token"):
            assert self.is_installed
            return "a-token\n"
        assert arguments[0] == "delete"
        if arguments[1] == "lease":
            self.leader = None
        elif arguments[1] == "node":
            if self.leader:
                self.waited_s += 45
            self.nodes -= set(arguments)
        else:
            self.strangers -= {each.removesuffix(".node-password.k3s") for each in arguments}
        self._change()
        return ""

    def read(self, *arguments: str) -> dict[str, list[Manifest]]:
        assert arguments == ("databases", "--all-namespaces")
        metadata = {"namespace": "shop", "uid": "u", "generation": 1}
        return {"items": [{"metadata": metadata | {"name": name}, "spec": {}} for name in self.databases]}

    def install(self, start_servers: Callable[[], None]) -> None:
        start_servers()
        assert self.nodes == self.disks == set(servers.NAMES)
        self.is_installed = True
        self._change()

    async def bring_back_all(self, _: object, lost: list[Manifest], __: object) -> list[Failure]:
        for each in lost:
            self.back.append(each["metadata"]["name"])
            self._change()
        return self.failures

    def make_copy(self) -> None:
        self.copies = {f"copy-{len(self.copies)}.zip": list(self.databases)} | self.copies
        self._change()

    def found(self) -> list[Snapshot]:
        return [Snapshot(datetime(2026, 12, 1, 12, tzinfo=UTC), name) for name in self.copies]


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Lab:
    return new_lab(monkeypatch, tmp_path)


def new_lab(monkeypatch: pytest.MonkeyPatch, folder: Path) -> Lab:
    lab = Lab()
    monkeypatch.setattr(servers, "STATE", folder)
    servers.make_token()
    replaced: dict[Any, dict[str, object]] = {
        servers: {
            "exist": lambda: bool(lab.disks),
            "ready": lambda: sorted(lab.nodes),
            "authority": lambda: "",
            "lose": lab.lose,
            "start": lab.start,
            "kubectl": lab.kubectl,
            "read": lab.read,
        },
        snapshots: {"load": lab.load, "make": lab.make_copy, "found": lab.found},
        second_site: {"prepare": lambda _: None, "start": lambda: None, "exists": lambda: lab.has_second_site},
        rebuild: {
            "check_computer": lambda: None,
            "admit_customers": lambda: None,
            "install": lab.install,
            "run": lab.run,
            "with_token": lambda *_: nullcontext(),
            "bring_back_all": lab.bring_back_all,
        },
    }
    for module, names in replaced.items():
        for name, stand_in in names.items():
            monkeypatch.setattr(module, name, stand_in)
    return lab


def test_everything_comes_back_from_the_newest_copy(lab: Lab) -> None:
    rebuild.rebuild()
    assert lab.back == ["orders", "carts"]
    assert rebuild.unfinished() is None
    rebuild.refuse_if_due()
    # The copies that were made on the way are older than this one, and may lack a database.
    assert lab.copies[lab.found()[0].name] == ["orders", "carts"]


def test_nobody_waits_for_a_server_that_is_gone(lab: Lab) -> None:
    rebuild.rebuild()
    assert lab.waited_s == 0


def test_whoever_kills_it_after_any_change_can_call_it_again(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def run(kill_after: int | None) -> Lab:
        lab = new_lab(monkeypatch, tmp_path)
        lab.kill_after = kill_after
        try:
            rebuild.rebuild()
        except KilledError:
            with pytest.raises(LabError, match="not all databases are back yet, and make rebuild goes on with that"):
                rebuild.refuse_if_due()
            rebuild.rebuild()
        return lab

    unharmed = run(None)
    assert unharmed.changes == 11
    for change in range(1, unharmed.changes + 1):
        killed = run(change)
        assert sorted(set(killed.back)) == ["carts", "orders"], change
        assert killed.disks == killed.nodes == set(servers.NAMES), change
        assert rebuild.unfinished() is None, change


def test_servers_with_disks_are_never_replaced_by_a_copy(lab: Lab) -> None:
    lab.disks = {"server2"}
    with pytest.raises(LabError, match="there are servers with disks, and they know more than any copy: make up"):
        rebuild.rebuild()
    assert lab.changes == 0
    assert rebuild.unfinished() is None


def test_without_the_key_nothing_is_begun(lab: Lab) -> None:
    servers.token().unlink()
    with pytest.raises(LabError, match=r"without .*cluster-token nobody can read what Kubernetes knew"):
        rebuild.rebuild()
    assert lab.changes == 0
    assert not servers.token().exists()


def test_a_copy_has_to_be_there(lab: Lab) -> None:
    with pytest.raises(LabError, match=re.escape("no copy other.zip; the newest ones are at-noon.zip, older.zip")):
        rebuild.rebuild("other.zip")
    lab.copies = {}
    with pytest.raises(LabError, match="the second site has no copy of what Kubernetes knew"):
        rebuild.rebuild()
    assert lab.changes == 0


def test_a_damaged_copy_is_not_the_end(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_: str) -> None:
        raise LabError("start managed database: unexpected EOF")

    with monkeypatch.context() as damaged:
        damaged.setattr(snapshots, "load", refuse)
        with pytest.raises(LabError, match=r"unexpected EOF\n.*\bmake rebuild FROM=older.zip$"):
            rebuild.rebuild()
        with pytest.raises(LabError, match=r"unexpected EOF\nthe second site has no copy that is older$"):
            rebuild.rebuild("older.zip")
    rebuild.rebuild("older.zip")
    assert lab.back == ["orders"]
    assert rebuild.unfinished() is None


def test_another_copy_will_not_do_once_kubernetes_is_back(lab: Lab) -> None:
    lab.failures = [Failure("shop/orders", "POST databases: 500", is_final=False)]
    with pytest.raises(LabError, match="500"):
        rebuild.rebuild("older.zip")
    with pytest.raises(LabError, match=re.escape("Kubernetes is back already, with older.zip")):
        rebuild.rebuild("at-noon.zip")
    lab.failures = []
    rebuild.rebuild("older.zip")
    assert rebuild.unfinished() is None


def test_servers_that_are_lost_once_more_begin_with_the_same_copy(lab: Lab) -> None:
    """A newer one may have been made while some databases were gone and not ordered again yet."""
    lab.kill_after = 9
    with pytest.raises(KilledError):
        rebuild.rebuild()
    lab.databases = ["carts"]
    lab.make_copy()
    lab.lose()
    rebuild.rebuild()
    assert lab.back == ["orders", "carts"]


def test_one_that_is_not_back_is_named_and_can_be_tried_again(lab: Lab) -> None:
    lab.failures = [
        Failure("shop/orders", "orders is not ready after 1800 s", is_final=False),
        Failure("shop/carts", "it was so new", is_final=True),
    ]
    expected = (
        "these databases are not back, or not with everything:\n"
        "  shop/orders: orders is not ready after 1800 s\n"
        "  shop/carts: it was so new\n"
        "make rebuild tries again"
    )
    with pytest.raises(LabError, match=f"^{re.escape(expected)}$"):
        rebuild.rebuild()
    assert rebuild.unfinished() is not None
    lab.failures = lab.failures[1:]
    with pytest.raises(
        LabError, match=r"^these databases are not back, or not with everything:\n  shop/carts: it was so new$"
    ):
        rebuild.rebuild()
    # Nothing is left to be tried.
    assert rebuild.unfinished() is None


def test_new_servers_do_not_take_the_place_of_lost_ones(lab: Lab) -> None:
    with pytest.raises(
        LabError, match="the second site has what Kubernetes knew at 12:00 UTC on 01 December: make reb"
    ):
        rebuild.refuse_if_due()
    lab.disks = {"server1"}
    rebuild.refuse_if_due()
    lab.disks, lab.copies = set(), {}
    rebuild.refuse_if_due()


def test_the_first_time_there_is_nothing_to_look_for(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    lab.has_second_site = False
    monkeypatch.setattr(snapshots, "found", lambda: pytest.fail("there is no second site yet"))
    rebuild.refuse_if_due()
