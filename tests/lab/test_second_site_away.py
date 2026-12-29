"""What becomes of a PostgreSQL while the second site hangs, and what can be restored after that."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from lab.programs import dbaas, delete_ours

from dbaas.core.archive import Delivery
from dbaas.core.model import Engine
from dbaas_lab import roles, second_site, servers
from dbaas_lab.customers import SHOP
from dbaas_lab.databases import archive_of
from dbaas_lab.shell import wait_until

NEW = "lab-test-after"


@pytest.fixture(autouse=True)
def clean_up(shop: Path) -> Iterator[None]:
    roles.psql(roles.primary("orders"), "DROP TABLE IF EXISTS lab_test", "CREATE TABLE lab_test (written text)")
    yield
    second_site.go_on()
    roles.psql(roles.primary("orders"), "DROP TABLE lab_test")
    delete_ours(shop)


def write(text: str) -> None:
    roles.psql(roles.primary("orders"), f"INSERT INTO lab_test VALUES ('{text}')")  # noqa: S608 (our own words)


def is_whole() -> bool:
    status = servers.read("database", "orders", f"--namespace={SHOP}")["status"]
    return bool(status["phase"] == "Ready")


def test_a_database_gives_up_its_history_and_not_a_server_and_then_begins_a_new_one(shop: Path) -> None:
    write("before")
    second_site.hang()
    place = roles.servers_of("orders")
    write("nobody takes this from the former primary")
    others = [server for pod, server in place.items() if pod != roles.primary("orders")]
    roles.move_primary(Engine.POSTGRESQL, "orders", others[0])
    write("while it hangs")
    wait_until(lambda: archive_of("orders").delivery is Delivery.GIVEN_UP, "the log is given up", 60)
    wait_until(is_whole, "the former primary is back", 60)
    assert "what is written now cannot be restored" in dbaas(shop, "backups")
    former = archive_of("orders").ranges
    second_site.go_on()
    # The history of this timeline was thrown away, too, and a restore does not need it.
    wait_until(lambda: archive_of("orders").ranges[1:] == former, "a new history begins", 240)
    assert archive_of("orders").delivery is Delivery.WORKS
    write("after")
    now = datetime.now(UTC)
    wait_until(lambda: archive_of("orders").ranges[0].last >= now, "the last row is at the second site", 120)
    assert f"{NEW} is ready" in dbaas(shop, "restore", archive_of("orders").name, f"--as={NEW}", "--single")
    assert roles.psql(roles.primary(NEW), "SELECT written FROM lab_test").splitlines() == [
        "before",
        "nobody takes this from the former primary",
        "while it hangs",
        "after",
    ]
