"""What the servers leave behind."""

import json

from dbaas_lab import servers
from dbaas_lab.shell import run


def test_every_volume_of_a_server_has_a_name() -> None:
    """The image asks for some by itself. "make purge" would leave those behind that compose.yaml does not name."""
    containers = map(servers.container, servers.NAMES)
    of_each = run(["docker", "inspect", "--format={{json .Mounts}}", *containers]).splitlines()
    volumes = [mount["Name"] for mounts in of_each for mount in json.loads(mounts) if mount["Type"] == "volume"]
    assert len(volumes) >= len(servers.NAMES)
    assert [name for name in volumes if not name.startswith("dbaas-platform_")] == []
