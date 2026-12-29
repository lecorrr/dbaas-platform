import os
import time
from pathlib import Path

import pytest
from unit.server_on_fakes import Server

# The clock on the wall of whoever runs this may show anything. Here it shows something else than UTC.
os.environ["TZ"] = "AWAY-3"
time.tzset()


@pytest.fixture
def server(tmp_path: Path) -> Server:
    return Server(tmp_path)
