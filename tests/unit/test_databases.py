"""What counts as the state of a database that a drill has worked with."""

import time

import pytest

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
