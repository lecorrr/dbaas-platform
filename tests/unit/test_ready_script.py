"""Who may answer customers: src/dbaas/pod/ready.sh."""

import pytest
from unit.server_on_fakes import (
    FIRST,
    IN_SYNC,
    LOST_ITS_PRIMARY,
    PRIMARY,
    RESTARTED_WITHOUT_PRIMARY,
    THIRD,
    Server,
    replica,
)


@pytest.mark.parametrize(
    ("info", "ready"),
    [
        (PRIMARY, True),
        (IN_SYNC, True),
        (replica(priority=0), False),
        (LOST_ITS_PRIMARY, True),
        (LOST_ITS_PRIMARY.replace(":4", ":61"), False),
        (RESTARTED_WITHOUT_PRIMARY, False),
    ],
)
def test_customers_read_only_from_a_server_that_is_up_to_date(server: Server, info: str, *, ready: bool) -> None:
    server.redis = {"127.0.0.1": info}
    server.run("ready.sh")
    assert (server.code == 0) is ready


@pytest.mark.parametrize(("named", "ready"), [(FIRST, True), (THIRD, False), (None, True)])
def test_customers_do_not_read_from_a_primary_that_is_none_any_more(
    server: Server, named: str | None, *, ready: bool
) -> None:
    """It was asleep, or cut off. The sentinel beside it knows better, if it is there."""
    server.redis, server.sentinels = {"127.0.0.1": PRIMARY}, {"127.0.0.1": named} if named else {}
    server.run("ready.sh")
    assert (server.code == 0) is ready


def test_a_server_that_is_still_loading_is_not_ready(server: Server) -> None:
    server.run("ready.sh")
    assert server.code != 0
