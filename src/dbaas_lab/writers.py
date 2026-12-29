"""Customers' programs that write all the time, each on a server of our choice."""

import json
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from dbaas_lab import customers, servers
from dbaas_lab.customer import CONFIRMED
from dbaas_lab.customers import SHOP
from dbaas_lab.databases import DATABASES
from dbaas_lab.shell import LabError, wait_until
from dbaas_lab.verdict import Note

_STEADY_S = 5.0
_RECOVERY_S = 180.0


@dataclass(frozen=True)
class Writer:
    engine: str
    server: str
    # The drill. A server keeps the logs of deleted pods for a while, and those of the last drill are not evidence now.
    run: str

    @property
    def pod(self) -> str:
        return f"writer-{self.engine}-{self.server}-{self.run}"


def everywhere(run: str) -> list[Writer]:
    """For each database one on every server."""
    return [Writer(engine, server, run) for engine in DATABASES for server in servers.NAMES]


@contextmanager
def at_work(crew: Sequence[Writer]) -> Iterator[None]:
    # A drill that was killed has left its own behind.
    _stop()
    pods = {"apiVersion": "v1", "kind": "List", "items": [_pod(writer) for writer in crew]}
    servers.kubectl("apply", "--server-side", "-f", "-", stdin=json.dumps(pods))
    try:
        servers.kubectl("wait", "pod", "--for=condition=Ready", "--timeout=60s", f"--namespace={SHOP}", "-l=app=writer")
        yield
    finally:
        _stop()


def _stop() -> None:
    if not servers.running():
        # They went with the servers.
        return
    servers.kubectl("delete", "pod", f"--namespace={SHOP}", "-l=app=writer", "--grace-period=1")


def notes(crew: Sequence[Writer]) -> dict[str, list[Note]]:
    """What the writers have noted until now, by engine. Those on a server that is off are left out."""
    running = servers.running()
    return _read([writer for writer in crew if writer.server in running], servers.on)


def last_notes(crew: Sequence[Writer]) -> dict[str, list[Note]]:
    """The same after all servers are off, from their disks."""
    return _read(crew, servers.with_disks_of)


def _read(crew: Sequence[Writer], on: Callable[..., str]) -> dict[str, list[Note]]:
    with ThreadPoolExecutor() as pool:
        logs = list(pool.map(lambda writer: _log(writer, on), crew))
    noted: dict[str, list[Note]] = {engine: [] for engine in DATABASES}
    for writer, log in zip(crew, logs, strict=True):
        noted[writer.engine] += parse_log(log)
    return noted


def wait_until_steady(crew: Sequence[Writer], since: float) -> None:
    """Until both databases have confirmed writes for five seconds without a pause, and all of that after `since`."""

    def steady() -> bool:
        now = time.time()
        if now - since < _STEADY_S:
            return False
        noted = notes(crew)
        return all(_is_steady(noted[engine], now) for engine in DATABASES)

    wait_until(steady, "customers write to both databases", _RECOVERY_S)


def _is_steady(noted: Sequence[Note], now: float) -> bool:
    start = now - _STEADY_S
    times = [start, *sorted(note.at for note in noted if note.answer == CONFIRMED and note.at > start), now]
    return max(later - earlier for earlier, later in pairwise(times)) < 1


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


def _log(writer: Writer, on: Callable[..., str]) -> str:
    """Read on the server itself, because Kubernetes there may be cut off from the others.

    There is one file for each start of the program. The first may end with half a line.
    """
    files = f"/var/log/pods/{SHOP}_{writer.pod}_*/program/*.log"
    return on(writer.server, "sh", "-c", f'for file in {files}; do cat "$file"; echo; done')


def _pod(writer: Writer) -> dict[str, Any]:
    pod = customers.program(SHOP, writer.pod, ["-m", "dbaas_lab.customer", writer.engine, writer.run])
    pod["metadata"]["labels"] = {"app": "writer"}
    pod["spec"]["nodeSelector"] = {"kubernetes.io/hostname": writer.server}
    secret = {"name": f"{DATABASES[writer.engine]}-app", "key": "uri"}
    pod["spec"]["containers"][0]["env"] = [{"name": "URI", "valueFrom": {"secretKeyRef": secret}}]
    return pod
