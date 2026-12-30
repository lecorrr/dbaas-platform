import time
from collections.abc import Callable, Mapping
from typing import Any

import pytest

from dbaas.core import redis
from dbaas.core.model import DATABASE_LABEL, Manifest, parse_database
from dbaas.operator import pod_scripts
from dbaas_lab import rebuild, second_site, servers, up
from dbaas_lab.shell import LabError


def stateful_set(image: str = "archiver:2", files: str = "2", **status: int) -> Manifest:
    containers = [{"image": "redis:8"}, {"image": image}]
    return {
        "metadata": {"generation": 4},
        "spec": {
            "replicas": 3,
            "template": {"metadata": {"annotations": {"files": files}}, "spec": {"containers": containers}},
        },
        "status": {"observedGeneration": 4, "updatedReplicas": 3, "readyReplicas": 3} | status,
    }


def test_a_redis_is_up_to_date_when_all_its_servers_were_replaced() -> None:
    of_this_version = stateful_set()
    assert up._is_up_to_date(stateful_set(), of_this_version)
    assert not up._is_up_to_date(stateful_set("archiver:1"), of_this_version)
    assert not up._is_up_to_date(stateful_set(files="1"), of_this_version)
    assert not up._is_up_to_date(stateful_set(observedGeneration=3), of_this_version)
    assert not up._is_up_to_date(stateful_set(updatedReplicas=2), of_this_version)
    assert not up._is_up_to_date(stateful_set(readyReplicas=2), of_this_version)


class Lab:
    """With the databases that somebody has ordered, and with servers of which some are still those of before."""

    def __init__(self) -> None:
        self.seconds = 0.0
        self.orders: list[Manifest] = []
        # From which second on it is in which phase.
        self.phases: dict[str, Mapping[float, str]] = {}
        self.up_to_date_after: dict[str, float] = {}
        # Until then Kubernetes shows the pods as they were before the servers were stopped.
        self.looked_after = 0.0
        self.admitted_after: float | None = None

    def order(self, name: str, engine: str, phases: Mapping[float, str], *, up_to_date_after: float = 0) -> None:
        metadata = {"namespace": "shop", "name": name, "uid": name, "generation": 1}
        version = {"postgresql": "18", "redis": "8"}[engine]
        spec = {"engine": engine, "version": version, "plan": "small", "highlyAvailable": True}
        self.orders.append({"metadata": metadata, "spec": spec})
        self.phases[name] = phases
        self.up_to_date_after[name] = up_to_date_after

    def read(self, kind: str, *_: str) -> Any:
        match kind:
            case "databases":
                return {"items": [each | {"status": self._status(each["metadata"]["name"])} for each in self.orders]}
            case "pods":
                return {"items": [self._pod(each["metadata"]["name"]) for each in self.orders]}
            case "statefulsets":
                of_redis = [each for each in self.orders if each["spec"]["engine"] == "redis"]
                return {"items": [self._stateful_set(each) for each in of_redis]}
        raise AssertionError(kind)

    def _status(self, name: str) -> Manifest:
        *_, phase = (each for since, each in self.phases[name].items() if since <= self.seconds)
        return {"phase": phase, "message": "3 of 3 servers ready" if phase == "Ready" else "2 of 3 servers ready"}

    def _pod(self, name: str) -> Manifest:
        # Kubernetes leaves out the parts of a second.
        begun = "2026-12-30T07:00:00Z" if self.seconds >= self.looked_after else "2026-12-30T06:59:59Z"
        states = [{"terminated": {"startedAt": "2026-12-29T07:00:00Z"}}, {"running": {"startedAt": begun}}]
        return {
            "metadata": {"namespace": "shop", "name": f"{name}-0", "labels": {DATABASE_LABEL: name}},
            "spec": {"nodeName": "server1"},
            "status": {"containerStatuses": [{"state": state} for state in states]},
        }

    def _stateful_set(self, order: Manifest) -> Manifest:
        database = parse_database(order)
        is_new = self.seconds >= self.up_to_date_after[database.name]
        made: Manifest = redis.workload(database, [], pod_scripts(), "archiver:2" if is_new else "archiver:1")[-1]
        made["metadata"]["generation"] = 4
        return made | {"status": {"observedGeneration": 4, "updatedReplicas": 3, "readyReplicas": 3}}


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch) -> Lab:
    lab = Lab()
    replaced: dict[Any, dict[str, Callable[..., object]]] = {
        second_site: {"prepare": lambda _: None},
        rebuild: {"refuse_if_due": lambda: None},
        servers: {"read": lab.read, "started": lambda: {"server1": "2026-12-30T07:00:00.734Z"}},
        time: {
            "monotonic": lambda: lab.seconds,
            "sleep": lambda seconds: setattr(lab, "seconds", lab.seconds + seconds),
        },
        up: {
            "check_computer": lambda: None,
            "install": lambda _: {"archiver": "archiver:2"},
            "admit_customers": lambda: setattr(lab, "admitted_after", lab.seconds),
        },
    }
    for module, names in replaced.items():
        for name, stand_in in names.items():
            monkeypatch.setattr(module, name, stand_in)
    return lab


def test_it_is_up_when_every_redis_has_its_new_servers(lab: Lab) -> None:
    lab.order("carts", "redis", {0: "Ready"}, up_to_date_after=80)
    lab.order("sessions", "redis", {0: "Ready"}, up_to_date_after=95)
    up.up()
    assert 100 <= lab.seconds < 101


def test_a_postgresql_gets_its_new_servers_one_after_the_other(lab: Lab) -> None:
    """In between it is ready, and before the first one, too."""
    lab.order("orders", "postgresql", {0: "Ready", 2: "Degraded", 30: "Ready", 31: "Degraded", 60: "Ready"})
    up.up()
    assert 65 <= lab.seconds < 66


def test_nobody_believes_what_kubernetes_says_before_a_server_has_looked_at_its_pods(lab: Lab) -> None:
    lab.order("orders", "postgresql", {0: "Ready"})
    lab.looked_after = 12
    up.up()
    assert 17 <= lab.seconds < 18


@pytest.mark.parametrize("engine", ["postgresql", "redis"])
def test_a_database_that_does_not_come_back_keeps_no_customer_out(lab: Lab, engine: str) -> None:
    lab.order("broken", engine, {0: "Ready", 1: "Degraded"})
    lab.order("sessions", "redis", {0: "Ready"}, up_to_date_after=60)
    with pytest.raises(LabError, match=r"after 300 s still not: .* \(shop/broken: 2 of 3 servers ready\)$"):
        up.up()
    assert lab.admitted_after == 0


@pytest.mark.parametrize("engine", ["postgresql", "redis"])
def test_nobody_waits_for_a_database_that_has_never_worked(lab: Lab, engine: str) -> None:
    """If its backup is damaged, for example, it never will."""
    lab.order("again", engine, {0: "Creating"}, up_to_date_after=1000)
    up.up()
    assert lab.seconds == 0


def test_when_the_servers_were_started(monkeypatch: pytest.MonkeyPatch) -> None:
    said = {"dbaas-server1": "a", "dbaas-server2": "b", "dbaas-server3": "c"}
    monkeypatch.setattr(servers, "run", lambda command: "\n".join(said[name] for name in command[3:]) + "\n")
    assert servers.started() == {"server1": "a", "server2": "b", "server3": "c"}
