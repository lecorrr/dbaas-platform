import os
import time
from pathlib import Path

import pytest
from unit.server_on_fakes import Server

# The clock on the wall of whoever runs this may show anything. Here it shows something else than UTC.
os.environ["TZ"] = "AWAY-3"
time.tzset()
# Nobody answers there. A test that asked the Docker of this computer would pass only where the lab has been built.
os.environ["DOCKER_HOST"] = "unix:///nobody"


@pytest.fixture
def server(tmp_path: Path) -> Server:
    return Server(tmp_path)
