"""After all servers are lost, with their disks: new ones, and on them all that the second site has.

First a copy tells Kubernetes what there was. Then everything is installed as on the first day, and each database is
ordered again. A file says how far this got, so it can be stopped anywhere and called again.
"""

import asyncio
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from dbaas.core.model import Manifest
from dbaas.disaster_recovery import Failure, bring_back_all, orders_in
from dbaas.kubernetes import with_token
from dbaas_lab import customers, second_site, servers, snapshots
from dbaas_lab.install import admit_customers, check_computer, install, step
from dbaas_lab.shell import LabError, keep, run, wait_until

_FIRST, *_OTHERS = servers.NAMES


@dataclass(frozen=True)
class Plan:
    snapshot: str
    # What was ordered when the copy was made. None until Kubernetes knows it again.
    lost: list[Manifest] | None = None


def unfinished() -> Plan | None:
    """What a rebuild that was stopped has still to do."""
    return Plan(**json.loads(_file().read_text())) if _file().exists() else None


def refuse_while_unfinished() -> None:
    """For all who would take a half of the lab for the whole."""
    if unfinished():
        raise LabError("not all databases are back yet, and make rebuild goes on with that")


def refuse_if_due() -> None:
    """For whoever wants to start new servers. They would know nothing, and soon every copy would say so."""
    refuse_while_unfinished()
    if servers.exist() or not second_site.exists():
        return
    second_site.start()
    copies = snapshots.found()
    if copies:
        raise LabError(
            f"all servers are gone, and the second site has what Kubernetes knew at {copies[0].at:%H:%M UTC on %d %B}: "
            "make rebuild brings everything back, and make purge deletes it"
        )


def rebuild(wanted: str | None = None) -> None:
    """From the newest copy, if none is named."""
    step("computer", check_computer)
    plan = _plan(wanted)
    print(f"{'copy':<12}{plan.snapshot}", flush=True)
    install(lambda: _start_with(plan.snapshot) if plan.lost is None else servers.start())
    failures = step("databases", _bring_back)
    admit_customers()
    # One that was made on the way may lack a database that was just about to be ordered again.
    step("a new copy", snapshots.make)
    if all(each.is_final for each in failures):
        _file().unlink()
    if failures:
        raise LabError(_in_words(failures))


def _plan(wanted: str | None) -> Plan:
    plan = unfinished()
    if servers.exist():
        if plan is None:
            raise LabError("there are servers with disks, and they know more than any copy: make up")
        if plan.lost is not None:
            if wanted not in {None, plan.snapshot}:
                raise LabError(f"Kubernetes is back already, with {plan.snapshot}")
            return plan
    if not servers.token().exists():
        raise LabError(f"without {servers.token()} nobody can read what Kubernetes knew")
    second_site.prepare([*customers.CUSTOMERS, second_site.PLATFORM])
    second_site.start()
    names = [each.name for each in snapshots.found()]
    if not names:
        raise LabError("the second site has no copy of what Kubernetes knew")
    # If the servers are lost once more, there may be newer copies, and they may know only half of the databases.
    name = wanted or (plan.snapshot if plan else names[0])
    if name not in names:
        raise LabError(f"the second site has no copy {name}; the newest ones are {', '.join(names[:5])}")
    return _keep(Plan(name))


def _start_with(snapshot: str) -> None:
    # What a rebuild has left that was stopped before Kubernetes was back.
    servers.lose()
    try:
        snapshots.load(snapshot)
    except LabError as error:
        raise LabError(f"{error}\n{_advice(snapshot)}") from error
    run(["docker", "compose", "up", "--detach", _FIRST])
    wait_until(lambda: _FIRST in servers.ready(), f"{_FIRST} has read the copy", 120)
    # Whoever held a lock when the copy was made is gone, and others would wait up to 45 seconds for a sign of life.
    servers.kubectl("delete", "lease", "--all", "--all-namespaces")
    # They were members with other disks and other passwords. Without this they are turned away as strangers.
    servers.kubectl("delete", "node", "--ignore-not-found", *_OTHERS)
    passwords = [f"{name}.node-password.k3s" for name in _OTHERS]
    servers.kubectl("delete", "secret", "--namespace=kube-system", "--ignore-not-found", *passwords)
    servers.start()
    _keep(Plan(snapshot, orders_in(servers.read("databases", "--all-namespaces")["items"])))


def _advice(unreadable: str) -> str:
    names = [each.name for each in snapshots.found()]
    older = names[names.index(unreadable) + 1 :]
    if not older:
        return "the second site has no copy that is older"
    return f"if {unreadable} is damaged, the one before it knows almost as much: make rebuild FROM={older[0]}"


def _bring_back() -> list[Failure]:
    plan = unfinished()
    if plan is None or plan.lost is None:
        raise LabError("nobody has written down which databases there were")
    lost = plan.lost
    token = servers.kubectl("create", "token", "disaster-recovery", "--namespace=dbaas-system", "--duration=1h")
    addresses = [f"https://{servers.address(name)}:6443" for name in servers.NAMES]

    async def bring_back() -> list[Failure]:
        async with with_token(addresses, servers.authority(), token.strip()) as api:
            return await bring_back_all(api, lost, print)

    return asyncio.run(bring_back())


def _in_words(failures: Sequence[Failure]) -> str:
    lines = [f"  {each.database}: {each.reason}" for each in failures]
    advice = "" if all(each.is_final for each in failures) else "\nmake rebuild tries again"
    return "\n".join(["these databases are not back, or not with everything:", *lines]) + advice


def _keep(plan: Plan) -> Plan:
    keep(_file(), json.dumps(asdict(plan), indent=2) + "\n")
    return plan


def _file() -> Path:
    return servers.state() / "rebuild.json"
