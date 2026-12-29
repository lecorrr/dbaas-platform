"""Builds the lab, or brings an existing one up to date. Can be stopped anywhere and run again."""

import hashlib
import json
import shutil
import time
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path

from dbaas_lab import customers, images, second_site, servers
from dbaas_lab.shell import ROOT, LabError, run, wait_until

# The first one that can hand over an image for one kind of processor only.
_NEEDS_DOCKER = 28
_NEEDS_MEMORY_GIB = 4
# The images once for this computer and once for each server, the databases, and some room to grow.
_NEEDS_DISK_GB = 12
_CNPG_URL = "https://github.com/cloudnative-pg/cloudnative-pg/releases/download/v1.30.3/cnpg-1.30.3.yaml"
_CNPG_SHA256 = "31b9ff24a7e69de6d2742ffc7f3bfb0363da0a98f5f1495bc625a2ee48177251"


def up() -> None:
    _step("computer", _check_computer)
    second_site.prepare([*customers.CUSTOMERS, second_site.PLATFORM])
    with ThreadPoolExecutor() as pool:
        # The longest waits do not depend on each other.
        starting = pool.submit(servers.start)
        downloading = pool.submit(images.download)
        own = _step("images", images.build)
        others = _step("downloads", downloading.result)
        _step("servers", starting.result)
    # Kubernetes takes up to half a minute to find a new kind of object, and nobody can order before that.
    servers.kubectl("apply", "--server-side", "--filename=/deploy/platform/databases.yaml")
    _step("loading", lambda: images.load([*others, *own.values()]))
    _step("names", _run_dns_everywhere)
    _step("boundaries", _wait_for_boundaries)
    _step("second site", _invite_customers)
    _step("postgresql", _install_cloudnative_pg)
    _step("platform", lambda: _install_platform(own["operator"]))
    for customer in customers.CUSTOMERS:
        _step(customer, lambda customer=customer: customers.admit(customer))  # type: ignore[misc]


def _step[T](name: str, work: Callable[[], T]) -> T:
    started = time.monotonic()
    result = work()
    print(f"{name:<12}ok  {time.monotonic() - started:5.0f} s", flush=True)
    return result


def _check_computer() -> None:
    docker = json.loads(run(["docker", "info", "--format", "{{json .}}"]))
    rootless = any("rootless" in option for option in docker["SecurityOptions"])
    if docker["OSType"] != "linux" or docker["OperatingSystem"] == "Docker Desktop" or rootless:
        raise LabError(
            "the lab needs Docker Engine on Linux, and neither Docker Desktop nor a rootless one, "
            "because the servers are reached by their own addresses"
        )
    if int(docker["ServerVersion"].partition(".")[0]) < _NEEDS_DOCKER:
        raise LabError(f"the lab needs Docker Engine {_NEEDS_DOCKER} or newer, and this is {docker['ServerVersion']}")
    if servers.running():
        return
    memory = dict(line.split(":") for line in Path("/proc/meminfo").read_text().splitlines())
    available_gib = int(memory["MemAvailable"].split()[0]) / 1024**2
    if available_gib < _NEEDS_MEMORY_GIB:
        raise LabError(f"the lab needs {_NEEDS_MEMORY_GIB} GiB of memory, and {available_gib:.1f} GiB are free")
    free_gb = shutil.disk_usage(docker["DockerRootDir"]).free / 1000**3
    if not servers.exist() and free_gb < _NEEDS_DISK_GB:
        raise LabError(f"the lab needs {_NEEDS_DISK_GB} GB on the disk of Docker, and {free_gb:.0f} GB are free")


def _run_dns_everywhere() -> None:
    """K3s starts one DNS server. If its computer dies, no customer finds any database for five minutes."""
    servers.kubectl("scale", "deployment/coredns", "--namespace=kube-system", f"--replicas={len(servers.NAMES)}")
    _wait_for("kube-system", "coredns")


def _wait_for_boundaries() -> None:
    """Containers of one server talk through a bridge, and Kubernetes' rules see that only if the kernel shows it.

    The first rule for a pod makes the kernel load the module for that. If it cannot, no customer is kept apart from
    another one on the same server, and nothing says so.
    """

    def shown() -> bool:
        switch = "/proc/sys/net/bridge/bridge-nf-call-iptables"
        return all(servers.on(server, "cat", switch).strip() == "1" for server in servers.NAMES)

    remedy = "sudo modprobe br_netfilter"
    wait_until(shown, f"the kernel shows Kubernetes what passes between two containers; try {remedy}", 60)


def _invite_customers() -> None:
    """Before the platform comes, because it writes there from the first moment."""
    second_site.furnish(second_site.PLATFORM)
    for customer in customers.CUSTOMERS:
        customers.invite(customer)


def _install_cloudnative_pg() -> None:
    _download_cloudnative_pg(ROOT / "deploy" / "cloudnative-pg" / _CNPG_URL.rpartition("/")[2])
    servers.kubectl("apply", "--server-side", "--force-conflicts", "--kustomize=/deploy/cloudnative-pg", timeout_s=120)
    _wait_for("cnpg-system", "cnpg-controller-manager")


def _download_cloudnative_pg(file: Path) -> None:
    def is_right(content: bytes) -> bool:
        return hashlib.sha256(content).hexdigest() == _CNPG_SHA256

    if file.exists() and is_right(file.read_bytes()):
        return
    with urllib.request.urlopen(_CNPG_URL, timeout=60) as response:
        content = response.read()
    if not is_right(content):
        raise LabError(f"{_CNPG_URL} is not the file that this version was tested with")
    file.write_bytes(content)


def _install_platform(operator_image: str) -> None:
    folder = ROOT / "deploy" / "platform"
    manifests = "\n---\n".join(file.read_text() for file in sorted(folder.glob("*.yaml")))
    released = f"dbaas-platform/operator:{version('dbaas-platform')}"
    if manifests.count(released) != 1:
        raise LabError(f"deploy/platform does not name the image {released} once")
    manifests = manifests.replace(released, operator_image)
    servers.kubectl("apply", "--server-side", "--force-conflicts", "--filename=-", stdin=manifests)
    _wait_for("dbaas-system", "operator")


def _wait_for(namespace: str, deployment: str) -> None:
    servers.kubectl(
        "rollout", "status", f"deployment/{deployment}", f"--namespace={namespace}", "--timeout=120s", timeout_s=130
    )
