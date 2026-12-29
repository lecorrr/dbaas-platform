from dbaas_lab import up


def test_a_redis_is_up_to_date_when_all_its_servers_were_replaced() -> None:
    def is_up_to_date(image: str = "archiver:2", **changes: int) -> bool:
        status = {"observedGeneration": 4, "updatedReplicas": 3, "readyReplicas": 3} | changes
        pod = {"spec": {"containers": [{"image": "redis:8"}, {"image": image}]}}
        stateful_set = {"metadata": {"generation": 4}, "spec": {"replicas": 3, "template": pod}, "status": status}
        return up._is_up_to_date(stateful_set, "archiver:2")

    assert is_up_to_date()
    assert not is_up_to_date("archiver:1")
    assert not is_up_to_date(observedGeneration=3)
    assert not is_up_to_date(updatedReplicas=2)
    assert not is_up_to_date(readyReplicas=2)
