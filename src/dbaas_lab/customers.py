"""Customers of the lab, and the file with which each of them orders."""

import base64
import json
import time
from pathlib import Path
from typing import Any

from dbaas.core.model import CUSTOMER_LABEL
from dbaas_lab import servers
from dbaas_lab.shell import LabError

SHOP, CLINIC = "shop", "clinic"
_VALID_FOR = "720h"


def kubeconfig(customer: str) -> Path:
    return servers.STATE / f"{customer}.kubeconfig"


def admit(customer: str) -> None:
    """All that makes a customer is a namespace with a label. The platform does the rest, and here we wait for it."""
    namespace = {"apiVersion": "v1", "kind": "Namespace"}
    metadata = {"name": customer, "labels": {CUSTOMER_LABEL: "true"}}
    servers.kubectl("apply", "--server-side", "-f", "-", stdin=json.dumps(namespace | {"metadata": metadata}))
    token = _token(customer)
    file = kubeconfig(customer)
    file.touch(mode=0o600)
    file.write_text(json.dumps(_config(customer, token), indent=2) + "\n")


def _token(customer: str) -> str:
    deadline = time.monotonic() + 60
    while True:
        try:
            return servers.kubectl(
                "create", "token", "customer", f"--namespace={customer}", f"--duration={_VALID_FOR}"
            ).strip()
        except LabError as error:
            if time.monotonic() > deadline:
                raise LabError(f"the platform has not set up {customer} within a minute: {error}") from error
            time.sleep(0.5)


def _config(customer: str, token: str) -> dict[str, Any]:
    """One entry for each server. The command line takes the first that answers; kubectl has --context."""
    authority = servers.on(servers.running()[0], "cat", "/var/lib/rancher/k3s/server/tls/server-ca.crt")
    ca = base64.b64encode(authority.encode()).decode()
    clusters = [
        {
            "name": server,
            "cluster": {"server": f"https://{servers.address(server)}:6443", "certificate-authority-data": ca},
        }
        for server in servers.NAMES
    ]
    contexts = [
        {"name": server, "context": {"cluster": server, "user": customer, "namespace": customer}}
        for server in servers.NAMES
    ]
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": clusters,
        "contexts": contexts,
        "users": [{"name": customer, "user": {"token": token}}],
        "current-context": servers.NAMES[0],
    }
