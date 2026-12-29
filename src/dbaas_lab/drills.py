"""Breaks something while customers write, and counts afterwards what is missing."""

import asyncio
import fcntl
import json
import secrets
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import pairwise

from dbaas.core.model import DATABASE_LABEL, Engine
from dbaas.kubernetes import KubernetesError, from_kubeconfig
from dbaas.orders import NotReadyError, Order, Orders
from dbaas_lab import roles, second_site, servers, writers
from dbaas_lab.customer import CONFIRMED
from dbaas_lab.customers import SHOP, kubeconfig
from dbaas_lab.shell import LabError, run, wait_until
from dbaas_lab.verdict import Note, Verdict, verdict
from dbaas_lab.writers import DATABASES, Writer

# Where a server keeps the disks of its databases, each in a folder of its own.
_DISKS = "/var/lib/rancher/k3s/storage"
_STEADY_S = 5.0
_RECOVERY_S = 180.0


@dataclass(frozen=True)
class Drill:
    text: str
    # Each gets the name of the server that the drill is about.
    break_it: Callable[[str], None]
    repair_it: Callable[[str], None] = lambda _: None
    # Whether customers can write again before anybody repairs anything.
    heals_itself: bool = True
    writers_on_that_server: bool = True


def drill(name: str) -> dict[str, Verdict]:
    """By engine, what the drill has shown."""
    if servers.running() != list(servers.NAMES):
        raise LabError("a drill needs all three servers: make up")
    with (servers.STATE / "drill.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LabError("another drill is running, and each would measure what the other one breaks") from error
        return _drill(name)


def _drill(name: str) -> dict[str, Verdict]:
    this, started = DRILLS[name], time.monotonic()

    def say(text: str) -> None:
        print(f"{time.monotonic() - started:4.0f} s  {text}", flush=True)

    print(f"{name}: {this.text}")
    order_databases()
    victim = roles.leader_of_kubernetes()
    roles.move_leader_of_cloudnative_pg(victim)
    say(f"whoever has to notice the loss of a server is on {victim}")
    for engine, database in DATABASES.items():
        roles.move_primary(engine, database, victim)
    _wait_until_whole()
    say("and so are both primaries")
    this_run = secrets.token_hex(4)
    crew = [
        Writer(engine, server, this_run)
        for engine in DATABASES
        for server in servers.NAMES
        if server != victim or this.writers_on_that_server
    ]
    writers.start(crew)
    try:
        _wait_until_steady(crew, since=time.time())
        say(f"{len(crew)} customers write")
        _check_primaries(victim)
        try:
            this.break_it(victim)
            say("broken")
            if this.heals_itself:
                _wait_until_steady(crew, since=time.time())
                say("customers can write again")
        finally:
            # Also after Ctrl+C. Otherwise a server stays cut off, and nobody remembers why.
            this.repair_it(victim)
        if not this.heals_itself:
            # Until the operators are back, a database is still said to be as it was before.
            _wait_until_steady(crew, since=time.time())
            say("customers can write again")
        _wait_until_whole()
        say("all servers of both databases work")
        _wait_until_steady(crew, since=time.time())
        noted = writers.notes(crew)
    finally:
        writers.stop()
    return {engine: _judge(engine, noted[engine], this_run) for engine in DATABASES}


def order_databases() -> None:
    """The customer's own way, if they are not there yet."""
    api, customer = from_kubeconfig(kubeconfig(SHOP))

    async def order() -> None:
        async with api:
            orders = Orders(api, customer)
            there = {each["metadata"]["name"] for each in await orders.all()}
            for engine, name in DATABASES.items():
                if name not in there:
                    await orders.create(Order(name, Engine(engine), version=None, plan="small", highly_available=True))
            for name in DATABASES.values():
                await orders.wait_until_ready(name, lambda _: None)

    try:
        asyncio.run(order())
    except (KubernetesError, NotReadyError) as error:
        raise LabError(str(error)) from error


def _wait_until_whole() -> None:
    wait_until(_is_whole, "all servers of both databases work", _RECOVERY_S)


def _is_whole() -> bool:
    databases = servers.read("databases", f"--namespace={SHOP}")["items"]
    phases = {each["metadata"]["name"]: each.get("status", {}).get("phase") for each in databases}
    return all(phases[name] == "Ready" for name in DATABASES.values())


def _check_primaries(victim: str) -> None:
    """One may have moved by itself meanwhile, because something else is wrong. Then a drill would prove nothing."""
    for database in DATABASES.values():
        pod = roles.primary(database)
        if roles.servers_of(database).get(pod) != victim:
            raise LabError(f"nothing was broken: the primary of {database} has left {victim} before that")


def _wait_until_steady(crew: Sequence[Writer], since: float) -> None:
    """Until both databases have confirmed writes for five seconds without a pause, and all of that after `since`."""

    def steady() -> bool:
        now = time.time()
        if now - since < _STEADY_S:
            return False
        noted = writers.notes(crew)
        return all(_is_steady(noted[engine], now) for engine in DATABASES)

    wait_until(steady, "customers write to both databases", _RECOVERY_S)


def _is_steady(noted: Sequence[Note], now: float) -> bool:
    start = now - _STEADY_S
    times = [start, *sorted(note.at for note in noted if note.answer == CONFIRMED and note.at > start), now]
    return max(later - earlier for earlier, later in pairwise(times)) < 1


def _judge(engine: str, noted: Sequence[Note], this_run: str) -> Verdict:
    database = DATABASES[engine]
    found: dict[str, set[str]] = {}

    def agree() -> bool:
        found.update(roles.contents(engine, database, this_run))
        return len({frozenset(keys) for keys in found.values()}) == 1

    wait_until(agree, f"all servers of {database} have the same data", 30)
    return verdict(noted, next(iter(found.values())))


def _next(server: str) -> str:
    return servers.NAMES[(servers.NAMES.index(server) + 1) % len(servers.NAMES)]


def _switch_over(victim: str) -> None:
    """Both databases at once."""
    with ThreadPoolExecutor() as pool:
        list(pool.map(lambda engine: roles.move_primary(engine, DATABASES[engine], _next(victim)), DATABASES))


def _switch_over_without_second_site(victim: str) -> None:
    second_site.hang()
    _switch_over(victim)
    # The former primary of PostgreSQL has log that nobody takes. It has to come back all the same.
    wait_until(lambda: not _is_whole(), "something is missing", 10)
    _wait_until_whole()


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
    for claim in (roles.primary("orders"), f"data-{roles.primary('carts')}"):
        servers.on(victim, "sh", "-c", f"find {_DISKS}/*_{SHOP}_{claim} -mindepth 1 -delete")
    # Sentinel's memory was on that disk, too.
    servers.on(
        victim, "kill", "-KILL", *_main_processes(victim), _main_process(victim, roles.primary("carts"), "sentinel")
    )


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


DRILLS = {
    "planned-move": Drill("Both primaries move to another server while people work", _switch_over),
    "primary-dies": Drill("The main process of both primaries is killed", _kill_primaries),
    "much-at-once": Drill(
        "A customer loads 600 MB into PostgreSQL within seconds, and then both primaries are killed",
        _load_much,
        repair_it=_unload,
    ),
    "primary-hangs": Drill(
        "Both primaries hang: their processes are there and answer nobody", _stop_primaries, repair_it=_wake_primaries
    ),
    "disk-lost": Drill("Both primaries lose their disk with everything on it", _lose_disks, repair_it=_give_up_disk),
    "second-site-hangs": Drill(
        "The second site hangs, and then both primaries move to another server",
        _switch_over_without_second_site,
        repair_it=lambda _: second_site.go_on(),
    ),
    "server-dies": Drill(
        "The server with both primaries loses its power",
        _cut_power,
        repair_it=lambda _: servers.start(),
        writers_on_that_server=False,
    ),
    "server-hangs": Drill(
        "The server with both primaries stands still, and later goes on as if nothing had happened",
        _freeze,
        repair_it=_thaw,
    ),
    "server-cut-off": Drill(
        "The server with both primaries loses the network to the others", _cut_off, repair_it=_reconnect
    ),
    "two-down": Drill(
        "Two servers, one of them with both primaries, lose their power for a minute. The last one waits",
        _leave_one,
        repair_it=lambda _: servers.start(),
        heals_itself=False,
    ),
    "blackout": Drill(
        "All three servers lose their power at the same moment, and get it back five seconds later",
        _cut_all_power,
        repair_it=lambda _: servers.start(),
        heals_itself=False,
    ),
}
