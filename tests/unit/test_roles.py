import pytest

from dbaas_lab import roles, servers


def test_a_database_that_nobody_has_looked_at_yet_has_no_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(servers, "read", lambda *_: {"metadata": {"name": "carts"}})
    assert roles.primary("carts") == ""


def test_cloudnative_pg_moves_only_from_two_pods_to_two_pods(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a server was away there may be one, or three."""
    pods = [roles._Pod("one", "server1")]

    def wait_for_the_second(*command: str) -> str:
        assert command[:2] == ("rollout", "status")
        pods.append(roles._Pod("two", "server2"))
        return ""

    monkeypatch.setattr(roles, "_cloudnative_pg", lambda: pods)
    monkeypatch.setattr(servers, "kubectl", wait_for_the_second)
    roles.move_leader_of_cloudnative_pg("server1")
    assert len(pods) == 2
