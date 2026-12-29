"""Builds the lab, or brings an existing one up to date. Can be stopped anywhere and run again."""

from dbaas.core import redis
from dbaas.core.model import DATABASE_LABEL, Engine, Manifest, parse_database
from dbaas.core.state import was_created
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
    """If the pods of a Redis have to change, the platform replaces one every half a minute."""
    scripts = pod_scripts()

    def are_up_to_date() -> bool:
        ordered = servers.read("databases", "--all-namespaces")["items"]
        # One that has not worked yet may never do, for example because its backup is damaged.
        databases = [parse_database(each) for each in ordered if was_created(each.get("status", {}))]
        of_this_version = {
            (each.customer, each.name): redis.workload(each, [], scripts, archiver_image)[-1]
            for each in databases
            if each.engine is Engine.REDIS
        }
        items = servers.read("statefulsets", "--all-namespaces", f"--selector={DATABASE_LABEL}")["items"]
        found = {(each["metadata"]["namespace"], each["metadata"]["name"]): each for each in items}
        late = [
            "/".join(name)
            for name, each in of_this_version.items()
            if name not in found or not _is_up_to_date(found[name], each)
        ]
        if late:
            raise LabError(", ".join(late))
        return True

    wait_until(are_up_to_date, "all servers of every Redis are of this version", 300)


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
