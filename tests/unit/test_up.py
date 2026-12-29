from dbaas.core.model import Manifest
from dbaas_lab import up


def stateful_set(image: str = "archiver:2", files: str = "2", **status: int) -> Manifest:
    containers = [{"image": "redis:8"}, {"image": image}]
    return {
        "metadata": {"generation": 4},
        "spec": {
            "replicas": 3,
            "template": {"metadata": {"annotations": {"files": files}}, "spec": {"containers": containers}},
        },
        "status": {"observedGeneration": 4, "updatedReplicas": 3, "readyReplicas": 3} | status,
    }


def test_a_redis_is_up_to_date_when_all_its_servers_were_replaced() -> None:
    of_this_version = stateful_set()
    assert up._is_up_to_date(stateful_set(), of_this_version)
    assert not up._is_up_to_date(stateful_set("archiver:1"), of_this_version)
    assert not up._is_up_to_date(stateful_set(files="1"), of_this_version)
    assert not up._is_up_to_date(stateful_set(observedGeneration=3), of_this_version)
    assert not up._is_up_to_date(stateful_set(updatedReplicas=2), of_this_version)
    assert not up._is_up_to_date(stateful_set(readyReplicas=2), of_this_version)
