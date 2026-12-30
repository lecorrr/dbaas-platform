"""The Kubernetes API, as far as the platform needs it."""

import asyncio
import base64
import os
import ssl
from collections.abc import Generator, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Self

import httpx
import yaml

from dbaas.core.model import ROLE_LABEL, Database, Manifest, Pod, Role

# The name under which Kubernetes records which fields of an object belong to the platform.
_FIELD_MANAGER = "dbaas"
_SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
# A dead API server does not refuse a connection, it stays silent.
_TIMEOUT = httpx.Timeout(3.0, connect=1.0)
# How often a request is sent that Kubernetes asks to send again, and the pause that it asks for.
_TRIES = 5
_PAUSE_SECONDS = 1


class KubernetesError(Exception):
    """Kubernetes refused a request, or did not answer it."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class NotFoundError(KubernetesError):
    pass


class ConflictError(KubernetesError):
    """The object exists already, or has changed since it was read."""


class ConfigError(Exception):
    """The kubeconfig cannot be used."""


class Kubernetes:
    """Used with "async with", which closes the connections in the end."""

    def __init__(self, http: httpx.AsyncClient, servers: Sequence[str]) -> None:
        self._http = http
        # Any of them will do. The first that answers is asked.
        self._servers = servers

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    async def list(self, api_version: str, kind: str, *, labels: str = "", namespace: str = "") -> list[Manifest]:
        """All objects of a kind, in all namespaces unless one is given."""
        answer = await self._request("GET", _path(api_version, kind, namespace), params={"labelSelector": labels})
        return [{"apiVersion": api_version, "kind": kind, **each} for each in answer["items"]]

    async def get(self, api_version: str, kind: str, namespace: str, name: str) -> Manifest:
        return await self._request("GET", _path(api_version, kind, namespace, name))

    async def apply(self, manifest: Manifest) -> Manifest:
        """Makes the object look like this, whether it exists or not, and leaves fields alone that are not in here."""
        # Each database writes under a name of its own. So Kubernetes refuses to give a part of one database to another,
        # which an operator could ask for that was asleep while a database was deleted and ordered again.
        owners = [owner["uid"] for owner in manifest["metadata"].get("ownerReferences", [])]
        params = {"fieldManager": "-".join([_FIELD_MANAGER, *owners]), "force": "true"}
        return await self._request("PATCH", _path_of(manifest), manifest, "apply-patch+yaml", params)

    async def create(self, manifest: Manifest) -> Manifest:
        """Fails with ConflictError if there is one."""
        path = _path(manifest["apiVersion"], manifest["kind"], manifest["metadata"]["namespace"])
        return await self._request("POST", path, manifest)

    async def delete(self, api_version: str, kind: str, namespace: str, name: str) -> None:
        """Begins the deletion. The object stays, and its name is taken, until everything that belongs to it is gone."""
        await self._request("DELETE", _path(api_version, kind, namespace, name), {"propagationPolicy": "Foreground"})

    async def delete_unchanged(self, manifest: Manifest) -> None:
        """Like `delete`. Fails with ConflictError if the object has changed since it was read."""
        as_read = {"resourceVersion": manifest["metadata"]["resourceVersion"]}
        await self._request("DELETE", _path_of(manifest), {"propagationPolicy": "Foreground", "preconditions": as_read})

    async def merge(self, api_version: str, kind: str, namespace: str, name: str, change: Manifest) -> None:
        """Changes some fields of an object that exists."""
        await self._request("PATCH", _path(api_version, kind, namespace, name), change, "merge-patch+json")

    async def evict(self, database: Database, pod: Pod) -> None:
        """Ends a pod, unless too few of the others are ready. Then it fails, and so it does if this one is gone."""
        path = _path("v1", "Pod", database.customer, pod.name) + "/eviction"
        eviction = {
            "apiVersion": "policy/v1",
            "kind": "Eviction",
            "metadata": {"namespace": database.customer, "name": pod.name},
            "deleteOptions": {"preconditions": {"uid": pod.uid}},
        }
        # Not `_request`, which would ask again and again.
        _answer(await self._send("POST", path, json=eviction))

    async def set_role(self, database: Database, pod: Pod, role: Role) -> None:
        """Fails with ConflictError if the pod has changed since it was read, because then somebody knew better."""
        metadata = {"resourceVersion": pod.resource_version, "labels": {ROLE_LABEL: role.value}}
        await self.merge("v1", "Pod", database.customer, pod.name, {"metadata": metadata})

    async def replace_status(self, manifest: Manifest) -> None:
        """Changes nothing but the status. Fails with ConflictError if the object has changed since it was read."""
        await self._request("PUT", _path_of(manifest) + "/status", manifest)

    async def merge_status(self, manifest: Manifest, change: Manifest) -> None:
        """Changes some fields of the status, whoever has changed others since the object was read."""
        await self._request("PATCH", _path_of(manifest) + "/status", {"status": change}, "merge-patch+json")

    async def _request(
        self,
        method: str,
        path: str,
        body: Manifest | None = None,
        content_type: str = "json",
        params: Mapping[str, str] | None = None,
    ) -> Manifest:
        headers = {"Content-Type": f"application/{content_type}"}
        tries = 1
        while True:
            response = await self._send(method, path, json=body, headers=headers, params=params)
            if response.status_code != httpx.codes.TOO_MANY_REQUESTS or tries == _TRIES:
                return _answer(response)
            # It has not looked at the request. It may have just started, or be learning what a database is.
            await asyncio.sleep(_PAUSE_SECONDS)
            tries += 1

    async def _send(self, method: str, path: str, **request: Any) -> httpx.Response:
        for server in self._servers:
            try:
                return await self._http.request(method, server + path, **request)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # Nothing has reached it, so it is safe to ask another one the same.
                continue
            except httpx.HTTPError as error:
                raise KubernetesError(f"{method} {path}: {type(error).__name__} {error}".rstrip()) from error
        raise KubernetesError(f"none of the servers answers: {', '.join(self._servers)}")


def _answer(response: httpx.Response) -> Manifest:
    try:
        answer: Manifest = response.json()
    except ValueError as error:
        raise KubernetesError(f"{response.request.url}: {response.status_code}, and the answer is no JSON") from error
    if response.is_success:
        return answer
    error_type = {404: NotFoundError, 409: ConflictError}.get(response.status_code, KubernetesError)
    raise error_type(answer.get("message", response.text), response.status_code)


def _path(api_version: str, kind: str, namespace: str, name: str = "") -> str:
    group = f"/api/{api_version}" if api_version == "v1" else f"/apis/{api_version}"
    plural = kind.lower().removesuffix("y") + ("ies" if kind.endswith("y") else "s")
    return group + (f"/namespaces/{namespace}" if namespace else "") + f"/{plural}" + (f"/{name}" if name else "")


def _path_of(manifest: Manifest) -> str:
    metadata = manifest["metadata"]
    return _path(manifest["apiVersion"], manifest["kind"], metadata["namespace"], metadata["name"])


class _ServiceAccountToken(httpx.Auth):
    """Kubernetes replaces the token about every hour, so it is read for every request."""

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        request.headers["Authorization"] = f"Bearer {(_SERVICE_ACCOUNT / 'token').read_text()}"
        yield request


def from_inside() -> Kubernetes:
    """For a program that runs in a pod."""
    authority = ssl.create_default_context(cafile=str(_SERVICE_ACCOUNT / "ca.crt"))
    http = httpx.AsyncClient(auth=_ServiceAccountToken(), verify=authority, timeout=_TIMEOUT)
    return Kubernetes(
        http, [f"https://{os.environ['KUBERNETES_SERVICE_HOST']}:{os.environ['KUBERNETES_SERVICE_PORT']}"]
    )


def from_kubeconfig(path: Path) -> tuple[Kubernetes, str]:
    """For a person: the API, and the namespace that the kubeconfig's current context is about.

    The file may have a context for each server of the same cluster. Then any of them will do.
    """
    try:
        config = yaml.safe_load(path.read_text())
        current = _named(config["contexts"], config["current-context"])["context"]
        same = [each["context"] for each in config["contexts"] if _same_customer(each["context"], current)]
        clusters = [_named(config["clusters"], context["cluster"])["cluster"] for context in (current, *same)]
        token = _named(config["users"], current["user"])["user"]["token"]
        namespace: str = current["namespace"]
        authorities = {base64.b64decode(cluster["certificate-authority-data"]).decode() for cluster in clusters}
    except OSError as error:
        raise ConfigError(f"{path}: {error.strerror}") from error
    except (yaml.YAMLError, StopIteration, KeyError, TypeError, ValueError) as error:
        raise ConfigError(f"{path} is not a customer's kubeconfig: {type(error).__name__} {error}") from error
    servers = list(dict.fromkeys(cluster["server"] for cluster in clusters))
    return with_token(servers, "\n".join(authorities), token), namespace


def with_token(servers: Sequence[str], authority: str, token: str) -> Kubernetes:
    http = httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        verify=ssl.create_default_context(cadata=authority),
        timeout=_TIMEOUT,
        # The servers are on a network of this computer, whatever proxy the shell has for the rest of the world.
        trust_env=False,
    )
    return Kubernetes(http, servers)


def _named(entries: Iterable[Mapping[str, Any]], name: str) -> Mapping[str, Any]:
    return next(entry for entry in entries if entry["name"] == name)


def _same_customer(context: Mapping[str, str], current: Mapping[str, str]) -> bool:
    return (context.get("user"), context.get("namespace")) == (current["user"], current["namespace"])
