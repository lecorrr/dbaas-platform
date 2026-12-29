"""Customers of the lab, the file with which each of them orders, and the pods in which their programs run."""

import base64
import json
import secrets
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from dbaas.core.customer import SECOND_SITE
from dbaas.core.model import CUSTOMER_LABEL
from dbaas_lab import images, second_site, servers
from dbaas_lab.shell import LabError, keep

SHOP, CLINIC = "shop", "clinic"
CUSTOMERS = (SHOP, CLINIC)
_VALID_FOR = "720h"


def kubeconfig(customer: str) -> Path:
    return servers.STATE / f"{customer}.kubeconfig"


def invite(customer: str) -> None:
    """What makes a customer: a namespace with a label, and a place of their own at the second site."""
    second_site.furnish(customer)
    namespace = {"apiVersion": "v1", "kind": "Namespace"}
    metadata = {"name": customer, "labels": {CUSTOMER_LABEL: "true"}}
    _apply(namespace | {"metadata": metadata})
    secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"namespace": customer, "name": SECOND_SITE}}
    _apply(secret | {"stringData": second_site.credentials(customer) | {"key": _encryption_key(customer)}})


def _apply(manifest: dict[str, Any]) -> None:
    servers.kubectl("apply", "--server-side", "--filename=-", stdin=json.dumps(manifest))


def _encryption_key(customer: str) -> str:
    """Made once. With another one nobody could read any more what is there already, and the store does not have it."""
    there = servers.kubectl("get", "secret", SECOND_SITE, f"--namespace={customer}", "--ignore-not-found", "-o=json")
    if there:
        return base64.b64decode(json.loads(there)["data"]["key"]).decode()
    return base64.b64encode(secrets.token_bytes(32)).decode()


def admit(customer: str) -> None:
    """Waits until the platform has set everything up for a customer, and writes the file with which they order."""
    token = _token(customer)
    keep(kubeconfig(customer), json.dumps(_config(customer, token), indent=2) + "\n")


def program(customer: str, name: str, arguments: Sequence[str]) -> dict[str, Any]:
    """A pod with a program in Python. Customers may not start any, so the lab does it for them."""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"namespace": customer, "name": name},
        "spec": {
            "terminationGracePeriodSeconds": 1,
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            # By default a question to a dead DNS server is asked again after five seconds.
            "dnsConfig": {"options": [{"name": "timeout", "value": "1"}, {"name": "attempts", "value": "3"}]},
            "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [
                {
                    "name": "program",
                    "image": images.built("customer"),
                    "args": ["python", *arguments],
                    "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "64Mi"}},
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                }
            ],
        },
    }


def _token(customer: str) -> str:
    deadline = time.monotonic() + 90
    while True:
        try:
            quota = servers.read("resourcequota", "databases", f"--namespace={customer}")
            if "used" in quota["status"]:
                return servers.kubectl(
                    "create", "token", "customer", f"--namespace={customer}", f"--duration={_VALID_FOR}"
                ).strip()
            reason = "Kubernetes does not count databases yet"
        except LabError as error:
            reason = str(error)
        if time.monotonic() > deadline:
            raise LabError(f"the platform has not set up {customer} within 90 s: {reason}")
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
