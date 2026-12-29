"""What the first server of a PostgreSQL begins with, in the words of CloudNativePG."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from dbaas.core.archive import Archive, NotRestorableError, Range, range_with
from dbaas.core.model import Manifest
from dbaas.core.postgres import BACKUP_PLUGIN, STORE_FOR_RESTORES
from dbaas.core.postgres_log import BaseBackup, timeline_of

_ORIGIN = "origin"
_PARTS = ("bootstrap", "externalClusters")


def beginning(archive: Archive, base_backups: Sequence[BaseBackup], moment: datetime | None) -> Manifest:
    """Everything until the end of this second. Without one it is everything that has arrived."""
    span = range_with(archive, moment)
    recovery: Manifest = {"source": _ORIGIN, "database": "app", "owner": "app"}
    if moment is not None:
        recovery["recoveryTarget"] = _target(span, base_backups, moment)
    parameters = {"barmanObjectName": STORE_FOR_RESTORES, "serverName": archive.name}
    return {
        "bootstrap": {"recovery": recovery},
        "externalClusters": [{"name": _ORIGIN, "plugin": {"name": BACKUP_PLUGIN, "parameters": parameters}}],
    }


def beginning_of(cluster: Mapping[str, Any]) -> Manifest:
    """What it was, when the archive may be gone by now."""
    return {part: cluster["spec"][part] for part in _PARTS if part in cluster["spec"]}


def _target(span: Range, base_backups: Sequence[BaseBackup], moment: datetime) -> Manifest:
    """Where PostgreSQL stops. It has to find something behind the target there, or it takes that for a mistake."""
    is_after_the_mark = span.marked is not None and moment >= span.marked
    # With one that was made after the mark, PostgreSQL would have gone past it already.
    latest = span.marked if span.marked is not None and is_after_the_mark else moment
    useful = [
        (each.first, each.id)
        for each in base_backups
        if each.first and each.first <= latest and timeline_of(each.file) == span.timeline
    ]
    if not useful:
        raise NotRestorableError(f"the base backup for {moment:%Y-%m-%dT%H:%M:%SZ} is gone")
    _, newest = max(useful)
    target = {"backupID": newest, "targetTLI": str(span.timeline)}
    if is_after_the_mark:
        # Nobody has written since, and so there is nothing with a later time.
        return target | {"targetLSN": span.lsn}
    return target | {"targetTime": f"{moment.astimezone(UTC):%Y-%m-%d %H:%M:%S}.999999+00"}
