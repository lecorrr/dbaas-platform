import sys
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path

import pytest

from dbaas_lab import cli, servers
from dbaas_lab.verdict import Restored, Verdict


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., list[str]]:
    """Runs one command and returns what it has done."""
    done: list[str] = []
    monkeypatch.setattr(servers, "STATE", tmp_path / "state")
    for name in ("up", "status", "_purge", "_list_drills", "_drill", "measure", "rebuild"):
        monkeypatch.setattr(
            cli, name, lambda *given, name=name: done.append(" ".join([name.strip("_"), *map(str, given)]))
        )
    monkeypatch.setattr(servers, "stop", lambda: done.append("stop"))

    def run(*arguments: str) -> list[str]:
        monkeypatch.setattr(sys, "argv", ["dbaas-lab", *arguments])
        done.clear()
        cli.main()
        return list(done)

    return run


def test_every_command_reaches_what_does_it(lab: Callable[..., list[str]]) -> None:
    for command in ("up", "status", "stop", "purge"):
        assert lab(command) == [command]
    assert lab("drill") == ["list_drills"]
    assert lab("drill", "blackout") == ["drill blackout"]
    assert lab("measure") == ["measure 3"]
    assert lab("measure", "--times=5") == ["measure 5"]
    assert lab("rebuild") == ["rebuild None"]
    assert lab("rebuild", "etcd-snapshot-server1-1.zip") == ["rebuild etcd-snapshot-server1-1.zip"]


@pytest.mark.parametrize("command", ["up", "drill blackout", "measure", "rebuild", "purge"])
def test_whoever_builds_the_lab_or_breaks_it_does_so_alone(lab: Callable[..., list[str]], command: str) -> None:
    with servers.alone(), pytest.raises(SystemExit, match="is still running"):
        lab(*command.split())
    assert len(lab(*command.split())) == 1


@pytest.mark.parametrize("command", ["status", "stop", "drill"])
def test_one_can_always_look_and_always_stop(lab: Callable[..., list[str]], command: str) -> None:
    with servers.alone():
        assert len(lab(command)) == 1


def test_whoever_stops_it_with_the_keyboard_sees_no_traceback(
    lab: Callable[..., list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(_: int) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "measure", interrupted)
    with pytest.raises(SystemExit, match="interrupted"):
        lab("measure")


@pytest.mark.parametrize(
    ("result", "is_as_promised"),
    [
        (Verdict(17.0, confirmed=1000, confirmed_lost=0, ok=1000, ok_lost=0), True),
        (Verdict(17.0, confirmed=1000, confirmed_lost=1, ok=1000, ok_lost=1), False),
        (Restored(190.0, confirmed=1000, confirmed_lost=300, missing_s=58.0, may_miss_s=70), True),
        (Restored(190.0, confirmed=1000, confirmed_lost=400, missing_s=71.0, may_miss_s=70), False),
        # Nobody has written, so this has shown nothing.
        (Verdict(float("inf"), confirmed=0, confirmed_lost=0, ok=10, ok_lost=0), False),
        (Restored(190.0, confirmed=0, confirmed_lost=0, missing_s=0, may_miss_s=70), False),
    ],
)
def test_a_drill_fails_when_more_is_lost_than_was_promised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: Verdict | Restored, *, is_as_promised: bool
) -> None:
    fine = Verdict(1.0, confirmed=1000, confirmed_lost=0, ok=1000, ok_lost=0)
    monkeypatch.setattr(servers, "STATE", tmp_path)
    monkeypatch.setattr(cli, "drill", lambda _: {"postgresql": fine, "redis": result})
    monkeypatch.setattr(sys, "argv", ["dbaas-lab", "drill", "blackout"])
    with nullcontext() if is_as_promised else pytest.raises(SystemExit, match="more is lost than may be, or nobody"):
        cli.main()
