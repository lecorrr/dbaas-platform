import time
from collections.abc import Callable
from typing import Any

import pytest

from dbaas.core import redis
from dbaas.core.model import Manifest, parse_database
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
        self.databases: list[Manifest] = []
        self.up_to_date_after: dict[str, float] = {}
        self.admitted_after: float | None = None

    def order(self, name: str, engine: str, version: str, *, phase: str, up_to_date_after: float = 0) -> None:
        metadata = {"namespace": "shop", "name": name, "uid": name, "generation": 1}
        spec = {"engine": engine, "version": version, "plan": "small", "highlyAvailable": True}
        self.databases.append({"metadata": metadata, "spec": spec, "status": {"phase": phase}})
        self.up_to_date_after[name] = up_to_date_after

    def read(self, kind: str, *_: str) -> Any:
        if kind == "databases":
            return {"items": self.databases}
        return {"items": [self._stateful_set(each) for each in self.databases if each["spec"]["engine"] == "redis"]}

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
        servers: {"read": lab.read},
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
    lab.order("orders", "postgresql", "18", phase="Ready")
    lab.order("carts", "redis", "8", phase="Ready", up_to_date_after=80)
    lab.order("sessions", "redis", "8", phase="Degraded", up_to_date_after=95)
    up.up()
    assert 95 <= lab.seconds < 96


def test_a_redis_that_is_not_whole_keeps_no_customer_out(lab: Lab) -> None:
    lab.order("carts", "redis", "8", phase="Unavailable", up_to_date_after=1000)
    lab.order("sessions", "redis", "8", phase="Ready", up_to_date_after=60)
    with pytest.raises(LabError, match=r"after 300 s still not: .*every Redis.* \(shop/carts\)$"):
        up.up()
    assert lab.admitted_after == 0


def test_nobody_waits_for_a_redis_that_has_never_worked(lab: Lab) -> None:
    """If its backup is damaged, for example, it never will."""
    lab.order("carts-again", "redis", "8", phase="Creating", up_to_date_after=1000)
    up.up()
    assert lab.seconds == 0
