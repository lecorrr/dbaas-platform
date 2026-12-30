import asyncio
import json
import ssl
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from unit.core.examples import database
from unit.fake_kubernetes import FakeKubernetes

from dbaas import kubernetes
from dbaas.core.model import API_VERSION, Pod, Role
from dbaas.kubernetes import ConfigError, ConflictError, Kubernetes, KubernetesError, NotFoundError, from_kubeconfig

type Handler = Callable[[httpx.Request], httpx.Response]


def api(handler: Handler, *servers: str) -> Kubernetes:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Kubernetes(http, servers or ["https://one"])


def fail_to_connect(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("", request=request)


@pytest.mark.parametrize(
    ("api_version", "kind", "namespace", "path"),
    [
        ("v1", "Pod", "", "/api/v1/pods"),
        ("v1", "Service", "shop", "/api/v1/namespaces/shop/services"),
        ("networking.k8s.io/v1", "NetworkPolicy", "shop", "/apis/networking.k8s.io/v1/namespaces/shop/networkpolicies"),
        ("dbaas.internal/v1alpha1", "Database", "", "/apis/dbaas.internal/v1alpha1/databases"),
    ],
)
def test_paths(api_version: str, kind: str, namespace: str, path: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == path
        return httpx.Response(200, json={"items": [{"metadata": {"name": "one"}}]})

    found = asyncio.run(api(handler).list(api_version, kind, namespace=namespace))
    assert found == [{"apiVersion": api_version, "kind": kind, "metadata": {"name": "one"}}]


@pytest.mark.parametrize(
    ("status", "expected"), [(404, NotFoundError), (409, ConflictError), (403, KubernetesError), (500, KubernetesError)]
)
def test_what_kubernetes_says_is_the_message(status: int, expected: type[KubernetesError]) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": "because of this"})

    with pytest.raises(expected, match="because of this") as caught:
        asyncio.run(api(handler).get("v1", "Pod", "shop", "carts-0"))
    assert type(caught.value) is expected
    assert caught.value.status == status


def test_some_fields_of_a_status_are_changed_whoever_has_changed_others() -> None:
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.method, request.url.path, request.headers["Content-Type"], json.loads(request.content)))
        return httpx.Response(200, json={})

    metadata = {"namespace": "shop", "name": "orders-0a1b2c3d", "resourceVersion": "7"}
    archive = {"apiVersion": "dbaas.internal/v1alpha1", "kind": "Archive", "metadata": metadata}
    asyncio.run(api(handler).merge_status(archive, {"check": {"result": "equal", "message": None}}))
    path = "/apis/dbaas.internal/v1alpha1/namespaces/shop/archives/orders-0a1b2c3d/status"
    change = {"status": {"check": {"result": "equal", "message": None}}}
    assert asked == [("PATCH", path, "application/merge-patch+json", change)]


def test_what_has_changed_since_it_was_read_is_not_deleted() -> None:
    kubernetes = FakeKubernetes()

    async def delete_too_late() -> None:
        async with kubernetes.api() as api:
            kubernetes.order("orders", "postgresql", "17")
            [read] = await api.list(API_VERSION, "Database")
            kubernetes.order("orders", "postgresql", "18")
            with pytest.raises(ConflictError):
                await api.delete_unchanged(read)
            [read_again] = await api.list(API_VERSION, "Database")
            await api.delete_unchanged(read_again)

    asyncio.run(delete_too_late())
    assert kubernetes.names("databases") == set()


def test_whoever_creates_something_hears_what_it_became() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", "/api/v1/namespaces/shop/pods")
        created = json.loads(request.content)
        created["metadata"]["uid"] = "uid-7"
        return httpx.Response(201, json=created)

    pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"namespace": "shop", "name": "one"}}
    assert asyncio.run(api(handler).create(pod))["metadata"]["uid"] == "uid-7"


def test_a_pod_that_may_not_go_yet_is_not_asked_to_again_and_again() -> None:
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.method, request.url.path, json.loads(request.content)["deleteOptions"]))
        return httpx.Response(429, json={"message": "it would violate the pod's disruption budget"})

    with pytest.raises(KubernetesError, match="disruption budget"):
        asyncio.run(api(handler).evict(database(), Pod("carts-1", Role.REPLICA, ready=True, uid="uid-7")))
    only_this_one = {"preconditions": {"uid": "uid-7"}}
    assert asked == [("POST", "/api/v1/namespaces/shop/pods/carts-1/eviction", only_this_one)]


def test_an_answer_that_is_no_json_is_an_error() -> None:
    with pytest.raises(KubernetesError, match="502, and the answer is no JSON"):
        asyncio.run(api(lambda _: httpx.Response(502, text="<html>")).get("v1", "Pod", "shop", "carts-0"))


@pytest.mark.parametrize(("busy", "tries"), [(2, 3), (99, 5)])
def test_a_kubernetes_that_asks_for_a_moment_gets_one(monkeypatch: pytest.MonkeyPatch, busy: int, tries: int) -> None:
    """It has not looked at the request. It says so when it has just started, or when the order form has changed."""
    monkeypatch.setattr(kubernetes, "_PAUSE_SECONDS", 0)
    answers = [httpx.Response(429, json={"message": "storage is (re)initializing"})] * busy
    answers.append(httpx.Response(200, json={"metadata": {"name": "carts"}}))
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.content))
        return answers[len(sent) - 1]

    creation = api(handler).create({"apiVersion": "v1", "kind": "Secret", "metadata": {"namespace": "shop"}})
    if busy < tries:
        asyncio.run(creation)
    else:
        with pytest.raises(KubernetesError, match="initializing"):
            asyncio.run(creation)
    assert sent == [("POST", b'{"apiVersion":"v1","kind":"Secret","metadata":{"namespace":"shop"}}')] * tries


def test_every_database_writes_under_a_name_of_its_own() -> None:
    writers = []

    def handler(request: httpx.Request) -> httpx.Response:
        writers.append(request.url.params["fieldManager"])
        return httpx.Response(200, json={})

    part = {"apiVersion": "v1", "kind": "Service", "metadata": {"namespace": "shop", "name": "carts-rw"}}
    asyncio.run(api(handler).apply(part))
    part["metadata"] |= {"ownerReferences": [{"uid": "uid-1"}]}  # type: ignore[operator]
    asyncio.run(api(handler).apply(part))
    assert writers == ["dbaas", "dbaas-uid-1"]


def test_when_a_server_is_dead_the_next_one_is_asked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return fail_to_connect(request) if request.url.host == "one" else httpx.Response(200, json={"from": "two"})

    kubernetes = api(handler, "https://one", "https://two")
    assert asyncio.run(kubernetes.get("v1", "Pod", "shop", "carts-0")) == {"from": "two"}


def test_a_change_that_may_have_arrived_is_not_sent_to_another_server() -> None:
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        raise httpx.ReadTimeout("", request=request)

    with pytest.raises(KubernetesError, match="ReadTimeout"):
        asyncio.run(api(handler, "https://one", "https://two").delete("v1", "Pod", "shop", "carts-0"))
    assert asked == ["one"]


def test_when_all_servers_are_dead_the_message_names_them() -> None:
    with pytest.raises(KubernetesError, match="none of the servers answers: https://one, https://two"):
        asyncio.run(api(fail_to_connect, "https://one", "https://two").get("v1", "Pod", "shop", "carts-0"))


def config(**changes: Any) -> dict[str, Any]:
    names = ("server1", "server2")
    return {
        "clusters": [
            {"name": name, "cluster": {"server": f"https://{name}:6443", "certificate-authority-data": "eA=="}}
            for name in names
        ],
        "contexts": [
            {"name": name, "context": {"cluster": name, "user": "shop", "namespace": "shop"}} for name in names
        ],
        "users": [{"name": "shop", "user": {"token": "secret"}}],
        "current-context": "server2",
    } | changes


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"current-context": "server9"}, "StopIteration"),
        ({"users": [{"name": "shop", "user": {}}]}, "KeyError 'token'"),
        ({"contexts": None}, "TypeError"),
    ],
)
def test_a_kubeconfig_that_cannot_be_used_is_named(tmp_path: Path, change: dict[str, Any], message: str) -> None:
    file = tmp_path / "kubeconfig"
    file.write_text(json.dumps(config(**change)))
    with pytest.raises(ConfigError, match=f"{file} is not a customer's kubeconfig: {message}"):
        from_kubeconfig(file)


def test_the_contexts_of_somebody_else_do_not_matter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The certificates in here are none.
    monkeypatch.setattr(ssl, "create_default_context", lambda **_: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    somebody_else = {"name": "home", "context": {"cluster": "server1", "user": "admin"}}
    file = tmp_path / "kubeconfig"
    file.write_text(json.dumps(config(contexts=[somebody_else, *config()["contexts"]])))
    assert from_kubeconfig(file)[1] == "shop"


def test_a_missing_kubeconfig_is_named(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="nowhere: No such file or directory"):
        from_kubeconfig(tmp_path / "nowhere")
