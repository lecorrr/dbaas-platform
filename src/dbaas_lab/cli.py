"""dbaas-lab: the provider's side, on this computer."""

import argparse
import shutil
import sys

from dbaas_lab import images, servers
from dbaas_lab.shell import LabError
from dbaas_lab.status import status
from dbaas_lab.up import up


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
    arguments = parser.parse_args()
    try:
        {"up": up, "status": status, "stop": servers.stop, "purge": _purge}[arguments.command]()
    except LabError as error:
        sys.exit(f"dbaas-lab: {error}")


def _purge() -> None:
    servers.purge()
    images.delete_own()
    # The keys of a cluster that is gone.
    shutil.rmtree(servers.STATE, ignore_errors=True)
