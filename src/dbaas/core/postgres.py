"""PostgreSQL: CloudNativePG runs it, and this module tells CloudNativePG what to run."""

from dbaas.core.model import DATABASE_LABEL, Database, Manifest, part_of

_PROBE = {"periodSeconds": 3, "timeoutSeconds": 5, "failureThreshold": 3}


def cluster(database: Database) -> Manifest:
    plan = database.plan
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
        "bootstrap": {"initdb": {"database": "app", "owner": "app", "dataChecksums": True}},
        "postgresql": {
            "parameters": _parameters(database),
            "pg_hba": ["hostnossl all all all reject"],
        },
        # A server that has to stop does not wait for its clients to leave by themselves. A program that keeps its
        # connections open never does, and by default new ones are refused for three minutes meanwhile.
        "smartShutdownTimeout": 0,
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
        # Each server asks the Kubernetes on its own computer. Otherwise the death of another computer could take the
        # lease away from a primary that is well, because it was just talking to the Kubernetes there.
        "env": [
            {"name": "KUBERNETES_SERVICE_HOST", "valueFrom": {"fieldRef": {"fieldPath": "status.hostIP"}}},
            {"name": "KUBERNETES_SERVICE_PORT", "value": "6443"},
        ],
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
    return part_of(database, "postgresql.cnpg.io/v1", "Cluster", database.name) | {"spec": spec}


def _parameters(database: Database) -> dict[str, str]:
    memory_mib, disk_mib = database.plan.memory_mib, database.plan.disk_gib * 1024
    return {
        "max_connections": "50",
        "shared_buffers": f"{memory_mib // 4}MB",
        "effective_cache_size": f"{memory_mib * 3 // 4}MB",
        "maintenance_work_mem": f"{memory_mib // 8}MB",
        "work_mem": f"{memory_mib // 64}MB",
        "max_wal_size": f"{disk_mib // 4}MB",
        # How often a replica that has lost its primary looks for the next one, instead of every 5 seconds. Without a
        # replica the new primary confirms nothing.
        "wal_retrieve_retry_interval": "1s",
        # The primary keeps the log that an absent replica still needs. Without a limit a server that is gone for a day
        # would fill the primary's disk.
        "max_slot_wal_keep_size": f"{disk_mib // 4}MB",
    }
