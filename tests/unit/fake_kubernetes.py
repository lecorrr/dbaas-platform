"""A Kubernetes API server in memory, as far as the platform uses one."""

import base64
import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime
from itertools import count
from typing import Any

import httpx

from dbaas.core.model import API_VERSION, DATABASE_LABEL, Manifest
from dbaas.kubernetes import Kubernetes

type Key = tuple[str, str, str]


class KilledError(BaseException):
    """The process is gone. Not an Exception, so that no handler takes it for a failed request."""


class FakeKubernetes:
    def __init__(self) -> None:
        self.objects: dict[Key, Manifest] = {}
        # What was applied last.
        self._descriptions: dict[Key, Manifest] = {}
        self._numbers = count(1)
        # Called after every request that changed something.
        self.after_change: Callable[[], None] = lambda: None
        self.changes = 0
        # Requests that fail: the start of "METHOD plural/name", and the HTTP status. With 0 there is no answer.
        self.broken: dict[str, int] = {}
        # The kinds of which nothing goes when it is deleted, because the server that it is on is away.
        self.held: set[str] = set()
        # Whether the part of Kubernetes that counts has found out that there are databases.
        self.counts_databases = True
        self.clock: Callable[[], datetime] = lambda: datetime(2026, 12, 1, 12, tzinfo=UTC)

    def api(self) -> Kubernetes:
        return Kubernetes(httpx.AsyncClient(transport=httpx.MockTransport(self._handle)), ["https://fake"])

    # For tests

    def order(self, name: str, engine: str, version: str, *, customer: str = "shop", **spec: Any) -> Manifest:
        full = {"engine": engine, "version": version, "plan": "small", "highlyAvailable": True} | spec
        metadata = {"namespace": customer, "name": name}
        return self._store("databases", {"apiVersion": API_VERSION, "metadata": metadata, "spec": full})

    def add_customer(self, name: str) -> None:
        self._store("namespaces", {"metadata": {"name": name, "labels": {"dbaas.internal/customer": "true"}}})

    def add_door(self, address: str, port: int) -> None:
        """What deploy/platform/second-site.yaml says."""
        metadata = {"namespace": "dbaas-system", "name": "second-site"}
        endpoint = {"addresses": [address], "conditions": {"ready": True}}
        self._store("endpointslices", {"metadata": metadata, "ports": [{"port": port}], "endpoints": [endpoint]})

    def add_pod(self, name: str, *, ready: bool = True, labels: dict[str, str], customer: str = "shop") -> None:
        conditions = [{"type": "Ready", "status": str(ready)}]
        metadata = {"namespace": customer, "name": name, "labels": labels}
        # In a real one it is a number. This one can be read.
        self._store("pods", {"metadata": metadata, "status": {"conditions": conditions, "podIP": f"address-of-{name}"}})

    def add_archive(self, name: str, database: Manifest, ranges: list[Manifest], message: str = "") -> None:
        metadata = {"namespace": "shop", "name": name}
        spec = {"database": name.rpartition("-")[0], **database}
        status = {"ranges": ranges, "message": message}
        self._store("archives", {"metadata": metadata, "spec": spec, "status": status})

    def add_base_backup(self, name: str, archive: str, *, stopped: str) -> None:
        metadata = {"namespace": "shop", "name": name, "labels": {"dbaas.internal/archive": archive}}
        file = "000000010000000000000007"
        status = {"phase": "completed", "stoppedAt": stopped, "beginWal": file, "endLSN": "0/7000100"}
        self._store("backups", {"metadata": metadata, "status": status | {"backupId": f"id-of-{name}"}})

    def get(self, plural: str, name: str, customer: str = "shop") -> Manifest:
        return self.objects[plural, customer, name]

    def names(self, plural: str, customer: str = "shop") -> set[str]:
        return {name for kind, namespace, name in self.objects if (kind, namespace) == (plural, customer)}

    # The API

    def _handle(self, request: httpx.Request) -> httpx.Response:
        plural, namespace, name, subresource = _parse(request.url.path)
        for what, status in self.broken.items():
            if f"{request.method} {plural}/{name}".startswith(what):
                if not status:
                    raise httpx.ReadTimeout("", request=request)
                return _refuse(status, f"{what} is broken")
        if request.method == "GET" and not name:
            return self._list(plural, namespace, request.url.params.get("labelSelector", ""))
        key = (plural, namespace, name)
        if request.method == "GET":
            return httpx.Response(200, json=self.objects[key]) if key in self.objects else _refuse(404, f"no {name}")
        return self._write(request, key, subresource)

    def _list(self, plural: str, namespace: str, label: str) -> httpx.Response:
        items = [
            each
            for (kind, where, _), each in sorted(self.objects.items())
            if kind == plural and namespace in ("", where) and _has(each, label)
        ]
        return httpx.Response(200, json={"items": items})

    def _evict(self, key: Key, eviction: Manifest) -> httpx.Response:
        """As with a PodDisruptionBudget that lets one of the pods of a database be away."""
        pod = self.objects[key]
        if pod["metadata"]["uid"] != eviction["deleteOptions"]["preconditions"]["uid"]:
            return _refuse(409, "the pod is another one")
        pods = [each for (kind, namespace, _), each in self.objects.items() if (kind, namespace) == key[:2]]
        others = [each for each in pods if _database(each) == _database(pod) and each is not pod]
        if any(each["status"]["conditions"][0]["status"] != "True" for each in others):
            return _refuse(429, "it would violate the pod's disruption budget")
        del self.objects[key]
        self.changes += 1
        self.after_change()
        return httpx.Response(201, json={})

    def _write(self, request: httpx.Request, key: Key, subresource: str) -> httpx.Response:
        body = json.loads(request.content or "{}")
        if subresource == "eviction":
            return self._evict(key, body)
        content_type = request.headers["Content-Type"].removeprefix("application/")
        if request.method == "POST":
            key = (key[0], key[1], body["metadata"]["name"])
            if key in self.objects:
                return _refuse(409, f"{key[2]} already exists")
        elif content_type != "apply-patch+yaml" and key not in self.objects:
            return _refuse(404, f"no {key[2]}")
        old = self.objects.get(key, {"metadata": {}})
        if not _is_as_expected(old, body):
            return _refuse(409, "the object has been modified")
        if request.method == "DELETE":
            assert body["propagationPolicy"] == "Foreground"
            if old.get("spec", {}).get("deletionProtection"):
                # As deploy/platform/databases.yaml says.
                return _refuse(403, f"database {key[2]} is protected")
            stored = self._delete(key)
        elif request.method == "PUT" and subresource == "status":
            stored = self._store(key[0], old | {"status": body["status"]})
        else:
            stored = self._store(key[0], _merged(self._still_described(key, old, content_type, body), body))
        if key[0] == "resourcequotas" and "status" not in stored:
            self._count(stored)
        self.changes += 1
        self.after_change()
        return httpx.Response(200, json=stored)

    def _still_described(self, key: Key, old: Manifest, content_type: str, body: Manifest) -> Manifest:
        """What was applied to an object goes when it is applied once more without that."""
        if content_type != "apply-patch+yaml":
            return old
        before, self._descriptions[key] = self._descriptions.get(key, {}), body
        return _without(old, before, body)

    def _delete(self, key: Key) -> Manifest:
        """Together with everything that belongs to it."""
        gone = self.objects[key]
        if key[0] in self.held:
            gone["metadata"]["deletionTimestamp"] = f"{self.clock():%Y-%m-%dT%H:%M:%SZ}"
            return gone
        del self.objects[key]
        self._descriptions.pop(key, None)
        for each, manifest in list(self.objects.items()):
            owners = [owner["uid"] for owner in manifest["metadata"].get("ownerReferences", [])]
            if gone["metadata"]["uid"] in owners and each in self.objects:
                self._delete(each)
        return gone

    def _count(self, quota: Manifest) -> None:
        """Kubernetes counts when a quota is new, after that request has been answered, and hardly ever again."""
        used = {"used": dict.fromkeys(quota["spec"]["hard"], "0")} if self.counts_databases else {}
        self._store("resourcequotas", quota | {"status": {"hard": quota["spec"]["hard"], **used}})

    def _store(self, plural: str, manifest: Manifest) -> Manifest:
        metadata = manifest["metadata"]
        key = (plural, metadata.get("namespace", ""), metadata["name"])
        old = self.objects.get(key)
        new = copy.deepcopy(manifest)
        if "stringData" in new:
            new["data"] = {
                name: base64.b64encode(text.encode()).decode() for name, text in new.pop("stringData").items()
            }
        if plural == "services":
            new["spec"].setdefault("clusterIP", f"10.43.0.{next(self._numbers)}")
        if plural == "pods":
            new.setdefault("status", {"phase": "Pending"})
        new["metadata"].setdefault("uid", f"uid-{next(self._numbers)}")
        new["metadata"].setdefault("creationTimestamp", f"{self.clock():%Y-%m-%dT%H:%M:%SZ}")
        same_order = old is not None and old.get("spec") == new.get("spec")
        generation = old["metadata"]["generation"] if old else 0
        new["metadata"]["generation"] = generation if same_order else generation + 1
        if plural == "statefulsets":
            present = new["metadata"]["generation"]
            new["status"] = {"observedGeneration": present, "updateRevision": f"{metadata['name']}-{present}"}
        if new != old:
            new["metadata"]["resourceVersion"] = str(next(self._numbers))
        self.objects[key] = new
        return new


def _has(manifest: Manifest, label: str) -> bool:
    """A label is asked for as "name" or as "name=value"."""
    name, _, value = label.partition("=")
    labels = manifest["metadata"].get("labels", {})
    return not label or (name in labels and value in ("", labels[name]))


def _database(pod: Manifest) -> str:
    name: str = pod["metadata"]["labels"][DATABASE_LABEL]
    return name


def _parse(path: str) -> tuple[str, str, str, str]:
    """/apis/<group>/<version>/namespaces/<namespace>/<plural>/<name>/<subresource>"""
    parts = path.strip("/").split("/")[2 if path.startswith("/api/") else 3 :]
    namespace = ""
    if parts[0] == "namespaces" and len(parts) > 2:
        _, namespace, *parts = parts
    plural, name, subresource, *_ = [*parts, "", ""]
    return plural, namespace, name, subresource


def _is_as_expected(old: Manifest, body: Manifest) -> bool:
    """A request may say which state of the object it is about."""
    state = body.get("preconditions") or body.get("metadata", {})
    return "resourceVersion" not in state or state["resourceVersion"] == old["metadata"].get("resourceVersion")


def _without(old: Manifest, applied_before: Manifest, applied_now: Manifest) -> Manifest:
    result = {}
    for key, value in old.items():
        before, now = applied_before.get(key), applied_now.get(key)
        if isinstance(value, dict) and isinstance(before, dict) and isinstance(now, dict):
            result[key] = _without(value, before, now)
        elif before is None or now is not None:
            result[key] = value
    return result


def _merged(old: Manifest, change: Manifest) -> Manifest:
    """What is null in the change is gone afterwards."""
    result = dict(old)
    for key, value in change.items():
        before = result.pop(key, None)
        if isinstance(value, dict):
            result[key] = _merged(before if isinstance(before, dict) else {}, value)
        elif value is not None:
            result[key] = value
    return result


def _refuse(status: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"kind": "Status", "message": message})
