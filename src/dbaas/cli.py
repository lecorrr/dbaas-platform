"""Order databases, and look after them.

Whose databases these are, the kubeconfig says: --kubeconfig, or the environment variable KUBECONFIG.
"""

import argparse
import asyncio
import os
import sys
from collections.abc import Callable, Coroutine
from contextlib import suppress
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any

from dbaas import orders
from dbaas.core.archive import NotRestorableError
from dbaas.core.model import PLANS, Engine
from dbaas.kubernetes import ConfigError, KubernetesError, from_kubeconfig
from dbaas.orders import NotReadyError, Order, Orders

type Command = Callable[[Orders, argparse.Namespace], Coroutine[Any, Any, None]]

# How long it is watched. After that it goes on by itself.
_RESTORE_S = 3600


async def _create(customer: Orders, arguments: argparse.Namespace) -> None:
    order = Order(
        name=arguments.name,
        engine=Engine(arguments.engine),
        version=arguments.version,
        plan=arguments.plan,
        highly_available=not arguments.single,
    )
    await customer.create(order)
    seconds = await customer.wait_until_ready(order.name, lambda news: print(f"{order.name}: {news}", flush=True))
    print(f"{order.name} is ready after {seconds:.0f} s. Its address and password: dbaas uri {order.name}")


async def _list(customer: Orders, _: argparse.Namespace) -> None:
    print(orders.table(await customer.all()))


async def _uri(customer: Orders, arguments: argparse.Namespace) -> None:
    print(await customer.uri(arguments.name))


async def _protect(customer: Orders, arguments: argparse.Namespace) -> None:
    await customer.set_protection(arguments.name, protected=True)


async def _unprotect(customer: Orders, arguments: argparse.Namespace) -> None:
    await customer.set_protection(arguments.name, protected=False)


async def _delete(customer: Orders, arguments: argparse.Namespace) -> None:
    seconds = await customer.delete(arguments.name)
    print(f"{arguments.name} is deleted after {seconds:.0f} s. What can be restored of it: dbaas backups")


async def _backups(customer: Orders, _: argparse.Namespace) -> None:
    print(orders.table_of_archives(await customer.archives()))


async def _restore(customer: Orders, arguments: argparse.Namespace) -> None:
    new = arguments.new_name
    origin = await customer.restore(arguments.name, new, arguments.to, highly_available=not arguments.single)
    until = f"until {origin['time']}" if "time" in origin else "that has arrived at the second site"
    print(f"{new} gets everything of {origin['archive']} {until}", flush=True)
    seconds = await customer.wait_until_ready(new, lambda news: print(f"{new}: {news}", flush=True), _RESTORE_S)
    print(f"{new} is ready after {seconds:.0f} s. Its address and password: dbaas uri {new}")


def _second(text: str) -> datetime:
    """Anybody who restores a database is in a hurry. So nobody guesses which time zone they mean."""
    moment = None
    with suppress(ValueError):
        moment = datetime.fromisoformat(text)
    if moment is None or moment.tzinfo is None:
        example = "2026-12-31T23:59:59"
        raise argparse.ArgumentTypeError(f"{text!r} is no time like {example}Z or {example}+02:00")
    return moment.astimezone(UTC).replace(microsecond=0)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dbaas", description=__doc__)
    parser.add_argument("--version", action="version", version=f"dbaas {version('dbaas-platform')}")
    parser.add_argument(
        "--kubeconfig", type=Path, default=os.environ.get("KUBECONFIG") or None, help="default: $KUBECONFIG"
    )
    commands = parser.add_subparsers(required=True)

    def add(name: str, command: Command, text: str) -> argparse.ArgumentParser:
        subparser = commands.add_parser(name, help=text)
        subparser.set_defaults(command=command)
        return subparser

    create = add("create", _create, "order a database and wait until it is ready")
    create.add_argument("name")
    create.add_argument("--engine", choices=list(Engine), required=True)
    create.add_argument("--version", help="default: the newest on offer")
    create.add_argument("--plan", choices=list(PLANS), default=next(iter(PLANS)))
    create.add_argument("--single", action="store_true", help="one server, which nothing replaces when it is lost")
    add("list", _list, "all databases and how they are")
    add("backups", _backups, "what can be restored, of databases that are deleted, too")
    restore = add("restore", _restore, "order a new database that begins with what an old one had")
    restore.add_argument("name", help="a database, or an archive as it is called in: dbaas backups")
    restore.add_argument("--as", dest="new_name", metavar="NEW", required=True, help="the name of the new database")
    restore.add_argument(
        "--to", type=_second, metavar="TIME", help="everything until the end of this second; default: everything"
    )
    restore.add_argument("--single", action="store_true", help="one server, which nothing replaces when it is lost")
    for name, command, text in (
        ("uri", _uri, "address, user and password of a database"),
        ("protect", _protect, "a protected database cannot be deleted; every new one is"),
        ("unprotect", _unprotect, "allow that a database is deleted"),
        ("delete", _delete, "delete a database with everything in it"),
    ):
        add(name, command, text).add_argument("name")
    return parser


async def _carry_out(arguments: argparse.Namespace) -> None:
    command: Command = arguments.command
    api, customer = from_kubeconfig(arguments.kubeconfig)
    async with api:
        await command(Orders(api, customer), arguments)


def main() -> None:
    parser = _parser()
    arguments = parser.parse_args()
    if arguments.kubeconfig is None:
        parser.error("say who you are: --kubeconfig FILE, or KUBECONFIG=FILE in the environment")
    try:
        asyncio.run(_carry_out(arguments))
    except (ConfigError, KubernetesError, NotReadyError, NotRestorableError) as error:
        sys.exit(f"dbaas: {error}")
    except KeyboardInterrupt:
        sys.exit("dbaas: interrupted. What you ordered goes on without you: dbaas list")
