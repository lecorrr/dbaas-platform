from dataclasses import replace
from datetime import UTC, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st
from unit.core.examples import NOON, database, identity

from dbaas.core.archive import Archive, Range, lateness, new_archive, parse_archive, status_of
from dbaas.core.model import Engine, Manifest

ORDERS = database(name="orders", engine=Engine.POSTGRESQL, version="18", uid="0a1b2c3d-4e5f")
EMPTY = Archive(customer="shop", name="orders-0a1b2c3d", uid="uid-9", database="orders", engine=Engine.POSTGRESQL)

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


def in_kubernetes(archive: Archive) -> Manifest:
    manifest = new_archive(ORDERS) | {"status": status_of(archive, "")}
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


@given(st.lists(ranges, max_size=3))
def test_what_is_written_can_be_read_again(some: list[Range]) -> None:
    archive = replace(EMPTY, ranges=tuple(some))
    assert parse_archive(in_kubernetes(archive)) == archive


def test_customers_read_times_the_way_kubernetes_writes_them() -> None:
    one = Range(NOON, NOON + timedelta(hours=1), timeline=3, marked=NOON + timedelta(minutes=59), lsn="0/3000060")
    assert status_of(replace(EMPTY, ranges=(one,)), "too late") == {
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
    archive = replace(EMPTY, ranges=(Range(NOON - timedelta(hours=1), NOON),))
    assert lateness(archive, NOON + timedelta(minutes=5)) == ""
    assert lateness(archive, NOON + timedelta(minutes=5, seconds=1)) == "nothing has arrived since then"
