"""What the platform sees when something is wrong that Kubernetes calls healthy, and what the servers leave behind."""

import json

from dbaas_lab import roles, servers
from dbaas_lab.customers import SHOP
from dbaas_lab.shell import run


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
        roles.wait_until(lambda: orders() == expected, f"the platform has noticed that {name} follows nobody", 60)
    finally:
        servers.on(server, "iptables", "--table=raw", "--delete=PREROUTING", *to_postgres, "--jump=DROP")
    roles.wait_until(lambda: orders() == ("Ready", "3 of 3 servers ready"), f"{name} follows again", 90)


def test_kubernetes_has_read_our_settings_on_every_server() -> None:
    """It would not mention a file that it has not found. lab/server.sh writes it."""
    for server in servers.NAMES:
        answer = servers.kubectl("get", "--raw", f"/api/v1/nodes/{server}/proxy/configz")
        settings = json.loads(answer)["kubeletconfig"]
        assert settings["nodeLeaseDurationSeconds"] == 12
        assert settings["crashLoopBackOff"] == {"maxContainerRestartPeriod": "10s"}
        assert settings["imageGCHighThresholdPercent"] == 100
        assert settings["evictionHard"] == {"imagefs.available": "0%", "nodefs.available": "0%"}


def test_every_volume_of_a_server_has_a_name() -> None:
    """The image asks for some by itself. "make purge" would leave those behind that compose.yaml does not name."""
    containers = map(servers.container, servers.NAMES)
    of_each = run(["docker", "inspect", "--format={{json .Mounts}}", *containers]).splitlines()
    volumes = [mount["Name"] for mounts in of_each for mount in json.loads(mounts) if mount["Type"] == "volume"]
    assert len(volumes) >= len(servers.NAMES)
    assert [name for name in volumes if not name.startswith("dbaas-platform_")] == []
