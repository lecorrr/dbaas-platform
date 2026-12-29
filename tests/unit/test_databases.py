"""What counts as the state of a database that a drill has worked with."""

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from dbaas.core.archive import Range
from dbaas_lab import databases, roles, servers
from dbaas_lab.shell import LabError


def test_the_contents_are_what_all_servers_have(monkeypatch: pytest.MonkeyPatch) -> None:
    """A replica that is behind for a moment has lost nothing."""
    seen = iter([{"orders-1": {"1", "2"}, "orders-2": {"1"}}, {"orders-1": {"1", "2"}, "orders-2": {"1", "2"}}])
    monkeypatch.setattr(roles, "contents", lambda *_: next(seen))
    monkeypatch.setattr(time, "sleep", lambda _: None)
    assert databases.contents("postgresql", "orders", "run") == {"1", "2"}


def test_nobody_says_what_is_there_when_the_servers_do_not_agree(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(roles, "contents", lambda *_: {"orders-1": {"1", "2"}, "orders-2": {"1"}})
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    with pytest.raises(LabError, match="all servers of orders have the same data"):
        databases.contents("postgresql", "orders", "run")


def test_a_new_database_that_nobody_has_looked_at_is_not_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    carts, orders = {"metadata": {"name": "carts"}}, {"metadata": {"name": "orders"}, "status": {"phase": "Ready"}}
    answers = iter([[carts, orders], [carts | {"status": {"phase": "Ready"}}, orders]])
    monkeypatch.setattr(servers, "read", lambda *_: {"items": next(answers)})
    monkeypatch.setattr(time, "sleep", lambda _: None)
    databases.wait_until_whole()
    assert list(answers) == []


def test_a_backup_that_ended_with_the_last_failover_will_not_do(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    old = Range(now - timedelta(hours=1), now - timedelta(minutes=2))
    new = Range(now - timedelta(minutes=1), now + timedelta(minutes=1))
    answers = {"carts": iter([[], [new], [new]]), "orders": iter([[old], [old], [new, old]])}
    monkeypatch.setattr(databases, "archive_of", lambda name: SimpleNamespace(ranges=next(answers[name])))
    monkeypatch.setattr(time, "sleep", lambda _: None)
    databases.wait_for_backups()
    assert [list(each) for each in answers.values()] == [[], []]
