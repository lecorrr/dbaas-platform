"""One look at everything."""

from collections.abc import Sequence
from datetime import UTC, datetime

from dbaas.orders import table
from dbaas_lab import rebuild, servers, snapshots
from dbaas_lab.shell import run


def status() -> None:
    if rebuild.unfinished():
        print("not all databases are back yet, and make rebuild goes on with that\n")
    running = servers.running()
    if not running:
        print("the servers are off: make up")
        return
    ready, memory = servers.ready(), _memory(running)
    for server in servers.NAMES:
        state = "off" if server not in running else "ready" if server in ready else "not ready"
        print(f"{server}  {state:<9}  {memory.get(servers.container(server), '')}".rstrip())
    print()
    for each in servers.read("deployments", "--all-namespaces")["items"]:
        works, wanted = each["status"].get("readyReplicas", 0), each["spec"]["replicas"]
        print(f"{each['metadata']['name']:<24}  {works} of {wanted}")
    print(f"\ncopies of what Kubernetes knows: {snapshots.in_words(datetime.now(UTC))}")
    databases = servers.read("databases", "--all-namespaces")["items"]
    for customer in sorted({each["metadata"]["namespace"] for each in databases}):
        print(f"\n{customer}")
        print(table([each for each in databases if each["metadata"]["namespace"] == customer]))


def _memory(running: Sequence[str]) -> dict[str, str]:
    """What each container uses, of the limit in compose.yaml."""
    names = [servers.container(server) for server in running]
    lines = run(["docker", "stats", "--no-stream", "--format", "{{.Name}}={{.MemUsage}}", *names]).splitlines()
    return dict(line.split("=") for line in lines)
