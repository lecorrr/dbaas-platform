"""The order of the steps when something breaks. The drills themselves need the lab."""

import signal
import subprocess
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

import pytest

from dbaas_lab import databases, faults, roles, servers, writers
from dbaas_lab.faults import Fault


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What has happened, in this order."""
    seen: list[str] = []

    def step(name: str) -> Callable[..., Any]:
        return lambda *_, **__: seen.append(name)

    for module, name in [
        (faults, "_check_primaries"),
        (roles, "move_leader_of_cloudnative_pg"),
        (roles, "move_primary"),
    ]:
        monkeypatch.setattr(module, name, lambda *_: None)
    monkeypatch.setattr(roles, "leader_of_kubernetes", lambda: "server2")
    monkeypatch.setattr(databases, "contents", lambda *_: set())
    monkeypatch.setattr(databases, "wait_until_whole", step("Ready"))
    monkeypatch.setattr(writers, "at_work", lambda _: nullcontext())
    monkeypatch.setattr(writers, "notes", lambda _: {"postgresql": [], "redis": []})
    monkeypatch.setattr(writers, "wait_until_steady", step("customers write"))
    return seen


def test_a_state_from_before_the_power_cut_does_not_count(seen: list[str]) -> None:
    """While two servers are away nobody can write one down. The operators do again when customers can write again."""

    def cut_power(victim: str) -> None:
        seen.append(f"no power on {victim}")

    def give_power(victim: str) -> None:
        seen.append(f"power on {victim}")

    Fault("Two servers lose their power", cut_power, give_power, heals_itself=False).carry_out(print)
    assert seen[-5:] == ["no power on server2", "power on server2", "customers write", "Ready", "customers write"]


def test_what_is_broken_is_repaired_after_ctrl_c_as_well(seen: list[str]) -> None:
    def cut_off(_: str) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        Fault("A server is cut off", cut_off, repair_it=seen.append).carry_out(print)
    assert seen[-1] == "server2"


def test_a_primary_may_end_by_itself_when_its_files_are_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """PostgreSQL looks for one of them once a minute, and that can be before the drill has ended it."""
    done: list[str] = []
    with subprocess.Popen(["/bin/sleep", "60"]) as redis, subprocess.Popen(["/bin/sleep", "60"]) as sentinel:
        with subprocess.Popen(["/bin/true"]) as postgres:
            pass
        processes = {"postgres": postgres, "redis": redis, "sentinel": sentinel}

        def find(_: str, __: str, container: str) -> str:
            done.append("find")
            return str(processes[container].pid)

        def on(_: str, *command: str) -> str:
            done.append("delete" if "-delete" in command[-1] else "end")
            return "" if done[-1] == "delete" else subprocess.run(command, check=True, text=True).stdout

        monkeypatch.setattr(roles, "primary", lambda database: f"{database}-1")
        monkeypatch.setattr(faults, "_main_process", find)
        monkeypatch.setattr(servers, "on", on)
        faults._lose_disks("server1")
        assert [redis.wait(5), sentinel.wait(5)] == [-signal.SIGKILL, -signal.SIGKILL]
    assert done == ["find", "find", "find", "delete", "delete", "end"]
