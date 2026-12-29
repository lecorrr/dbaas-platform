"""Which server has which role, and how to move one. The provider sees this, and customers do not."""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise

from dbaas.core.model import DATABASE_LABEL, parse_pod
from dbaas_lab import servers
from dbaas_lab.customers import SHOP
from dbaas_lab.shell import LabError

_NAMESPACE = f"--namespace={SHOP}"


def primary(database: str) -> str:
    """The pod that customers write to."""
    name: str = servers.read("database", database, _NAMESPACE).get("status", {}).get("primary", "")
    return name


def servers_of(database: str) -> dict[str, str]:
    """Each pod of a database, and the server that it is on."""
    pods = servers.read("pods", _NAMESPACE, f"-l={DATABASE_LABEL}={database}")["items"]
    return {pod["metadata"]["name"]: pod["spec"].get("nodeName", "") for pod in pods if parse_pod(pod).role}


def contents(engine: str, database: str, run: str) -> dict[str, set[str]]:
    """What a drill has left on each server: read there, and not over the customer's address."""
    return {pod: _CONTENTS[engine](pod, run) for pod in servers_of(database)}


def move_primary(engine: str, database: str, server: str) -> None:
    on = {where: pod for pod, where in servers_of(database).items()}
    if primary(database) != on[server]:
        _MOVE[engine](database, on[server])
        wait_until(lambda: primary(database) == on[server], f"{on[server]} is the primary")


def leader_of_kubernetes() -> str:
    """The server whose controller manager is at work. It is the one that notices when another server dies."""
    lease = servers.read("lease", "kube-controller-manager", "--namespace=kube-system")
    server: str = lease["spec"]["holderIdentity"].partition("_")[0]
    return server


def move_leader_of_cloudnative_pg(server: str) -> None:
    """There are two pods, on two servers, and one of them is at work.

    New pods are kept away from the other servers meanwhile. Otherwise a new one is sometimes faster than the one that
    is to take over.
    """
    _wait_for_cloudnative_pg()
    at_work, idle = _cloudnative_pg()
    if at_work.server == server:
        return
    others = [each for each in servers.NAMES if each != server]
    servers.kubectl("cordon", *others)
    try:
        if idle.server != server:
            servers.kubectl("delete", "pod", idle.name, "--namespace=cnpg-system")
            _wait_for_cloudnative_pg()
        servers.kubectl("delete", "pod", at_work.name, "--namespace=cnpg-system")
        wait_until(lambda: _cloudnative_pg()[0].server == server, f"CloudNativePG on {server} is at work")
    finally:
        servers.kubectl("uncordon", *others)
    _wait_for_cloudnative_pg()


def wait_until(done: Callable[[], bool], what: str, timeout_s: float = 90) -> None:
    deadline = time.monotonic() + timeout_s
    reason = "no"
    while time.monotonic() < deadline:
        try:
            if done():
                return
        except LabError as error:
            # Kubernetes is not there for a moment, or not all of it. The wait goes on, and says so in the end.
            reason = str(error)
        time.sleep(0.5)
    raise LabError(f"after {timeout_s:.0f} s still not: {what} ({reason})")


@dataclass(frozen=True)
class _Pod:
    name: str
    server: str


def _wait_for_cloudnative_pg() -> None:
    """Until there are two pods again, and only two."""
    servers.kubectl("rollout", "status", "deployment/cnpg-controller-manager", "--namespace=cnpg-system")


def _cloudnative_pg() -> list[_Pod]:
    """The pod at work comes first."""
    holder = servers.read("lease", "db9c8771.cnpg.io", "--namespace=cnpg-system")["spec"]["holderIdentity"]
    pods = [
        _Pod(pod["metadata"]["name"], pod["spec"].get("nodeName", ""))
        for pod in servers.read("pods", "--namespace=cnpg-system")["items"]
        if "deletionTimestamp" not in pod["metadata"]
    ]
    at_work = [pod for pod in pods if holder.startswith(f"{pod.name}_")]
    if not at_work:
        raise LabError(f"no pod of CloudNativePG is at work, and the last one was {holder}")
    return at_work + [pod for pod in pods if pod not in at_work]


def _postgresql_contents(pod: str, run: str) -> set[str]:
    query = f"SELECT key FROM writes WHERE run = '{run}'"  # noqa: S608 (hexadecimal digits of our own)
    command = ("psql", "--dbname=app", "--no-align", "--tuples-only", "--command", query)
    return set(servers.kubectl("exec", pod, _NAMESPACE, "--container=postgres", "--", *command).split())


def _redis_contents(pod: str, run: str) -> set[str]:
    keys = _redis_cli(pod, "--scan", "--pattern", f"{run}:*", "--count", "1000").split()
    return {key.removeprefix(f"{run}:") for key in keys}


def _redis_cli(pod: str, *arguments: str) -> str:
    """As the platform's own user, whose password is only in the pod."""
    script = 'REDISCLI_AUTH=$(cat /secrets/platform) exec redis-cli --user platform "$@"'
    command = ("sh", "-c", script, "redis-cli", *arguments)
    return servers.kubectl("exec", pod, _NAMESPACE, "--container=redis", "--", *command)


def _promote_postgresql(database: str, pod: str) -> None:
    """The same as "kubectl cnpg promote", a program of its own that the lab would have to download."""
    status = {
        "targetPrimary": pod,
        "targetPrimaryTimestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "phase": "Switchover in progress",
        "phaseReason": f"Switching over to {pod}",
    }
    patch = json.dumps({"status": status})
    servers.kubectl("patch", "cluster", database, _NAMESPACE, "--subresource=status", "--type=merge", "--patch", patch)


def _promote_redis(database: str, pod: str) -> None:
    """Sentinel takes the replica that is preferred, and only without one the replica that has the most.

    Nobody writes while the primary changes. Otherwise the old one goes on taking writes until it is told, the third
    server goes on confirming them until it is told, and then both throw them away. And no server is preferred before it
    has every write: if the old primary died just then, the preferred one would win against one that has more.
    """
    old = primary(database)

    def new_primary() -> list[str]:
        return _sentinel(old, "get-master-addr-by-name", database).split()

    before = new_primary()
    # It ends by itself, in case something goes wrong here.
    _redis_cli(old, "client", "pause", "20000", "write")
    end = _offset(old)
    wait_until(lambda: _offset(pod) >= end, f"{pod} has everything that {old} has")
    _redis_cli(pod, "config", "set", "replica-priority", "1")
    try:
        _let_sentinel_see(old, database, "1")
        _sentinel(old, "failover", database)
        wait_until(lambda: new_primary() != before, f"the sentinels agree on {pod}")
        # Sentinel does this too, but only after ten seconds. It sends the customers who are still connected away.
        _redis_cli(old, "replicaof", *new_primary())
        _redis_cli(old, "client", "unpause")
    finally:
        _redis_cli(pod, "config", "set", "replica-priority", "100")


def _let_sentinel_see(pod: str, database: str, priority: str) -> None:
    """The sentinel beside that Redis asks for the priorities every ten seconds, unless it is told to hurry."""

    def has_seen() -> bool:
        return ("slave-priority", priority) in pairwise(_sentinel(pod, "replicas", database).split("\n"))

    _sentinel(pod, "debug", "info-period", "200")
    try:
        wait_until(has_seen, f"the sentinel of {pod} knows which server is preferred")
    finally:
        _sentinel(pod, "debug", "info-period", "10000")


def _sentinel(pod: str, *command: str) -> str:
    return _redis_cli(pod, "-p", "26379", "--raw", "sentinel", *command)


def _offset(pod: str) -> int:
    """How much of the stream of writes a server has."""
    fields = dict(line.split(":", 1) for line in _redis_cli(pod, "info", "replication").split() if ":" in line)
    return int(fields["master_repl_offset"])


_CONTENTS = {"postgresql": _postgresql_contents, "redis": _redis_contents}
_MOVE = {"postgresql": _promote_postgresql, "redis": _promote_redis}
