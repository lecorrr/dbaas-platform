"""How the lab moves a primary: what it says to whom, and what it leaves behind."""

from collections.abc import Callable

import pytest

from dbaas_lab import roles, servers
from dbaas_lab.shell import LabError


class Redis:
    """Three servers and their sentinels, as far as moving the primary needs them."""

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.primary = "carts-0"
        self.offsets = {"carts-0": 90, "carts-1": 90, "carts-2": 80}
        self.priorities = dict.fromkeys(self.offsets, "100")
        self.breaks_at = "nothing"

    def cli(self, pod: str, *arguments: str) -> str:
        command = " ".join(arguments).removeprefix("-p 26379 ").removeprefix("--raw ")
        self.commands.append(f"{pod}: {command}")
        if command.startswith(self.breaks_at):
            raise LabError("interrupted")
        if command == "info replication":
            offset, self.offsets[pod] = self.offsets[pod], 90
            return f"role:slave\r\nmaster_repl_offset:{offset}\r\n"
        if command.startswith("config set replica-priority"):
            self.priorities[pod] = arguments[-1]
        if command.startswith("sentinel replicas"):
            return "\n".join(f"name\n{each}\nslave-priority\n{number}" for each, number in self.priorities.items())
        if command.startswith("sentinel failover"):
            self.primary = min(self.priorities, key=lambda each: int(self.priorities[each]))
        if command.startswith("sentinel get-master-addr-by-name"):
            return f"address-of-{self.primary}\n6379\n"
        return "OK"


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> Redis:
    fake = Redis()

    def at_once(done: Callable[[], bool], what: str, timeout_s: float = 0) -> None:
        assert any(done() for _ in range(2)), what

    monkeypatch.setattr(roles, "_redis_cli", fake.cli)
    monkeypatch.setattr(roles, "primary", lambda _: fake.primary)
    monkeypatch.setattr(roles, "wait_until", at_once)
    return fake


def test_sentinel_prefers_a_server_only_while_that_one_has_every_write(redis: Redis) -> None:
    """If the primary dies meanwhile, Sentinel takes the server that it prefers, even if another one has more."""
    roles._promote_redis("carts", "carts-2")
    assert redis.primary == "carts-2"
    said = redis.commands
    preferred = said.index("carts-2: config set replica-priority 1")
    caught_up = [number for number, each in enumerate(said) if each == "carts-2: info replication"][-1]
    assert said.index("carts-0: client pause 20000 write") < caught_up < preferred
    assert set(redis.priorities.values()) == {"100"}


@pytest.mark.parametrize("breaks_at", ["sentinel replicas", "sentinel failover", "replicaof"])
def test_a_move_that_is_interrupted_leaves_no_preference_behind(redis: Redis, breaks_at: str) -> None:
    redis.breaks_at = breaks_at
    with pytest.raises(LabError, match="interrupted"):
        roles._promote_redis("carts", "carts-2")
    assert set(redis.priorities.values()) == {"100"}
    assert [each for each in redis.commands if "info-period" in each][-1] == "carts-0: sentinel debug info-period 10000"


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
