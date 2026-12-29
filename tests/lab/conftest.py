import os
from pathlib import Path

import pytest

from dbaas_lab import drills, servers
from dbaas_lab.customers import CLINIC, SHOP, kubeconfig


@pytest.fixture(scope="session", autouse=True)
def lab() -> None:
    """The three servers, and in the shop the two databases that the drills use, too."""
    if servers.running() != list(servers.NAMES):
        pytest.exit("the lab is off: make up", returncode=1)
    drills.order_databases()


@pytest.fixture
def shop() -> Path:
    return kubeconfig(SHOP)


@pytest.fixture
def clinic(monkeypatch: pytest.MonkeyPatch) -> Path:
    """The other customer. Commands without --kubeconfig are its commands."""
    monkeypatch.setitem(os.environ, "KUBECONFIG", str(kubeconfig(CLINIC)))
    return kubeconfig(CLINIC)
