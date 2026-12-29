from pathlib import Path

import pytest
import yaml
from unit.core.examples import database, identity

from dbaas.core import customer
from dbaas.core.model import Manifest


def boundaries() -> dict[str, Manifest]:
    """By kind, without what the platform's own programs get."""
    return {each["kind"]: each for each in customer.boundaries("shop") if each["metadata"]["name"] != "dbaas:backups"}


def test_what_every_customer_gets() -> None:
    parts = [*customer.boundaries("shop"), customer.quota("shop"), *customer.access_to_password(database())]
    assert sorted(identity(each) for each in parts) == [
        "networking.k8s.io/v1 NetworkPolicy shop/only-this-customer",
        "rbac.authorization.k8s.io/v1 Role shop/carts-app",
        "rbac.authorization.k8s.io/v1 Role shop/customer",
        "rbac.authorization.k8s.io/v1 RoleBinding shop/carts-app",
        "rbac.authorization.k8s.io/v1 RoleBinding shop/customer",
        "rbac.authorization.k8s.io/v1 RoleBinding shop/dbaas:backups",
        "v1 ResourceQuota shop/databases",
        "v1 ServiceAccount shop/customer",
    ]


def test_only_the_customer_and_the_platform_reach_a_customers_pods() -> None:
    policy = boundaries()["NetworkPolicy"]
    assert policy["metadata"] == {"namespace": "shop", "name": "only-this-customer"}
    assert policy["spec"] == {
        "podSelector": {},
        "policyTypes": ["Ingress"],
        "ingress": [
            {
                "from": [
                    {"podSelector": {}},
                    {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "dbaas-system"}}},
                    {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "cnpg-system"}}},
                ]
            }
        ],
    }


def test_a_customer_cannot_order_without_end() -> None:
    assert customer.quota("shop")["spec"] == {"hard": {"count/databases.dbaas.internal": "5"}}


@pytest.mark.parametrize(
    ("answer", "too_early"),
    [
        ({}, False),
        ({"status": {}}, False),
        ({"status": {"hard": {"count/databases.dbaas.internal": "5"}}}, True),
        ({"status": {"hard": {"count/databases.dbaas.internal": "5"}, "used": {}}}, False),
    ],
)
def test_a_quota_from_before_there_were_databases(answer: Manifest, too_early: bool) -> None:
    assert customer.is_too_early(answer) is too_early


def test_a_customer_may_order_databases_and_look_at_their_archives() -> None:
    assert boundaries()["Role"]["rules"] == [
        {
            "apiGroups": ["dbaas.internal"],
            "resources": ["databases"],
            "verbs": ["get", "list", "watch", "create", "patch", "delete"],
        },
        {"apiGroups": ["dbaas.internal"], "resources": ["archives"], "verbs": ["get", "list", "watch"]},
    ]
    binding = boundaries()["RoleBinding"]
    assert binding["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "customer"}
    assert binding["subjects"] == [{"kind": "ServiceAccount", "namespace": "shop", "name": "customer"}]
    assert boundaries()["ServiceAccount"]["automountServiceAccountToken"] is False


def test_what_looks_after_the_backups_gets_its_rights_customer_by_customer() -> None:
    (binding,) = (each for each in customer.boundaries("shop") if each["metadata"]["name"] == "dbaas:backups")
    assert binding["subjects"] == [{"kind": "ServiceAccount", "namespace": "dbaas-system", "name": "backups"}]
    given = binding["roleRef"]
    assert given["apiGroup"] == "rbac.authorization.k8s.io"
    folder = Path(__file__).parents[3] / "deploy" / "platform"
    roles = {
        each["metadata"]["name"]: each["rules"]
        for file in ("backups.yaml", "operator.yaml")
        for each in yaml.safe_load_all((folder / file).read_text())
        if each["kind"] == given["kind"] == "ClusterRole"
    }
    assert given["name"] in roles
    # Kubernetes lets the operator give away only this one of the rights that it does not have itself.
    assert [each["resourceNames"] for each in roles["dbaas-operator"] if "bind" in each["verbs"]] == [[given["name"]]]
    # Whoever may read Secrets or run pods everywhere is the administrator.
    everywhere = {kind for each in roles["dbaas-backups"] for kind in each["resources"]}
    assert everywhere.isdisjoint({"secrets", "pods"})


def test_of_all_secrets_a_customer_reads_only_their_own_password() -> None:
    role, binding = customer.access_to_password(database())
    assert role["rules"] == [
        {"apiGroups": [""], "resources": ["secrets"], "resourceNames": ["carts-app"], "verbs": ["get"]}
    ]
    assert role["metadata"]["name"] == binding["metadata"]["name"] == "carts-app"
    assert (role["apiVersion"], role["kind"], binding["kind"]) == (
        "rbac.authorization.k8s.io/v1",
        "Role",
        "RoleBinding",
    )
    assert binding["roleRef"]["name"] == "carts-app"
    assert binding["subjects"] == [{"kind": "ServiceAccount", "namespace": "shop", "name": "customer"}]


def test_a_customers_pods_run_without_special_rights() -> None:
    assert customer.NAMESPACE_LABELS == {"pod-security.kubernetes.io/enforce": "restricted"}
