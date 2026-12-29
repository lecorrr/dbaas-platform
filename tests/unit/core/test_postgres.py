import pytest
from unit.core.examples import database, pod

from dbaas.core.model import PLANS, Engine, Role
from dbaas.core.postgres import cluster, mark_lost, unfinished

ORDERS = database(name="orders", engine=Engine.POSTGRESQL, version="18")


def test_a_write_is_confirmed_when_a_second_server_has_it() -> None:
    assert cluster(ORDERS)["spec"]["postgresql"]["synchronous"] == {
        "method": "any",
        "number": 1,
        "dataDurability": "required",
        "failoverQuorum": True,
    }


def test_a_single_server_does_not_wait_for_another() -> None:
    spec = cluster(database(engine=Engine.POSTGRESQL, version="17", highly_available=False))["spec"]
    assert spec["instances"] == 1
    assert "synchronous" not in spec["postgresql"]


def test_every_server_is_on_a_computer_of_its_own() -> None:
    spec = cluster(ORDERS)["spec"]
    assert spec["instances"] == 3
    assert spec["affinity"] == {
        "enablePodAntiAffinity": True,
        "podAntiAffinityType": "required",
        "topologyKey": "kubernetes.io/hostname",
    }


def test_passwords_and_data_never_travel_unencrypted() -> None:
    assert cluster(ORDERS)["spec"]["postgresql"]["pg_hba"] == ["hostnossl all all all reject"]


def test_the_pods_carry_the_name_of_the_database() -> None:
    manifest = cluster(ORDERS)
    assert (manifest["apiVersion"], manifest["kind"]) == ("postgresql.cnpg.io/v1", "Cluster")
    assert manifest["metadata"]["name"] == "orders"
    assert manifest["spec"]["inheritedMetadata"] == {"labels": {"dbaas.internal/database": "orders"}}
    assert manifest["spec"]["imageName"] == "ghcr.io/cloudnative-pg/postgresql:18.7-minimal-trixie"


def test_the_plan_decides_the_size() -> None:
    small = cluster(ORDERS)["spec"]
    assert small["storage"] == {"size": "1Gi"}
    assert small["resources"] == {
        "requests": {"cpu": "500m", "memory": "256Mi"},
        "limits": {"cpu": "500m", "memory": "256Mi"},
    }
    assert small["postgresql"]["parameters"] == {
        "max_connections": "50",
        "shared_buffers": "64MB",
        "effective_cache_size": "192MB",
        "maintenance_work_mem": "32MB",
        "work_mem": "4MB",
        "max_wal_size": "256MB",
        "wal_retrieve_retry_interval": "1s",
        "wal_receiver_timeout": "40s",
        "max_slot_wal_keep_size": "256MB",
    }
    medium = cluster(database(engine=Engine.POSTGRESQL, version="18", plan=PLANS["medium"]))["spec"]
    assert medium["storage"] == {"size": "4Gi"}
    assert medium["postgresql"]["parameters"]["shared_buffers"] == "128MB"
    assert medium["postgresql"]["parameters"]["max_wal_size"] == "1024MB"


def test_checksums_are_on_and_the_customer_gets_a_database_of_their_own() -> None:
    assert cluster(ORDERS)["spec"]["bootstrap"] == {
        "initdb": {"database": "app", "owner": "app", "dataChecksums": True}
    }


def test_a_server_that_has_to_stop_does_not_wait_for_its_clients() -> None:
    assert cluster(ORDERS)["spec"]["smartShutdownTimeout"] == 0


def test_a_primary_that_is_well_keeps_its_lease_when_another_computer_dies() -> None:
    spec = cluster(ORDERS)["spec"]
    # Longer than an election in etcd, which takes 2 seconds with the settings in lab/k3s.yaml.
    assert spec["primaryLease"] == {"leaseDurationSeconds": 8, "renewDeadlineSeconds": 6, "retryPeriodSeconds": 1}
    assert spec["env"] == [
        {"name": "KUBERNETES_SERVICE_HOST", "valueFrom": {"fieldRef": {"fieldPath": "status.hostIP"}}},
        {"name": "KUBERNETES_SERVICE_PORT", "value": "6443"},
    ]


def test_a_server_that_hangs_is_gone_before_another_one_is_promoted() -> None:
    spec = cluster(ORDERS)["spec"]
    readiness, liveness = spec["probes"]["readiness"], spec["probes"]["liveness"]
    # Each probe gets no answer until its timeout, and the next one starts at once.
    promoted = (
        readiness["failureThreshold"] * readiness["timeoutSeconds"] + spec["primaryLease"]["leaseDurationSeconds"]
    )
    # The two probes do not start together, so one of them may be a period late.
    late = liveness["periodSeconds"]
    ended = late + liveness["failureThreshold"] * liveness["timeoutSeconds"] + liveness["terminationGracePeriodSeconds"]
    assert ended < promoted


@pytest.mark.parametrize(
    ("status", "text"),
    [
        ({"phase": "Cluster in healthy state"}, ""),
        ({"phase": "Failing over"}, "failing over"),
        ({"phase": "Setting up primary"}, "setting up primary"),
        ({}, "not begun"),
    ],
)
def test_what_is_going_on_in_a_cluster(status: dict[str, str], text: str) -> None:
    assert unfinished({"status": status}) == text


def test_nothing_has_begun_in_a_cluster_that_nobody_has_seen_yet() -> None:
    assert unfinished({}) == "not begun"


def test_what_the_primary_says_about_its_replicas_is_a_few_seconds_old_at_most() -> None:
    assert cluster(ORDERS)["spec"]["monitoring"] == {"metricsQueriesTTL": "5s"}


def test_a_replica_that_the_primary_does_not_name_is_lost() -> None:
    primary, follower, stray = pod("orders-1", Role.PRIMARY), pod("orders-2"), pod("orders-3")
    not_ready, helper = pod("orders-4", ready=False), pod("orders-4-join", None)
    marked = mark_lost([primary, follower, stray, not_ready, helper], {"orders-2"})
    assert [each.name for each in marked] == ["orders-1", "orders-2", "orders-3", "orders-4", "orders-4-join"]
    assert [each.name for each in marked if each.lost] == ["orders-3"]
