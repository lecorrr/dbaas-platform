import os
import subprocess
import sys
from pathlib import Path

import pytest
from unit.core.examples import NOON, database, identity, pod

from dbaas.core.archive import Delivery
from dbaas.core.model import PLANS, Engine, Manifest, Role
from dbaas.core.postgres import (
    EMPTY,
    Beginning,
    beginning_of,
    cluster,
    has_failed,
    has_sender,
    log_fails_since,
    mark_lost,
    object_stores,
    patience,
    platform_secret,
    unfinished,
)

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
        "reserved_connections": "2",
        "shared_buffers": "64MB",
        "effective_cache_size": "192MB",
        "maintenance_work_mem": "32MB",
        "work_mem": "4MB",
        "max_wal_size": "256MB",
        "wal_retrieve_retry_interval": "1s",
        "wal_receiver_timeout": "40s",
        "wal_keep_size": "256MB",
        "archive_timeout": "60s",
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


def test_the_primary_keeps_nothing_for_a_replica_that_is_away_but_a_quarter_of_the_disk() -> None:
    spec = cluster(ORDERS)["spec"]
    assert spec["replicationSlots"] == {"highAvailability": {"enabled": False}}
    assert spec["postgresql"]["parameters"]["wal_keep_size"] == "256MB"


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


def test_the_log_goes_to_the_customers_own_place_at_the_second_site() -> None:
    store, _ = object_stores("shop")
    assert identity(store) == "barmancloud.cnpg.io/v1 ObjectStore shop/second-site"

    def key(name: str) -> dict[str, str]:
        return {"name": "second-site", "key": name}

    assert store["spec"]["configuration"] == {
        "destinationPath": "s3://shop/",
        "endpointURL": "https://10.43.0.20:8443",
        "endpointCA": key("ca.crt"),
        "s3Credentials": {
            "accessKeyId": key("id"),
            "secretAccessKey": key("secret"),
            "sseCustomerKey": key("key"),
        },
        "wal": {
            "compression": "zstd",
            "maxParallel": 1,
            "archiveAdditionalCommandArgs": ["--read-timeout=10"],
            "restoreAdditionalCommandArgs": ["--read-timeout=3"],
        },
        "data": {"compression": "zstd", "immediateCheckpoint": True, "jobs": 1},
    }
    assert cluster(ORDERS)["spec"]["plugins"] == [
        {
            "name": "barman-cloud.cloudnative-pg.io",
            "enabled": True,
            "isWALArchiver": True,
            "parameters": {"barmanObjectName": "second-site", "serverName": "orders-uid-1"},
        }
    ]


@pytest.mark.parametrize(
    ("delivery", "closed_after"),
    [(Delivery.WORKS, "60s"), (Delivery.RESUMES, "60s"), (Delivery.WAITS, "1h"), (Delivery.GIVEN_UP, "0")],
)
def test_the_servers_stay_whatever_becomes_of_the_log(delivery: Delivery, closed_after: str) -> None:
    usual, manifest = cluster(ORDERS), cluster(ORDERS, EMPTY, delivery)
    spec = manifest["spec"]
    assert spec["postgresql"]["parameters"].pop("archive_timeout") == closed_after
    is_given_up = delivery is Delivery.GIVEN_UP
    assert spec["plugins"][0]["enabled"] is not is_given_up
    # Otherwise all servers would be replaced to get rid of the program that sends the log.
    annotations = {"cnpg.io/reconcilePodSpec": "disabled"} if is_given_up else {}
    assert manifest["metadata"].pop("annotations") == usual["metadata"].pop("annotations") | annotations
    # And nothing else is different.
    del usual["spec"]["postgresql"]["parameters"]["archive_timeout"]
    spec["plugins"][0]["enabled"] = True
    assert manifest == usual


def test_cloudnative_pg_says_since_when_the_log_is_not_delivered() -> None:
    ready = {"type": "Ready", "status": "False", "lastTransitionTime": "2026-12-01T11:00:00Z"}
    works = {"type": "ContinuousArchiving", "status": "True", "lastTransitionTime": "2026-12-01T11:30:00Z"}
    fails = works | {"status": "False", "lastTransitionTime": "2026-12-01T12:00:00Z"}
    assert log_fails_since({"status": {"conditions": [ready, fails]}}) == NOON
    assert log_fails_since({"status": {"conditions": [ready, works]}}) is None
    assert log_fails_since({}) is None


def test_what_stands_beside_a_server_reserves_all_that_it_may_use() -> None:
    """Otherwise Kubernetes ends the whole server first when a computer runs out of memory."""
    store, _ = object_stores("shop")
    resources = store["spec"]["instanceSidecarConfiguration"]["resources"]
    assert resources["limits"] == {"cpu": "200m", "memory": "256Mi"}
    # A number of tries is hidden there.
    assert resources["requests"].pop("ephemeral-storage")
    assert resources["requests"] == resources["limits"]


def test_only_a_restore_waits_for_a_second_site_that_is_away() -> None:
    """Its pod gets the environment of the servers. Nothing but the resources comes from the store for restores."""
    always, at_a_restore = [store["spec"]["instanceSidecarConfiguration"] for store in object_stores("shop")]
    assert at_a_restore["env"] == always["env"]
    assert always["env"] == [
        *cluster(ORDERS)["spec"]["env"],
        {"name": "AWS_RETRY_MODE", "value": "standard"},
        {"name": "AWS_MAX_ATTEMPTS", "valueFrom": {"resourceFieldRef": {"resource": "requests.ephemeral-storage"}}},
        {"name": "PYTHONPATH", "value": "/projected"},
    ]
    assert always["resources"]["requests"]["ephemeral-storage"] == "1"
    assert at_a_restore["resources"]["requests"]["ephemeral-storage"] == "100"


def test_nobody_tries_for_a_minute_to_reach_a_second_site_that_is_silent(tmp_path: Path) -> None:
    """A replica cannot become the primary before it has asked there for the next file of the log."""
    files = patience("shop")
    assert identity(files) == "v1 ConfigMap shop/second-site"
    # A server starts without them, too.
    source = {"configMap": {"name": "second-site", "optional": True}}
    assert cluster(ORDERS)["spec"]["projectedVolumeTemplate"] == {"sources": [source]}
    for name, text in files["data"].items():
        (tmp_path / name).write_text(text)
    # This is how barman asks for a connection. It has no option for that.
    program = "from botocore.config import Config; print(Config(read_timeout=10).connect_timeout)"
    environment = os.environ | {"PYTHONPATH": str(tmp_path)}
    answer = subprocess.run(
        [sys.executable, "-c", program], env=environment, capture_output=True, check=True, text=True
    )
    assert (answer.stdout, answer.stderr) == ("3\n", "")


def test_a_restore_reads_the_same_place_in_more_of_a_hurry() -> None:
    always, at_a_restore = object_stores("shop")
    assert identity(at_a_restore) == "barmancloud.cnpg.io/v1 ObjectStore shop/second-site-for-restores"
    log = at_a_restore["spec"]["configuration"].pop("wal")
    assert log == always["spec"]["configuration"].pop("wal") | {
        "maxParallel": 4,
        "restoreAdditionalCommandArgs": ["--read-timeout=30"],
    }
    assert at_a_restore["spec"]["configuration"] == always["spec"]["configuration"]
    resources = at_a_restore["spec"]["instanceSidecarConfiguration"]["resources"]
    assert resources["limits"] == {"cpu": "2", "memory": "320Mi"}
    assert resources["requests"] == {"cpu": "200m", "memory": "320Mi", "ephemeral-storage": "100"}


def test_a_server_from_before_the_backups_has_nobody_who_sends_them() -> None:
    before = {"spec": {"initContainers": [{"name": "bootstrap-controller"}], "containers": [{"name": "postgres"}]}}
    assert not has_sender(before)
    assert not has_sender({"spec": {"containers": [{"name": "postgres"}]}})
    before["spec"]["initContainers"].append({"name": "plugin-barman-cloud"})
    assert has_sender(before)


def test_a_database_begins_empty_unless_the_order_says_otherwise() -> None:
    spec = cluster(ORDERS)["spec"]
    assert spec["bootstrap"] == {"initdb": {"database": "app", "owner": "app", "dataChecksums": True}}
    assert "externalClusters" not in spec
    recovery: Manifest = {"bootstrap": {"recovery": {"source": "origin"}}, "externalClusters": [{"name": "origin"}]}
    assert cluster(ORDERS, Beginning(recovery))["spec"] == spec | recovery


def test_only_as_long_as_a_database_is_new_it_says_so_and_what_it_must_have_read() -> None:
    # Whoever begins anew finds what the last try has sent to the second site.
    always = {"cnpg.io/skipEmptyWalArchiveCheck": "enabled"}
    file = "000000030000000000000003"
    for begun, notes in (
        (EMPTY, {"dbaas.internal/new": "true"}),
        (Beginning({}, file), {"dbaas.internal/new": "true", "dbaas.internal/must-read": file}),
        (Beginning({}, is_new=False), {}),
    ):
        assert cluster(ORDERS, begun)["metadata"]["annotations"] == always | notes


def test_what_a_database_has_begun_with_stays_as_it_is() -> None:
    """The archive may be gone long before the database."""
    recovery: Manifest = {"bootstrap": {"recovery": {"source": "origin"}}, "externalClusters": [{"name": "origin"}]}
    for begun in (Beginning(recovery, "000000030000000000000003"), Beginning(recovery, is_new=False), EMPTY):
        assert beginning_of(cluster(ORDERS, begun)) == begun


def test_a_database_from_before_there_were_backups_is_not_new() -> None:
    old = {"metadata": {"name": "orders"}, "spec": {"instances": 3, **EMPTY.parts}}
    assert beginning_of(old) == Beginning(EMPTY.parts, is_new=False)


def test_cloudnative_pg_says_when_it_does_not_try_again() -> None:
    phases = {
        "Cluster in healthy state": False,
        "Setting up primary": False,
        "Cluster is unrecoverable and needs manual intervention": True,
    }
    assert {phase: has_failed({"status": {"phase": phase}}) for phase in phases} == phases
    assert not has_failed({})


def test_a_move_waits_twenty_seconds_for_the_log_and_not_an_hour() -> None:
    assert cluster(ORDERS)["spec"]["switchoverDelay"] == 20


def test_the_platform_gets_in_although_customers_hold_all_connections() -> None:
    spec = cluster(ORDERS)["spec"]
    (role,) = spec["managed"]["roles"]
    assert role == {
        "name": "dbaas_platform",
        "ensure": "present",
        "login": True,
        "connectionLimit": 2,
        "inRoles": ["pg_monitor", "pg_use_reserved_connections", "pg_checkpoint"],
        "passwordSecret": {"name": "orders-platform"},
    }
    assert spec["postgresql"]["parameters"]["reserved_connections"] == str(role["connectionLimit"])
    secret = platform_secret(ORDERS, "ours")
    assert identity(secret) == "v1 Secret shop/orders-platform"
    assert secret["type"] == "kubernetes.io/basic-auth"
    assert secret["stringData"] == {"username": "dbaas_platform", "password": "ours"}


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
