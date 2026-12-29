"""What the first server of a PostgreSQL begins with, in the words of CloudNativePG."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from dbaas.core import check, postgres
from dbaas.core.archive import Archive, NotRestorableError, Range, range_with
from dbaas.core.model import Database, Manifest
from dbaas.core.postgres import BACKUP_PLUGIN, STORE_FOR_RESTORES
from dbaas.core.postgres_log import BaseBackup, is_in

_ORIGIN = "origin"
_PARTS = ("bootstrap", "externalClusters")
# By its number, PostgreSQL would insist on the history of a timeline. That is one file, written when a new primary
# begins, and the second site drops it after nine days, however long that primary lives. Without it "latest" ends in the
# timeline of the base backup. A later one leads through there, and has everything that was confirmed.
_TIMELINE = {"targetTLI": "latest"}


def beginning(archive: Archive, base_backups: Sequence[BaseBackup], moment: datetime | None) -> Manifest:
    """Everything until the end of this second. Without one it is everything that has arrived."""
    return _recovery(archive, _target(range_with(archive, moment), base_backups, moment))


def _recovery(archive: Archive, target: Manifest) -> Manifest:
    recovery = {"source": _ORIGIN, "database": "app", "owner": "app", "recoveryTarget": target}
    parameters = {"barmanObjectName": STORE_FOR_RESTORES, "serverName": archive.name}
    return {
        "bootstrap": {"recovery": recovery},
        "externalClusters": [{"name": _ORIGIN, "plugin": {"name": BACKUP_PLUGIN, "parameters": parameters}}],
    }


def beginning_of(cluster: Mapping[str, Any]) -> Manifest:
    """What it was, when the archive may be gone by now."""
    return {part: cluster["spec"][part] for part in _PARTS if part in cluster["spec"]}


def _target(span: Range, base_backups: Sequence[BaseBackup], moment: datetime | None) -> Manifest:
    """Where PostgreSQL begins, and where it stops. It has to find something behind that place, or it takes it for a
    mistake.
    """
    is_after_the_mark = moment is None or (span.marked is not None and moment >= span.marked)
    # With one that was made after the mark, PostgreSQL would have gone past it already.
    end = (span.marked if is_after_the_mark else moment) or span.last
    useful = [(each.first, each.id) for each in base_backups if each.first and is_in(span, each, end)]
    if not useful:
        raise NotRestorableError(f"the base backup for {moment or end:%Y-%m-%dT%H:%M:%SZ} is gone")
    # By its name. Otherwise it would be the newest one at the second site, even if it was taken out as a bad one.
    _, newest = max(useful)
    target = {"backupID": newest, **_TIMELINE}
    if moment is None:
        return target
    if is_after_the_mark:
        # Nobody has written since, and so there is nothing with a later time.
        return target | {"targetLSN": span.lsn}
    return target | {"targetTime": f"{moment.astimezone(UTC):%Y-%m-%d %H:%M:%S}.999999+00"}


def scratch_database(archive: Archive) -> Database:
    """The one that a check makes and throws away."""
    return Database(
        customer=archive.customer,
        name=check.scratch_metadata(archive)["name"],
        uid=archive.uid,
        generation=0,
        engine=archive.engine,
        version=archive.version,
        plan=archive.plan,
        highly_available=False,
    )


def scratch(archive: Archive, begins_with: BaseBackup, until: BaseBackup) -> Manifest:
    """It has all that there was when the second base backup was complete."""
    metadata = check.scratch_metadata(archive)
    target = {"backupID": begins_with.id, **_TIMELINE, "targetLSN": until.end}
    spec = postgres.cluster(scratch_database(archive), _recovery(archive, target))["spec"]
    # What it writes itself goes nowhere.
    del spec["plugins"]
    spec |= {"inheritedMetadata": {"labels": metadata["labels"]}, "priorityClassName": check.PRIORITY_CLASS}
    (role,) = spec["managed"]["roles"]
    # Here the platform may read everything, and only here.
    role |= {"inRoles": [*role["inRoles"], "pg_read_all_data"], "bypassrls": True}
    return {"apiVersion": postgres.CLUSTER_API_VERSION, "kind": "Cluster", "metadata": metadata, "spec": spec}


def scratch_secret(archive: Archive, cluster: Mapping[str, Any], password: str) -> Manifest:
    """It goes together with this cluster."""
    secret = postgres.platform_secret(scratch_database(archive), password)
    names = {"apiVersion": cluster["apiVersion"], "kind": cluster["kind"], "name": cluster["metadata"]["name"]}
    owner = names | {"uid": cluster["metadata"]["uid"], "blockOwnerDeletion": True}
    metadata = {"namespace": archive.customer, "name": secret["metadata"]["name"], "ownerReferences": [owner]}
    return secret | {"metadata": metadata}
