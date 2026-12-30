"""The operator with a Kubernetes, sentinels and servers that are not there."""

import asyncio
from datetime import UTC, datetime

from unit.fake_kubernetes import FakeKubernetes

from dbaas.core.model import DATABASE_LABEL, POSTGRES_ROLE_LABEL, ROLE_LABEL, Manifest
from dbaas.operator import InPods, Operator, Questions, pod_scripts
from dbaas.rounds import Work

NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)


class Sentinels:
    """Stand-ins for the sentinels of all databases: which server number each of them names, or None for no answer."""

    def __init__(self, kubernetes: FakeKubernetes) -> None:
        self.named: list[int | None] = [0, 0, 0]
        self._kubernetes = kubernetes

    def address(self, server: int) -> str:
        address: str = self._kubernetes.get("services", f"carts-{server}")["spec"]["clusterIP"]
        return address

    async def ask(self, sentinel: str, database: str, password: str) -> str | None:
        assert database == "carts"
        assert len(password) == 48
        named = self.named[[self.address(server) for server in range(3)].index(sentinel)]
        return None if named is None else self.address(named)


class Platform:
    def __init__(self) -> None:
        self.kubernetes = FakeKubernetes()
        self.kubernetes.add_customer("shop")
        self.sentinels = Sentinels(self.kubernetes)
        # Who follows the PostgreSQL primary at an address, or None for no answer.
        self.followers: dict[str, set[str] | None] = {}
        self.now = NOON
        self.operator = self.another_operator()

    def another_operator(self, *, archiver: str = "archiver:1") -> Operator:
        in_pods = InPods(pod_scripts(), archiver)
        ask = Questions(self.sentinels.ask, self._followers)
        return Operator(self.kubernetes.api(), ask, in_pods, lambda: self.now)

    async def _followers(self, primary: str) -> set[str] | None:
        return self.followers[primary]

    def round(self, operator: Operator | None = None) -> None:
        async def one_round() -> None:
            async with asyncio.TaskGroup() as tasks:
                await (operator or self.operator).round(Work(tasks))

        asyncio.run(one_round())

    def start_redis(self, *, ready: bool = True) -> None:
        """What Kubernetes does with pods that are missing."""
        revision = self.kubernetes.get("statefulsets", "carts")["status"]["updateRevision"]
        for server in range(3):
            if f"carts-{server}" not in self.kubernetes.names("pods"):
                labels = {DATABASE_LABEL: "carts", ROLE_LABEL: "replica", "controller-revision-hash": revision}
                self.kubernetes.add_pod(f"carts-{server}", ready=ready, labels=labels)

    def start_postgres(self) -> None:
        for number, role in enumerate(("primary", "replica", "replica"), 1):
            self.kubernetes.add_pod(f"orders-{number}", labels={DATABASE_LABEL: "orders", POSTGRES_ROLE_LABEL: role})
        self.kubernetes.get("clusters", "orders")["status"] = {"phase": "Cluster in healthy state"}
        self.followers = {"address-of-orders-1": {"orders-2", "orders-3"}}

    def roles(self) -> list[str]:
        return [self.kubernetes.get("pods", f"carts-{server}")["metadata"]["labels"][ROLE_LABEL] for server in range(3)]

    def status(self, name: str) -> Manifest:
        status: Manifest = self.kubernetes.get("databases", name)["status"]
        return status
