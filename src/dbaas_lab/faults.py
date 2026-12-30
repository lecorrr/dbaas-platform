"""Breaks something while customers write, and counts afterwards what is missing."""

import json
import secrets
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from dbaas.core.model import DATABASE_LABEL
from dbaas_lab import databases, roles, second_site, servers, writers
from dbaas_lab.customers import SHOP
from dbaas_lab.databases import DATABASES
from dbaas_lab.shell import LabError, run, wait_until
from dbaas_lab.verdict import Verdict, verdict
from dbaas_lab.writers import Writer

# Where a server keeps the disks of its databases, each in a folder of its own.
_DISKS = "/var/lib/rancher/k3s/storage"


@dataclass(frozen=True)
class Fault:
    text: str
    # Each gets the name of the server that it is about.
    break_it: Callable[[str], None]
    repair_it: Callable[[str], None] = lambda _: None
    # Whether customers can write again before anybody repairs anything.
    heals_itself: bool = True
    writers_on_that_server: bool = True

    def carry_out(self, say: Callable[[str], None]) -> dict[str, Verdict]:
        victim = roles.leader_of_kubernetes()
        roles.move_leader_of_cloudnative_pg(victim)
        say(f"whoever has to notice the loss of a server is on {victim}")
        for engine, database in DATABASES.items():
            roles.move_primary(engine, database, victim)
        databases.wait_until_whole()
        say("and so are both primaries")
        this_run = secrets.token_hex(4)
        crew = [each for each in writers.everywhere(this_run) if each.server != victim or self.writers_on_that_server]
        with writers.at_work(crew):
            writers.wait_until_steady(crew, since=time.time())
            say(f"{len(crew)} customers write")
            _check_primaries(victim)
            self._break_and_repair(victim, crew, say)
            databases.wait_until_whole()
            say("all servers of both databases work")
            writers.wait_until_steady(crew, since=time.time())
            noted = writers.notes(crew)
        return {
            engine: verdict(noted[engine], databases.contents(engine, name, this_run))
            for engine, name in DATABASES.items()
        }

    def _break_and_repair(self, victim: str, crew: Sequence[Writer], say: Callable[[str], None]) -> None:
        try:
            self.break_it(victim)
            say("broken")
            if self.heals_itself:
                writers.wait_until_steady(crew, since=time.time())
                say("customers can write again")
        finally:
            # Also after Ctrl+C. Otherwise a server stays cut off, and nobody remembers why.
            self.repair_it(victim)
        if not self.heals_itself:
            # Until the operators are back, a database is still said to be as it was before.
            writers.wait_until_steady(crew, since=time.time())
            say("customers can write again")


def _check_primaries(victim: str) -> None:
    """One may have moved by itself meanwhile, because something else is wrong. Then a drill would prove nothing."""
    for database in DATABASES.values():
        pod = roles.primary(database)
        if roles.servers_of(database).get(pod) != victim:
            raise LabError(f"nothing was broken: the primary of {database} has left {victim} before that")


def _next(server: str) -> str:
    return servers.NAMES[(servers.NAMES.index(server) + 1) % len(servers.NAMES)]


def _switch_over(victim: str) -> None:
    """Both databases at once."""
    with ThreadPoolExecutor() as pool:
        list(pool.map(lambda engine: roles.move_primary(engine, DATABASES[engine], _next(victim)), DATABASES))


def _switch_over_without_second_site(victim: str) -> None:
    """At the same moment. Two seconds later nobody is led there any more, and nothing is difficult."""
    second_site.hang()
    _switch_over(victim)
    # The former primary of PostgreSQL has log that nobody takes. It has to come back all the same.
    wait_until(lambda: not databases.are_whole(), "something is missing", 10)
    databases.wait_until_whole()


def _kill_primaries(victim: str) -> None:
    """Nobody can prepare for this signal: it is how a process ends when memory runs out."""
    servers.on(victim, "kill", "-KILL", *_main_processes(victim))


def _load_much(victim: str) -> None:
    """More within ten seconds than a primary keeps of its log for its replicas."""
    rows = (
        "SELECT n, md5(n::text) || md5((n + 1)::text) || md5((n + 2)::text) AS text FROM generate_series(1, 1500000) n"
    )
    load = (_UNLOAD, f"CREATE TABLE much AS {rows}", "CREATE INDEX ON much (text)")
    roles.psql(roles.primary("orders"), *load)
    _kill_primaries(victim)


def _unload(_: str) -> None:
    wait_until(lambda: roles.psql(roles.primary("orders"), _UNLOAD) == "", "what this drill has loaded is gone")


_UNLOAD = "DROP TABLE IF EXISTS much"


def _stop_primaries(victim: str) -> None:
    """They are there, their connections are open, and they answer nobody."""
    postgres, redis = _main_processes(victim)
    # From outside a signal can stop the first process of a container, and from inside all the others at once.
    # PostgreSQL has one for each customer. Redis has no others.
    servers.on(victim, "kill", "-STOP", postgres, redis)
    servers.on(victim, "nsenter", "-t", postgres, "-p", "kill", "-STOP", "-1")


def _wake_primaries(victim: str) -> None:
    """Those that Kubernetes has not ended meanwhile. They still think that they are the primary."""
    stopped = "grep -l '^State:.T' /proc/[0-9]*/status | cut -d / -f 3"
    servers.on(victim, "sh", "-c", f"{stopped} | xargs -r kill -CONT")


def _main_processes(victim: str) -> list[str]:
    """Of PostgreSQL and of Redis."""
    return [
        _main_process(victim, roles.primary("orders"), "postgres"),
        _main_process(victim, roles.primary("carts"), "redis"),
    ]


def _main_process(victim: str, pod: str, container: str) -> str:
    label = f"io.kubernetes.pod.name={pod}"
    identifier = servers.on(victim, "crictl", "ps", "--quiet", "--label", label, "--name", f"^{container}$").strip()
    return str(json.loads(servers.on(victim, "crictl", "inspect", identifier))["info"]["pid"])


def _lose_disks(victim: str) -> None:
    """The files of both primaries are gone, and then the processes that had them open."""
    # Sentinel's memory was on that disk, too.
    processes = [*_main_processes(victim), _main_process(victim, roles.primary("carts"), "sentinel")]
    for claim in (roles.primary("orders"), f"data-{roles.primary('carts')}"):
        servers.on(victim, "sh", "-c", f"find {_DISKS}/*_{SHOP}_{claim} -mindepth 1 -delete")
    # Once a minute PostgreSQL looks whether its lock file is there, and ends by itself if not.
    end = "kill -KILL $process || [ ! -e /proc/$process ] || exit 1"
    servers.on(victim, "sh", "-c", f"for process in {' '.join(processes)}; do {end}; done")


def _give_up_disk(victim: str) -> None:
    """A Redis with an empty disk copies everything from the others.

    CloudNativePG does not do that by itself: an empty disk may be a mistake, and somebody has to say that it is lost.
    """
    selector = (f"-l={DATABASE_LABEL}={DATABASES['postgresql']}", f"--field-selector=spec.nodeName={victim}")
    for pod in servers.read("pods", f"--namespace={SHOP}", *selector)["items"]:
        name = pod["metadata"]["name"]
        servers.kubectl("delete", f"pvc/{name}", f"pod/{name}", f"--namespace={SHOP}", "--wait=false")


def _cut_power(*victims: str) -> None:
    run(["docker", "kill", *map(servers.container, victims)])


def _freeze(victim: str) -> None:
    """All at once and without a word, like a virtual machine that is moved to another host."""
    run(["docker", "pause", servers.container(victim)])


def _thaw(victim: str) -> None:
    # If it is frozen. The drill may have been interrupted before that.
    if victim not in servers.running():
        run(["docker", "unpause", servers.container(victim)])


def _cut_off(victim: str) -> None:
    """Nothing gets in or out, and nobody is told: neither the server nor the others see an error."""
    for rule in _RULES:
        servers.on(victim, "iptables", *rule.format("--insert").split())


def _reconnect(victim: str) -> None:
    for rule in _RULES:
        # If it is there. The drill may have been interrupted before that.
        script = f"! iptables {rule.format('--check')} 2>/dev/null || iptables {rule.format('--delete')}"
        servers.on(victim, "sh", "-c", script)


_RULES = (
    "--table=raw {} PREROUTING --in-interface=eth0 --jump=DROP",
    "--table=mangle {} POSTROUTING --out-interface=eth0 --jump=DROP",
)


def _leave_one(victim: str) -> None:
    """Long enough for the last one to take over, if anything let it, and for the others to forget when they left."""
    _cut_power(victim, _next(victim))
    time.sleep(60)


def _cut_all_power(_: str) -> None:
    _cut_power(*servers.NAMES)
    time.sleep(5)


FAULTS = {
    "planned-move": Fault("Both primaries move to another server while people work", _switch_over),
    "primary-dies": Fault("The main process of both primaries is killed", _kill_primaries),
    "much-at-once": Fault(
        "A customer loads 600 MB into PostgreSQL within seconds, and then both primaries are killed",
        _load_much,
        repair_it=_unload,
    ),
    "primary-hangs": Fault(
        "Both primaries hang: their processes are there and answer nobody", _stop_primaries, repair_it=_wake_primaries
    ),
    "disk-lost": Fault("Both primaries lose their disk with everything on it", _lose_disks, repair_it=_give_up_disk),
    "second-site-hangs": Fault(
        "The second site hangs, and at the same moment both primaries move to another server",
        _switch_over_without_second_site,
        repair_it=lambda _: second_site.go_on(),
    ),
    "server-dies": Fault(
        "The server with both primaries loses its power",
        _cut_power,
        repair_it=lambda _: servers.start(),
        writers_on_that_server=False,
    ),
    "server-hangs": Fault(
        "The server with both primaries stands still, and later goes on as if nothing had happened",
        _freeze,
        repair_it=_thaw,
    ),
    "server-cut-off": Fault(
        "The server with both primaries loses the network to the others", _cut_off, repair_it=_reconnect
    ),
    "two-down": Fault(
        "Two servers, one of them with both primaries, lose their power for a minute. The last one waits",
        _leave_one,
        repair_it=lambda _: servers.start(),
        heals_itself=False,
    ),
    "blackout": Fault(
        "All three servers lose their power at the same moment, and get it back five seconds later",
        _cut_all_power,
        repair_it=lambda _: servers.start(),
        heals_itself=False,
    ),
}
