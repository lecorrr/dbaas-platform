from pathlib import Path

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
