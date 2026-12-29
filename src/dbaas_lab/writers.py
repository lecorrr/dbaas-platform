"""Customers' programs that write all the time, each on a server of our choice."""

import json
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from dbaas_lab import customers, servers
from dbaas_lab.customers import SHOP
from dbaas_lab.shell import LabError
from dbaas_lab.verdict import Note

# The databases of the drills, by engine.
DATABASES = {"postgresql": "orders", "redis": "carts"}


@dataclass(frozen=True)
class Writer:
    engine: str
    server: str
    # The drill. A server keeps the logs of deleted pods for a while, and those of the last drill are not evidence now.
    run: str

    @property
    def pod(self) -> str:
        return f"writer-{self.engine}-{self.server}-{self.run}"


def start(writers: Sequence[Writer]) -> None:
    # A drill that was killed has left its own behind.
    stop()
    pods = {"apiVersion": "v1", "kind": "List", "items": [_pod(writer) for writer in writers]}
    servers.kubectl("apply", "--server-side", "-f", "-", stdin=json.dumps(pods))
    servers.kubectl("wait", "pod", "--for=condition=Ready", "--timeout=60s", f"--namespace={SHOP}", "-l=app=writer")


def stop() -> None:
    servers.kubectl("delete", "pod", f"--namespace={SHOP}", "-l=app=writer", "--grace-period=1")


def notes(writers: Sequence[Writer]) -> dict[str, list[Note]]:
    """What the writers have noted until now, by engine. Those on a server that is off are left out."""
    running = servers.running()
    present = [writer for writer in writers if writer.server in running]
    with ThreadPoolExecutor() as pool:
        logs = list(pool.map(_log, present))
    noted: dict[str, list[Note]] = {engine: [] for engine in DATABASES}
    for writer, log in zip(present, logs, strict=True):
        noted[writer.engine] += parse_log(log)
    return noted


def parse_log(log: str) -> list[Note]:
    """The files that Kubernetes keeps of a pod's output: before each line a time, a stream and a flag."""
    noted, errors = [], []
    for line in log.splitlines():
        match line.split(" ", 3):
            case [_, "stdout", _, text] if text.endswith("}"):
                entry = json.loads(text)
                noted.append(Note(entry["key"], entry["answer"], entry["at"]))
            case [_, "stderr", _, text]:
                errors.append(text)
            case _:
                # The end of a file, or half a line, because its server lost power just then.
                pass
    if errors:
        raise LabError(f"a customer's program has crashed, so its notes are not complete: {errors[-1]}")
    return noted


def _log(writer: Writer) -> str:
    """Read on the server itself, because Kubernetes there may be cut off from the others.

    There is one file for each start of the program. The first may end with half a line.
    """
    files = f"/var/log/pods/{SHOP}_{writer.pod}_*/program/*.log"
    return servers.on(writer.server, "sh", "-c", f'for file in {files}; do cat "$file"; echo; done')


def _pod(writer: Writer) -> dict[str, Any]:
    pod = customers.program(SHOP, writer.pod, ["-m", "dbaas_lab.customer", writer.engine, writer.run])
    pod["metadata"]["labels"] = {"app": "writer"}
    pod["spec"]["nodeSelector"] = {"kubernetes.io/hostname": writer.server}
    secret = {"name": f"{DATABASES[writer.engine]}-app", "key": "uri"}
    pod["spec"]["containers"][0]["env"] = [{"name": "URI", "valueFrom": {"secretKeyRef": secret}}]
    return pod
