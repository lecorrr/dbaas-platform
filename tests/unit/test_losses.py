"""What a drill does with the lab when something is lost, and what it lets nobody call restored."""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from dbaas_lab import databases, losses, roles, servers, snapshots, writers
from dbaas_lab.customer import CONFIRMED, FAILED
from dbaas_lab.losses import LOSSES
from dbaas_lab.shell import LabError
from dbaas_lab.verdict import Note, Restored

NOW = datetime(2026, 12, 1, 12, 0, 30, 400_000, tzinfo=UTC).timestamp()
BOTH = ("postgresql", "redis")


class Lab:
    """Says what a drill does with it, and has what the drill will find there."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.done: list[str] = []
        # What the customers' programs have written down, and what is in a database afterwards.
        self.notes: list[Note] = []
        self.found: set[str] = set()
        self.passwords = "as always"

        def step(text: str, answer: Any = None) -> Callable[..., Any]:
            def do(*_: Any, **__: Any) -> Any:
                self.done.append(text)
                return answer

            return do

        monkeypatch.setattr(time, "time", lambda: NOW)
        monkeypatch.setattr(time, "sleep", lambda _: None)
        monkeypatch.setattr(roles, "primary", lambda name: f"{name}-1")
        monkeypatch.setattr(databases, "wait_for_backups", step("both can be restored"))
        monkeypatch.setattr(databases, "contents", lambda *_: self.found)
        monkeypatch.setattr(writers, "at_work", self._at_work)
        monkeypatch.setattr(writers, "wait_until_steady", lambda *_, **__: None)
        monkeypatch.setattr(writers, "notes", lambda _: dict.fromkeys(BOTH, self.notes))
        self.step = step

    @contextmanager
    def _at_work(self, _: object) -> Iterator[None]:
        self.done.append("customers write")
        yield
        self.done.append("customers stop")


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch) -> Lab:
    return Lab(monkeypatch)


@pytest.fixture
def with_deleted_data(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> Lab:
    lab.notes = [
        Note("long before", CONFIRMED, NOW - 20),
        Note("just before", CONFIRMED, NOW - 0.5),
        Note("in the second that is not over", CONFIRMED, NOW - 0.1),
        Note("not confirmed", FAILED, NOW - 9),
        Note("after", CONFIRMED, NOW + 60),
    ]
    lab.found = {"long before", "just before"}
    ready_at = {"postgresql": int(NOW) + 120, "redis": int(NOW) + 45}
    monkeypatch.setattr(roles, "psql", lambda _, command: lab.done.append(command))
    monkeypatch.setattr(roles, "redis_cli", lambda *_: lab.done.append("DEL"))
    monkeypatch.setattr(
        databases, "as_customer", lambda work: ready_at if work is not losses._delete_new_ones else lab.done.append("-")
    )
    return lab


def test_deleted_data_is_all_there_until_the_second_before(with_deleted_data: Lab) -> None:
    said: list[str] = []
    results = LOSSES["data-deleted"].carry_out(said.append)
    assert "deleted; both are ordered as they were at 12:00:29 UTC" in said
    assert results == {
        "postgresql": Restored(120, confirmed=2, confirmed_lost=0, missing_s=0, may_miss_s=0),
        "redis": Restored(45, confirmed=2, confirmed_lost=0, missing_s=0, may_miss_s=0),
    }
    # The first and the last step delete what this drill orders.
    assert with_deleted_data.done == [
        *("-", "both can be restored", "customers write", "DROP TABLE writes", "DEL", "customers stop", "-")
    ]


def test_a_single_write_that_is_missing_after_a_mistake_is_one_too_many(with_deleted_data: Lab) -> None:
    with_deleted_data.found = {"long before"}
    results = LOSSES["data-deleted"].carry_out(print)
    assert [each.is_as_promised for each in results.values()] == [False, False]


def test_a_database_that_was_not_put_back_far_enough_is_no_result(with_deleted_data: Lab) -> None:
    with_deleted_data.found |= {"after"}
    with pytest.raises(LabError, match="drill-orders has writes from after 12:00:29 UTC"):
        LOSSES["data-deleted"].carry_out(print)


@pytest.fixture
def with_lost_servers(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> Lab:
    before = [Note("a", CONFIRMED, NOW - 60), Note("b", CONFIRMED, NOW - 58), Note("c", CONFIRMED, NOW - 0.5)]
    lab.found = {"a", "x"}
    # What the programs on the new servers write.
    lab.notes = [Note("w", FAILED, NOW + 150), Note("y", CONFIRMED, NOW + 201), Note("x", CONFIRMED, NOW + 200)]
    last_pieces = iter(["000A", "000A", "000B"])

    def last_notes(_: object) -> dict[str, list[Note]]:
        lab.done.append("their notes are read")
        return dict.fromkeys(BOTH, before)

    def rebuild(copy: str) -> None:
        lab.done.append(f"rebuilt from {copy}")

    monkeypatch.setattr(roles, "psql", lambda *_: next(last_pieces))
    monkeypatch.setattr(snapshots, "make", lab.step("a copy is made", "newest.zip"))
    monkeypatch.setattr(servers, "read", lambda *_: {"data": lab.passwords})
    monkeypatch.setattr(losses, "run", lambda command: lab.done.append(" ".join(command)))
    monkeypatch.setattr(writers, "last_notes", last_notes)
    monkeypatch.setattr(servers, "lose", lab.step("the disks are deleted"))
    monkeypatch.setattr(losses, "rebuild", rebuild)
    return lab


def test_after_the_loss_of_all_servers_the_last_minute_may_be_missing(with_lost_servers: Lab) -> None:
    results = LOSSES["all-servers-lost"].carry_out(print)
    came_back = Restored(200.0, confirmed=3, confirmed_lost=2, missing_s=58.0, may_miss_s=70)
    assert results == {"postgresql": came_back, "redis": replace(came_back, may_miss_s=15)}
    assert [each.is_as_promised for each in results.values()] == [True, False]
    assert with_lost_servers.done == [
        "both can be restored",
        # Without the programs that write from now on.
        "a copy is made",
        "customers write",
        "docker kill dbaas-server1 dbaas-server2 dbaas-server3",
        # As long as there are disks to read them from.
        "their notes are read",
        "the disks are deleted",
        "customers stop",
        "rebuilt from newest.zip",
        "customers write",
        "customers stop",
    ]


def test_a_rebuild_with_new_passwords_is_none(with_lost_servers: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    def rebuild(_: str) -> None:
        with_lost_servers.passwords = "another one"

    monkeypatch.setattr(losses, "rebuild", rebuild)
    with pytest.raises(LabError, match="would have to change the passwords"):
        LOSSES["all-servers-lost"].carry_out(print)
