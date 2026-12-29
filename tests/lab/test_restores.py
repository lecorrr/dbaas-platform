"""What somebody has deleted comes back, through the customer's own command, in a new database beside the old one."""

import asyncio
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import NamedTuple

import pytest
from lab.programs import dbaas, delete_ours

from dbaas.core.model import API_VERSION, Engine
from dbaas.kubernetes import from_kubeconfig
from dbaas_lab import roles, servers
from dbaas_lab.customers import CLINIC
from dbaas_lab.databases import archive_of
from dbaas_lab.shell import wait_until

NEW = "lab-test-restored"


@pytest.fixture(autouse=True)
def clean_up(shop: Path, clinic: Path) -> Iterator[None]:
    yield
    delete_ours(shop)
    delete_ours(clinic)


class Content(NamedTuple):
    """Something that somebody writes four times a second for six seconds, and when each of it was written."""

    database: str
    write: Callable[[str], str]
    read: Callable[[str], str]
    delete: Callable[[str], str]


# Never close to the end of a second: between the time in the row and the time of the commit are some milliseconds.
WRITE_ROWS = """
DO $$
DECLARE start timestamptz := date_trunc('second', clock_timestamp()) + interval '1.1 s';
BEGIN
    FOR n IN 0..23 LOOP
        PERFORM pg_sleep_until(start + n * interval '0.25 s');
        INSERT INTO lab_test VALUES (clock_timestamp());
        COMMIT;
    END LOOP;
END $$
"""
ROWS = Content(
    "orders",
    lambda pod: roles.psql(pod, "CREATE TABLE lab_test (written timestamptz)", WRITE_ROWS),
    lambda pod: roles.psql(pod, "SELECT floor(extract(epoch FROM written)) FROM lab_test ORDER BY written"),
    lambda pod: roles.psql(pod, "DROP TABLE IF EXISTS lab_test"),
)
# Within a script Redis has one time, and that is the one in its log.
WRITE_ITEM = "return redis.call('RPUSH', KEYS[1], redis.call('TIME')[1])"
ITEMS = Content(
    "carts",
    lambda pod: roles.redis_cli(pod, "-r", "24", "-i", "0.25", "EVAL", WRITE_ITEM, "1", "lab-test"),
    lambda pod: roles.redis_cli(pod, "LRANGE", "lab-test", "0", "-1"),
    lambda pod: roles.redis_cli(pod, "DEL", "lab-test"),
)


@pytest.mark.parametrize("content", [ROWS, ITEMS], ids=["postgresql", "redis"])
def test_everything_until_the_end_of_that_second_comes_back_and_nothing_after(shop: Path, content: Content) -> None:
    old = roles.primary(content.database)
    # An earlier run may have been interrupted.
    content.delete(old)
    content.write(old)
    written = content.read(old).split()
    assert len(written) == 24
    moment = written[12]
    content.delete(old)
    time = datetime.fromtimestamp(int(moment), UTC).isoformat()
    said = dbaas(shop, "restore", content.database, f"--as={NEW}", f"--to={time}", "--single")
    assert f"{NEW} is ready" in said
    assert content.read(roles.primary(NEW)).split() == [each for each in written if each <= moment]
    old_uri, new_uri = (dbaas(shop, "uri", name) for name in (content.database, NEW))
    assert old_uri.partition("@")[0] != new_uri.partition("@")[0]


def test_a_moment_after_which_nobody_has_written_comes_back_too(shop: Path) -> None:
    """PostgreSQL stops in front of the first commit after the wanted second. If there is none, it does not start."""
    old = roles.primary("orders")
    ROWS.delete(old)
    roles.psql(old, "CREATE TABLE lab_test AS SELECT now() AS written")
    created = datetime.now(UTC)

    def has_been_quiet() -> bool:
        newest = archive_of("orders").ranges[0]
        return newest.marked is not None and created < newest.marked < newest.last - timedelta(seconds=10)

    wait_until(has_been_quiet, "nobody writes any more", 180)
    moment = archive_of("orders").ranges[0].last
    dbaas(shop, "restore", "orders", f"--as={NEW}", f"--to={moment.isoformat()}", "--single")
    assert ROWS.read(roles.primary(NEW)) == ROWS.read(old)


def test_a_deleted_database_comes_back_with_the_last_thing_that_was_written(shop: Path) -> None:
    lost = "lab-test-lost"
    dbaas(shop, "create", lost, "--engine=redis", "--single")
    wait_until(lambda: bool(archive_of(lost).ranges), "there is something to restore", 60)
    archive = archive_of(lost).name
    roles.redis_cli(roles.primary(lost), "SET", "lab-test", "just before the end")
    dbaas(shop, "unprotect", lost)
    assert f"{lost} is deleted" in dbaas(shop, "delete", lost)
    # Not by the name of the database. After an earlier run of this test there are two of it.
    assert f"{NEW} gets everything of {archive}" in dbaas(shop, "restore", archive, f"--as={NEW}", "--single")
    assert roles.redis_cli(roles.primary(NEW), "GET", "lab-test").strip() == "just before the end"


def test_nobody_restores_what_belongs_to_another_customer(clinic: Path) -> None:
    archive = archive_of("orders").name
    for name in ("orders", archive):
        assert dbaas(clinic, "restore", name, f"--as={NEW}") == "refused: dbaas: there is nothing of that name"
    # The command only knows what this customer may see. Whoever writes the order by hand gets no further.
    order = {
        "apiVersion": API_VERSION,
        "kind": "Database",
        "metadata": {"namespace": CLINIC, "name": NEW},
        "spec": {"engine": Engine.POSTGRESQL, "version": "18", "plan": "small", "restoreFrom": {"archive": archive}},
    }
    api, _ = from_kubeconfig(clinic)

    async def create() -> None:
        async with api:
            await api.create(order)

    asyncio.run(create())
    read = partial(servers.read, "database", NEW, f"--namespace={CLINIC}")
    message = f"0 of 3 servers ready; there is no archive {archive}"
    wait_until(lambda: read().get("status", {}).get("message") == message, "the order is refused", 20)
