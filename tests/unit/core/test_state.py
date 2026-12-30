from collections import Counter
from dataclasses import replace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from unit.core.examples import NOON, database, pod

from dbaas.core.model import Pod, Role
from dbaas.core.state import Phase, Progress, judge, majority, role_changes, was_created

PRIMARY = pod("carts-0", Role.PRIMARY)
REPLICAS = [pod("carts-1"), pod("carts-2")]


@given(st.lists(st.one_of(st.none(), st.sampled_from("abc")), max_size=7))
def test_a_majority_is_more_than_half_of_all_voters_present_or_not(votes: list[str | None]) -> None:
    winner = majority(votes)
    counts = Counter(vote for vote in votes if vote is not None)
    if winner is None:
        assert all(count * 2 <= len(votes) for count in counts.values())
    else:
        assert counts[winner] * 2 > len(votes)


def test_the_old_primary_steps_back_before_the_new_one_steps_up() -> None:
    changes = role_changes([REPLICAS[0], PRIMARY, REPLICAS[1]], "carts-1")
    assert changes == [(PRIMARY, Role.REPLICA), (REPLICAS[0], Role.PRIMARY)]


def test_nothing_changes_when_the_primary_stays() -> None:
    assert role_changes([PRIMARY, *REPLICAS], "carts-0") == []


def test_a_pod_without_a_role_gets_one() -> None:
    new = pod("carts-0", None)
    assert role_changes([new], "carts-0") == [(new, Role.PRIMARY)]


@pytest.mark.parametrize(
    ("status", "created"), [({}, False), ({"phase": "Creating"}, False), ({"phase": "Ready"}, True)]
)
def test_a_database_is_created_once_it_has_worked(status: dict[str, str], created: bool) -> None:
    assert was_created(status) is created


@pytest.mark.parametrize(
    ("pods", "before", "phase", "message"),
    [
        ([], {}, Phase.CREATING, "0 of 3 servers ready"),
        ([PRIMARY, REPLICAS[0]], {}, Phase.CREATING, "2 of 3 servers ready"),
        ([PRIMARY, *REPLICAS], {}, Phase.READY, "3 of 3 servers ready"),
        ([PRIMARY, REPLICAS[0]], {"phase": "Ready"}, Phase.DEGRADED, "2 of 3 servers ready"),
        # The primary alone does not confirm writes.
        ([PRIMARY], {"phase": "Degraded"}, Phase.UNAVAILABLE, "1 of 3 servers ready"),
        (REPLICAS, {"phase": "Ready"}, Phase.UNAVAILABLE, "2 of 3 servers ready; no primary"),
        ([], {"phase": "Unavailable"}, Phase.UNAVAILABLE, "0 of 3 servers ready"),
        ([PRIMARY, *REPLICAS], {"phase": "Unavailable"}, Phase.READY, "3 of 3 servers ready"),
    ],
)
def test_phases(pods: list[Pod], before: dict[str, str], phase: Phase, message: str) -> None:
    status = judge(database(), pods, before, NOON)
    assert (status["phase"], status["message"]) == (phase, message)


@pytest.mark.parametrize(("before", "phase"), [({}, Phase.CREATING), ({"phase": "Ready"}, Phase.DEGRADED)])
def test_servers_that_are_ready_are_not_enough_while_something_is_going_on(
    before: dict[str, str], phase: Phase
) -> None:
    status = judge(database(), [PRIMARY, *REPLICAS], before, NOON, Progress("failing over"))
    assert (status["phase"], status["message"]) == (phase, "3 of 3 servers ready; failing over")


def test_why_a_database_begins_anew_is_said_until_it_is_ready() -> None:
    begins_anew = "it begins anew, because the log is torn"
    failed = judge(database(), [PRIMARY, *REPLICAS], {}, NOON, Progress("looking at it", "the log is torn"))
    assert (failed["phase"], failed["message"]) == ("Creating", f"3 of 3 servers ready; {begins_anew}")
    second_try = judge(database(), [], failed, NOON, Progress("setting up primary"))
    assert second_try["message"] == f"0 of 3 servers ready; setting up primary; {begins_anew}"
    later = judge(database(), [PRIMARY], second_try, NOON, Progress(failure="the disk is full"))
    assert later["message"] == "1 of 3 servers ready; it begins anew, because the disk is full"
    ready = judge(database(), [PRIMARY, *REPLICAS], later, NOON)
    assert (ready["phase"], ready["message"]) == ("Ready", "3 of 3 servers ready")
    assert "failure" not in ready


def test_a_replica_that_follows_nobody_does_not_count() -> None:
    lost = [replace(each, lost=True) for each in REPLICAS]
    one = judge(database(), [PRIMARY, REPLICAS[0], lost[1]], {"phase": "Ready"}, NOON)
    assert (one["phase"], one["message"]) == (
        Phase.DEGRADED,
        "2 of 3 servers ready; carts-2 does not follow the primary",
    )
    both = judge(database(), [PRIMARY, *lost], {"phase": "Ready"}, NOON)
    assert both["phase"] == Phase.UNAVAILABLE


def test_a_server_that_cannot_begin_says_why() -> None:
    failed = replace(PRIMARY, ready=False, failure="nobody there")
    assert judge(database(), [failed], {}, NOON)["message"] == "0 of 3 servers ready; carts-0: nobody there"
    # That was before it has worked.
    assert judge(database(), [replace(failed, ready=True)], {}, NOON)["message"] == "1 of 3 servers ready"


def test_a_single_server_is_enough_for_a_database_that_has_only_one() -> None:
    assert judge(database(highly_available=False), [PRIMARY], {}, NOON)["phase"] == Phase.READY


def test_a_helper_that_belongs_to_the_database_is_not_one_of_its_servers() -> None:
    helper = pod("carts-0-join", None)
    assert judge(database(), [PRIMARY, REPLICAS[0], helper], {}, NOON)["message"] == "2 of 3 servers ready"


def test_the_status_says_where_the_database_is_and_which_order_it_answers() -> None:
    status = judge(database(), [PRIMARY, *REPLICAS], {}, NOON)
    assert status["primary"] == "carts-0"
    assert (status["address"], status["secret"]) == ("carts-rw.shop.svc", "carts-app")
    assert status["observedGeneration"] == 3
    assert "primary" not in judge(database(), REPLICAS, {}, NOON)


def test_a_database_that_finds_no_room_says_so_but_not_at_once() -> None:
    def message(homeless_for_s: int) -> str:
        homeless = [pod(name, ready=False, homeless_for_s=homeless_for_s) for name in ("carts-1", "carts-2")]
        return str(judge(database(), [PRIMARY, *homeless], {}, NOON)["message"])

    assert message(10) == "1 of 3 servers ready"
    reason = "0/3 nodes are available: 3 Insufficient memory"
    assert message(11) == f"1 of 3 servers ready; no place for a server: {reason}"


def condition(pods: list[Pod], before: dict[str, Any]) -> dict[str, str]:
    (only,) = judge(database(), pods, before, NOON)["conditions"]
    assert only["type"] == "Ready"
    return dict(only)


def test_the_condition_says_whether_the_customer_can_work() -> None:
    degraded = condition([PRIMARY, REPLICAS[0]], {"phase": "Ready"})
    assert (degraded["status"], degraded["reason"]) == ("True", "Degraded")
    assert degraded["message"] == "2 of 3 servers ready"
    lost = condition([PRIMARY], {"phase": "Ready"})
    assert (lost["status"], lost["reason"]) == ("False", "Unavailable")


def test_the_condition_keeps_its_time_until_it_changes() -> None:
    old = {"type": "Ready", "status": "True", "lastTransitionTime": "2026-11-30T00:00:00Z"}
    before = {"phase": "Ready", "conditions": [{"type": "Other"}, old]}
    assert condition([PRIMARY, REPLICAS[0]], before)["lastTransitionTime"] == "2026-11-30T00:00:00Z"
    assert condition([PRIMARY], before)["lastTransitionTime"] == "2026-12-01T12:00:00Z"
    assert condition([PRIMARY], {})["lastTransitionTime"] == "2026-12-01T12:00:00Z"
