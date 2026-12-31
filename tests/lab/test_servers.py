"""What the platform sees when something is wrong that Kubernetes calls healthy, and what the servers leave behind."""

import json
import time
from typing import Any

from dbaas.core.model import DATABASE_LABEL, PLANS
from dbaas.core.postgres import object_stores
from dbaas_lab import customers, roles, servers
from dbaas_lab.customers import CLINIC, SHOP
from dbaas_lab.databases import DATABASES
from dbaas_lab.shell import run, wait_until


def test_a_replica_that_does_not_follow_the_primary_is_not_counted() -> None:
    """Its pod is ready all the time, and CloudNativePG has nothing to do."""

    def orders() -> tuple[str, str]:
        status = servers.read("database", "orders", f"--namespace={SHOP}")["status"]
        return status["phase"], status["message"]

    replicas = "--selector=dbaas.internal/database=orders,cnpg.io/instanceRole=replica"
    replica = servers.read("pods", f"--namespace={SHOP}", replicas)["items"][0]
    name, server = replica["metadata"]["name"], replica["spec"]["nodeName"]
    to_postgres = (f"--source={replica['status']['podIP']}", "--protocol=tcp", "--destination-port=5432")
    servers.on(server, "iptables", "--table=raw", "--insert=PREROUTING", *to_postgres, "--jump=DROP")
    try:
        expected = ("Degraded", f"2 of 3 servers ready; {name} does not follow the primary")
        wait_until(lambda: orders() == expected, f"the platform has noticed that {name} follows nobody", 60)
    finally:
        servers.on(server, "iptables", "--table=raw", "--delete=PREROUTING", *to_postgres, "--jump=DROP")
    wait_until(lambda: orders() == ("Ready", "3 of 3 servers ready"), f"{name} follows again", 90)


def test_a_replica_cannot_take_over_before_its_copy_of_the_primary_is_on_its_disk() -> None:
    """Until then its files are from before the copy. After a power cut the others would get those from it."""
    primary = roles.primary("carts")
    replica = next(pod for pod in sorted(roles.servers_of("carts")) if pod != primary)

    def said() -> dict[str, str]:
        lines = roles.redis_cli(replica, "--raw", "info", "replication", "persistence").splitlines()
        return dict(line.strip().split(":", 1) for line in lines if ":" in line)

    def phase() -> str:
        return str(servers.read("database", "carts", f"--namespace={SHOP}")["status"]["phase"])

    for number in range(100):
        roles.redis_cli(primary, "set", f"to-copy:{number}", "x", "ex", "300")
    microseconds = 20_000_000 // int(roles.redis_cli(primary, "--raw", "dbsize"))
    roles.redis_cli(replica, "config", "set", "rdb-key-save-delay", str(microseconds))
    try:
        address, port = said()["master_host"], said()["master_port"]
        roles.redis_cli(replica, "replicaof", "no", "one")
        roles.redis_cli(replica, "replicaof", address, port)
        wait_until(lambda: said()["slave_priority"] == "0", f"{replica} may not take over", 10)
        wait_until(lambda: phase() == "Degraded", "the platform counts one server less", 15)
        # Its snapshot takes 20 seconds.
        at_that_time = said()
        assert at_that_time["master_link_status"] == "up"
        assert (at_that_time["aof_rewrite_in_progress"], at_that_time["slave_priority"]) == ("1", "0")
    finally:
        roles.redis_cli(replica, "config", "set", "rdb-key-save-delay", "0")
    wait_until(lambda: said()["slave_priority"] == "100", f"{replica} may take over again", 60)
    assert said()["aof_rewrite_in_progress"] == "0"
    wait_until(lambda: phase() == "Ready", "all three count", 30)


def test_kubernetes_has_read_our_settings_on_every_server() -> None:
    """It would not mention a file that it has not found. lab/server.sh writes it."""
    for server in servers.NAMES:
        answer = servers.kubectl("get", "--raw", f"/api/v1/nodes/{server}/proxy/configz")
        settings = json.loads(answer)["kubeletconfig"]
        assert settings["nodeLeaseDurationSeconds"] == 12
        assert settings["crashLoopBackOff"] == {"maxContainerRestartPeriod": "10s"}
        assert settings["imageGCHighThresholdPercent"] == 100
        assert settings["evictionHard"] == {"imagefs.available": "0%", "nodefs.available": "0%"}


def test_names_are_found_without_the_other_servers() -> None:
    """One of them may be dead, and nobody knows it yet. Whoever asks its DNS server may never hear the name."""
    pod, server = min(roles.servers_of("carts").items())
    dns = servers.read("pods", "--namespace=kube-system", "--selector=k8s-app=kube-dns")["items"]
    others = ",".join(each["status"]["podIP"] for each in dns if each["spec"]["nodeName"] != server)
    questions = (f"--destination={others}", "--protocol=udp", "--destination-port=53", "--jump=DROP")
    # Not in the usual table. There Kubernetes keeps putting its own rules first, and they let everything through.
    servers.on(server, "iptables", "--table=mangle", "--insert=FORWARD", *questions)
    try:
        started = time.monotonic()
        twenty_times = "for each in $(seq 20); do getent hosts carts-rw || exit 1; done"
        found = servers.kubectl("exec", pod, f"--namespace={SHOP}", "--container=redis", "--", "sh", "-c", twenty_times)
        assert len(found.splitlines()) == 20
        assert time.monotonic() - started < 2
    finally:
        servers.on(server, "iptables", "--table=mangle", "--delete=FORWARD", *questions)


def test_every_volume_of_a_server_has_a_name() -> None:
    """The image asks for some by itself. "make purge" would leave those behind that compose.yaml does not name."""
    containers = map(servers.container, servers.NAMES)
    of_each = run(["docker", "inspect", "--format={{json .Mounts}}", *containers]).splitlines()
    volumes = [mount["Name"] for mounts in of_each for mount in json.loads(mounts) if mount["Type"] == "volume"]
    assert len(volumes) >= len(servers.NAMES)
    assert [name for name in volumes if not name.startswith("dbaas-platform_")] == []


def _memory_mib(pod: dict[str, Any]) -> int:
    """What Kubernetes keeps free for it, and for whatever stands beside it."""
    beside = [each for each in pod["spec"].get("initContainers", []) if each.get("restartPolicy") == "Always"]
    all_of_it = [*pod["spec"]["containers"], *beside]
    asked = [each["resources"].get("requests", {}).get("memory", "0Mi") for each in all_of_it]
    return sum(int(each.removesuffix("Mi")) for each in asked)


def test_four_databases_a_drill_and_a_check_fit_on_the_servers() -> None:
    """The drill that restores both databases has four of them, and on every server a program that writes into each."""
    writers = len(DATABASES) * _memory_mib(customers.program(SHOP, "writer", []))
    left = {}
    for node in servers.read("nodes")["items"]:
        name = node["metadata"]["name"]
        pods = servers.read("pods", "--all-namespaces", f"--field-selector=spec.nodeName={name}")["items"]
        platform = [each for each in pods if each["metadata"]["namespace"] not in {SHOP, CLINIC}]
        both = [each for each in pods if each["metadata"].get("labels", {}).get(DATABASE_LABEL) in DATABASES.values()]
        assert len(both) == len(DATABASES)
        room = int(node["status"]["allocatable"]["memory"].removesuffix("Ki")) // 1024
        left[name] = room - writers - sum(map(_memory_mib, [*platform, *both, *both]))
    assert min(left.values()) >= 0, left
    # A check of a PostgreSQL needs the most while it restores.
    _, for_restores = object_stores(SHOP)
    beside = for_restores["spec"]["instanceSidecarConfiguration"]["resources"]["requests"]["memory"]
    assert max(left.values()) >= PLANS["small"].memory_mib + int(beside.removesuffix("Mi")), left


def test_a_plugin_that_hangs_is_restarted() -> None:
    """CloudNativePG asks the one on its server before all that it does. Meanwhile no PostgreSQL gets a new primary."""
    server = servers.NAMES[0]

    def plugin() -> dict[str, Any]:
        on_server = ("--selector=app=barman-cloud", f"--field-selector=spec.nodeName={server}")
        (pod,) = servers.read("pods", "--namespace=cnpg-system", *on_server)["items"]
        (container,) = pod["status"]["containerStatuses"]
        return {"id": container["containerID"].partition("://")[2], "ready": container["ready"]}

    before = plugin()["id"]
    process = json.loads(servers.on(server, "crictl", "inspect", before))["info"]["pid"]
    servers.on(server, "kill", "-STOP", str(process))
    wait_until(lambda: plugin()["id"] != before and plugin()["ready"], "there is another one", 40)
