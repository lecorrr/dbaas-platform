"""What a customer can order, and what the platform sees of it."""

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

# An object the way the Kubernetes API takes and returns it.
type Manifest = dict[str, Any]

GROUP = "dbaas.internal"
API_VERSION = f"{GROUP}/v1alpha1"
CUSTOMER_LABEL = f"{GROUP}/customer"
DATABASE_LABEL = f"{GROUP}/database"
ROLE_LABEL = f"{GROUP}/role"
# CloudNativePG marks its primary with a label of its own.
POSTGRES_ROLE_LABEL = "cnpg.io/instanceRole"

# The Secret with a customer's key to the place where backups lie. Whoever looks after that place makes it, not the
# platform, and that is what makes a customer, together with the namespace.
SECOND_SITE = "second-site"
# deploy/platform/second-site.yaml says the same. An address, because a name needs a server for names.
SECOND_SITE_URL = "https://10.43.0.20:8443"


class InvalidDatabaseError(Exception):
    """An order that this version of the platform cannot carry out."""


class Engine(StrEnum):
    POSTGRESQL = "postgresql"
    REDIS = "redis"


@dataclass(frozen=True)
class Plan:
    """What each server of a database gets. All of it is reserved, so that neighbours cannot take it away."""

    name: str
    memory_mib: int
    cpu_millis: int
    disk_gib: int


PLANS = {plan.name: plan for plan in (Plan("small", 256, 500, 1), Plan("medium", 512, 1000, 4))}

IMAGES = {
    (Engine.POSTGRESQL, "17"): "ghcr.io/cloudnative-pg/postgresql:17.12-minimal-trixie",
    (Engine.POSTGRESQL, "18"): "ghcr.io/cloudnative-pg/postgresql:18.7-minimal-trixie",
    (Engine.REDIS, "8"): "redis:8.12.2-alpine",
}


def newest_version(engine: Engine) -> str:
    return max((version for each, version in IMAGES if each is engine), key=int)


@dataclass(frozen=True)
class Origin:
    """What a database begins with if it does not begin empty."""

    archive: str
    # Everything until the end of this second. None is for everything that the second site has.
    moment: datetime | None = None


@dataclass(frozen=True)
class Database:
    customer: str
    name: str
    uid: str
    generation: int
    engine: Engine
    version: str
    plan: Plan
    highly_available: bool
    origin: Origin | None = None

    @property
    def servers(self) -> int:
        return 3 if self.highly_available else 1

    @property
    def confirming_servers(self) -> int:
        """How many servers have a write before the customer is told that it is safe."""
        return 2 if self.highly_available else 1

    @property
    def image(self) -> str:
        return IMAGES[self.engine, self.version]

    @property
    def address(self) -> str:
        """Always leads to the primary."""
        return f"{self.name}-rw.{self.customer}.svc"

    @property
    def secret(self) -> str:
        """The name of the Secret with the customer's user and password."""
        return f"{self.name}-app"

    @property
    def platform_secret(self) -> str:
        """The name of the Secret with the password that only the platform and the servers know."""
        return f"{self.name}-platform"

    @property
    def archive(self) -> str:
        """The folder at the second site with everything that this database is restored from."""
        return archive_name(self.name, self.uid)


def archive_name(database: str, uid: str) -> str:
    """The next database of the same name gets another one."""
    return f"{database}-{uid[:8]}"


def parse_database(manifest: Mapping[str, Any]) -> Database:
    """The CRD refuses wrong orders. What still fails here was ordered from a newer version of the platform."""
    metadata, spec = manifest["metadata"], manifest["spec"]
    try:
        engine, version, plan = Engine(spec["engine"]), spec["version"], PLANS[spec["plan"]]
        IMAGES[engine, version]
    except (KeyError, ValueError) as error:
        raise InvalidDatabaseError(f"this version of the platform does not know {error}") from error
    return Database(
        customer=metadata["namespace"],
        name=metadata["name"],
        uid=metadata["uid"],
        generation=metadata["generation"],
        engine=engine,
        version=version,
        plan=plan,
        highly_available=spec["highlyAvailable"],
        origin=_parse_origin(spec["restoreFrom"]) if "restoreFrom" in spec else None,
    )


def _parse_origin(spec: Mapping[str, str]) -> Origin:
    return Origin(spec["archive"], datetime.fromisoformat(spec["time"]) if "time" in spec else None)


def password_in(secret: Mapping[str, Any]) -> str:
    return base64.b64decode(secret["data"]["password"]).decode()


class Role(StrEnum):
    PRIMARY = "primary"
    REPLICA = "replica"


@dataclass(frozen=True)
class Unscheduled:
    """Kubernetes finds no place for a pod."""

    reason: str
    since: datetime


@dataclass(frozen=True)
class Pod:
    """One server of a database, or rather its processes."""

    name: str
    role: Role | None
    ready: bool
    uid: str = ""
    # Which version of its template it was made from.
    revision: str = ""
    unscheduled: Unscheduled | None = None
    # Changes with every change of the pod, so that a decision about an older state can be refused.
    resource_version: str = ""
    address: str = ""
    # It says that it is ready, and the primary does not know it.
    lost: bool = False
    # Why it does not begin, in the words of one of its programs.
    failure: str = ""


def parse_pod(manifest: Mapping[str, Any]) -> Pod:
    metadata, labels = manifest["metadata"], manifest["metadata"]["labels"]
    conditions = {each["type"]: each for each in manifest.get("status", {}).get("conditions", [])}
    # CloudNativePG has more words than these two. "unhealthy" is one, for a primary that has crashed.
    role = labels.get(ROLE_LABEL) or labels.get(POSTGRES_ROLE_LABEL)
    placed = conditions.get("PodScheduled", {})
    unscheduled = None
    if placed.get("status") == "False" and placed["reason"] == "Unschedulable":
        # The first sentence says what is missing. The rest is about other ways that the scheduler has tried.
        reason = placed["message"].partition(". ")[0]
        unscheduled = Unscheduled(reason, datetime.fromisoformat(placed["lastTransitionTime"]))
    return Pod(
        name=metadata["name"],
        role=Role(role) if role in Role else None,
        ready=conditions.get("Ready", {}).get("status") == "True" and "deletionTimestamp" not in metadata,
        uid=metadata["uid"],
        revision=labels.get("controller-revision-hash", ""),
        unscheduled=unscheduled,
        resource_version=metadata["resourceVersion"],
        address=manifest.get("status", {}).get("podIP", ""),
        failure=_failure(manifest.get("status", {})),
    )


def _failure(status: Mapping[str, Any]) -> str:
    for each in (*status.get("initContainerStatuses", []), *status.get("containerStatuses", [])):
        ended = each["state"].get("terminated") or each.get("lastState", {}).get("terminated") or {}
        if ended.get("exitCode") and "message" in ended:
            return str(ended["message"])
    return ""


def part_of(database: Database, api_version: str, kind: str, name: str) -> Manifest:
    """The beginning of an object that belongs to a database and is deleted together with it."""
    return {
        "apiVersion": api_version,
        "kind": kind,
        "metadata": {
            "namespace": database.customer,
            "name": name,
            "labels": {DATABASE_LABEL: database.name},
            "ownerReferences": [
                {
                    "apiVersion": API_VERSION,
                    "kind": "Database",
                    "name": database.name,
                    "uid": database.uid,
                    "controller": True,
                    "blockOwnerDeletion": True,
                }
            ],
        },
    }
