"""Redis: the platform runs it itself, with a Sentinel beside every Redis."""

import json
from collections.abc import Mapping, Sequence
from hashlib import sha256

from dbaas.core.model import (
    DATABASE_LABEL,
    ROLE_LABEL,
    SECOND_SITE,
    SECOND_SITE_URL,
    Database,
    Manifest,
    Origin,
    Plan,
    Pod,
    Role,
    part_of,
)

REDIS_PORT = 6379
SENTINEL_PORT = 26379
ARCHIVER_PORT = 8080
PLATFORM_USER = "platform"
CUSTOMER_USER = "customer"
# What the official image runs as.
_UID, _GID = 999, 1000
# The environment variable with which the programs in a pod know which server this is.
_SERVER = {"name": "SERVER", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}}
NO_RIGHTS = {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}}
# For every pod with a Redis in it. None of them needs Kubernetes.
POD = {
    "automountServiceAccountToken": False,
    "enableServiceLinks": False,
    "securityContext": {
        "runAsNonRoot": True,
        "runAsUser": _UID,
        "runAsGroup": _GID,
        "fsGroup": _GID,
        "seccompProfile": {"type": "RuntimeDefault"},
    },
}
RUN_VOLUME = {"name": "run", "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}}
# Without this key there are no backups, but there is a database.
SECOND_SITE_VOLUME = {
    "name": "second-site",
    "secret": {"secretName": SECOND_SITE, "defaultMode": 0o440, "optional": True},
}


def servers(database: Database) -> list[str]:
    return [f"{database.name}-{ordinal}" for ordinal in range(database.servers)]


def archivers(database: Database) -> list[str]:
    """Where they answer. Each of them knows only what its own server has written as the primary."""
    return [f"{server}.{database.customer}.svc:{ARCHIVER_PORT}" for server in servers(database)]


def server_services(database: Database) -> list[Manifest]:
    """An address for every server that stays the same when its pod does not.

    Redis and Sentinel tell each other addresses and keep them for good. A pod gets a new one with every restart, and a
    host name stops resolving while the pod is away.
    """
    return [
        part_of(database, "v1", "Service", server)
        | {
            "spec": {
                "selector": {"statefulset.kubernetes.io/pod-name": server},
                "ports": [
                    {"name": "redis", "port": REDIS_PORT},
                    {"name": "sentinel", "port": SENTINEL_PORT},
                    {"name": "archiver", "port": ARCHIVER_PORT},
                ],
                # The servers have to find each other before any of them is ready.
                "publishNotReadyAddresses": True,
            }
        }
        for server in servers(database)
    ]


def customer_services(database: Database) -> list[Manifest]:
    """<name>-rw leads to the primary and <name>-ro to the replicas."""

    def service(suffix: str, role: Role, *, even_if_not_ready: bool) -> Manifest:
        return part_of(database, "v1", "Service", f"{database.name}-{suffix}") | {
            "spec": {
                "selector": {DATABASE_LABEL: database.name, ROLE_LABEL: role.value},
                "ports": [{"name": "redis", "port": REDIS_PORT}],
                "publishNotReadyAddresses": even_if_not_ready,
            }
        }

    # Who the primary is, the sentinels decide. A server that Kubernetes takes for dead may still be it.
    return [
        service("rw", Role.PRIMARY, even_if_not_ready=True),
        service("ro", Role.REPLICA, even_if_not_ready=False),
    ]


def secrets(database: Database, *, customer_password: str, platform_password: str) -> list[Manifest]:
    host = database.address
    return [
        part_of(database, "v1", "Secret", database.secret)
        | {
            "stringData": {
                "username": CUSTOMER_USER,
                "password": customer_password,
                "host": host,
                "port": str(REDIS_PORT),
                "uri": f"redis://{CUSTOMER_USER}:{customer_password}@{host}:{REDIS_PORT}/0",
            }
        },
        part_of(database, "v1", "Secret", database.platform_secret) | {"stringData": {"password": platform_password}},
    ]


def initialised_mark(database: Database) -> Manifest:
    """From here on the database is not empty, so a server with an empty disk must not become its primary."""
    return part_of(database, "v1", "ConfigMap", f"{database.name}-initialised") | {"data": {"initialised": "yes"}}


def workload(
    database: Database, addresses: Sequence[str], scripts: Mapping[str, str], archiver_image: str
) -> list[Manifest]:
    """The servers themselves. The addresses are those of `server_services`, in the same order."""
    files = {**scripts, "redis.conf": _settings(database)}
    # A drain waits until the replicas have caught up with the last server that left.
    budget = part_of(database, "policy/v1", "PodDisruptionBudget", database.name) | {
        "spec": {"maxUnavailable": 1, "selector": {"matchLabels": {DATABASE_LABEL: database.name}}}
    }
    stateful_set = _stateful_set(database, addresses, archiver_image)
    # A server reads its files when it starts. For Kubernetes it is not outdated when only they have changed.
    digest = sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:16]
    stateful_set["spec"]["template"]["metadata"]["annotations"] = {"dbaas.internal/files": digest}
    return [
        part_of(database, "v1", "ConfigMap", f"{database.name}-files") | {"data": files},
        budget,
        stateful_set,
    ]


def next_to_replace(stateful_set: Manifest, pods: Sequence[Pod]) -> Pod | None:
    """A server that still runs what an earlier version of this platform has put into its pod. The primary is the last.

    Kubernetes would replace them itself, but it does not know which one is the primary.
    """
    status = stateful_set.get("status", {})
    if status.get("observedGeneration") != stateful_set["metadata"]["generation"]:
        # Kubernetes has not looked at the template yet, so it has no name for what is in there.
        return None
    outdated = [pod for pod in pods if pod.revision != status["updateRevision"]]
    return min(outdated, key=lambda pod: (pod.role is Role.PRIMARY, pod.name), default=None)


def _settings(database: Database) -> str:
    memory_mib = database.plan.memory_mib
    settings = {
        "port": str(REDIS_PORT),
        "dir": "/data",
        "protected-mode": "no",
        "user": "default off",
        "appendonly": "yes",
        "appendfsync": "everysec",
        "aof-timestamp-enabled": "yes",
        "save": '""',
        # The rest is for connections, the replicas' backlog and the copy that rewriting the log makes.
        "maxmemory": f"{memory_mib * 6 // 10}mb",
        # A full database refuses writes. It does not make room by dropping data that nobody asked it to drop.
        "maxmemory-policy": "noeviction",
        "repl-backlog-size": f"{memory_mib // 16}mb",
        "repl-diskless-sync-delay": "0",
        "client-output-buffer-limit": f"replica {memory_mib // 4}mb {memory_mib // 8}mb 60",
    }
    if database.highly_available:
        # A primary that nobody follows stops taking writes, because they would be lost with it.
        settings |= {
            "min-replicas-to-write": str(database.confirming_servers - 1),
            "min-replicas-max-lag": "10",
        }
    return "".join(f"{name} {value}\n" for name, value in settings.items())


def _stateful_set(database: Database, addresses: Sequence[str], archiver_image: str) -> Manifest:
    labels = {DATABASE_LABEL: database.name}
    containers = [_container(database, "redis", addresses), _archiver(database, archiver_image)]
    if database.highly_available:
        containers.insert(1, _container(database, "sentinel", addresses))
    pod = POD | {
        "affinity": {
            "podAntiAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": [
                    {"labelSelector": {"matchLabels": labels}, "topologyKey": "kubernetes.io/hostname"}
                ]
            }
        },
        "initContainers": [_restorer(database, database.origin, archiver_image)] if database.origin else [],
        "containers": containers,
        "volumes": [
            RUN_VOLUME,
            {"name": "platform", "projected": {"sources": _platform_files(database)}},
            {"name": "secrets", "projected": {"defaultMode": 0o440, "sources": _passwords(database)}},
            SECOND_SITE_VOLUME,
        ],
    }
    return part_of(database, "apps/v1", "StatefulSet", database.name) | {
        "spec": {
            "replicas": database.servers,
            "serviceName": "",
            "selector": {"matchLabels": labels},
            "podManagementPolicy": "Parallel",
            # The platform decides when a server may restart, not Kubernetes.
            "updateStrategy": {"type": "OnDelete"},
            "persistentVolumeClaimRetentionPolicy": {"whenDeleted": "Delete", "whenScaled": "Retain"},
            "template": {"metadata": {"labels": {**labels, ROLE_LABEL: Role.REPLICA.value}}, "spec": pod},
            "volumeClaimTemplates": [
                {
                    "metadata": {"name": "data"},
                    "spec": {
                        "accessModes": ["ReadWriteOnce"],
                        "resources": {"requests": {"storage": f"{database.plan.disk_gib}Gi"}},
                    },
                }
            ],
        }
    }


def _container(database: Database, name: str, addresses: Sequence[str]) -> Manifest:
    resources = resources_of_redis(database.plan) if name == "redis" else {"cpu": "50m", "memory": "32Mi"}
    container: Manifest = {
        "name": name,
        "image": database.image,
        "command": ["/bin/sh", f"/platform/{name}.sh"],
        "env": [_SERVER, {"name": "SERVERS", "value": " ".join(addresses)}],
        "ports": [{"containerPort": REDIS_PORT if name == "redis" else SENTINEL_PORT}],
        "resources": {"requests": resources, "limits": resources},
        "securityContext": NO_RIGHTS,
        "volumeMounts": [
            {"name": "data", "mountPath": "/data"},
            {"name": "platform", "mountPath": "/platform"},
            {"name": "secrets", "mountPath": "/secrets"},
        ],
    }
    if name == "redis":
        container["volumeMounts"].append({"name": "run", "mountPath": "/run/redis"})
        container["readinessProbe"] = {
            "exec": {"command": ["/bin/sh", "/platform/ready.sh"]},
            "periodSeconds": 3,
            "timeoutSeconds": 5,
            "failureThreshold": 2,
        }
    return container


def _archiver(database: Database, image: str) -> Manifest:
    """`src/dbaas_archiver` sends everything that is written here to the second site, if this is the primary."""
    settings = {
        "ARCHIVE": database.archive,
        "BUCKET": database.customer,
        "SECOND_SITE_URL": SECOND_SITE_URL,
        "HAS_REPLICAS": "yes" if database.highly_available else "no",
        # Redis itself needs up to two thirds of the disk while it rewrites its log.
        "MOST_HELD_BYTES": str(database.plan.disk_gib * 1024**3 // 4),
        "PORT": str(ARCHIVER_PORT),
    }
    resources = {"cpu": "100m", "memory": "96Mi"}
    return {
        "name": "archiver",
        "image": image,
        "env": [_SERVER, *({"name": name, "value": value} for name, value in settings.items())],
        "ports": [{"containerPort": ARCHIVER_PORT}],
        "resources": {"requests": resources, "limits": resources},
        "securityContext": NO_RIGHTS,
        "livenessProbe": {
            "httpGet": {"path": "/", "port": ARCHIVER_PORT},
            "initialDelaySeconds": 30,
            "periodSeconds": 20,
            "timeoutSeconds": 5,
        },
        "volumeMounts": [
            {"name": "data", "mountPath": "/data", "readOnly": True},
            {"name": "secrets", "mountPath": "/secrets"},
            {"name": "second-site", "mountPath": "/second-site"},
        ],
    }


def _restorer(database: Database, origin: Origin, image: str) -> Manifest:
    """`src/dbaas_archiver/restore.py` fetches what the first server begins with, and does nothing after that."""
    settings = {"BUCKET": database.customer, "SECOND_SITE_URL": SECOND_SITE_URL, "RESTORE_FROM": origin.archive}
    if origin.moment:
        settings["RESTORE_UNTIL"] = origin.moment.isoformat()
    # Redis is not there yet, so the pod does not need more for it.
    resources = resources_of_redis(database.plan)
    return {
        "name": "restore",
        "image": image,
        "command": ["python", "-m", "dbaas_archiver.restore"],
        "env": [_SERVER, *({"name": name, "value": value} for name, value in settings.items())],
        "resources": {"requests": resources, "limits": resources},
        "securityContext": NO_RIGHTS,
        "volumeMounts": [
            {"name": "data", "mountPath": "/data"},
            {"name": "platform", "mountPath": "/platform"},
            {"name": "second-site", "mountPath": "/second-site"},
        ],
    }


def resources_of_redis(plan: Plan) -> dict[str, str]:
    return {"cpu": f"{plan.cpu_millis}m", "memory": f"{plan.memory_mib}Mi"}


def _platform_files(database: Database) -> list[Manifest]:
    return [
        {"configMap": {"name": f"{database.name}-files"}},
        {"configMap": {"name": f"{database.name}-initialised", "optional": True}},
    ]


def _passwords(database: Database) -> list[Manifest]:
    def file(secret: str, path: str) -> Manifest:
        return {"secret": {"name": secret, "items": [{"key": "password", "path": path}]}}

    return [file(database.secret, CUSTOMER_USER), file(database.platform_secret, PLATFORM_USER)]
