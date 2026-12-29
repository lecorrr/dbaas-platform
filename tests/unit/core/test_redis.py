import re
from typing import Any

from unit.core.examples import NOON, database, identity

from dbaas.core import redis
from dbaas.core.model import PLANS, Manifest, Origin, Pod, Role

ADDRESSES = ["10.43.0.1", "10.43.0.2", "10.43.0.3"]
SINGLE = database(highly_available=False)


def workload(**changes: Any) -> dict[str, Manifest]:
    made = redis.workload(database(**changes), ADDRESSES, {"redis.sh": "echo hello"}, "archiver:1")
    return {each["kind"]: each for each in made}


def settings(**changes: Any) -> dict[str, str]:
    lines = workload(**changes)["ConfigMap"]["data"]["redis.conf"].splitlines()
    return dict(line.split(" ", 1) for line in lines)


def containers(**changes: Any) -> dict[str, Manifest]:
    return {each["name"]: each for each in workload(**changes)["StatefulSet"]["spec"]["template"]["spec"]["containers"]}


def test_the_parts_of_a_database() -> None:
    parts = [
        *redis.server_services(SINGLE),
        *redis.customer_services(SINGLE),
        *redis.secrets(SINGLE, customer_password="theirs", platform_password="ours"),
        redis.initialised_mark(SINGLE),
        *redis.workload(SINGLE, ADDRESSES[:1], {}, "archiver:1"),
    ]
    assert sorted(identity(each) for each in parts) == [
        "apps/v1 StatefulSet shop/carts",
        "policy/v1 PodDisruptionBudget shop/carts",
        "v1 ConfigMap shop/carts-files",
        "v1 ConfigMap shop/carts-initialised",
        "v1 Secret shop/carts-app",
        "v1 Secret shop/carts-platform",
        "v1 Service shop/carts-0",
        "v1 Service shop/carts-ro",
        "v1 Service shop/carts-rw",
    ]


def test_every_server_has_an_address_that_does_not_change_with_its_pod() -> None:
    services = redis.server_services(database())
    assert [each["metadata"]["name"] for each in services] == ["carts-0", "carts-1", "carts-2"]
    assert services[1]["spec"] == {
        "selector": {"statefulset.kubernetes.io/pod-name": "carts-1"},
        "ports": [
            {"name": "redis", "port": 6379},
            {"name": "sentinel", "port": 26379},
            {"name": "archiver", "port": 8080},
        ],
        "publishNotReadyAddresses": True,
    }
    assert len(redis.server_services(SINGLE)) == 1


def test_customers_have_an_address_for_the_primary_and_one_for_the_replicas() -> None:
    to_primary, to_replicas = redis.customer_services(database())
    assert to_primary["metadata"]["name"] == "carts-rw"
    assert to_primary["spec"] == {
        "selector": {"dbaas.internal/database": "carts", "dbaas.internal/role": "primary"},
        "ports": [{"name": "redis", "port": 6379}],
        "publishNotReadyAddresses": True,
    }
    assert to_replicas["metadata"]["name"] == "carts-ro"
    assert to_replicas["spec"]["selector"]["dbaas.internal/role"] == "replica"
    assert to_replicas["spec"]["publishNotReadyAddresses"] is False


def test_the_customers_secret_has_all_that_a_program_needs() -> None:
    customers, platforms = redis.secrets(database(), customer_password="theirs", platform_password="ours")
    assert customers["metadata"]["name"] == "carts-app"
    assert customers["stringData"] == {
        "username": "customer",
        "password": "theirs",
        "host": "carts-rw.shop.svc",
        "port": "6379",
        "uri": "redis://customer:theirs@carts-rw.shop.svc:6379/0",
    }
    assert platforms["metadata"]["name"] == "carts-platform"
    assert platforms["stringData"] == {"password": "ours"}
    assert "ours" not in str(customers)
    assert (customers["kind"], platforms["kind"]) == ("Secret", "Secret")


def test_the_pods_can_mount_the_mark_that_the_database_was_in_use() -> None:
    mark = redis.initialised_mark(database())
    assert (mark["kind"], mark["metadata"]["name"], mark["data"]) == (
        "ConfigMap",
        "carts-initialised",
        {"initialised": "yes"},
    )
    volumes = {each["name"]: each for each in workload()["StatefulSet"]["spec"]["template"]["spec"]["volumes"]}
    assert volumes["platform"]["projected"]["sources"] == [
        {"configMap": {"name": "carts-files"}},
        {"configMap": {"name": "carts-initialised", "optional": True}},
    ]


def test_scripts_and_settings_are_in_one_folder() -> None:
    files = workload()["ConfigMap"]
    assert files["metadata"]["name"] == "carts-files"
    assert files["data"].keys() == {"redis.sh", "redis.conf"}
    assert files["data"]["redis.sh"] == "echo hello"


def test_a_primary_without_replicas_stops_taking_writes() -> None:
    assert settings()["min-replicas-to-write"] == "1"
    assert settings()["min-replicas-max-lag"] == "10"
    assert "min-replicas-to-write" not in settings(highly_available=False)


def test_the_settings_keep_what_customers_write() -> None:
    small = settings()
    assert small == {
        "port": "6379",
        "dir": "/data",
        "protected-mode": "no",
        "user": "default off",
        "appendonly": "yes",
        "appendfsync": "everysec",
        "aof-timestamp-enabled": "yes",
        "save": '""',
        "maxmemory": "153mb",
        "maxmemory-policy": "noeviction",
        "repl-backlog-size": "16mb",
        "repl-diskless-sync-delay": "0",
        "client-output-buffer-limit": "replica 64mb 32mb 60",
        "min-replicas-to-write": "1",
        "min-replicas-max-lag": "10",
    }
    assert settings(plan=PLANS["medium"])["maxmemory"] == "307mb"


def test_every_server_runs_redis_and_a_sentinel() -> None:
    both = {name: container for name, container in containers().items() if name != "archiver"}
    assert both.keys() == {"redis", "sentinel"}
    for name, each in both.items():
        assert each["command"] == ["/bin/sh", f"/platform/{name}.sh"]
        assert each["image"] == "redis:8.12.2-alpine"
        assert each["env"] == [
            {"name": "SERVER", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
            {"name": "SERVERS", "value": "10.43.0.1 10.43.0.2 10.43.0.3"},
        ]
    assert both["redis"]["ports"] == [{"containerPort": 6379}]
    assert both["sentinel"]["ports"] == [{"containerPort": 26379}]
    assert containers(highly_available=False).keys() == {"redis", "archiver"}


def test_beside_every_redis_is_one_who_sends_its_log_to_the_second_site() -> None:
    archiver = containers()["archiver"]
    settings = {each["name"]: each["value"] for each in archiver["env"][1:]}
    assert archiver["env"][0] == {"name": "SERVER", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}}
    assert settings == {
        "ARCHIVE": "carts-uid-1",
        "BUCKET": "shop",
        "SECOND_SITE_URL": "https://10.43.0.20:8443",
        "HAS_REPLICAS": "yes",
        "MOST_HELD_BYTES": str(256 * 1024**2),
        "PORT": "8080",
    }
    assert archiver["image"] == "archiver:1"
    assert archiver["ports"] == [{"containerPort": 8080}]
    assert archiver["livenessProbe"] == {
        "httpGet": {"path": "/", "port": 8080},
        "initialDelaySeconds": 30,
        "periodSeconds": 20,
        "timeoutSeconds": 5,
    }
    (without_replicas,) = (
        each["value"]
        for each in containers(highly_available=False)["archiver"]["env"]
        if each["name"] == "HAS_REPLICAS"
    )
    assert without_replicas == "no"


def test_a_restored_redis_has_a_program_that_runs_before_it() -> None:
    def before(origin: Origin | None) -> list[Manifest]:
        pod = workload(origin=origin)["StatefulSet"]["spec"]["template"]["spec"]
        found: list[Manifest] = pod["initContainers"]
        return found

    assert before(None) == []
    (first,) = before(Origin("old-0a1b2c3d", NOON))
    assert (first["name"], first["image"]) == ("restore", "archiver:1")
    assert first["command"] == ["python", "-m", "dbaas_archiver.restore"]
    server, *settings = first["env"]
    assert server == {"name": "SERVER", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}}
    assert {each["name"]: each["value"] for each in settings} == {
        "BUCKET": "shop",
        "SECOND_SITE_URL": "https://10.43.0.20:8443",
        "RESTORE_FROM": "old-0a1b2c3d",
        "RESTORE_UNTIL": "2026-12-01T12:00:00+00:00",
    }
    assert [(each["name"], each["mountPath"]) for each in first["volumeMounts"]] == [
        ("data", "/data"),
        ("platform", "/platform"),
        ("second-site", "/second-site"),
    ]
    # It is gone when Redis starts, so it may use as much, and the pod does not need more for it.
    assert first["resources"] == containers()["redis"]["resources"]
    assert first["securityContext"] == containers()["redis"]["securityContext"]
    (first,) = before(Origin("old-0a1b2c3d"))
    assert "RESTORE_UNTIL" not in {each["name"] for each in first["env"]}


def test_only_redis_decides_whether_a_server_is_ready() -> None:
    assert containers()["redis"]["readinessProbe"] == {
        "exec": {"command": ["/bin/sh", "/platform/ready.sh"]},
        "periodSeconds": 3,
        "timeoutSeconds": 5,
        "failureThreshold": 2,
    }
    assert "readinessProbe" not in containers()["sentinel"]
    assert "readinessProbe" not in containers()["archiver"]


def test_what_the_plan_promises_is_reserved() -> None:
    reserved = {"cpu": "500m", "memory": "256Mi"}
    assert containers()["redis"]["resources"] == {"requests": reserved, "limits": reserved}
    little = {"cpu": "50m", "memory": "32Mi"}
    assert containers()["sentinel"]["resources"] == {"requests": little, "limits": little}
    more = {"cpu": "100m", "memory": "96Mi"}
    assert containers()["archiver"]["resources"] == {"requests": more, "limits": more}


def test_each_server_is_on_a_computer_of_its_own_and_keeps_its_disk() -> None:
    spec = workload()["StatefulSet"]["spec"]
    assert spec["replicas"] == 3
    (rule,) = spec["template"]["spec"]["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert rule == {
        "labelSelector": {"matchLabels": {"dbaas.internal/database": "carts"}},
        "topologyKey": "kubernetes.io/hostname",
    }
    (disk,) = spec["volumeClaimTemplates"]
    assert disk["metadata"] == {"name": "data"}
    assert disk["spec"] == {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}
    assert spec["persistentVolumeClaimRetentionPolicy"] == {"whenDeleted": "Delete", "whenScaled": "Retain"}


def test_kubernetes_neither_restarts_servers_by_itself_nor_waits_for_one_before_the_next() -> None:
    spec = workload()["StatefulSet"]["spec"]
    assert spec["updateStrategy"] == {"type": "OnDelete"}
    assert spec["podManagementPolicy"] == "Parallel"
    assert spec["serviceName"] == ""
    budget = workload()["PodDisruptionBudget"]["spec"]
    assert budget == {"maxUnavailable": 1, "selector": {"matchLabels": {"dbaas.internal/database": "carts"}}}


def pods(*revisions: str, primary: int) -> list[Pod]:
    roles = [Role.PRIMARY if number == primary else Role.REPLICA for number in range(len(revisions))]
    both = zip(roles, revisions, strict=True)
    return [Pod(f"carts-{number}", role, ready=True, revision=each) for number, (role, each) in enumerate(both)]


def test_the_primary_is_the_last_one_that_is_replaced() -> None:
    stateful_set = {"metadata": {"generation": 3}, "status": {"observedGeneration": 3, "updateRevision": "new"}}
    first = redis.next_to_replace(stateful_set, pods("old", "older", "old", primary=0))
    second = redis.next_to_replace(stateful_set, pods("old", "new", "old", primary=0))
    third = redis.next_to_replace(stateful_set, pods("old", "new", "new", primary=0))
    assert [each and each.name for each in (first, second, third)] == ["carts-1", "carts-2", "carts-0"]
    assert redis.next_to_replace(stateful_set, pods("new", "new", "new", primary=0)) is None


def test_servers_that_run_already_are_replaced_when_a_script_or_a_setting_changes() -> None:
    """Kubernetes compares what describes the pods, and the content of a ConfigMap is no part of that."""

    def digest(plan: str = "small", **scripts: str) -> str:
        *_, stateful_set = redis.workload(database(plan=PLANS[plan]), ADDRESSES, scripts, "archiver:1")
        ((name, value),) = stateful_set["spec"]["template"]["metadata"]["annotations"].items()
        assert name == "dbaas.internal/files"
        return str(value)

    usual = digest(first="1", second="2")
    assert re.fullmatch("[0-9a-f]{16}", usual)
    assert usual == digest(second="2", first="1")
    assert usual != digest(first="1", second="3")
    assert usual != digest("medium", first="1", second="2")


def test_nobody_is_replaced_before_kubernetes_has_seen_the_new_template() -> None:
    old = {"metadata": {"generation": 4}, "status": {"observedGeneration": 3, "updateRevision": "older"}}
    assert redis.next_to_replace(old, pods("old", "old", "old", primary=0)) is None
    assert redis.next_to_replace({"metadata": {"generation": 1}}, []) is None


def test_a_new_pod_is_a_replica_until_the_sentinels_say_otherwise() -> None:
    spec = workload()["StatefulSet"]["spec"]
    labels = {"dbaas.internal/database": "carts"}
    assert spec["selector"] == {"matchLabels": labels}
    assert spec["template"]["metadata"]["labels"] == labels | {"dbaas.internal/role": "replica"}


def test_the_pods_have_no_rights_that_they_do_not_need() -> None:
    pod = workload()["StatefulSet"]["spec"]["template"]["spec"]
    assert (pod["automountServiceAccountToken"], pod["enableServiceLinks"]) == (False, False)
    assert pod["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 999,
        "runAsGroup": 1000,
        "fsGroup": 1000,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    for each in containers().values():
        assert each["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }


def test_files_are_where_the_scripts_look_for_them() -> None:
    def mounts(container: Manifest) -> dict[str, str]:
        return {each["name"]: each["mountPath"] for each in container["volumeMounts"]}

    shared = {"data": "/data", "platform": "/platform", "secrets": "/secrets"}
    assert mounts(containers()["sentinel"]) == shared
    assert mounts(containers()["redis"]) == shared | {"run": "/run/redis"}
    assert containers()["archiver"]["volumeMounts"] == [
        {"name": "data", "mountPath": "/data", "readOnly": True},
        {"name": "secrets", "mountPath": "/secrets"},
        {"name": "second-site", "mountPath": "/second-site"},
    ]
    volumes = {each["name"]: each for each in workload()["StatefulSet"]["spec"]["template"]["spec"]["volumes"]}
    assert volumes["run"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "1Mi"}
    # A customer without this key has no backups, but databases.
    assert volumes["second-site"]["secret"] == {"secretName": "second-site", "defaultMode": 0o440, "optional": True}
    assert volumes["secrets"]["projected"] == {
        "defaultMode": 0o440,
        "sources": [
            {"secret": {"name": "carts-app", "items": [{"key": "password", "path": "customer"}]}},
            {"secret": {"name": "carts-platform", "items": [{"key": "password", "path": "platform"}]}},
        ],
    }
