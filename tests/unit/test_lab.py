import os
import stat
from pathlib import Path

import pytest
import yaml

from dbaas.core.model import IMAGES, SECOND_SITE_URL
from dbaas_lab import images, second_site, servers
from dbaas_lab.shell import ROOT, run


def test_every_database_image_is_loaded_into_the_servers() -> None:
    assert set(IMAGES.values()) <= images.pinned().keys()


def test_the_servers_have_the_addresses_that_the_lab_expects() -> None:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    for name in servers.NAMES:
        service = compose["services"][name]
        assert service["networks"]["servers"]["ipv4_address"] == servers.address(name)
        assert service["container_name"] == servers.container(name)
        assert service["hostname"] == name
    assert compose["services"]["second-site"]["networks"]["servers"]["ipv4_address"] == second_site.ADDRESS


def test_the_way_to_the_second_site_leads_there() -> None:
    service, endpoints = yaml.safe_load_all((ROOT / "deploy" / "platform" / "second-site.yaml").read_text())
    assert service["spec"]["clusterIP"] == second_site.DOOR
    assert f"https://{second_site.DOOR}:{second_site.PORT}" == SECOND_SITE_URL
    assert service["spec"]["ports"] == endpoints["ports"] == [{"name": "s3", "port": second_site.PORT}]
    assert [each["addresses"] for each in endpoints["endpoints"]] == [[second_site.ADDRESS]]


def test_what_an_interrupted_drill_has_left_asleep_is_woken_up(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Docker does not start it, because it is not off."""
    commands: list[str] = []

    def run(command: list[str], **_: float) -> str:
        commands.append(" ".join(command))
        return "dbaas-server3\ndbaas-second-site\n" if "--status=paused" in command else ""

    monkeypatch.setattr(servers, "run", run)
    monkeypatch.setattr(servers, "STATE", tmp_path)
    monkeypatch.setattr(servers, "ready", lambda: list(servers.NAMES))
    servers.start()
    assert commands[-3:] == [
        "docker unpause dbaas-server3",
        "docker unpause dbaas-second-site",
        "docker compose up --detach",
    ]


def test_when_servers_are_deleted_the_second_site_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also what a rebuild has left that was stopped while a server read the copy."""
    containers = {"server1": ["dbaas-server1", "dbaas-platform-server1-run-2f1b"], "server3": ["dbaas-server3"]}
    volumes = ["dbaas-platform_server1", "dbaas-platform_server1-logs", "dbaas-platform_server3"]
    deleted: list[str] = []

    def run(command: list[str]) -> str:
        match command:
            case [
                "docker",
                "ps",
                "--all",
                "--quiet",
                "--filter=label=com.docker.compose.project=dbaas-platform",
                label,
            ]:
                service = label.removeprefix("--filter=label=com.docker.compose.service=")
                return "\n".join(containers.get(service, []))
            case ["docker", "volume", "ls", "--quiet", "--filter", "name=^dbaas-platform_server[123]"]:
                return "\n".join(volumes)
            case ["docker", "rm", "--force", *names] | ["docker", "volume", "rm", *names] if names:
                deleted.extend(names)
        return ""

    monkeypatch.setattr(servers, "run", run)
    assert servers.exist()
    servers.lose()
    assert deleted == [*containers["server1"], *containers["server3"], *volumes]
    containers, volumes = {}, []
    assert not servers.exist()
    servers.lose()
    assert len(deleted) == 6


def test_a_secret_is_not_on_the_command_line() -> None:
    """Every other user of this computer can read those."""
    assert run(["sh", "-c", 'printf "$KEY in $HOME"'], secrets={"KEY": "secret"}) == f"secret in {os.environ['HOME']}"


def test_a_power_cut_leaves_a_key_or_none_and_never_half_of_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A file that was new when the power went is often still there, with nothing in it."""

    def the_power_goes(*_: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(servers, "STATE", tmp_path / "state")
    monkeypatch.setattr(Path, "replace", the_power_goes)
    with pytest.raises(KeyboardInterrupt):
        servers.make_token()
    assert not (tmp_path / "state" / "cluster-token").exists()
    monkeypatch.undo()
    monkeypatch.setattr(servers, "STATE", tmp_path / "state")
    servers.make_token()
    token = (tmp_path / "state" / "cluster-token").read_text()
    servers.make_token()
    assert (tmp_path / "state" / "cluster-token").read_text() == token
    assert len(token) == 64
    modes = [stat.S_IMODE(path.stat().st_mode) for path in (tmp_path / "state", tmp_path / "state" / "cluster-token")]
    assert modes == [0o700, 0o600]
