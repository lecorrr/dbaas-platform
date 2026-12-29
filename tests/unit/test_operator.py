import asyncio
import copy
from datetime import UTC, datetime, timedelta

import pytest
from unit.fake_kubernetes import FakeKubernetes, KilledError

from dbaas.core.model import DATABASE_LABEL, POSTGRES_ROLE_LABEL, ROLE_LABEL, Manifest
from dbaas.operator import InPods, Operator, pod_scripts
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
        return Operator(self.kubernetes.api(), self.sentinels.ask, self._followers, in_pods, lambda: self.now)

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


@pytest.fixture
def platform() -> Platform:
    return Platform()


@pytest.fixture
def carts(platform: Platform) -> Platform:
    """A platform with a Redis database that works."""
    platform.kubernetes.order("carts", "redis", "8")
    platform.round()
    platform.start_redis()
    platform.round()
    platform.round()
    assert platform.status("carts")["phase"] == "Ready"
    return platform


def test_a_customer_gets_boundaries_before_anything_is_ordered(platform: Platform) -> None:
    platform.round()
    assert platform.kubernetes.names("networkpolicies") == {"only-this-customer"}
    assert platform.kubernetes.names("resourcequotas") == {"databases"}
    labels = platform.kubernetes.get("namespaces", "shop", "")["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"


def test_a_customer_can_order_as_soon_as_kubernetes_counts_databases(platform: Platform) -> None:
    """A quota that it saw before that refuses every order."""

    def quota() -> Manifest:
        return platform.kubernetes.get("resourcequotas", "databases")

    platform.kubernetes.counts_databases = False
    for _ in range(3):
        platform.round()
    assert "used" not in quota()["status"]
    platform.kubernetes.counts_databases = True
    platform.round()
    platform.round()
    assert "used" in quota()["status"]
    made = quota()["metadata"]["uid"]
    platform.now += timedelta(minutes=1)
    platform.round()
    assert quota()["metadata"]["uid"] == made


def test_an_order_in_a_namespace_that_is_no_customers_is_left_alone(platform: Platform) -> None:
    platform.kubernetes.order("orders", "postgresql", "18", customer="kube-system")
    platform.round()
    assert platform.kubernetes.names("clusters", "kube-system") == set()


def test_nothing_is_repaired_while_a_database_is_being_deleted(carts: Platform) -> None:
    carts.kubernetes.get("databases", "carts")["metadata"]["deletionTimestamp"] = "2026-12-01T12:00:00Z"
    del carts.kubernetes.objects["statefulsets", "shop", "carts"]
    carts.now += timedelta(minutes=1)
    carts.round()
    assert "carts" not in carts.kubernetes.names("statefulsets")


def test_postgresql_is_ready_when_all_its_servers_are(platform: Platform) -> None:
    platform.kubernetes.order("orders", "postgresql", "18")
    platform.round()
    assert platform.kubernetes.names("clusters") == {"orders"}
    assert platform.status("orders")["phase"] == "Creating"
    platform.start_postgres()
    platform.round()
    assert platform.status("orders")["phase"] == "Ready"
    assert platform.status("orders")["primary"] == "orders-1"


@pytest.fixture
def orders(platform: Platform) -> Platform:
    """A platform with a PostgreSQL database that works."""
    platform.kubernetes.order("orders", "postgresql", "18")
    platform.round()
    platform.start_postgres()
    platform.round()
    assert platform.status("orders")["phase"] == "Ready"
    return platform


def test_an_old_primary_that_has_come_back_is_not_a_replica_yet(orders: Platform) -> None:
    """It was cut off. It is ready, too, and does not know that there is another one."""
    orders.kubernetes.get("clusters", "orders")["status"] = {"phase": "Failing over"}
    orders.round()
    assert orders.status("orders")["phase"] == "Degraded"
    assert orders.status("orders")["message"] == "3 of 3 servers ready; failing over"


@pytest.mark.parametrize(
    ("followers", "phase", "message"),
    [
        ({"orders-2"}, "Degraded", "2 of 3 servers ready; orders-3 does not follow the primary"),
        (None, "Degraded", "3 of 3 servers ready; the primary does not say who follows it"),
    ],
)
def test_a_replica_has_to_follow_the_primary(
    orders: Platform, followers: set[str] | None, phase: str, message: str
) -> None:
    orders.followers = {"address-of-orders-1": followers}
    orders.round()
    assert (orders.status("orders")["phase"], orders.status("orders")["message"]) == (phase, message)


def test_without_a_primary_there_is_nobody_to_ask(orders: Platform) -> None:
    orders.kubernetes.get("pods", "orders-1")["metadata"]["labels"][POSTGRES_ROLE_LABEL] = "unhealthy"
    orders.followers = {}
    orders.round()
    assert orders.status("orders")["message"] == "2 of 3 servers ready; no primary"


def test_nobody_is_the_primary_of_a_new_redis_before_a_server_has_started(platform: Platform) -> None:
    platform.kubernetes.order("carts", "redis", "8")
    platform.round()
    platform.start_redis(ready=False)
    platform.round()
    assert platform.roles() == ["replica", "replica", "replica"]
    # With this mark a server with an empty disk refuses to be the primary, and at first all disks are empty.
    assert "carts-initialised" not in platform.kubernetes.names("configmaps")


def test_the_mark_is_there_before_customers_can_reach_the_primary(platform: Platform) -> None:
    platform.kubernetes.order("carts", "redis", "8")
    platform.round()
    platform.start_redis()
    seen = []
    platform.kubernetes.after_change = lambda: seen.append(
        ("primary" in platform.roles(), "carts-initialised" in platform.kubernetes.names("configmaps"))
    )
    platform.round()
    assert platform.roles() == ["primary", "replica", "replica"]
    assert (True, False) not in seen


def test_the_address_follows_the_primary_that_the_sentinels_name(carts: Platform) -> None:
    carts.sentinels.named = [None, 2, 2]
    carts.round()
    assert carts.roles() == ["replica", "replica", "primary"]


@pytest.mark.parametrize("named", [[None, None, 2], [0, 1, 2], [None, None, None]])
def test_without_a_majority_the_address_stays(carts: Platform, named: list[int | None]) -> None:
    carts.sentinels.named = named
    carts.round()
    assert carts.roles() == ["primary", "replica", "replica"]


def test_the_address_never_leads_to_two_primaries(carts: Platform) -> None:
    carts.sentinels.named = [1, 1, 1]
    seen = []
    carts.kubernetes.after_change = lambda: seen.append(carts.roles().count("primary"))
    carts.round()
    assert carts.roles() == ["replica", "primary", "replica"]
    assert max(seen) == 1


def test_a_failover_does_not_wait_for_a_repair_that_fails(carts: Platform) -> None:
    carts.sentinels.named = [1, 1, 1]
    carts.now += timedelta(minutes=1)
    carts.kubernetes.broken = {"PATCH statefulsets": 422}
    carts.round()
    assert carts.roles() == ["replica", "primary", "replica"]


def test_customers_see_what_is_wrong_although_the_repair_fails(carts: Platform) -> None:
    carts.kubernetes.add_pod("carts-2", ready=False, labels={DATABASE_LABEL: "carts", ROLE_LABEL: "replica"})
    carts.now += timedelta(minutes=1)
    carts.kubernetes.broken = {"PATCH statefulsets": 422}
    carts.round()
    assert carts.status("carts")["phase"] == "Degraded"


def test_an_operator_that_saw_an_older_state_changes_nothing(carts: Platform) -> None:
    """Both operators read the pods. One is slow, and meanwhile the other has moved the address."""
    slow = carts.another_operator()
    carts.round(slow)
    before = copy.deepcopy(carts.kubernetes.objects)

    async def one_round() -> None:
        async def answers_after_the_other(_sentinel: str, _database: str, _password: str) -> str:
            carts.sentinels.named = [2, 2, 2]
            for server, role in enumerate(("replica", "replica", "primary")):
                pod = carts.kubernetes.get("pods", f"carts-{server}")
                labels = {**pod["metadata"]["labels"], ROLE_LABEL: role}
                metadata = pod["metadata"] | {"labels": labels, "resourceVersion": f"newer-{server}"}
                carts.kubernetes.objects["pods", "shop", f"carts-{server}"] = pod | {"metadata": metadata}
            return carts.sentinels.address(0)

        slow._ask_sentinel = answers_after_the_other
        async with asyncio.TaskGroup() as tasks:
            await slow.round(Work(tasks))

    asyncio.run(one_round())
    assert carts.roles() == ["replica", "replica", "primary"]
    assert carts.kubernetes.objects.keys() == before.keys()


def test_what_somebody_deletes_comes_back_within_half_a_minute(carts: Platform) -> None:
    del carts.kubernetes.objects["networkpolicies", "shop", "only-this-customer"]
    del carts.kubernetes.objects["services", "shop", "carts-rw"]
    carts.now += timedelta(seconds=29)
    carts.round()
    assert "carts-rw" not in carts.kubernetes.names("services")
    carts.now += timedelta(seconds=1)
    carts.round()
    assert "carts-rw" in carts.kubernetes.names("services")
    assert carts.kubernetes.names("networkpolicies") == {"only-this-customer"}


def test_a_database_that_works_costs_no_writes(carts: Platform) -> None:
    before = carts.kubernetes.changes
    carts.round()
    carts.round()
    assert carts.kubernetes.changes == before


def test_one_impossible_database_does_not_stop_the_others(platform: Platform, caplog: pytest.LogCaptureFixture) -> None:
    platform.kubernetes.order("old", "postgresql", "9")
    platform.kubernetes.order("odd", "redis", "8", plan=None)
    platform.kubernetes.order("orders", "postgresql", "18")
    platform.round()
    assert platform.kubernetes.names("clusters") == {"orders"}
    assert "shop/old: this version of the platform does not know" in caplog.text


def test_a_pod_that_nobody_can_read_does_not_stop_the_failover_of_the_others(
    carts: Platform, caplog: pytest.LogCaptureFixture
) -> None:
    carts.kubernetes.order("orders", "postgresql", "18")
    carts.kubernetes.add_pod("orders-1", labels={DATABASE_LABEL: "orders", POSTGRES_ROLE_LABEL: "primary"})
    carts.kubernetes.get("pods", "orders-1")["status"]["conditions"] = [{"nobody": "expected this"}]
    carts.sentinels.named = [1, 1, 1]
    carts.round()
    assert carts.roles() == ["replica", "primary", "replica"]
    assert "shop/orders: a bug" in caplog.text


def test_passwords_are_made_once(carts: Platform) -> None:
    before = carts.kubernetes.get("secrets", "carts-app")["data"]
    carts.now += timedelta(minutes=1)
    carts.round()
    carts.round(carts.another_operator())
    assert carts.kubernetes.get("secrets", "carts-app")["data"] == before


def test_a_password_that_is_lost_is_not_replaced_by_another_one(carts: Platform) -> None:
    """The servers know the old one. With a new one nobody could ask the sentinels any more who the primary is."""
    del carts.kubernetes.objects["secrets", "shop", "carts-platform"]
    carts.now += timedelta(minutes=1)
    carts.round()
    assert carts.kubernetes.names("secrets") == {"carts-app"}
    carts.sentinels.named = [1, 1, 1]
    carts.round()
    assert carts.roles() == ["replica", "primary", "replica"]


def _without_accidents(objects: dict[tuple[str, str, str], Manifest]) -> dict[tuple[str, str, str], Manifest]:
    """Without passwords, addresses and version numbers, which differ from run to run."""
    result = {}
    for key, each in sorted(copy.deepcopy(objects).items()):
        for name in ("uid", "resourceVersion", "generation", "ownerReferences"):
            each["metadata"].pop(name, None)
        if key[0] == "secrets":
            each["data"] = sorted(each["data"])
        if key[0] in ("services", "statefulsets"):
            each.pop("spec")
        result[key] = each
    return result


def test_an_operator_killed_after_any_change_leaves_nothing_that_the_next_one_cannot_finish() -> None:
    def run(kill_after: int | None) -> Platform:
        platform = Platform()
        platform.kubernetes.order("carts", "redis", "8")
        platform.kubernetes.order("orders", "postgresql", "18")

        def die() -> None:
            if platform.kubernetes.changes == kill_after:
                raise KilledError

        platform.kubernetes.after_change = die
        for number in range(6):
            if number == 2:
                platform.start_redis()
            try:
                platform.round()
            except* KilledError:
                platform.operator = platform.another_operator()
        return platform

    unharmed = run(None)
    assert unharmed.kubernetes.changes > 20
    for change in range(1, unharmed.kubernetes.changes + 1):
        killed = run(change)
        assert _without_accidents(killed.kubernetes.objects) == _without_accidents(unharmed.kubernetes.objects), change


def _replacements(carts: Platform) -> list[str]:
    """The next version of the platform is at work for three minutes. Who is replaced, in this order?"""
    carts.operator, evicted = carts.another_operator(archiver="archiver:2"), []
    for _ in range(3 * 60):
        there = carts.kubernetes.names("pods")
        carts.now += timedelta(seconds=1)
        carts.round()
        evicted += sorted(there - carts.kubernetes.names("pods"))
        if carts.sentinels.named == [0, 0, 0] and "carts-0" in evicted:
            carts.sentinels.named = [1, 1, 1]
        carts.start_redis()
    return evicted


def test_a_new_version_replaces_one_server_after_the_other_and_the_primary_last(carts: Platform) -> None:
    assert _replacements(carts) == ["carts-1", "carts-2", "carts-0"]
    assert carts.roles() == ["replica", "primary", "replica"]
    assert _replacements(carts) == []


def test_no_server_is_replaced_while_another_one_is_away(carts: Platform, caplog: pytest.LogCaptureFixture) -> None:
    carts.kubernetes.get("pods", "carts-2")["status"]["conditions"][0]["status"] = "False"
    assert _replacements(carts) == []
    assert "disruption budget" not in caplog.text


def test_a_server_that_was_replaced_meanwhile_is_left_alone(carts: Platform) -> None:
    """Both operators have read the pods, and the other one was faster."""
    carts.operator = carts.another_operator(archiver="archiver:2")

    def replace() -> None:
        carts.kubernetes.after_change = lambda: None
        del carts.kubernetes.objects["pods", "shop", "carts-1"]
        carts.start_redis()

    carts.kubernetes.after_change = replace
    carts.round()
    assert carts.kubernetes.names("pods") == {"carts-0", "carts-1", "carts-2"}
