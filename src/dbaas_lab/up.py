"""Builds the lab, or brings an existing one up to date. Can be stopped anywhere and run again."""

from collections.abc import Mapping
from typing import Any

from dbaas.core.model import DATABASE_LABEL
from dbaas_lab import customers, second_site, servers
from dbaas_lab.install import check_computer, install, step
from dbaas_lab.shell import wait_until


def up() -> None:
    step("computer", check_computer)
    second_site.prepare([*customers.CUSTOMERS, second_site.PLATFORM])
    own = install(servers.start)
    step("databases", lambda: _wait_for_databases(own["archiver"]))
    for customer in customers.CUSTOMERS:
        step(customer, lambda customer=customer: customers.admit(customer))  # type: ignore[misc]


def _wait_for_databases(archiver_image: str) -> None:
    """If the pods of a Redis have to change, the platform replaces one every half a minute."""

    def are_up_to_date() -> bool:
        found = servers.read("statefulsets", "--all-namespaces", f"--selector={DATABASE_LABEL}")["items"]
        return all(_is_up_to_date(each, archiver_image) for each in found)

    wait_until(are_up_to_date, "all servers of every Redis are of this version", 300)


def _is_up_to_date(stateful_set: Mapping[str, Any], archiver_image: str) -> bool:
    spec, status = stateful_set["spec"], stateful_set.get("status", {})
    return (
        archiver_image in {each["image"] for each in spec["template"]["spec"]["containers"]}
        and status.get("observedGeneration") == stateful_set["metadata"]["generation"]
        and spec["replicas"] == status.get("updatedReplicas") == status.get("readyReplicas")
    )
