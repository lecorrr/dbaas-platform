"""The parts of a drill that decide what counts. The drills themselves need the lab."""

import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from dbaas_lab import drills, roles, servers, writers
from dbaas_lab.customer import CONFIRMED, FAILED, OK
from dbaas_lab.shell import LabError
from dbaas_lab.verdict import Note
from dbaas_lab.writers import parse_log

NOW = 100.0
EVERY_HALF_SECOND = [NOW - 5 + 0.5 * number for number in range(11)]


def notes(*times: float, answer: str = CONFIRMED) -> list[Note]:
    return [Note(str(at), answer, at) for at in times]


def test_steady_means_five_seconds_without_a_pause() -> None:
    assert drills._is_steady(notes(*EVERY_HALF_SECOND), NOW)
    # Several customers, whose notes come one after the other.
    assert drills._is_steady(notes(*reversed(EVERY_HALF_SECOND)), NOW)


@pytest.mark.parametrize(
    "noted",
    [
        [],
        notes(*(at for at in EVERY_HALF_SECOND if at != 97.0)),
        notes(*EVERY_HALF_SECOND[:-2]),
        notes(*EVERY_HALF_SECOND[2:]),
        notes(*EVERY_HALF_SECOND, answer=OK),
        notes(*EVERY_HALF_SECOND, answer=FAILED),
    ],
    ids=["nothing", "a pause", "silent since a second", "only just begun", "not confirmed", "errors"],
)
def test_not_steady(noted: list[Note]) -> None:
    assert not drills._is_steady(noted, NOW)


def test_a_verdict_waits_until_all_servers_have_the_same(monkeypatch: pytest.MonkeyPatch) -> None:
    """A replica that is behind for a moment has lost nothing."""
    seen = iter([{"orders-1": {"1", "2"}, "orders-2": {"1"}}, {"orders-1": {"1", "2"}, "orders-2": {"1", "2"}}])
    monkeypatch.setattr(roles, "contents", lambda *_: next(seen))
    monkeypatch.setattr(time, "sleep", lambda _: None)
    result = drills._judge("postgresql", notes(1, 2, 3), "run")
    assert (result.confirmed, result.confirmed_lost) == (3, 1)


def test_there_is_no_verdict_when_the_servers_do_not_agree(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(roles, "contents", lambda *_: {"orders-1": {"1", "2"}, "orders-2": {"1"}})
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    with pytest.raises(LabError, match="all servers of orders have the same data"):
        drills._judge("postgresql", notes(1, 2), "run")


def test_a_drill_waits_until_somebody_has_looked_at_a_new_database(monkeypatch: pytest.MonkeyPatch) -> None:
    carts, orders = {"metadata": {"name": "carts"}}, {"metadata": {"name": "orders"}, "status": {"phase": "Ready"}}
    answers = iter([[carts, orders], [carts | {"status": {"phase": "Ready"}}, orders]])
    monkeypatch.setattr(servers, "read", lambda *_: {"items": next(answers)})
    monkeypatch.setattr(time, "sleep", lambda _: None)
    drills._wait_until_whole()
    assert list(answers) == []


def test_a_state_from_before_the_power_cut_does_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """While two servers are away nobody can write one down. The operators do again when customers can write again."""
    seen: list[str] = []

    def step(name: str) -> Callable[..., Any]:
        return lambda *_, **__: seen.append(name)

    monkeypatch.setattr(servers, "running", lambda: list(servers.NAMES))
    for module, name in [
        (drills, "refuse_while_unfinished"),
        (drills, "order_databases"),
        (drills, "_check_primaries"),
        (drills, "_judge"),
        (roles, "leader_of_kubernetes"),
        (roles, "move_leader_of_cloudnative_pg"),
        (roles, "move_primary"),
        (writers, "start"),
        (writers, "stop"),
    ]:
        monkeypatch.setattr(module, name, lambda *_: None)
    monkeypatch.setattr(writers, "notes", lambda _: {"postgresql": [], "redis": []})
    monkeypatch.setattr(drills, "_wait_until_steady", step("customers write"))
    monkeypatch.setattr(drills, "_wait_until_whole", step("Ready"))
    two_down = replace(drills.DRILLS["two-down"], break_it=step("no power"), repair_it=step("power"))
    monkeypatch.setitem(drills.DRILLS, "two-down", two_down)
    drills.drill("two-down")
    assert seen[-5:] == ["no power", "power", "customers write", "Ready", "customers write"]


@pytest.mark.parametrize("running", [[], ["server1", "server3"]], ids=["the lab is off", "a server is off"])
def test_a_drill_needs_all_servers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, running: list[str]) -> None:
    monkeypatch.setattr(servers, "STATE", tmp_path / "does not exist yet")
    monkeypatch.setattr(servers, "running", lambda: running)
    with pytest.raises(LabError, match="needs all three servers: make up"):
        drills.drill("primary-dies")


def test_there_is_no_drill_as_long_as_databases_are_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """It would order them, and then their names are taken."""
    monkeypatch.setattr(servers, "STATE", tmp_path)
    monkeypatch.setattr(servers, "running", lambda: list(servers.NAMES))
    (tmp_path / "rebuild.json").write_text('{"snapshot": "etcd-snapshot-server1-1.zip", "lost": []}')
    with pytest.raises(LabError, match="not all databases are back yet, and make rebuild goes on with that"):
        drills.drill("primary-dies")


def line(text: str, stream: str = "stdout") -> str:
    return f"2026-12-28T18:28:25.268043Z {stream} F {text}"


NOTED = line('{"key": "a-1", "answer": "confirmed", "at": 1.5}')


def test_the_notes_of_a_program_that_was_started_twice() -> None:
    second = line('{"key": "b-1", "answer": "failed", "error": "OSError: gone", "at": 9.5}')
    assert parse_log(f"{NOTED}\n\n{second}\n\n") == [Note("a-1", CONFIRMED, 1.5), Note("b-1", FAILED, 9.5)]


@pytest.mark.parametrize("length", range(len(NOTED)))
def test_half_a_line_is_no_note(length: int) -> None:
    assert parse_log(f"{NOTED}\n{NOTED[:length]}\n") == [Note("a-1", CONFIRMED, 1.5)]


def test_a_program_that_crashed_is_no_witness() -> None:
    crash = [line("Traceback (most recent call last):", "stderr"), line("KeyError: 'x'", "stderr")]
    with pytest.raises(LabError, match="not complete: KeyError: 'x'"):
        parse_log("\n".join([NOTED, *crash]))
