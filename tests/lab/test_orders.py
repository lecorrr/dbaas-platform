"""Orders from the first to the last day, and those that Kubernetes refuses."""

import asyncio
import json
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from lab.programs import run_as
from unit.core.examples import MADE_BY_CLOUDNATIVE_PG

from dbaas.core.customer import DATABASES_PER_CUSTOMER
from dbaas.core.model import API_VERSION, Engine
from dbaas.kubernetes import KubernetesError, from_kubeconfig
from dbaas.orders import Order, Orders
from dbaas_lab import servers
from dbaas_lab.customers import CLINIC, SHOP
from dbaas_lab.shell import LabError, wait_until

pytestmark = pytest.mark.usefixtures("clinic", "clean_up")

# In front of the name of every database that these tests order. Others may belong to whoever tries out the lab.
OURS = "lab-test-"


@pytest.fixture
def clean_up(clinic: Path) -> Iterator[None]:
    """Also what a test has left behind that failed, or was interrupted."""
    api, customer = from_kubeconfig(clinic)
    orders = Orders(api, customer)

    async def delete_ours() -> None:
        async with api:
            names = [each["metadata"]["name"] for each in await orders.all()]
            ours = [name for name in names if name.startswith(OURS)]
            await asyncio.gather(*(orders.set_protection(name, protected=False) for name in ours))
            await asyncio.gather(*(orders.delete(name) for name in ours))

    yield
    asyncio.run(delete_ours())


def dbaas(*arguments: str) -> str:
    """The customer's command line, the way a customer starts it."""
    program = Path(sys.executable).with_name("dbaas")
    result = subprocess.run([program, *arguments], capture_output=True, text=True, timeout=120, check=False)
    return (result.stdout if result.returncode == 0 else f"refused: {result.stderr}").strip()


def left_of(name: str) -> list[str]:
    """Everything in Kubernetes with this name in front, and every folder on a server's disk."""
    kinds = (
        "pods,services,secrets,configmaps,persistentvolumeclaims,statefulsets,clusters.postgresql.cnpg.io,"
        "poddisruptionbudgets,roles,rolebindings"
    )
    parts = servers.kubectl("get", kinds, f"--namespace={CLINIC}", "--output=name").split()
    folders = [
        folder
        for server in servers.NAMES
        for folder in servers.on(server, "ls", "/var/lib/rancher/k3s/storage").split()
        if f"_{CLINIC}_" in folder
    ]
    return [each for each in parts if each.partition("/")[2].startswith(name)] + [
        each for each in folders if name in each
    ]


def test_an_order_from_the_first_to_the_last_day() -> None:
    assert "lab-test-archive is ready" in dbaas(
        "create", "lab-test-archive", "--engine=postgresql", "--version=17", "--single"
    )
    ask = "import psycopg, sys; print(psycopg.connect(sys.argv[1]).execute('SHOW server_version_num').fetchone()[0])"
    assert run_as(CLINIC, ask, dbaas("uri", "lab-test-archive")).startswith("17")
    assert "lab-test-archive  postgresql 17  small  Ready" in dbaas("list")

    assert "database lab-test-archive is protected" in dbaas("delete", "lab-test-archive")
    dbaas("unprotect", "lab-test-archive")
    with pytest.raises(LabError, match="goes together with all its parts"):
        servers.kubectl("delete", "database", "lab-test-archive", f"--namespace={CLINIC}", "--cascade=background")
    assert "lab-test-archive is deleted" in dbaas("delete", "lab-test-archive")
    wait_until(lambda: left_of("lab-test-archive") == [], "nothing is left of the database", 30)


def test_the_next_database_of_the_same_name_has_nothing_of_the_last_one() -> None:
    write = "import redis, sys; print(redis.Redis.from_url(sys.argv[1]).incr('visits'))"
    passwords = set()
    for _ in range(2):
        dbaas("create", "lab-test-visitors", "--engine=redis", "--single")
        passwords.add(dbaas("uri", "lab-test-visitors"))
        assert run_as(CLINIC, write, dbaas("uri", "lab-test-visitors")) == "1"
        dbaas("unprotect", "lab-test-visitors")
        assert "lab-test-visitors is deleted" in dbaas("delete", "lab-test-visitors")
    assert len(passwords) == 2


def order(namespace: str = CLINIC, name: str = "lab-test-archive", **spec: Any) -> str:
    """The way to order without our command line: kubectl, with an administrator's rights, and without doing it."""
    manifest = {
        "apiVersion": API_VERSION,
        "kind": "Database",
        "metadata": {"namespace": namespace, "name": name},
        "spec": {"engine": "postgresql", "version": "18", "plan": "small", **spec},
    }
    return servers.kubectl("create", "--dry-run=server", "--filename=-", stdin=json.dumps(manifest))


def test_a_right_order_is_taken() -> None:
    assert "created" in order()


@pytest.mark.parametrize(
    ("wrong", "message"),
    [
        ({"name": "a" * 41}, "a name has up to 40 lower-case letters"),
        ({"name": "9lives"}, "begins with a letter"),
        # Another database that is called web has rights of this name.
        ({"name": "web-app"}, "the platform needs this name"),
        ({"engine": "mysql"}, 'Unsupported value: "mysql"'),
        ({"plan": "huge"}, 'Unsupported value: "huge"'),
        ({"version": "16"}, "versions on offer: postgresql 17 and 18, redis 8"),
        ({"engine": "redis", "version": "18"}, "versions on offer: postgresql 17 and 18, redis 8"),
        ({"namespace": "default"}, "this namespace does not belong to a customer"),
    ],
    ids=lambda each: "-".join(each) if isinstance(each, dict) else "",
)
def test_a_wrong_order_is_refused(wrong: dict[str, str], message: str) -> None:
    with pytest.raises(LabError, match=message):
        order(**wrong)


@pytest.mark.parametrize(
    ("command", "message"),
    [
        (("patch", "database", "orders", "--type=merge", '--patch={"spec": {"plan": "medium"}}'), "only deletionProt"),
        (("delete", "database", "orders", "--cascade=foreground"), "database orders is protected"),
        (("delete", "namespace", SHOP), "this namespace belongs to a customer"),
        (("delete", "crd", "databases.dbaas.internal"), "all databases of all customers would go with it"),
        (("delete", "crd", "clusters.postgresql.cnpg.io"), "all databases of all customers would go with it"),
        (("delete", "crd", "archives.dbaas.internal"), "all databases of all customers would go with it"),
        (("delete", "archives", "--all"), "an archive goes by itself"),
        *(
            (("delete", *part), "this is a part of a database")
            for part in (
                ("statefulset", "carts"),
                ("cluster", "orders"),
                ("configmap", "carts-initialised"),
                ("secret", "carts-platform"),
                ("secret", "orders-ca"),
                ("service", "carts-0"),
                ("serviceaccount", "orders"),
                ("backups.postgresql.cnpg.io", "--all"),
            )
        ),
    ],
    ids=lambda each: " ".join(each[:3]) if isinstance(each, tuple) else "",
)
def test_not_even_an_administrator_does_this_by_mistake(command: tuple[str, ...], message: str) -> None:
    with pytest.raises(LabError, match=message):
        servers.kubectl(*command, f"--namespace={SHOP}", "--dry-run=server")


def test_an_administrator_can_replace_a_broken_server() -> None:
    for part in ("pod/carts-0", "pvc/data-carts-0"):
        assert "deleted" in servers.kubectl("delete", part, f"--namespace={SHOP}", "--dry-run=server")


def test_we_know_all_parts_whose_names_cloudnative_pg_chooses() -> None:
    """The order form refuses names that collide with these. A new version may have more of them."""
    kinds = servers.kubectl("api-resources", "--namespaced", "--verbs=list", "--output=name").split()
    items = servers.read(",".join(kinds), f"--namespace={SHOP}", "--ignore-not-found")["items"]
    of_postgresql = [
        each
        for each in items
        if any(
            owner["apiVersion"].startswith("postgresql.cnpg.io/")
            for owner in each["metadata"].get("ownerReferences", [])
        )
    ]
    names = {(each["kind"], re.sub(r"-\d+$", "-1", each["metadata"]["name"])) for each in of_postgresql}
    assert len(names) > 10
    assert {(kind, *name.split("orders")) for kind, name in names} <= MADE_BY_CLOUDNATIVE_PG


def test_there_is_an_end_to_how_many_one_customer_can_order(clinic: Path) -> None:
    api, customer = from_kubeconfig(clinic)
    orders = Orders(api, customer)

    async def order_too_many() -> None:
        async with api:
            for number in range(DATABASES_PER_CUSTOMER - len(await orders.all())):
                name = f"{OURS}cache-{number}"
                await orders.create(Order(name, Engine.REDIS, version=None, plan="small", highly_available=False))
            with pytest.raises(KubernetesError, match="exceeded quota"):
                await orders.create(
                    Order(f"{OURS}cache", Engine.REDIS, version=None, plan="small", highly_available=False)
                )

    asyncio.run(order_too_many())


def test_what_somebody_deletes_by_hand_comes_back() -> None:
    policy = ("networkpolicy", "only-this-customer", f"--namespace={CLINIC}")
    servers.kubectl("delete", *policy)
    wait_until(lambda: bool(servers.read(*policy)), "the platform has restored the policy", 40)
