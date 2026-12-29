"""When there is no drill. The drills themselves need the lab."""

from pathlib import Path

import pytest

from dbaas_lab import drills, servers
from dbaas_lab.shell import LabError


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
