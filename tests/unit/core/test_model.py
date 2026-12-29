import base64
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from unit.core.examples import NOON, database

from dbaas.core.model import (
    IMAGES,
    PLANS,
    Engine,
    InvalidDatabaseError,
    Manifest,
    Origin,
    Role,
    Unscheduled,
    newest_version,
    parse_database,
    parse_pod,
    part_of,
    password_in,
)


def order(**spec: Any) -> Manifest:
    return {
        "metadata": {"namespace": "shop", "name": "carts", "uid": "uid-1", "generation": 3},
        "spec": {"engine": "redis", "version": "8", "plan": "small", "highlyAvailable": True} | spec,
    }


def test_an_order_is_read_as_it_was_written() -> None:
    assert parse_database(order()) == database()
    assert parse_database(order(plan="medium", highlyAvailable=False)) == database(
        plan=PLANS["medium"], highly_available=False
    )


def test_an_order_says_what_to_begin_with() -> None:
    assert parse_database(order(restoreFrom={"archive": "carts-0a1b2c3d"})).origin == Origin("carts-0a1b2c3d")
    origin = parse_database(order(restoreFrom={"archive": "carts-0a1b2c3d", "time": "2026-12-01T12:00:07Z"})).origin
    assert origin == Origin("carts-0a1b2c3d", NOON + timedelta(seconds=7))


@pytest.mark.parametrize(
    ("spec", "unknown"),
    [({"engine": "mysql"}, "mysql"), ({"version": "18"}, "18"), ({"plan": "huge"}, "huge")],
)
def test_an_order_from_a_newer_platform_is_refused_by_name(spec: Manifest, unknown: str) -> None:
    with pytest.raises(InvalidDatabaseError, match=f"this version of the platform does not know .*{unknown}"):
        parse_database(order(**spec))


def test_three_servers_of_which_two_confirm_or_a_single_one() -> None:
    assert (database().servers, database().confirming_servers) == (3, 2)
    single = database(highly_available=False)
    assert (single.servers, single.confirming_servers) == (1, 1)


def test_a_customer_finds_address_and_password_by_the_name_of_the_database() -> None:
    assert database().address == "carts-rw.shop.svc"
    assert database().secret == "carts-app"


def test_a_database_that_is_ordered_again_has_an_archive_of_its_own() -> None:
    first, second = (database(uid=f"{begin}-91f5-4c0e-9d3c-5a4f1c0e7b11") for begin in ("0b9f6c1e", "7d2e4a90"))
    assert (first.archive, second.archive) == ("carts-0b9f6c1e", "carts-7d2e4a90")


def test_every_database_runs_an_image_with_an_exact_version() -> None:
    assert database().image == "redis:8.12.2-alpine"
    for (_, version), image in IMAGES.items():
        assert image.partition(":")[2].startswith(f"{version}.")


def test_without_a_version_a_customer_gets_the_newest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(IMAGES, (Engine.POSTGRESQL, "9"), "older, although the digit is larger")
    assert newest_version(Engine.POSTGRESQL) == "18"
    assert newest_version(Engine.REDIS) == "8"


def pod_manifest(labels: Manifest | None = None, **changes: Any) -> Manifest:
    labels = {"dbaas.internal/role": "primary"} if labels is None else labels
    metadata = {"name": "carts-0", "uid": "uid-7", "resourceVersion": "42", "labels": labels}
    return {"metadata": metadata, "status": {"conditions": [{"type": "Ready", "status": "True"}]}} | changes


def test_a_pod_says_its_role_in_our_label_or_in_cloudnativepgs() -> None:
    ours = parse_pod(pod_manifest())
    assert (ours.name, ours.role, ours.ready, ours.unscheduled, ours.resource_version) == (
        "carts-0",
        Role.PRIMARY,
        True,
        None,
        "42",
    )
    assert not ours.lost
    assert parse_pod(pod_manifest({"cnpg.io/instanceRole": "replica"})).role is Role.REPLICA
    assert parse_pod(pod_manifest({})).role is None


def test_a_pod_says_from_which_template_it_was_made() -> None:
    of_a_stateful_set = parse_pod(pod_manifest({"controller-revision-hash": "carts-84779b44d"}))
    assert (of_a_stateful_set.uid, of_a_stateful_set.revision) == ("uid-7", "carts-84779b44d")
    assert parse_pod(pod_manifest()).revision == ""


def test_a_pod_has_an_address_as_soon_as_it_has_a_place() -> None:
    assert parse_pod(pod_manifest(status={"podIP": "10.42.0.19"})).address == "10.42.0.19"
    assert parse_pod(pod_manifest(status={})).address == ""


def test_a_role_that_nobody_knows_is_no_role() -> None:
    assert parse_pod(pod_manifest({"cnpg.io/instanceRole": "unhealthy"})).role is None


def test_a_pod_that_is_going_away_is_not_ready() -> None:
    metadata = pod_manifest()["metadata"] | {"deletionTimestamp": "2026-12-01T12:00:00Z"}
    assert not parse_pod(pod_manifest(metadata=metadata)).ready
    assert not parse_pod(pod_manifest(status={})).ready
    assert not parse_pod({"metadata": pod_manifest()["metadata"]}).ready
    assert not parse_pod(pod_manifest(status={"conditions": [{"type": "Ready", "status": "False"}]})).ready


def test_a_pod_without_a_place_says_why_and_since_when() -> None:
    condition = {
        "type": "PodScheduled",
        "status": "False",
        "reason": "Unschedulable",
        "message": "0/3 nodes are available: 3 Insufficient memory. preemption: 0/3 nodes are available: 3 No victims.",
        "lastTransitionTime": "2026-12-01T12:00:00Z",
    }
    since = datetime(2026, 12, 1, 12, tzinfo=UTC)
    assert parse_pod(pod_manifest(status={"conditions": [condition]})).unscheduled == Unscheduled(
        "0/3 nodes are available: 3 Insufficient memory", since
    )
    placed = condition | {"status": "True"}
    assert parse_pod(pod_manifest(status={"conditions": [placed]})).unscheduled is None


def test_a_mishap_of_the_scheduler_is_no_lack_of_room() -> None:
    """It tries again at once. Its words are about its own work, and nobody who reads them could do anything."""
    condition = {
        "type": "PodScheduled",
        "status": "False",
        "reason": "SchedulerError",
        "message": 'running PreBind plugin "VolumeBinding": the object has been modified',
        "lastTransitionTime": "2026-12-01T12:00:00Z",
    }
    assert parse_pod(pod_manifest(status={"conditions": [condition]})).unscheduled is None


FAILED = {"terminated": {"exitCode": 1, "message": "the second site has nothing of carts-0a1b2c3d"}}


@pytest.mark.parametrize(
    ("state", "last_state", "failure"),
    [
        (FAILED, {}, "the second site has nothing of carts-0a1b2c3d"),
        ({"waiting": {"reason": "CrashLoopBackOff"}}, FAILED, "the second site has nothing of carts-0a1b2c3d"),
        ({"running": {}}, FAILED, "the second site has nothing of carts-0a1b2c3d"),
        ({"terminated": {"exitCode": 0}}, FAILED, ""),
        ({"running": {}}, {}, ""),
        ({"terminated": {"exitCode": 137}}, {}, ""),
    ],
    ids=["just now", "Kubernetes waits", "it tries again", "it has worked", "the first time", "without a word"],
)
def test_a_pod_says_why_it_cannot_begin(state: Manifest, last_state: Manifest, failure: str) -> None:
    status = {"initContainerStatuses": [{"name": "restore", "state": state, "lastState": last_state}]}
    assert parse_pod(pod_manifest(status=status)).failure == failure


def test_a_server_that_refuses_to_start_says_why() -> None:
    damaged = {"terminated": {"exitCode": 1, "message": "the backup is damaged"}}
    fine = {"state": {"terminated": {"exitCode": 0}}, "lastState": {}}
    silent = {"state": {"waiting": {}}, "lastState": {"terminated": {"exitCode": 137}}}
    status = {
        "initContainerStatuses": [fine],
        "containerStatuses": [silent, {"state": {"waiting": {}}, "lastState": damaged}],
    }
    assert parse_pod(pod_manifest(status=status)).failure == "the backup is damaged"


def test_every_part_of_a_database_goes_away_with_it() -> None:
    assert part_of(database(), "v1", "Service", "carts-rw") == {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "namespace": "shop",
            "name": "carts-rw",
            "labels": {"dbaas.internal/database": "carts"},
            "ownerReferences": [
                {
                    "apiVersion": "dbaas.internal/v1alpha1",
                    "kind": "Database",
                    "name": "carts",
                    "uid": "uid-1",
                    "controller": True,
                    "blockOwnerDeletion": True,
                }
            ],
        },
    }


def test_a_password_is_read_from_a_secret_the_way_kubernetes_returns_it() -> None:
    assert password_in({"data": {"password": base64.b64encode(b"ours").decode()}}) == "ours"
