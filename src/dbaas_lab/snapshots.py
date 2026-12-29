"""Copies of all that Kubernetes knows. Without one, nobody could say afterwards whose backups those are.

K3s makes them itself, every five minutes on another server, and sends them to the second site.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from botocore.exceptions import BotoCoreError, ClientError

from dbaas_lab import second_site, servers
from dbaas_lab.second_site import PLATFORM
from dbaas_lab.shell import LabError, run

FOLDER = "etcd"
_NAME = re.compile(rf"{FOLDER}/([\w-]+-(\d+)\.zip)")
# While one server is off there is a gap of ten minutes.
_LATE_AFTER = timedelta(minutes=11)


@dataclass(frozen=True)
class Snapshot:
    at: datetime
    name: str


def prepare() -> None:
    """Tells K3s where they go. It never deletes one there. It could not, and they go by themselves like the backups."""
    account = second_site.credentials(PLATFORM)
    settings = {
        "endpoint": f"{second_site.ADDRESS}:{second_site.PORT}",
        "endpoint-ca": account["ca.crt"],
        "access-key": account["id"],
        "secret-key": account["secret"],
        "bucket": PLATFORM,
        "folder": FOLDER,
        "retention": "0",
        # While it waits for a second site that hangs, a server makes no other copy.
        "timeout": "20s",
    }
    metadata = {"namespace": "kube-system", "name": "snapshots"}
    data = {f"etcd-s3-{name}": value for name, value in settings.items()}
    servers.apply({"apiVersion": "v1", "kind": "Secret", "metadata": metadata, "stringData": data})


def make() -> str:
    """One more, now. Returns its name."""
    before = found()
    servers.on(servers.running()[0], "k3s", "etcd-snapshot", "save")
    newest = next(iter(found()), None)
    # K3s says nothing if it could keep it only on its own disk.
    if newest is None or newest in before:
        raise LabError("the second site has not got a copy of what Kubernetes knows")
    return newest.name


def load(name: str) -> None:
    """Puts one of them on server1, which has to be off and without a disk. What it says about the others is history."""
    account = second_site.credentials(PLATFORM)
    secrets = {
        "K3S_TOKEN": servers.token().read_text(),
        "AWS_ACCESS_KEY_ID": account["id"],
        "AWS_SECRET_ACCESS_KEY": account["secret"],
    }
    # Not from the Secret above, because that is in the copy.
    settings = {
        "cluster-reset-restore-path": name,
        "etcd-s3-endpoint": f"{second_site.ADDRESS}:{second_site.PORT}",
        "etcd-s3-endpoint-ca": "/ca.crt",
        "etcd-s3-bucket": PLATFORM,
        "etcd-s3-folder": FOLDER,
    }
    run(
        [
            *("docker", "compose", "run", "--rm", "--no-deps", "--no-TTY", "--entrypoint=k3s"),
            *(f"--env={each}" for each in secrets),
            f"--volume={second_site.authority()}:/ca.crt:ro",
            *("server1", "server", "--cluster-reset", "--etcd-s3"),
            *(f"--{setting}={value}" for setting, value in settings.items()),
        ],
        secrets=secrets,
        timeout_s=180,
    )


def found() -> list[Snapshot]:
    """At the second site, the newest first."""
    account = second_site.credentials(PLATFORM)
    pages = second_site.connect(account["id"], account["secret"]).get_paginator("list_objects_v2")
    try:
        names = [each["Key"] for page in pages.paginate(Bucket=PLATFORM) for each in page.get("Contents", [])]
    except (BotoCoreError, ClientError) as error:
        raise LabError(f"the second site: {error}") from error
    matches = [_NAME.fullmatch(name) for name in names]
    snapshots = [Snapshot(datetime.fromtimestamp(int(match[2]), UTC), match[1]) for match in matches if match]
    return sorted(snapshots, key=lambda each: each.at, reverse=True)


def in_words(now: datetime) -> str:
    """How much of what Kubernetes knows would be lost with all servers."""
    try:
        snapshots = found()
    except LabError as error:
        return f"unknown; {error}"
    if not snapshots:
        return "none yet"
    age = now - snapshots[0].at
    minutes = int(age.total_seconds() // 60)
    return f"the newest is {minutes} min old" + (", and that is too long ago" if age > _LATE_AFTER else "")
