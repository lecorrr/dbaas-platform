from pathlib import Path

import yaml

from dbaas_lab import servers

COMPOSE = Path(__file__).parents[2] / "compose.yaml"


def test_the_servers_have_the_addresses_that_the_lab_expects() -> None:
    compose = yaml.safe_load(COMPOSE.read_text())
    for name in servers.NAMES:
        service = compose["services"][name]
        assert service["networks"]["servers"]["ipv4_address"] == servers.address(name)
        assert service["container_name"] == servers.container(name)
        assert service["hostname"] == name
