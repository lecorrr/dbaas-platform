"""PostgreSQL: CloudNativePG runs it, and this module tells CloudNativePG what to run."""

from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from dbaas.core.archive import Delivery
from dbaas.core.model import (
    DATABASE_LABEL,
    GROUP,
    SECOND_SITE,
    SECOND_SITE_URL,
    Database,
    Manifest,
    Pod,
    Role,
    part_of,
)

CLUSTER_API_VERSION = "postgresql.cnpg.io/v1"
PLATFORM_USER = "dbaas_platform"
BACKUP_PLUGIN = "barman-cloud.cloudnative-pg.io"
# The second site once more, for whoever reads there: in a hurry, and as long as it takes.
STORE_FOR_RESTORES = f"{SECOND_SITE}-for-restores"
# Each program asks the Kubernetes on its own computer. Otherwise the death of another computer could take the lease
# away from a primary that is well, because it was just talking to the Kubernetes there.
_KUBERNETES_HERE = [
    {"name": "KUBERNETES_SERVICE_HOST", "valueFrom": {"fieldRef": {"fieldPath": "status.hostIP"}}},
    {"name": "KUBERNETES_SERVICE_PORT", "value": "6443"},
]
_PROBE = {"periodSeconds": 3, "timeoutSeconds": 5, "failureThreshold": 3}
# On a cluster of which nobody knows yet whether its first server has everything. As long as this is there, its
# database is not ready, and may be thrown away to begin anew. deploy/platform/databases.yaml relies on it, too.
_NEW = f"{GROUP}/new"
_MUST_READ = f"{GROUP}/must-read"
# The second site gets whole files of the log only. So one is closed after this time even if it is not full, as soon as
# there is anything in it. If this site is lost, this is what is lost of the data.
_CLOSED_AFTER = {
    Delivery.WORKS: "60s",
    Delivery.RESUMES: "60s",
    # Nobody waits for them, and each one takes 16 MiB of the disk.
    Delivery.WAITS: "1h",
    # Never. By that the platform sees that the log is thrown away.
    Delivery.GIVEN_UP: "0",
}


@dataclass(frozen=True)
class Beginning:
    """What the first server of a PostgreSQL begins with."""

    # In the words of CloudNativePG.
    parts: Manifest
    # The last file of the log that it must have read before anybody may use it, or nothing.
    must_read: str = ""
    # Whether nobody knows yet that it has everything.
    is_new: bool = True


# `postgres_restore` has other ones.
EMPTY = Beginning({"bootstrap": {"initdb": {"database": "app", "owner": "app", "dataChecksums": True}}})


def cluster(database: Database, beginning: Beginning = EMPTY, delivery: Delivery = Delivery.WORKS) -> Manifest:
    plan, is_given_up = database.plan, delivery is Delivery.GIVEN_UP
    resources = {"cpu": f"{plan.cpu_millis}m", "memory": f"{plan.memory_mib}Mi"}
    spec: Manifest = {
        "instances": database.servers,
        "imageName": database.image,
        "inheritedMetadata": {"labels": {DATABASE_LABEL: database.name}},
        "storage": {"size": f"{plan.disk_gib}Gi"},
        "resources": {"requests": resources, "limits": resources},
        "affinity": {
            "enablePodAntiAffinity": True,
            "podAntiAffinityType": "required",
            "topologyKey": "kubernetes.io/hostname",
        },
        **beginning.parts,
        "postgresql": {
            "parameters": _parameters(database) | {"archive_timeout": _CLOSED_AFTER[delivery]},
            "pg_hba": ["hostnossl all all all reject"],
        },
        # A server that has to stop does not wait for its clients to leave by themselves. A program that keeps its
        # connections open never does, and by default new ones are refused for three minutes meanwhile.
        "smartShutdownTimeout": 0,
        # And it does not wait longer for the second site to take the rest of its log, instead of an hour. The replicas
        # have everything that was confirmed.
        "switchoverDelay": 20,
        # A replica may begin when the primary has not renewed its lease for this long, instead of 15 seconds. That is
        # also how long Kubernetes has for ending a primary that hangs, before there is another one.
        "primaryLease": {"leaseDurationSeconds": 8, "renewDeadlineSeconds": 6, "retryPeriodSeconds": 1},
        # A server that hangs is noticed after three tries in 15 seconds, instead of 30. Both probes notice it at the
        # same time: "readiness" starts the failover, and "liveness" ends the hanging server before the lease lets
        # another one be promoted. By default it has half an hour to end by itself, and could wake up meanwhile.
        "probes": {
            "readiness": _PROBE,
            "liveness": _PROBE | {"terminationGracePeriodSeconds": 2},
        },
        # By default the primary keeps its log for each replica until that has it, and replicas do so for each other.
        # Without a limit an absent replica fills the primary's disk. With one, a customer who loads much at once goes
        # beyond it, and then nobody can follow the next primary.
        "replicationSlots": {"highAvailability": {"enabled": False}},
        "env": _KUBERNETES_HERE,
        # The operator asks the primary who follows it. By default the answer may be half a minute old.
        "monitoring": {"metricsQueriesTTL": "5s"},
        # A server starts without these files, too.
        "projectedVolumeTemplate": {"sources": [{"configMap": {"name": SECOND_SITE, "optional": True}}]},
        "plugins": [
            {
                "name": BACKUP_PLUGIN,
                # Without it a file of the log counts as delivered at once.
                "enabled": not is_given_up,
                "isWALArchiver": True,
                "parameters": {"barmanObjectName": SECOND_SITE, "serverName": database.archive},
            }
        ],
        "managed": {"roles": [_platform_role(database)]},
    }
    if database.highly_available:
        # "required": without a second server the primary stops confirming writes, and nothing confirmed is ever on one
        # server only. "failoverQuorum": nobody is promoted who might miss a confirmed write.
        spec["postgresql"]["synchronous"] = {
            "method": "any",
            "number": database.confirming_servers - 1,
            "dataDurability": "required",
            "failoverQuorum": True,
        }
    manifest = part_of(database, CLUSTER_API_VERSION, "Cluster", database.name)
    manifest["metadata"]["annotations"] = _annotations(beginning, is_given_up=is_given_up)
    return manifest | {"spec": spec}


def _annotations(beginning: Beginning, *, is_given_up: bool) -> dict[str, str]:
    # Nobody else has an archive of that name. And whoever begins anew finds there what the last try has sent.
    annotations = {"cnpg.io/skipEmptyWalArchiveCheck": "enabled"}
    if is_given_up:
        # Otherwise CloudNativePG would replace all servers to take the program away that sends the log.
        annotations["cnpg.io/reconcilePodSpec"] = "disabled"
    if beginning.is_new:
        annotations[_NEW] = "true"
    if beginning.must_read:
        annotations[_MUST_READ] = beginning.must_read
    return annotations


def beginning_of(cluster: Mapping[str, Any]) -> Beginning:
    """What it was. The archive may be gone by now."""
    must_read = cluster["metadata"].get("annotations", {}).get(_MUST_READ, "")
    parts = {part: cluster["spec"][part] for part in ("bootstrap", "externalClusters") if part in cluster["spec"]}
    return Beginning(parts, must_read, is_new(cluster))


def is_new(cluster: Mapping[str, Any]) -> bool:
    return _NEW in cluster["metadata"].get("annotations", {})


def has_sender(server: Mapping[str, Any]) -> bool:
    """Whether something stands beside this server that sends its backups.

    A server from before 0.2.0 has nothing there, and an update replaces the primary last.
    """
    return any(each["name"] == "plugin-barman-cloud" for each in server["spec"].get("initContainers", []))


def first_server(database: Database) -> str:
    """The one that CloudNativePG makes from nothing or from a backup. The others are copies of it."""
    return f"{database.name}-1"


@dataclass(frozen=True)
class _Reading:
    """How somebody reads the log at the second site."""

    files_at_once: int
    # For how long the second site may be silent, and how often it is asked before it counts as away.
    silence_seconds: int
    tries: int


# A replica gets the same from the primary.
_IN_PASSING = _Reading(files_at_once=1, silence_seconds=3, tries=1)
# PostgreSQL takes the first file that it does not get for the end of the log. So whoever restores waits for it for a
# quarter of an hour. And without several files at a time, a busy day would take an hour.
_TO_THE_END = _Reading(files_at_once=4, silence_seconds=30, tries=100)
# The plugin gives the pod that restores the environment of the servers, and only the resources are its own. So the
# number of tries travels there: as a request for so many bytes of disk.
_TRIES = "ephemeral-storage"


def patience(customer: str) -> Manifest:
    """For how long whoever stands beside a server tries to reach the second site.

    barman has no option for that, and by default it is a minute. A replica that is to become the primary asks for the
    next file of the log before it does, and customers would wait with it when the line has just been lost.
    """
    # Python runs a file of this name before every program.
    limit = f"Config.OPTION_DEFAULTS['connect_timeout'] = {_IN_PASSING.silence_seconds}"
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"namespace": customer, "name": SECOND_SITE},
        "data": {"sitecustomize.py": f"from botocore.config import Config\n\n{limit}\n"},
    }


def object_stores(customer: str) -> list[Manifest]:
    """How the servers of this customer reach the second site, with this customer's key."""
    # A base backup and a file of the log at the same time need 172 MiB, however large the database is.
    always = {"cpu": "200m", "memory": "256Mi"}
    # For several files at a time. Nothing else runs in this pod.
    at_a_restore = {"cpu": "200m", "memory": "320Mi"}
    return [
        _object_store(customer, SECOND_SITE, {"requests": always, "limits": always}, _IN_PASSING),
        _object_store(
            customer,
            STORE_FOR_RESTORES,
            {"requests": at_a_restore, "limits": at_a_restore | {"cpu": "2"}},
            _TO_THE_END,
        ),
    ]


def _object_store(customer: str, name: str, resources: Manifest, reading: _Reading) -> Manifest:
    def key(name: str) -> Manifest:
        return {"name": SECOND_SITE, "key": name}

    return {
        "apiVersion": "barmancloud.cnpg.io/v1",
        "kind": "ObjectStore",
        "metadata": {"namespace": customer, "name": name},
        "spec": {
            "configuration": {
                "destinationPath": f"s3://{customer}/",
                "endpointURL": SECOND_SITE_URL,
                "endpointCA": key("ca.crt"),
                "s3Credentials": {
                    "accessKeyId": key("id"),
                    "secretAccessKey": key("secret"),
                    # The store encrypts with it whatever it gets, and forgets it again.
                    "sseCustomerKey": key("key"),
                },
                "wal": {
                    "compression": "zstd",
                    "maxParallel": reading.files_at_once,
                    "archiveAdditionalCommandArgs": ["--read-timeout=10"],
                    "restoreAdditionalCommandArgs": [f"--read-timeout={reading.silence_seconds}"],
                },
                "data": {
                    "compression": "zstd",
                    # Otherwise a backup waits for the next checkpoint, which takes up to five minutes.
                    "immediateCheckpoint": True,
                    # The default is two programs that send, which take 34 MiB more and no less time.
                    "jobs": 1,
                },
            },
            "instanceSidecarConfiguration": {
                "env": [
                    *_KUBERNETES_HERE,
                    {"name": "AWS_RETRY_MODE", "value": "standard"},
                    {"name": "AWS_MAX_ATTEMPTS", "valueFrom": {"resourceFieldRef": {"resource": f"requests.{_TRIES}"}}},
                    # The plugin gives its container all that the server beside it has, and there this is the folder
                    # of `projectedVolumeTemplate`.
                    {"name": "PYTHONPATH", "value": "/projected"},
                ],
                "resources": resources | {"requests": resources["requests"] | {_TRIES: str(reading.tries)}},
            },
        },
    }


def platform_secret(database: Database, password: str) -> Manifest:
    return part_of(database, "v1", "Secret", database.platform_secret) | {
        "type": "kubernetes.io/basic-auth",
        "stringData": {"username": PLATFORM_USER, "password": password},
    }


def _platform_role(database: Database) -> Manifest:
    """With it the platform asks a database about its log. It can read no table of a customer."""
    return {
        "name": PLATFORM_USER,
        "ensure": "present",
        "login": True,
        "connectionLimit": 2,
        # The second one lets it in when customers have taken all other connections.
        "inRoles": ["pg_monitor", "pg_use_reserved_connections", "pg_checkpoint"],
        "passwordSecret": {"name": database.platform_secret},
    }


def unfinished(cluster: Mapping[str, Any]) -> str:
    """What CloudNativePG is still busy with, in its own words, or nothing.

    The pods do not say it. A primary that was cut off is ready when it comes back, and it can take a minute until it
    hears that it has to follow another one.
    """
    phase: str = cluster.get("status", {}).get("phase", "not begun")
    return "" if phase == "Cluster in healthy state" else phase[0].lower() + phase[1:]


def has_failed(cluster: Mapping[str, Any]) -> bool:
    """Whether CloudNativePG could not make one of the servers, seven times in ten minutes. It does not try again."""
    return bool(unfinished(cluster).startswith("cluster is unrecoverable"))


def log_fails_since(cluster: Mapping[str, Any]) -> datetime | None:
    """Since when the primary cannot deliver its log. None if it can."""
    for each in cluster.get("status", {}).get("conditions", []):
        if each["type"] == "ContinuousArchiving" and each["status"] == "False":
            return datetime.fromisoformat(each["lastTransitionTime"])
    return None


def mark_lost(pods: Sequence[Pod], followers: Set[str]) -> list[Pod]:
    """Finds the replicas that do not follow the primary, by the names of those that do.

    CloudNativePG calls them healthy, because they answer. But one that has received something which the new primary
    never got can follow nobody any more, and the database has a server less than it seems.
    """
    return [replace(pod, lost=pod.ready and pod.role is Role.REPLICA and pod.name not in followers) for pod in pods]


def _parameters(database: Database) -> dict[str, str]:
    memory_mib, disk_mib = database.plan.memory_mib, database.plan.disk_gib * 1024
    return {
        "max_connections": "50",
        # For the platform, beside the three that PostgreSQL keeps for itself.
        "reserved_connections": "2",
        "shared_buffers": f"{memory_mib // 4}MB",
        "effective_cache_size": f"{memory_mib * 3 // 4}MB",
        "maintenance_work_mem": f"{memory_mib // 8}MB",
        "work_mem": f"{memory_mib // 64}MB",
        "max_wal_size": f"{disk_mib // 4}MB",
        # How often a replica that has lost its primary looks for the next one, instead of every 5 seconds. Without a
        # replica the new primary confirms nothing.
        "wal_retrieve_retry_interval": "1s",
        # How long a replica stands by a primary that is silent, instead of 5 seconds. Kubernetes needs about 25 to give
        # up a server and to take the address away from it. A replica that has left before that knocks at the same door
        # again. If the server hangs while its network still accepts connections, it waits there, and when the server
        # wakes up, the old primary has a second server again and confirms what the new one never sees.
        "wal_receiver_timeout": "40s",
        # How much of its log the primary keeps for a replica that comes back. One that has missed more reads it at the
        # second site.
        "wal_keep_size": f"{disk_mib // 4}MB",
    }
