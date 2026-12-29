"""The pod in which a Redis reads a base, and then the one before it with the log. It is thrown away afterwards."""

from collections.abc import Mapping
from typing import Any

from dbaas.core import check
from dbaas.core.archive import Archive
from dbaas.core.check import Contents
from dbaas.core.model import IMAGES, SECOND_SITE_URL, Manifest
from dbaas.core.redis import NO_RIGHTS, POD, RUN_VOLUME, SECOND_SITE_VOLUME, resources_of_redis


def scratch(archive: Archive, archiver_image: str, script: str) -> Manifest:
    """`src/dbaas_archiver/check.py` fetches the files, and `src/dbaas/check.sh` has Redis read them."""
    settings = {
        "ARCHIVE": archive.name,
        "SESSION": archive.comparable,
        "BUCKET": archive.customer,
        "SECOND_SITE_URL": SECOND_SITE_URL,
    }
    resources = resources_of_redis(archive.plan)
    both = {
        "resources": {"requests": resources, "limits": resources},
        "securityContext": NO_RIGHTS,
        "terminationMessagePolicy": "FallbackToLogsOnError",
    }
    data = {"name": "data", "mountPath": "/data"}
    fetch = both | {
        "name": "fetch",
        "image": archiver_image,
        "command": ["python", "-m", "dbaas_archiver.check"],
        "env": [{"name": name, "value": value} for name, value in settings.items()],
        "volumeMounts": [data, {"name": "second-site", "mountPath": "/second-site"}],
    }
    compare = both | {
        "name": "compare",
        "image": IMAGES[archive.engine, archive.version],
        "command": ["/bin/sh", "-c", script],
        "volumeMounts": [data, {"name": "run", "mountPath": "/run/redis"}],
    }
    # Two times what one Redis has.
    disk = {"name": "data", "emptyDir": {"sizeLimit": f"{2 * archive.plan.disk_gib}Gi"}}
    spec = POD | {
        "restartPolicy": "Never",
        "priorityClassName": check.PRIORITY_CLASS,
        "initContainers": [fetch],
        "containers": [compare],
        "volumes": [disk, RUN_VOLUME, SECOND_SITE_VOLUME],
    }
    return {"apiVersion": "v1", "kind": "Pod", "metadata": check.scratch_metadata(archive), "spec": spec}


def contents_in(pod: Mapping[str, Any]) -> tuple[Contents, Contents]:
    """What the script has written down: of the base by itself, and of the one before it with the log."""
    (container,) = pod["status"]["containerStatuses"]
    found = {}
    for line in container["state"]["terminated"]["message"].splitlines():
        folder, keys, checksum = line.split()
        found[folder] = {"keys": (int(keys), checksum)}
    return found["by-itself"], found["with-the-log"]
