"""dbaas-lab: the provider's side, on this computer."""

import argparse
import shutil
import sys
from collections.abc import Callable

from dbaas_lab import images, servers
from dbaas_lab.drills import DRILLS, drill
from dbaas_lab.measurements import measure
from dbaas_lab.rebuild import rebuild
from dbaas_lab.shell import LabError
from dbaas_lab.status import status
from dbaas_lab.up import up
from dbaas_lab.verdict import in_words


def main() -> None:
    parser = argparse.ArgumentParser(prog="dbaas-lab", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("up", "build the lab, start it, or bring it up to date"),
        ("status", "one look at everything"),
        ("stop", "stop the servers, which gives the memory back; the databases stay"),
        ("purge", "delete the servers with everything on them, our images and the keys"),
    ):
        commands.add_parser(name, help=text)
    drills = commands.add_parser("drill", help="break something while customers write, and count what is lost")
    drills.add_argument("name", nargs="?", choices=DRILLS, help="without a name: the list")
    measuring = commands.add_parser("measure", help="run all drills several times and write the README's table")
    measuring.add_argument("--times", type=int, default=3)
    rebuilding = commands.add_parser(
        "rebuild", help="after all servers are lost: everything again, from the second site"
    )
    rebuilding.add_argument("copy", nargs="?", help="of what Kubernetes knew; the newest one, if none is named")
    arguments = parser.parse_args()
    try:
        _run(arguments)
    except LabError as error:
        sys.exit(f"dbaas-lab: {error}")
    except KeyboardInterrupt:
        sys.exit("dbaas-lab: interrupted")


def _run(arguments: argparse.Namespace) -> None:
    # One can always look, and always stop.
    free: dict[str, Callable[[], None]] = {"status": status, "stop": servers.stop}
    alone: dict[str, Callable[[], None]] = {
        "up": up,
        "drill": lambda: _drill(arguments.name),
        "measure": lambda: measure(arguments.times),
        "rebuild": lambda: rebuild(arguments.copy),
        "purge": _purge,
    }
    if arguments.command == "drill" and arguments.name is None:
        _list_drills()
    elif arguments.command in free:
        free[arguments.command]()
    else:
        with servers.alone():
            alone[arguments.command]()


def _list_drills() -> None:
    for name, this in DRILLS.items():
        print(f"{name:<16}{this.text}")


def _drill(name: str) -> None:
    results = drill(name)
    print(in_words(results))
    if not all(each.is_as_promised for each in results.values()):
        sys.exit("dbaas-lab: more is lost than may be, or nobody has got a write confirmed")


def _purge() -> None:
    servers.purge()
    images.delete_own()
    # The keys of a cluster that is gone.
    shutil.rmtree(servers.STATE, ignore_errors=True)
