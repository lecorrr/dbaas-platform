from typing import Any

from unit.core.examples import archive, database, identity

from dbaas.core import redis, redis_check
from dbaas.core.model import PLANS, Engine, Manifest

BASE = "20261201T120000000000Z-carts-1"
CARTS = archive(name="carts-5e6f7a8b", database="carts", engine=Engine.REDIS, version="8", comparable=BASE)


def scratch() -> Manifest:
    return redis_check.scratch(CARTS, "archiver:1", "the script")


def folders_of(container: Manifest) -> dict[str, str]:
    return {each["name"]: each["mountPath"] for each in container["volumeMounts"]}


def test_one_program_fetches_the_files_and_a_redis_reads_them() -> None:
    assert identity(scratch()) == "v1 Pod shop/check-uid-9"
    spec: Any = scratch()["spec"]
    (fetch,), (compare,) = spec["initContainers"], spec["containers"]
    assert (fetch["image"], fetch["command"]) == ("archiver:1", ["python", "-m", "dbaas_archiver.check"])
    assert {each["name"]: each["value"] for each in fetch["env"]} == {
        "ARCHIVE": "carts-5e6f7a8b",
        "SESSION": BASE,
        "BUCKET": "shop",
        "SECOND_SITE_URL": "https://10.43.0.20:8443",
    }
    assert compare["image"].startswith("redis:8")
    assert compare["command"] == ["/bin/sh", "-c", "the script"]
    # Only one of them has the key to the second site.
    assert folders_of(fetch) == {"data": "/data", "second-site": "/second-site"}
    assert folders_of(compare) == {"data": "/data", "run": "/run/redis"}
    # A message about a failure begins with this.
    assert (fetch["name"], compare["name"]) == ("fetch", "compare")


def test_a_check_takes_as_much_as_one_redis_and_room_for_two_copies() -> None:
    spec: Any = redis_check.scratch(archive(**vars(CARTS) | {"plan": PLANS["medium"]}), "archiver:1", "")["spec"]
    (one,) = (
        each
        for each in redis.workload(database(plan=PLANS["medium"]), [], {}, "archiver:1")[-1]["spec"]["template"][
            "spec"
        ]["containers"]
        if each["name"] == "redis"
    )
    for each in (*spec["initContainers"], *spec["containers"]):
        assert each["resources"] == one["resources"]
    (disk,) = (each["emptyDir"] for each in spec["volumes"] if each["name"] == "data")
    assert disk == {"sizeLimit": f"{2 * PLANS['medium'].disk_gib}Gi"}


def test_a_check_runs_once_and_without_special_rights() -> None:
    pod = scratch()
    spec: Any = pod["spec"]
    assert pod["metadata"]["labels"] == {"dbaas.internal/check": "carts-5e6f7a8b"}
    assert spec["restartPolicy"] == "Never"
    assert spec["priorityClassName"] == "dbaas-check"
    assert spec["automountServiceAccountToken"] is False
    for each in (*spec["initContainers"], *spec["containers"]):
        assert each["securityContext"] == redis.NO_RIGHTS
        # Otherwise nobody would hear why it has failed.
        assert each["terminationMessagePolicy"] == "FallbackToLogsOnError"


def test_what_the_script_has_written_down() -> None:
    ended = {"exitCode": 0, "message": "by-itself 7 abc\nwith-the-log 8 abd\n"}
    pod = {"status": {"containerStatuses": [{"name": "compare", "state": {"terminated": ended}}]}}
    assert redis_check.contents_in(pod) == ({"keys": (7, "abc")}, {"keys": (8, "abd")})
