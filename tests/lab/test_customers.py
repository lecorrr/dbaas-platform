"""Whether Kubernetes really keeps customers apart. The rules themselves are compared in the unit tests."""

import asyncio
import json
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from lab.programs import run_as

from dbaas.core.model import API_VERSION
from dbaas.kubernetes import Kubernetes, KubernetesError, from_kubeconfig
from dbaas.orders import Orders
from dbaas_lab import servers
from dbaas_lab.customers import CLINIC, SHOP

# Prints which of the addresses in its arguments take a connection within ten seconds. Everybody has to knock for longer
# than it takes until a new pod is let through. Otherwise nobody gets in, and it looks as if customers were kept apart.
KNOCK = """
import concurrent.futures, json, socket, sys, time

deadline = time.monotonic() + 10

def is_open(address):
    host, port = address.split(":")
    while time.monotonic() < deadline:
        try:
            socket.create_connection((host, int(port)), timeout=1).close()
            return True
        except OSError:
            time.sleep(0.2)
    return False

addresses = sys.argv[1:]
with concurrent.futures.ThreadPoolExecutor(len(addresses)) as pool:
    print(json.dumps([address for address, yes in zip(addresses, pool.map(is_open, addresses)) if yes]))
"""


def addresses_of_the_shop(shop: Path) -> list[str]:
    """What its programs use, and what is behind that: every single server, and the sentinels."""
    api, customer = from_kubeconfig(shop)

    async def ask() -> list[str]:
        async with api:
            return [await Orders(api, customer).uri(name) for name in ("orders", "carts")]

    addresses = [urlsplit(uri).netloc.rpartition("@")[2] for uri in asyncio.run(ask())]
    pods = servers.read("pods", f"--namespace={SHOP}", "--selector=dbaas.internal/database")["items"]
    for pod in pods:
        ports = [port["containerPort"] for each in pod["spec"]["containers"] for port in each.get("ports", [])]
        addresses += [f"{pod['status']['podIP']}:{port}" for port in ports]
    return addresses


def test_only_the_customers_own_programs_reach_its_databases(shop: Path) -> None:
    addresses = addresses_of_the_shop(shop)
    assert len(addresses) >= 2 + 3 + 6
    assert json.loads(run_as(SHOP, KNOCK, *addresses)) == addresses
    assert json.loads(run_as(CLINIC, KNOCK, *addresses)) == []


# The channel in which the sentinels tell each other who the primary is.
TALK = """
import json, redis, sys

channel, me = "__sentinel__:hello", redis.Redis.from_url(sys.argv[1], decode_responses=True)

def said(work):
    try:
        return str(work())
    except redis.ResponseError as error:
        return str(error)

listening = me.pubsub()
listening.psubscribe("*")
print(json.dumps([
    said(lambda: me.publish(channel, "x")),
    said(lambda: me.eval("return redis.call('publish', KEYS[1], 'x')", 1, channel)),
    said(lambda: me.publish("news", "x")),
]))
"""


def test_a_customer_cannot_tell_the_sentinels_who_the_primary_is(shop: Path) -> None:
    api, customer = from_kubeconfig(shop)

    async def uri() -> str:
        async with api:
            return await Orders(api, customer).uri("carts")

    directly, in_a_script, news = json.loads(run_as(SHOP, TALK, asyncio.run(uri())))
    assert "No permissions to access a channel" in directly
    assert "No permissions to access a channel" in in_a_script
    # Whoever listens to everything hears it.
    assert news == "1"


type Request = Callable[[Kubernetes], Coroutine[Any, Any, Any]]

POD = {"apiVersion": "v1", "kind": "Pod", "metadata": {"namespace": SHOP, "name": "mine"}, "spec": {}}


def answer(kubeconfig: Path, request: Request) -> int:
    """200, or what Kubernetes says instead."""
    api, _ = from_kubeconfig(kubeconfig)

    async def ask() -> int:
        async with api:
            try:
                await request(api)
            except KubernetesError as error:
                return error.status
            return 200

    return asyncio.run(ask())


def test_a_customer_reads_the_passwords_of_its_databases_and_no_other_secret(shop: Path, clinic: Path) -> None:
    def read(name: str) -> Request:
        return lambda api: api.get("v1", "Secret", SHOP, name)

    names = {each["metadata"]["name"] for each in servers.read("secrets", f"--namespace={SHOP}")["items"]}
    assert names > {"orders-app", "carts-app"}
    assert {name for name in names if answer(shop, read(name)) == 200} == {"orders-app", "carts-app"}
    assert answer(clinic, read("orders-app")) == 403


@pytest.mark.parametrize(
    "request_",
    [
        lambda api: api.list("v1", "Secret", namespace=SHOP),
        lambda api: api.list("v1", "Pod", namespace=SHOP),
        # Whoever may start a pod in a namespace can read every Secret in it.
        lambda api: api.create(POD),
        lambda api: api.list(API_VERSION, "Database"),
        lambda api: api.list("v1", "Node"),
        lambda api: api.merge("v1", "Namespace", "", SHOP, {"metadata": {"labels": {"a": "b"}}}),
        lambda api: api.delete("networking.k8s.io/v1", "NetworkPolicy", SHOP, "only-this-customer"),
    ],
    ids=["secrets", "pods", "start a pod", "all databases", "servers", "its namespace", "its boundaries"],
)
def test_a_customer_may_not(shop: Path, request_: Request) -> None:
    assert answer(shop, request_) == 403


def test_a_customer_does_not_see_the_databases_of_another(shop: Path, clinic: Path) -> None:
    assert answer(shop, lambda api: api.list(API_VERSION, "Database", namespace=SHOP)) == 200
    assert answer(clinic, lambda api: api.list(API_VERSION, "Database", namespace=SHOP)) == 403
    assert answer(clinic, lambda api: api.delete(API_VERSION, "Database", SHOP, "orders")) == 403


def test_a_customer_looks_at_its_own_archives_and_changes_nothing_there(shop: Path, clinic: Path) -> None:
    (archive,) = (each["metadata"]["name"] for each in servers.read("archives", f"--namespace={SHOP}")["items"])
    assert answer(shop, lambda api: api.get(API_VERSION, "Archive", SHOP, archive)) == 200
    assert answer(clinic, lambda api: api.get(API_VERSION, "Archive", SHOP, archive)) == 403
    assert (
        answer(shop, lambda api: api.merge(API_VERSION, "Archive", SHOP, archive, {"spec": {"plan": "medium"}})) == 403
    )
    assert answer(shop, lambda api: api.delete(API_VERSION, "Archive", SHOP, archive)) == 403
