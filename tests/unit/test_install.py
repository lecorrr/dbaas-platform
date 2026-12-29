import hashlib
import io
import json
import re
import shutil
import time
import urllib.request
from collections.abc import Sequence
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dbaas_lab import images, install, servers
from dbaas_lab.shell import ROOT, LabError

DOCKER = {
    "ServerVersion": "28.0.0",
    "OSType": "linux",
    "OperatingSystem": "Ubuntu 26.04 LTS",
    "SecurityOptions": ["name=apparmor", "name=seccomp,profile=builtin", "name=cgroupns"],
    "DockerRootDir": "/var/lib/docker",
}


def check(
    monkeypatch: pytest.MonkeyPatch,
    *,
    memory_gib: float = 20,
    disk_gb: float = 100,
    lab: str = "none",
    new_images: Sequence[str] = (),
    **docker: Any,
) -> None:
    meminfo = f"MemTotal:       32000000 kB\nMemAvailable:   {memory_gib * 1024**2:.0f} kB\n"
    monkeypatch.setattr(install, "run", lambda _: json.dumps(DOCKER | docker))
    monkeypatch.setattr(servers, "running", lambda: ["server1"] if lab == "running" else [])
    monkeypatch.setattr(servers, "exist", lambda: lab != "none")
    monkeypatch.setattr(images, "missing", lambda: new_images)
    monkeypatch.setattr(Path, "read_text", lambda _: meminfo)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=disk_gb * 1000**3))
    install.check_computer()


@pytest.mark.parametrize(
    "computer",
    [
        {"memory_gib": 4, "disk_gb": 16},
        {"lab": "stopped", "memory_gib": 4, "disk_gb": 0},
        {"lab": "running", "memory_gib": 0, "disk_gb": 0},
        {"lab": "running", "memory_gib": 0, "disk_gb": 7, "new_images": ["redis:9"]},
    ],
    ids=["nothing is there", "it is off", "it runs", "a new version"],
)
def test_a_computer_that_will_do(monkeypatch: pytest.MonkeyPatch, computer: dict[str, Any]) -> None:
    check(monkeypatch, **computer)


@pytest.mark.parametrize(
    ("computer", "message"),
    [
        ({"memory_gib": 3.9}, "needs 4 GiB of memory, and 3.9 GiB are free"),
        ({"disk_gb": 15}, "needs 16 GB more on the disk of Docker, and 15 GB are free"),
        (
            {"disk_gb": 6, "lab": "running", "new_images": ["redis:9"]},
            "needs 7 GB more on the disk of Docker, and 6 GB are free",
        ),
        ({"memory_gib": 3.9, "lab": "stopped"}, "needs 4 GiB of memory, and 3.9 GiB are free"),
        ({"OperatingSystem": "Docker Desktop"}, "neither Docker Desktop nor a rootless one"),
        ({"SecurityOptions": ["name=seccomp,profile=builtin", "name=rootless"]}, "neither Docker Desktop nor"),
        ({"OSType": "windows"}, "needs Docker Engine on Linux"),
        ({"ServerVersion": "27.5.1"}, "needs Docker Engine 28 or newer, and this is 27.5.1"),
    ],
    ids=["memory", "disk", "update", "off", "docker desktop", "rootless", "windows", "old docker"],
)
def test_a_computer_that_will_not(monkeypatch: pytest.MonkeyPatch, computer: dict[str, Any], message: str) -> None:
    with pytest.raises(LabError, match=message):
        check(monkeypatch, **computer)


@pytest.mark.parametrize("there", [None, b"apiVersion: v1\nkind: Names", b"complete"])
def test_a_file_that_is_missing_or_damaged_is_downloaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, there: bytes | None
) -> None:
    """The power may have gone while it was written."""
    downloads = []

    def download(url: str, **_: float) -> io.BytesIO:
        downloads.append(url)
        return io.BytesIO(b"complete")

    monkeypatch.setattr(urllib.request, "urlopen", download)
    file = tmp_path / "cnpg.yaml"
    if there:
        file.write_bytes(there)
    released = replace(install._CLOUDNATIVE_PG, sha256=hashlib.sha256(b"complete").hexdigest())
    install._download(released, file)
    assert file.read_bytes() == b"complete"
    assert downloads == ([] if there == b"complete" else [released.url])


def test_another_file_than_the_one_we_know_is_not_used(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_, **__: io.BytesIO(b"something else"))
    with pytest.raises(LabError, match="is not the file that this version was tested with"):
        install._download(install._BARMAN_CLOUD, tmp_path / "barman-cloud.yaml")
    assert list(tmp_path.iterdir()) == []


def test_customers_are_kept_apart_only_if_the_kernel_shows_what_passes_between_containers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first rule about it makes the kernel load what is missing. That takes a moment, and may fail."""
    clock, loaded = iter(range(1000)), ["server1", "server3"]

    def on(server: str, *_: str) -> str:
        if server not in loaded:
            raise LabError("cat: can't open '/proc/sys/net/bridge/bridge-nf-call-iptables': No such file or directory")
        return "1\n"

    monkeypatch.setattr(servers, "on", on)
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(time, "sleep", lambda _: None)
    with pytest.raises(LabError, match=r"sudo modprobe br_netfilter .*No such file"):
        install._wait_for_boundaries()
    monkeypatch.setattr(time, "sleep", lambda _: loaded.append("server2"))
    install._wait_for_boundaries()


def test_what_is_deployed_is_of_this_version() -> None:
    """Otherwise "make up" waits for an image that nobody has, but only after it has built and loaded everything."""
    text = "\n".join(file.read_text() for file in (ROOT / "deploy" / "platform").glob("*.yaml"))
    images = re.findall(r"dbaas-platform/\S+", text)
    assert {image.strip('"}') for image in images} == {
        f"dbaas-platform/{name}:{version('dbaas-platform')}" for name in ("operator", "archiver")
    }
