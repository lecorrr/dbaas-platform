from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from unit.core.examples import NOON, archive, database, identity

from dbaas.core.archive import (
    Archive,
    Check,
    Delivery,
    NotRestorableError,
    NotYetError,
    Range,
    Result,
    choose,
    lateness,
    new_archive,
    parse_archive,
    range_with,
    require_same_kind,
    status_of,
)
from dbaas.core.model import PLANS, Engine, Manifest

ORDERS = database(name="orders", engine=Engine.POSTGRESQL, version="18", uid="0a1b2c3d-4e5f")
EMPTY = archive()

moments = st.integers(0, 4_000_000_000).map(lambda seconds: datetime.fromtimestamp(seconds, UTC))
ranges = st.builds(
    Range,
    first=moments,
    last=moments,
    timeline=st.integers(0, 2**31),
    marked=st.none() | moments,
    lsn=st.sampled_from(["", "0/3000060"]),
    bases=st.lists(moments, max_size=3).map(tuple),
)


checks = st.builds(
    Check,
    at=moments,
    backup=st.just("20261201T120002"),
    result=st.sampled_from(Result),
    message=st.sampled_from(["", "public.orders: 7 by itself, 8 with the log"]),
    seconds=st.integers(0, 9999),
)


def in_kubernetes(written: Archive) -> Manifest:
    manifest = new_archive(ORDERS) | {"status": status_of(written, "")}
    manifest["metadata"]["uid"] = "uid-9"
    return manifest


def test_it_says_what_the_database_was() -> None:
    manifest = new_archive(ORDERS)
    assert identity(manifest) == "dbaas.internal/v1alpha1 Archive shop/orders-0a1b2c3d"
    assert manifest["spec"] == {"database": "orders", "engine": "postgresql", "version": "18", "plan": "small"}
    # With an owner it would go with that one.
    assert "ownerReferences" not in manifest["metadata"]
    manifest["metadata"]["uid"] = "uid-9"
    assert parse_archive(manifest) == EMPTY


# Of Redis, which has no timelines.
@example([Range(NOON, NOON + timedelta(hours=1))], None, "", Delivery.WORKS, "")
@example([], Check(NOON, "20261201T120002", Result.FAILED, seconds=0), "", Delivery.WORKS, "")
@given(
    st.lists(ranges, max_size=3),
    st.none() | checks,
    st.sampled_from(["", "20261201T120002"]),
    st.sampled_from(Delivery),
    st.sampled_from(["", "000000030000000000000012"]),
)
def test_what_is_written_can_be_read_again(
    some: list[Range], check: Check | None, comparable: str, delivery: Delivery, whole_from: str
) -> None:
    written = replace(
        archive(ranges=tuple(some), check=check, comparable=comparable, whole_from=whole_from),
        delivery=delivery,
        since=None if delivery is Delivery.WORKS else NOON,
    )
    assert parse_archive(in_kubernetes(written)) == written


def test_customers_read_times_the_way_kubernetes_writes_them() -> None:
    one = Range(NOON, NOON + timedelta(hours=1), timeline=3, marked=NOON + timedelta(minutes=59), lsn="0/3000060")
    assert status_of(archive(ranges=(one,)), "too late") == {
        "ranges": [
            {
                "from": "2026-12-01T12:00:00Z",
                "until": "2026-12-01T13:00:00Z",
                "timeline": 3,
                "marked": "2026-12-01T12:59:00Z",
                "lsn": "0/3000060",
            }
        ],
        "message": "too late",
    }
    assert status_of(EMPTY, "") == {}


def test_an_archive_that_is_left_behind_says_so() -> None:
    assert lateness(EMPTY, NOON) == "nothing can be restored yet"
    late = archive(ranges=(Range(NOON - timedelta(hours=1), NOON),))
    assert lateness(late, NOON + timedelta(minutes=5)) == ""
    assert lateness(late, NOON + timedelta(minutes=5, seconds=1)) == "nothing has arrived since then"


def test_a_moment_lies_in_one_of_the_ranges() -> None:
    old = Range(NOON, NOON + timedelta(minutes=10))
    new = Range(NOON + timedelta(minutes=12), NOON + timedelta(minutes=20))
    both = archive(ranges=(new, old))
    for minute, expected in {0: old, 10: old, 12: new, 20: new}.items():
        assert range_with(both, NOON + timedelta(minutes=minute)) == expected
    assert range_with(both, None) == new
    refusals = {
        -1: "orders-0a1b2c3d goes back to 2026-12-01T12:00:00Z and no further",
        11: "of orders-0a1b2c3d nothing can be restored between 2026-12-01T12:10:00Z and 2026-12-01T12:12:00Z",
        21: "the second site has orders-0a1b2c3d until 2026-12-01T12:20:00Z",
    }
    for minute, message in refusals.items():
        with pytest.raises(NotRestorableError) as caught:
            range_with(both, NOON + timedelta(minutes=minute))
        assert str(caught.value) == message
        # Only the last one may still change.
        assert isinstance(caught.value, NotYetError) == (minute == 21)


@pytest.mark.parametrize("moment", [None, NOON])
def test_a_new_archive_may_still_get_something(moment: datetime | None) -> None:
    with pytest.raises(NotYetError, match="nothing of orders-0a1b2c3d can be restored yet"):
        range_with(EMPTY, moment)


@pytest.mark.parametrize(
    ("order", "message"),
    [
        ({"engine": Engine.REDIS, "version": "8"}, "orders-0a1b2c3d is a postgresql 18"),
        ({"version": "17"}, "orders-0a1b2c3d is a postgresql 18"),
        ({"plan": PLANS["small"]}, "orders-0a1b2c3d needs the plan medium"),
    ],
)
def test_a_database_is_restored_into_one_of_its_kind(order: dict[str, Any], message: str) -> None:
    alike: dict[str, Any] = {"engine": Engine.POSTGRESQL, "version": "18", "plan": PLANS["medium"]}
    require_same_kind(archive(plan=PLANS["medium"]), database(**alike))
    require_same_kind(archive(plan=PLANS["small"]), database(**alike))
    with pytest.raises(NotRestorableError) as caught:
        require_same_kind(archive(plan=PLANS["medium"]), database(**alike | order))
    assert str(caught.value) == message


def test_a_moment_belongs_to_one_of_several_databases_of_the_same_name() -> None:
    old = archive(name="orders-old", ranges=(Range(NOON, NOON + timedelta(minutes=10)),))
    new = archive(name="orders-new", ranges=(Range(NOON + timedelta(minutes=20), NOON + timedelta(minutes=30)),))

    def chosen(minute: int, *, growing: str = "orders-new") -> str:
        return choose([old, new], NOON + timedelta(minutes=minute), {growing}).name

    assert (chosen(5), chosen(25)) == ("orders-old", "orders-new")
    # It is on its way, if there is still a database that it can come from.
    assert chosen(31) == "orders-new"
    with pytest.raises(NotRestorableError) as caught:
        chosen(31, growing="another")
    assert str(caught.value) == (
        "the second site has orders-old until 2026-12-01T12:10:00Z; "
        "the second site has orders-new until 2026-12-01T12:30:00Z"
    )
    with pytest.raises(NotRestorableError, match="orders-new goes back to 2026-12-01T12:20:00Z and no further"):
        chosen(15)


def test_whoever_has_the_moment_goes_before_the_new_database_of_that_name() -> None:
    """Somebody has ordered an empty one after the loss, and then looks for what was lost."""
    old = archive(name="orders-old", ranges=(Range(NOON, NOON + timedelta(minutes=10)),))
    new = archive(name="orders-new")
    for both in ([old, new], [new, old]):
        assert choose(both, NOON + timedelta(minutes=5), {"orders-new"}).name == "orders-old"
        # Nobody has written to the old one since.
        assert choose(both, NOON + timedelta(minutes=11), {"orders-new"}).name == "orders-new"


def test_without_a_moment_somebody_has_to_say_which_one() -> None:
    old = archive(name="orders-old", ranges=(Range(NOON, NOON + timedelta(minutes=10)),))
    assert choose([old], None, set()) == old
    with pytest.raises(NotRestorableError, match="say which one: orders-0a1b2c3d, orders-old"):
        choose([old, archive()], None, {"orders-0a1b2c3d"})
    # Somebody has just ordered it, and wants a second one like it.
    assert choose([archive()], None, {"orders-0a1b2c3d"}) == archive()
    with pytest.raises(NotRestorableError, match="nothing of orders-0a1b2c3d can be restored yet"):
        choose([archive()], None, set())
    with pytest.raises(NotRestorableError, match=r"^there is nothing of that name$"):
        choose([], None, set())
