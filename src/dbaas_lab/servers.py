"""The three servers: containers that stand in for computers, each with its own disk, address and Kubernetes."""

import fcntl
import json
import secrets
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from dbaas_lab.shell import ROOT, LabError, keep, run

NAMES = ("server1", "server2", "server3")
STATE = ROOT / ".lab"


def address(server: str) -> str:
    """compose.yaml says the same, and a test compares them."""
    return f"10.79.0.{11 + NAMES.index(server)}"


def container(server: str) -> str:
    return f"dbaas-{server}"


def running() -> list[str]:
    names = run(["docker", "ps", "--filter", "status=running", "--format", "{{.Names}}"]).split()
    return [server for server in NAMES if container(server) in names]


def started() -> dict[str, str]:
    """When each of them was switched on the last time."""
    times = run(["docker", "inspect", "--format={{.State.StartedAt}}", *map(container, NAMES)]).split()
    return dict(zip(NAMES, times, strict=True))


def exist() -> bool:
    """Whether there is one at all, on or off."""
    return bool(_volumes())


def _volumes() -> list[str]:
    return run(["docker", "volume", "ls", "--quiet", "--filter", "name=^dbaas-platform_server[123]"]).split()


def on(server: str, *command: str, stdin: str | None = None, timeout_s: float = 60) -> str:
    return run(["docker", "exec", "-i", container(server), *command], stdin=stdin, timeout_s=timeout_s)


def with_disks_of(server: str, *command: str) -> str:
    """The same as `on` for a server that is off."""
    name = container(server)
    image = run(["docker", "inspect", "--format={{.Config.Image}}", name]).strip()
    beside = ("--rm", "--network=none", f"--volumes-from={name}:ro", f"--entrypoint={command[0]}")
    return run(["docker", "run", *beside, image, *command[1:]])


def kubectl(*arguments: str, stdin: str | None = None, timeout_s: float = 60, via: str | None = None) -> str:
    """Asks the Kubernetes on one server; without `via` it is the first that runs."""
    server = via or next(iter(running()), None)
    if server is None:
        raise LabError("the servers are off: make up")
    return on(server, "kubectl", *arguments, stdin=stdin, timeout_s=timeout_s)


def read(*arguments: str, via: str | None = None) -> Any:
    return json.loads(kubectl("get", *arguments, "--output=json", via=via))


def apply(manifest: Mapping[str, Any]) -> None:
    kubectl("apply", "--server-side", "--filename=-", stdin=json.dumps(manifest))


def authority() -> str:
    """The certificate of the one who signs for Kubernetes."""
    return on(running()[0], "cat", "/var/lib/rancher/k3s/server/tls/server-ca.crt")


def ready() -> list[str]:
    """The servers that Kubernetes counts on."""
    return [
        node["metadata"]["name"]
        for node in read("nodes")["items"]
        if any(each["type"] == "Ready" and each["status"] == "True" for each in node["status"]["conditions"])
    ]


def start(timeout_s: float = 240) -> None:
    """Starts whatever is off, the second site included, and waits for all three servers."""
    make_token()
    # A drill that was killed leaves one like this, and Docker does not start what is not off.
    for paused in run(["docker", "compose", "ps", "--status=paused", "--format={{.Name}}"]).split():
        run(["docker", "unpause", paused])
    # The first time this gets two images, and the store's has 300 MB.
    run(["docker", "compose", "up", "--detach"], timeout_s=600)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            missing = sorted(set(NAMES) - set(ready()))
        except LabError as error:
            # Before two of them have found each other, Kubernetes answers nothing.
            reason = str(error)
        else:
            if not missing:
                return
            reason = f"not ready: {', '.join(missing)}"
        time.sleep(1)
    raise LabError(
        f"the servers did not get ready within {timeout_s:.0f} s; {reason}; docker logs dbaas-server1 has more, "
        "and make stop before make up starts all of them anew"
    )


def stop() -> None:
    run(["docker", "compose", "stop", "--timeout", "30"], timeout_s=120)


def lose() -> None:
    """Deletes the servers with their disks. The second site stays."""
    for name in NAMES:
        labels = ("com.docker.compose.project=dbaas-platform", f"com.docker.compose.service={name}")
        filters = [f"--filter=label={label}" for label in labels]
        containers = run(["docker", "ps", "--all", "--quiet", *filters]).split()
        if containers:
            run(["docker", "rm", "--force", *containers])
    volumes = _volumes()
    if volumes:
        run(["docker", "volume", "rm", *volumes])


def purge() -> None:
    """Deletes everything, the second site included."""
    run(["docker", "compose", "down", "--volumes", "--remove-orphans", "--timeout", "5"], timeout_s=120)


def make_token() -> None:
    """What a server has to know to join the cluster."""
    if not token().exists():
        keep(token(), secrets.token_hex(32))


def token() -> Path:
    return state() / "cluster-token"


@contextmanager
def alone() -> Iterator[None]:
    """For whoever builds the lab, breaks it or deletes it. Two at once would each undo what the other one does."""
    with (state() / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LabError("make up, drill, measure, rebuild or purge is still running") from error
        yield


def state() -> Path:
    """The folder with the lab's keys. Nobody else on this computer may look into it."""
    STATE.mkdir(mode=0o700, exist_ok=True)
    return STATE
