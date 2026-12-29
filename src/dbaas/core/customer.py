"""A customer is a namespace with the label dbaas.internal/customer. This is what keeps customers apart."""

from dbaas.core.model import GROUP, Database, Manifest, part_of

# The databases of one customer. More are refused when they are ordered, not when there is no room left for them.
DATABASES_PER_CUSTOMER = 5
_ACCOUNT = "customer"
_RBAC = "rbac.authorization.k8s.io"
# Only the platform's own programs reach into a customer's namespace.
_PLATFORM_NAMESPACES = ("dbaas-system", "cnpg-system")
# deploy/platform/backups.yaml says what is in it.
_BACKUPS_ROLE = "dbaas-backups-of-a-customer"

NAMESPACE_LABELS = {"pod-security.kubernetes.io/enforce": "restricted"}


def boundaries(customer: str) -> list[Manifest]:
    return [_network_policy(customer), *_account(customer), _way_in_for_backups(customer)]


def _way_in_for_backups(customer: str) -> Manifest:
    """It reads and restores backups in the namespaces of customers, and has no business in any other."""
    # No database can have a name with a colon.
    return _object(customer, f"{_RBAC}/v1", "RoleBinding", "dbaas:backups") | {
        "roleRef": {"apiGroup": _RBAC, "kind": "ClusterRole", "name": _BACKUPS_ROLE},
        "subjects": [{"kind": "ServiceAccount", "namespace": "dbaas-system", "name": "backups"}],
    }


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
    look = ["get", "list", "watch"]
    rules = [
        {"apiGroups": [GROUP], "resources": ["databases"], "verbs": [*look, "create", "patch", "delete"]},
        {"apiGroups": [GROUP], "resources": ["archives"], "verbs": look},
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
