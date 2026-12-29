from datetime import UTC, datetime, timedelta
from typing import Any

from dbaas.core.archive import Archive
from dbaas.core.model import PLANS, Database, Engine, Manifest, Pod, Role, Unscheduled

NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)

# The kind of everything that CloudNativePG makes for a database, and what comes before and after the database's name.
MADE_BY_CLOUDNATIVE_PG = {
    *((kind, "", "") for kind in ("FailoverQuorum", "Lease", "Role", "RoleBinding", "ServiceAccount")),
    *(("PodDisruptionBudget", "", end) for end in ("", "-primary")),
    *((kind, "", "-barman-cloud") for kind in ("Role", "RoleBinding")),
    *(("Secret", "", f"-{end}") for end in ("app", "ca", "replication", "server")),
    *(("Service", "", f"-{end}") for end in ("r", "ro", "rw")),
    *((kind, "", f"-{number}") for kind in ("Pod", "PersistentVolumeClaim") for number in range(1, 10)),
}


def identity(manifest: Manifest) -> str:
    """What Kubernetes finds an object by."""
    metadata = manifest["metadata"]
    return f"{manifest['apiVersion']} {manifest['kind']} {metadata['namespace']}/{metadata['name']}"


def database(**changes: Any) -> Database:
    fields: dict[str, Any] = {
        "customer": "shop",
        "name": "carts",
        "uid": "uid-1",
        "generation": 3,
        "engine": Engine.REDIS,
        "version": "8",
        "plan": PLANS["small"],
        "highly_available": True,
    }
    return Database(**fields | changes)


def archive(**changes: Any) -> Archive:
    fields: dict[str, Any] = {
        "customer": "shop",
        "name": "orders-0a1b2c3d",
        "uid": "uid-9",
        "database": "orders",
        "engine": Engine.POSTGRESQL,
        "version": "18",
        "plan": PLANS["small"],
    }
    return Archive(**fields | changes)


def pod(name: str, role: Role | None = Role.REPLICA, *, ready: bool = True, homeless_for_s: int | None = None) -> Pod:
    unscheduled = None
    if homeless_for_s is not None:
        unscheduled = Unscheduled(
            "0/3 nodes are available: 3 Insufficient memory", NOON - timedelta(seconds=homeless_for_s)
        )
    return Pod(name=name, role=role, ready=ready, unscheduled=unscheduled)
