"""Builds the lab, or brings an existing one up to date. Can be stopped anywhere and run again."""

from collections.abc import Mapping, Sequence

from dbaas.core import redis
from dbaas.core.model import DATABASE_LABEL, Database, Engine, Manifest, parse_database
from dbaas.core.state import Phase, was_created
from dbaas.operator import pod_scripts
from dbaas_lab import customers, rebuild, second_site, servers
from dbaas_lab.install import admit_customers, check_computer, install, step
from dbaas_lab.shell import LabError, wait_until


def up() -> None:
    step("computer", check_computer)
    second_site.prepare([*customers.CUSTOMERS, second_site.PLATFORM])
    rebuild.refuse_if_due()
    own = install(servers.start)
    # Before the wait, because one database that is not well is no reason to keep everybody out.
    admit_customers()
    step("databases", lambda: _wait_for_databases(own["archiver"]))


def _wait_for_databases(archiver_image: str) -> None:
    """Until each one that has worked before works again, with all its servers, and those are of this version."""

    def all_work() -> bool:
        late = _late(_that_have_worked(), archiver_image)
        if late:
            raise LabError("; ".join(late))
        return True

    if _that_have_worked():
        # The platform replaces one server after the other, and looks at first as if there was nothing to do.
        wait_until(all_work, "every database works, with all its servers and in this version", 300, steady_s=5)


def _that_have_worked() -> list[Manifest]:
    """The others may never do, for example because their backup is damaged."""
    ordered = servers.read("databases", "--all-namespaces")["items"]
    return [each for each in ordered if was_created(each.get("status", {}))]


def _late(databases: Sequence[Manifest], archiver_image: str) -> list[str]:
    """Those that are not there yet, and why."""
    started, scripts = servers.started(), pod_scripts()
    from_before = {_database_of(pod) for pod in _parts("pods") if _is_from_before(pod, started)}
    stateful_sets = {_database_of(each): each for each in _parts("statefulsets")}

    def is_of_this_version(database: Database) -> bool:
        if database.engine is Engine.POSTGRESQL:
            # It is not ready while CloudNativePG replaces its servers.
            return True
        found = stateful_sets.get(_name(database))
        return found is not None and _is_up_to_date(found, redis.workload(database, [], scripts, archiver_image)[-1])

    late = []
    for each in databases:
        database, status = parse_database(each), each["status"]
        if _name(database) in from_before:
            late.append(f"{_name(database)}: its servers do not run again yet")
        elif status["phase"] != Phase.READY:
            late.append(f"{_name(database)}: {status['message']}")
        elif not is_of_this_version(database):
            late.append(f"{_name(database)}: not all its servers are of this version")
    return late


def _parts(kind: str) -> list[Manifest]:
    parts: list[Manifest] = servers.read(kind, "--all-namespaces", f"--selector={DATABASE_LABEL}")["items"]
    return parts


def _name(database: Database) -> str:
    return f"{database.customer}/{database.name}"


def _database_of(part: Manifest) -> str:
    return f"{part['metadata']['namespace']}/{part['metadata']['labels'][DATABASE_LABEL]}"


def _is_from_before(pod: Manifest, started: Mapping[str, str]) -> bool:
    """Until a server has looked at its pods, Kubernetes shows them as they were before it was switched off."""
    states = [each["state"].get("running") for each in pod["status"].get("containerStatuses", [])]
    # Both write the time in the same way, but Kubernetes leaves out the parts of a second.
    second = len("2026-12-30T07:00:00")
    return any(each["startedAt"][:second] < started[pod["spec"]["nodeName"]][:second] for each in states if each)


def _is_up_to_date(stateful_set: Manifest, of_this_version: Manifest) -> bool:
    def runs(manifest: Manifest) -> tuple[Manifest, list[str]]:
        template = manifest["spec"]["template"]
        return template["metadata"].get("annotations", {}), [each["image"] for each in template["spec"]["containers"]]

    status = stateful_set.get("status", {})
    return (
        runs(stateful_set) == runs(of_this_version)
        and status.get("observedGeneration") == stateful_set["metadata"]["generation"]
        and stateful_set["spec"]["replicas"] == status.get("updatedReplicas") == status.get("readyReplicas")
    )
