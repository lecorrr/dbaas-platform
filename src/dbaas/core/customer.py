"""A customer is a namespace with the label dbaas.internal/customer. This is what keeps customers apart."""

from dbaas.core.model import GROUP, Database, Manifest, part_of

# The databases of one customer. More are refused when they are ordered, not when there is no room left for them.
DATABASES_PER_CUSTOMER = 5
_ACCOUNT = "customer"
_RBAC = "rbac.authorization.k8s.io"
# Only the platform's own programs reach into a customer's namespace.
_PLATFORM_NAMESPACES = ("dbaas-system", "cnpg-system")

# The Secret with a customer's key to the place where backups lie. Whoever looks after that place makes it, not the
# platform, and that is what makes a customer, together with the namespace.
SECOND_SITE = "second-site"

NAMESPACE_LABELS = {"pod-security.kubernetes.io/enforce": "restricted"}


def boundaries(customer: str) -> list[Manifest]:
    return [_network_policy(customer), *_account(customer)]


def access_to_password(database: Database) -> list[Manifest]:
    """The customer may read this one Secret. Others in the namespace hold the platform's own passwords and keys."""
    name = database.secret
    rules = [{"apiGroups": [""], "resources": ["secrets"], "resourceNames": [name], "verbs": ["get"]}]
    return [
        part_of(database, f"{_RBAC}/v1", "Role", name) | {"rules": rules},
        part_of(database, f"{_RBAC}/v1", "RoleBinding", name) | _binding(database.customer, name),
    ]


def _network_policy(customer: str) -> Manifest:
    neighbours: list[Manifest] = [{"podSelector": {}}]
    neighbours += [
        {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": namespace}}}
        for namespace in _PLATFORM_NAMESPACES
    ]
    return _object(customer, "networking.k8s.io/v1", "NetworkPolicy", "only-this-customer") | {
        "spec": {"podSelector": {}, "policyTypes": ["Ingress"], "ingress": [{"from": neighbours}]}
    }


def quota(customer: str) -> Manifest:
    return _object(customer, "v1", "ResourceQuota", "databases") | {
        "spec": {"hard": {f"count/databases.{GROUP}": str(DATABASES_PER_CUSTOMER)}}
    }


def is_too_early(answer: Manifest) -> bool:
    """Kubernetes needs up to half a minute to find a new kind of object, and counts what it knows when a quota is new.

    One from before that has no number of databases. So it refuses every order, for up to five minutes.
    """
    status = answer.get("status", {})
    return "hard" in status and "used" not in status


def _account(customer: str) -> list[Manifest]:
    rules = [
        {
            "apiGroups": [GROUP],
            "resources": ["databases"],
            "verbs": ["get", "list", "watch", "create", "patch", "delete"],
        }
    ]
    return [
        _object(customer, "v1", "ServiceAccount", _ACCOUNT) | {"automountServiceAccountToken": False},
        _object(customer, f"{_RBAC}/v1", "Role", _ACCOUNT) | {"rules": rules},
        _object(customer, f"{_RBAC}/v1", "RoleBinding", _ACCOUNT) | _binding(customer, _ACCOUNT),
    ]


def _binding(customer: str, role: str) -> Manifest:
    return {
        "roleRef": {"apiGroup": _RBAC, "kind": "Role", "name": role},
        "subjects": [{"kind": "ServiceAccount", "namespace": customer, "name": _ACCOUNT}],
    }


def _object(customer: str, api_version: str, kind: str, name: str) -> Manifest:
    return {"apiVersion": api_version, "kind": kind, "metadata": {"namespace": customer, "name": name}}
