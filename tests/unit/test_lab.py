from pathlib import Path

import pytest
import yaml

from dbaas.core.model import IMAGES
from dbaas_lab import images, servers

COMPOSE = Path(__file__).parents[2] / "compose.yaml"


def test_every_database_image_is_loaded_into_the_servers() -> None:
    assert set(IMAGES.values()) <= images.pinned().keys()


def test_the_servers_have_the_addresses_that_the_lab_expects() -> None:
    compose = yaml.safe_load(COMPOSE.read_text())
    for name in servers.NAMES:
        service = compose["services"][name]
        assert service["networks"]["servers"]["ipv4_address"] == servers.address(name)
        assert service["container_name"] == servers.container(name)
        assert service["hostname"] == name


def test_a_server_that_an_interrupted_drill_has_left_asleep_is_woken_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Docker does not start it, because it is not off."""
    commands: list[str] = []

    def run(command: list[str], **_: float) -> str:
        commands.append(" ".join(command))
        return "dbaas-server3\n" if "status=paused" in command else ""

    monkeypatch.setattr(servers, "run", run)
    monkeypatch.setattr(servers, "STATE", tmp_path)
    monkeypatch.setattr(servers, "ready", lambda: list(servers.NAMES))
    servers.start()
    assert commands[-2:] == ["docker unpause dbaas-server3", "docker compose up --detach server1 server2 server3"]
