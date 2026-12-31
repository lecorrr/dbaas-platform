"""Puts everything on the servers that runs there: the images, what Kubernetes itself needs, and the platform."""

import base64
import hashlib
import json
import shutil
import time
import urllib.request
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

from dbaas_lab import certificates, customers, images, second_site, servers, snapshots
from dbaas_lab.shell import ROOT, LabError, run, wait_until

# The first one that can hand over an image for one kind of processor only.
_NEEDS_DOCKER = 28
_NEEDS_MEMORY_GIB = 4
_CNPG_NAMESPACE = "cnpg-system"
_PLATFORM = ROOT / "deploy" / "platform"
# The images once for this computer and once for each server, the databases, and some room to grow.
_NEEDS_DISK_GB = 16
# What a new version may bring, the same way. The databases are on this disk, too, and stop when it is full.
_UPDATE_NEEDS_DISK_GB = 7


@dataclass(frozen=True)
class _Released:
    """What others have published, as this version was tested with it."""

    url: str
    sha256: str
    # Beside the changes to it, below the folder "deploy".
    file: str


_CLOUDNATIVE_PG = _Released(
    "https://github.com/cloudnative-pg/cloudnative-pg/releases/download/v1.30.3/cnpg-1.30.3.yaml",
    "31b9ff24a7e69de6d2742ffc7f3bfb0363da0a98f5f1495bc625a2ee48177251",
    "cloudnative-pg/cnpg-1.30.3.yaml",
)
_BARMAN_CLOUD = _Released(
    "https://github.com/cloudnative-pg/plugin-barman-cloud/releases/download/v0.16.0/manifest.yaml",
    "aee614683892dd4b44ff9f7afaca55254f1c28de17abbaa0552bf2e1228f7155",
    "barman-cloud/barman-cloud-0.16.0.yaml",
)


def install(start_servers: Callable[[], object]) -> Mapping[str, str]:
    """Returns our own images by their name. What is there already stays, and this can be stopped anywhere."""
    with ThreadPoolExecutor() as pool:
        # The longest waits do not depend on each other.
        starting = pool.submit(start_servers)
        downloading = pool.submit(images.download)
        own = step("images", images.build)
        others = step("downloads", downloading.result)
        step("servers", starting.result)
    # Kubernetes takes up to half a minute to find a new kind of object, and nobody can order before that.
    first = [f"--filename=/deploy/platform/{name}.yaml" for name in ("0-namespace", "databases")]
    servers.kubectl("apply", "--server-side", *first)
    step("loading", lambda: images.load([*others, *own.values()]))
    step("names", _run_dns_everywhere)
    step("boundaries", _wait_for_boundaries)
    step("second site", _invite_customers)
    step("postgresql", _install_cloudnative_pg)
    step("platform", lambda: _install_platform(own))
    return own


def admit_customers() -> None:
    for customer in customers.CUSTOMERS:
        step(customer, lambda customer=customer: customers.admit(customer))  # type: ignore[misc]


def step[T](name: str, work: Callable[[], T]) -> T:
    started = time.monotonic()
    result = work()
    print(f"{name:<12}ok  {time.monotonic() - started:5.0f} s", flush=True)
    return result


def check_computer() -> None:
    docker = json.loads(run(["docker", "info", "--format", "{{json .}}"]))
    rootless = any("rootless" in option for option in docker["SecurityOptions"])
    if docker["OSType"] != "linux" or docker["OperatingSystem"] == "Docker Desktop" or rootless:
        raise LabError(
            "the lab needs Docker Engine on Linux, and neither Docker Desktop nor a rootless one, "
            "because the servers are reached by their own addresses"
        )
    if int(docker["ServerVersion"].partition(".")[0]) < _NEEDS_DOCKER:
        raise LabError(f"the lab needs Docker Engine {_NEEDS_DOCKER} or newer, and this is {docker['ServerVersion']}")
    if not servers.running():
        _check_memory()
    _check_disk(docker["DockerRootDir"])


def _check_memory() -> None:
    memory = dict(line.split(":") for line in Path("/proc/meminfo").read_text().splitlines())
    available_gib = int(memory["MemAvailable"].split()[0]) / 1024**2
    if available_gib < _NEEDS_MEMORY_GIB:
        raise LabError(f"the lab needs {_NEEDS_MEMORY_GIB} GiB of memory, and {available_gib:.1f} GiB are free")


def _check_disk(folder: str) -> None:
    if servers.exist() and not images.missing():
        return
    needed_gb = _UPDATE_NEEDS_DISK_GB if servers.exist() else _NEEDS_DISK_GB
    free_gb = shutil.disk_usage(folder).free / 1000**3
    if free_gb < needed_gb:
        raise LabError(f"the lab needs {needed_gb} GB more on the disk of Docker, and {free_gb:.0f} GB are free")


def _run_dns_everywhere() -> None:
    """K3s starts one DNS server. If its computer dies, no customer finds any database for five minutes.

    With three of them, everybody asks the one on the same server, and the others only while that one is not ready. By
    default every third question goes to a dead one until Kubernetes gives it up, and most programs ask that one again.
    """
    where = "--namespace=kube-system"
    servers.kubectl("scale", "deployment/coredns", where, f"--replicas={len(servers.NAMES)}")
    nearest = json.dumps({"spec": {"trafficDistribution": "PreferSameNode"}})
    servers.kubectl("patch", "service", "kube-dns", where, "--type=merge", f"--patch={nearest}")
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
    snapshots.prepare()
    authority = {"ca.crt": second_site.credentials(second_site.PLATFORM)["ca.crt"]}
    metadata = {"namespace": "dbaas-system", "name": "second-site"}
    servers.apply({"apiVersion": "v1", "kind": "ConfigMap", "metadata": metadata, "data": authority})
    for customer in customers.CUSTOMERS:
        customers.invite(customer)


def _install_cloudnative_pg() -> None:
    _install(_CLOUDNATIVE_PG)
    shown = [
        _introduce("barman-cloud", "barman-cloud-server-tls"),
        _introduce("barman-cloud-client", "barman-cloud-client-tls"),
    ]
    _install(_BARMAN_CLOUD)
    # CloudNativePG reads the certificates only when it starts. With others in its description it starts anew.
    fingerprint = hashlib.sha256("".join(shown).encode()).hexdigest()
    annotations = {"dbaas.internal/certificates": fingerprint}
    patch = json.dumps({"spec": {"template": {"metadata": {"annotations": annotations}}}})
    for deployment in ("cnpg-controller-manager", "barman-cloud"):
        where = f"--namespace={_CNPG_NAMESPACE}"
        servers.kubectl("patch", "deployment", deployment, where, "--type=merge", f"--patch={patch}")
        _wait_for(_CNPG_NAMESPACE, deployment)


def _install(released: _Released) -> None:
    file = ROOT / "deploy" / released.file
    _download(released, file)
    servers.kubectl("apply", "--server-side", "--force-conflicts", f"--kustomize=/deploy/{file.parent.name}")


def _download(released: _Released, file: Path) -> None:
    def is_right(content: bytes) -> bool:
        return hashlib.sha256(content).hexdigest() == released.sha256

    if file.exists() and is_right(file.read_bytes()):
        return
    with urllib.request.urlopen(released.url, timeout=60) as response:  # noqa: S310 (written at the top of this file)
        content = response.read()
    if not is_right(content):
        raise LabError(f"{released.url} is not the file that this version was tested with")
    file.write_bytes(content)


def _introduce(program: str, secret: str) -> str:
    """The certificate of a program of the platform. It is a new one if there is none that is good for a while."""
    where = f"--namespace={_CNPG_NAMESPACE}"
    there = servers.kubectl("get", "secret", secret, where, "--ignore-not-found", "--output=jsonpath={.data.tls\\.crt}")
    if there and not certificates.is_due(base64.b64decode(there).decode(), datetime.now(UTC)):
        return there
    identity = certificates.issue(program)
    # With the one who signed it, because a program written in Go shows its certificate to nobody who does not name
    # that one.
    chain = identity.certificate + identity.authority
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "kubernetes.io/tls",
        "metadata": {"namespace": _CNPG_NAMESPACE, "name": secret},
        "stringData": {"tls.crt": chain, "tls.key": identity.key},
    }
    servers.apply(manifest)
    return base64.b64encode(chain.encode()).decode()


def _install_platform(own_images: Mapping[str, str]) -> None:
    manifests = "\n---\n".join(file.read_text() for file in sorted(_PLATFORM.glob("*.yaml")))
    # What runs here are not the released images but those that were just built.
    for name, image in own_images.items():
        manifests = manifests.replace(f"dbaas-platform/{name}:{version('dbaas-platform')}", image)
    servers.kubectl("apply", "--server-side", "--force-conflicts", "--filename=-", stdin=manifests)
    for deployment in ("operator", "backups"):
        _wait_for("dbaas-system", deployment)


def _wait_for(namespace: str, deployment: str) -> None:
    servers.kubectl(
        "rollout", "status", f"deployment/{deployment}", f"--namespace={namespace}", "--timeout=120s", timeout_s=130
    )
