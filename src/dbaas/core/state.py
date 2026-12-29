"""Who the primary is, and how a database is doing."""

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from dbaas.core.model import Database, Manifest, Pod, Role

_PATIENCE = timedelta(seconds=10)


class Phase(StrEnum):
    CREATING = "Creating"
    READY = "Ready"
    # Works, and the next loss would stop it.
    DEGRADED = "Degraded"
    # Confirms no writes.
    UNAVAILABLE = "Unavailable"


def majority(votes: Sequence[str | None]) -> str | None:
    """What more than half of the voters name. A voter that does not answer still counts as one."""
    named = Counter(vote for vote in votes if vote is not None)
    return next((each for each, count in named.items() if count > len(votes) / 2), None)


def role_changes(pods: Sequence[Pod], primary: str) -> list[tuple[Pod, Role]]:
    """The old primary comes first, so that the customer's address never leads to two of them."""
    wanted = [(pod, Role.PRIMARY if pod.name == primary else Role.REPLICA) for pod in pods]
    return sorted(
        ((pod, role) for pod, role in wanted if pod.role is not role), key=lambda change: change[1] is Role.PRIMARY
    )


def was_created(status: Mapping[str, Any]) -> bool:
    """Whether the database has worked before, by the status it has now."""
    return status.get("phase") not in (None, Phase.CREATING)


def judge(
    database: Database, pods: Sequence[Pod], before: Mapping[str, Any], now: datetime, unfinished: str = ""
) -> Manifest:
    """The new status of a database, from its pods, from the status it had `before`, and from what is still going on."""
    ready = [pod for pod in pods if pod.ready and pod.role and not pod.lost]
    primary = next((pod.name for pod in ready if pod.role is Role.PRIMARY), None)
    phase = _phase(database, ready=len(ready), has_primary=primary is not None, created=was_created(before))
    if phase is Phase.READY and unfinished:
        phase = Phase.DEGRADED if was_created(before) else Phase.CREATING
    message = _message(database, pods, now, ready=len(ready), has_primary=primary is not None)
    if unfinished:
        message = f"{message}; {unfinished}"
    status = {
        "observedGeneration": database.generation,
        "phase": phase.value,
        "message": message,
        "address": database.address,
        "secret": database.secret,
        "conditions": [_ready_condition(phase, message, before, now)],
    }
    return status | ({"primary": primary} if primary else {})


def _phase(database: Database, *, ready: int, has_primary: bool, created: bool) -> Phase:
    if has_primary and ready == database.servers:
        return Phase.READY
    if not created:
        return Phase.CREATING
    return Phase.DEGRADED if has_primary and ready >= database.confirming_servers else Phase.UNAVAILABLE


def _message(database: Database, pods: Sequence[Pod], now: datetime, *, ready: int, has_primary: bool) -> str:
    parts = [f"{ready} of {database.servers} servers ready"]
    if ready and not has_primary:
        parts.append("no primary")
    parts += [f"{pod.name} does not follow the primary" for pod in pods if pod.lost]
    parts += [f"{pod.name}: {pod.failure}" for pod in pods if pod.failure and not pod.ready]
    # For a moment every new pod has no place.
    homeless = {pod.unscheduled for pod in pods if pod.unscheduled and now - pod.unscheduled.since > _PATIENCE}
    parts += sorted(f"no place for a server: {each.reason}" for each in homeless)
    return "; ".join(parts)


def _ready_condition(phase: Phase, message: str, before: Mapping[str, Any], now: datetime) -> Manifest:
    """What "kubectl wait --for=condition=Ready" looks at: whether the customer can work."""
    works = "True" if phase in (Phase.READY, Phase.DEGRADED) else "False"
    old: Mapping[str, str] = next((each for each in before.get("conditions", []) if each["type"] == "Ready"), {})
    since = old["lastTransitionTime"] if old.get("status") == works else now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "type": "Ready",
        "status": works,
        "reason": phase.value,
        "message": message,
        "lastTransitionTime": since,
    }
