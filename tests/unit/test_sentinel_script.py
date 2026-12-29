"""What runs beside Redis: src/dbaas/pod/sentinel.sh."""

from pathlib import Path

import pytest
from unit.server_on_fakes import (
    FIRST,
    IN_SYNC,
    LOST_ITS_PRIMARY,
    PRIMARY,
    RESTARTED_WITHOUT_PRIMARY,
    SECOND,
    THIRD,
    UNFINISHED,
    Server,
    all_name,
    replica,
)


def test_the_first_sentinels_watch_the_first_server(server: Server) -> None:
    server.name, server.initialised = "carts-2", False
    config = server.run("sentinel.sh")
    assert f"sentinel monitor carts {FIRST} 6379 2\n" in config
    assert f"sentinel announce-ip {THIRD}\n" in config


def test_a_sentinel_with_a_new_disk_learns_from_the_others(server: Server) -> None:
    server.sentinels = {THIRD: SECOND}
    assert f"sentinel monitor carts {SECOND} 6379 2\n" in server.run("sentinel.sh")


def test_a_sentinel_with_a_new_disk_does_not_guess(server: Server) -> None:
    assert server.run("sentinel.sh") == "waiting: no other sentinel says who the primary is\n"


def test_a_sentinel_keeps_its_id_after_it_has_lost_its_disk(tmp_path: Path) -> None:
    before, after = Server(tmp_path / "before", initialised=False), Server(tmp_path / "after", initialised=False)
    another = Server(tmp_path / "another", name="carts-1", initialised=False)
    ids = [
        [line for line in each.run("sentinel.sh").splitlines() if line.startswith("sentinel myid ")]
        for each in (before, after, another)
    ]
    assert ids[0] == ids[1] != ids[2]


def test_a_sentinel_goes_on_with_what_it_remembers(server: Server) -> None:
    server.remembered, server.sentinels = "sentinel monitor carts 10.0.0.9 6379 2\n", all_name(FIRST)
    assert server.run("sentinel.sh") == f"== started with\n{server.remembered}"


UP = "uptime_in_seconds:10\r\n"


def followed_by(*lags: int, state: str = "online") -> str:
    replicas = [
        f"slave{n}:ip=10.0.0.{n},port=6379,state={state},offset=9,lag={lag},io-thread=0\r\n"
        for n, lag in enumerate(lags)
    ]
    return UP + PRIMARY + "".join(replicas)


def client(name: str, idle: int, user: str = "platform") -> str:
    """A line of "client list", as Redis 8.12 writes it."""
    return (
        f"id=115 addr=10.42.2.147:41934 laddr=10.42.1.147:6379 fd=11 name={name} age=127 idle={idle} flags=N db=0 "
        f"sub=0 psub=0 multi=-1 qbuf=0 obl=0 tot-mem=2400 events=r cmd=ping user={user} redir=-1 resp=2 lib-name=\r\n"
    )


OWN, SECOND_ONE = client("sentinel-d03b267a-cmd", 0), client("sentinel-6e2273ee-cmd", 1)
SILENT = client("sentinel-6e2273ee-cmd", 2) + client("sentinel-a72dd031-cmd", 60)


@pytest.mark.parametrize(
    ("info", "clients", "stops"),
    [
        (followed_by(2, 4), OWN + SILENT, True),
        (followed_by(), OWN, True),
        # A replica that was being filled when the network broke.
        (followed_by(0, state="send_bulk"), OWN + SILENT, True),
        (followed_by(), OWN + client("sentinel-6e2273ee-cmd", 0, user="customer") + client("cart-service", 0), True),
        (followed_by(3, 1), OWN + SILENT, False),
        # The two others were away. One has come back, and both sentinels have made this server the primary.
        (followed_by(), OWN + SECOND_ONE, False),
        (PRIMARY + UP.replace("10", "9"), "", False),
        (UP + IN_SYNC, OWN + SILENT, False),
        (UP + LOST_ITS_PRIMARY, OWN + SILENT, False),
    ],
    ids=[
        "cut off",
        "the others have never come",
        "with half a replica",
        "a customer with the name of a sentinel",
        "one replica follows",
        "a new primary",
        "just started",
        "a replica",
        "a replica that is cut off",
    ],
)
def test_a_primary_that_is_cut_off_stops(server: Server, info: str, clients: str, *, stops: bool) -> None:
    server.looks = [(info, clients)] * 2
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    assert ("(Redis stops)" in server.run("sentinel.sh")) is stops


CUT_OFF = (followed_by(), OWN + SILENT)


def test_a_primary_that_is_cut_off_is_told_to_stop_until_it_does(server: Server) -> None:
    """Redis refuses for as long as its first snapshot after a full copy is not complete."""
    server.looks = [CUT_OFF] * 4
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    said = server.run("sentinel.sh")
    assert said.count("(Redis stops)") == 3
    assert said.count("stopping Redis: ") == 1


@pytest.mark.parametrize(
    "then",
    [(followed_by(), OWN + SECOND_ONE), (followed_by(0), OWN + SILENT), (UP + IN_SYNC, OWN)],
    ids=["the other sentinels are back", "a replica is back", "it has become a replica"],
)
def test_one_look_is_not_enough_to_stop_a_primary(server: Server, then: tuple[str, str]) -> None:
    """The sentinel that makes a server the primary ends all connections to it except its own."""
    server.looks = [CUT_OFF, then, CUT_OFF, then]
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    assert "(Redis stops)" not in server.run("sentinel.sh")


EVERY_30_SECONDS, EVERY_10_SECONDS = "carts failover-timeout 15000", "carts failover-timeout 5000"


@pytest.mark.parametrize(
    ("looks", "settings"),
    [
        (
            [IN_SYNC, LOST_ITS_PRIMARY, LOST_ITS_PRIMARY, IN_SYNC],
            [EVERY_30_SECONDS, EVERY_10_SECONDS, EVERY_30_SECONDS],
        ),
        ([IN_SYNC, LOST_ITS_PRIMARY, PRIMARY], [EVERY_30_SECONDS, EVERY_10_SECONDS, EVERY_30_SECONDS]),
        ([LOST_ITS_PRIMARY, LOST_ITS_PRIMARY], [EVERY_30_SECONDS]),
        (["", RESTARTED_WITHOUT_PRIMARY], [EVERY_30_SECONDS]),
    ],
    ids=["it was there", "its replica takes over", "it has started since", "all have started since"],
)
def test_a_sentinel_that_saw_the_primary_go_asks_for_votes_more_often(
    server: Server, looks: list[str], settings: list[str]
) -> None:
    """The others refuse every replica. Whenever one of them is elected, nothing happens until the next election."""
    server.looks = [(each, "") for each in looks]
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    server.run("sentinel.sh")
    assert [each for each in server.settings if "failover-timeout" in each] == settings


MAY_NOT, MAY = "replica-priority 0 ", "replica-priority 100 "
CHOSEN, PREFERRED = replica("down", -1, priority=1), replica(priority=1)


@pytest.mark.parametrize(
    ("looks", "settings"),
    [
        (
            [
                replica("down", -1, 0),
                replica("down", -1, 0, master_sync_in_progress=1),
                replica(priority=0, aof_rewrite_in_progress=1),
                replica(priority=0),
                replica(),
            ],
            [MAY],
        ),
        ([replica(priority=0, aof_rewrite_scheduled=1), replica("down", 1, 0, aof_rewrite_scheduled=1)], []),
        ([replica("down", 1, 0, aof_rewrite_in_progress=1), replica("down", 3, 0)], [MAY]),
        ([PRIMARY, PRIMARY, replica("down", -1), replica(priority=0)], [MAY, MAY_NOT, MAY]),
        ([PRIMARY, replica(aof_rewrite_scheduled=1), replica(priority=0)], [MAY, MAY_NOT, MAY]),
        ([replica("down", 2, master_sync_in_progress=1)], [MAY_NOT]),
        ([replica("down", 2, aof_enabled=0)], [MAY_NOT]),
        ([IN_SYNC, replica(aof_rewrite_in_progress=1), LOST_ITS_PRIMARY], []),
        ([replica("down", -1, 0), CHOSEN, CHOSEN, PRIMARY, PRIMARY], [MAY]),
        ([CHOSEN] * 61 + [replica("down", -1, 0)], [MAY_NOT]),
        ([PREFERRED] * 5, []),
        ([PREFERRED] * 61 + [IN_SYNC], [MAY]),
        ([replica(priority=1, aof_rewrite_scheduled=1)], [MAY_NOT]),
        (["", ""], []),
    ],
    ids=[
        "a replica starts",
        "there is no room for its snapshot",
        "the primary dies before its snapshot is complete",
        "a primary becomes a replica",
        "a primary has become a replica, and was too fast for us",
        "it copies everything once more",
        "it is reading the copy",
        "an ordinary rewrite changes nothing",
        "somebody has chosen it, and it takes over",
        "somebody has chosen it, and it does not take over",
        "the lab moves the primary there",
        "the lab was killed before it could tidy up",
        "it was chosen too early",
        "Redis does not answer",
    ],
)
def test_sentinel_may_choose_a_replica_that_has_everything_on_its_disk(
    server: Server, looks: list[str], settings: list[str]
) -> None:
    server.looks = [(each, "") for each in looks]
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    server.run("sentinel.sh")
    assert [each for each in server.settings if each.startswith("replica-priority")] == settings


def test_sentinel_does_not_choose_a_replica_whose_first_snapshot_is_not_complete(server: Server) -> None:
    """INFO looks as in an ordinary rewrite. Only the name of a file tells them apart."""
    server.looks = [(replica(aof_rewrite_in_progress=1), "")]
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    server.prepare = lambda data: (data / UNFINISHED).touch()
    server.run("sentinel.sh")
    assert MAY_NOT in server.settings
