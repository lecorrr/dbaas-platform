import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from dbaas_lab import cli, servers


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


@pytest.mark.parametrize("command", ["up", "drill blackout", "measure", "rebuild"])
def test_whoever_builds_the_lab_or_breaks_it_does_so_alone(lab: Callable[..., list[str]], command: str) -> None:
    with servers.alone(), pytest.raises(SystemExit, match="is still running"):
        lab(*command.split())
    assert len(lab(*command.split())) == 1


@pytest.mark.parametrize("command", ["status", "stop", "purge", "drill"])
def test_one_can_always_look_and_always_stop(lab: Callable[..., list[str]], command: str) -> None:
    with servers.alone():
        assert len(lab(command)) == 1
