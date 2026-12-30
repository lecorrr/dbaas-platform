"""Whether PostgreSQL, with what we tell it, stops at the moment that the customer has asked for."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st
from unit.core.examples import NOON, archive, database, identity

from dbaas.core.archive import Archive, NotRestorableError, NotYetError, Range, new_archive, parse_archive, status_of
from dbaas.core.model import Engine, Manifest
from dbaas.core.postgres import Beginning, cluster
from dbaas.core.postgres_log import BaseBackup, LogState, Mark, extended, silence
from dbaas.core.postgres_restore import beginning, missing, scratch, scratch_database, scratch_secret

SECOND = timedelta(seconds=1)
ORDERS = database(name="orders", engine=Engine.POSTGRESQL, version="18", uid="0a1b2c3d-4e5f")
EMPTY = archive()


def file(number: int, *, timeline: int = 3) -> str:
    return f"{timeline:08X}{number:016X}"


def base_backup(at: timedelta, *, timeline: int = 3) -> BaseBackup:
    """Complete from this second on."""
    return BaseBackup("one", NOON + at, first=NOON + at, file=file(7, timeline=timeline), id=f"{at.seconds}")


def target_of(found: Beginning) -> Manifest:
    target: Manifest = found.parts["bootstrap"]["recovery"]["recoveryTarget"]
    return target


def from_kubernetes(written: Archive) -> Archive:
    """Its times have lost their fractions there."""
    manifest = new_archive(ORDERS) | {"status": status_of(written, "")}
    manifest["metadata"]["uid"] = written.uid
    return parse_archive(manifest)


@dataclass
class Primary:
    """The log of a PostgreSQL that arrives at the second site at once, and what somebody makes of it there."""

    now: datetime = NOON
    lsn: int = 0x3000000
    transaction: int = 700
    # When, where in the log, and whether it is a customer's.
    commits: list[tuple[datetime, int, bool]] = field(default_factory=list)
    base_backups: list[BaseBackup] = field(default_factory=list)
    archive: Archive = EMPTY
    mark: Mark | None = None

    def commit(self, *, of_a_customer: bool = True) -> None:
        self.lsn += 0x100
        self.transaction += 1
        self.commits.append((self.now, self.lsn, of_a_customer))

    def leave_mark(self) -> None:
        before = f"{self.transaction + 1}:{self.transaction + 1}:"
        self.commit(of_a_customer=False)
        self.mark = Mark(self.now, f"0/{self.lsn:X}", file(7), silence(before, self.transaction))
        self.look()

    def look(self) -> None:
        if self.mark:
            transactions = f"{self.transaction + 1}:{self.transaction + 1}:"
            state = LogState(self.now, transactions, file(7), file(8), 0, 60, "0/8000028", checkpoint=self.now)
            self.archive = extended(self.archive, self.base_backups, self.mark, state)

    def make_base_backup(self) -> None:
        """Its name says where the log was at the end of it."""
        first = self.now.replace(microsecond=0) + SECOND
        self.base_backups.append(BaseBackup(f"at-{self.now}", self.now, first=first, file=file(7), id=f"{self.lsn:X}"))

    def recover(self, moment: datetime) -> list[datetime]:
        """The customers' commits that PostgreSQL has replayed when it stops."""
        target = target_of(beginning(from_kubernetes(self.archive), self.base_backups, moment))
        if "targetLSN" in target:
            end = int(target["targetLSN"].removeprefix("0/"), 16)
        else:
            time = datetime.fromisoformat(target["targetTime"])
            later = [lsn for at, lsn, _ in self.commits if at > time]
            assert later, "recovery ended before configured recovery target was reached"
            end = later[0] - 1
        assert int(target["backupID"], 16) <= end, "requested recovery stop point is before consistent recovery point"
        return [at for at, lsn, of_a_customer in self.commits if of_a_customer and lsn <= end]


steps = st.lists(
    st.tuples(st.sampled_from(["commit", "commit", "leave_mark", "look", "make_base_backup"]), st.floats(0.001, 5)),
    max_size=30,
)


@given(steps)
def test_a_restore_has_every_commit_until_the_end_of_that_second_and_none_later(
    steps: list[tuple[str, float]],
) -> None:
    primary = Primary()
    primary.make_base_backup()
    for step, seconds in [*steps, ("leave_mark", 2.5)]:
        primary.now += timedelta(seconds=seconds)
        getattr(primary, step)()
    (span,) = primary.archive.ranges
    moment = span.first
    while moment <= span.last:
        assert primary.recover(moment) == [
            at for at, _, of_a_customer in primary.commits if of_a_customer and at < moment + SECOND
        ]
        moment += SECOND


def test_cloudnative_pg_is_told_where_everything_lies() -> None:
    span = Range(NOON, NOON + 60 * SECOND, 3, NOON + 50 * SECOND, "0/3000060")
    found = beginning(archive(ranges=(span,)), [base_backup(0 * SECOND)], NOON + 7 * SECOND).parts
    assert found["bootstrap"]["recovery"] == {
        "source": "origin",
        "database": "app",
        "owner": "app",
        "recoveryTarget": {"backupID": "0", "targetTLI": "latest", "targetTime": "2026-12-01 12:00:07.999999+00"},
    }
    (origin,) = found["externalClusters"]
    assert origin["name"] == "origin"
    assert origin["plugin"]["name"] == "barman-cloud.cloudnative-pg.io"
    assert origin["plugin"]["parameters"] == {
        "barmanObjectName": "second-site-for-restores",
        "serverName": "orders-0a1b2c3d",
    }


def test_after_the_last_mark_nobody_has_written_so_the_restore_stops_there() -> None:
    span = Range(NOON, NOON + 60 * SECOND, 3, NOON + 50 * SECOND, "0/3000060")
    for second, expected in {49: "targetTime", 50: "targetLSN", 60: "targetLSN"}.items():
        found = beginning(archive(ranges=(span,)), [base_backup(0 * SECOND)], NOON + second * SECOND)
        assert expected in target_of(found)


def test_the_last_mark_can_only_be_reached_from_a_base_backup_before_it() -> None:
    """Behind the newer one there is no mark yet, although it is complete, too."""
    span = Range(NOON, NOON + 60 * SECOND, 3, NOON + 50 * SECOND, "0/3000060")
    found = beginning(archive(ranges=(span,)), [base_backup(0 * SECOND), base_backup(55 * SECOND)], span.last)
    assert target_of(found) == {
        "backupID": "0",
        "targetTLI": "latest",
        "targetLSN": "0/3000060",
    }


def test_a_restore_reads_as_little_of_the_log_as_possible() -> None:
    old, new = Range(NOON, NOON + 60 * SECOND, 2), Range(NOON + 100 * SECOND, NOON + 190 * SECOND, 3)
    backups = [base_backup(at * SECOND, timeline=2 if at < 100 else 3) for at in (0, 40, 100, 150)]
    backups.append(BaseBackup("unfinished", NOON))
    chosen = {
        second: beginning(archive(ranges=(new, old)), backups, NOON + second * SECOND)
        for second in (39, 40, 60, 100, 149, 150, 190)
    }
    targets = {second: target_of(each) for second, each in chosen.items()}
    assert {second: target["backupID"] for second, target in targets.items()} == {
        39: "0",
        40: "40",
        60: "40",
        100: "100",
        149: "100",
        150: "150",
        190: "150",
    }
    # By its number PostgreSQL would want the history of a timeline, too. That is written once and expires after nine
    # days, and many a primary lives longer.
    assert {target["targetTLI"] for target in targets.values()} == {"latest"}


def test_a_restore_never_begins_before_log_that_was_thrown_away() -> None:
    """The primary is the same one before and after that, so the ranges have the same timeline."""
    old, new = Range(NOON, NOON + 60 * SECOND, 3), Range(NOON + 100 * SECOND, NOON + 190 * SECOND, 3)
    both = archive(ranges=(new, old))
    backups = [base_backup(at * SECOND) for at in (0, 40, 80, 100)]
    for second, expected in {60: "40", 100: "100", 190: "100"}.items():
        found = beginning(both, backups, NOON + second * SECOND)
        assert target_of(found)["backupID"] == expected
    with pytest.raises(NotRestorableError, match="the base backup for 2026-12-01T12:01:40Z is gone"):
        beginning(both, backups[:3], NOON + 100 * SECOND)


def test_without_a_moment_it_is_everything_that_is_there() -> None:
    whole = archive(ranges=(Range(NOON, NOON + 60 * SECOND, 3, NOON + 50 * SECOND, "1/3000060"),))
    backups = [base_backup(at * SECOND) for at in (0, 40, 55)]
    found = beginning(whole, backups, None)
    assert found.parts["bootstrap"]["recovery"] == {
        "source": "origin",
        "database": "app",
        "owner": "app",
        "recoveryTarget": {"backupID": "40", "targetTLI": "latest"},
    }
    # PostgreSQL takes whatever it does not get for the end. So it is told apart what has to be there.
    assert found.must_read == "000000030000000100000003"
    # At a moment it stops only behind that, and otherwise refuses to begin.
    assert beginning(whole, backups, NOON + 45 * SECOND).must_read == ""
    assert beginning(whole, backups, NOON + 60 * SECOND).must_read == ""
    with pytest.raises(NotYetError, match="nothing of orders-0a1b2c3d can be restored yet"):
        beginning(EMPTY, [], None)


@pytest.mark.parametrize("moment", [None, NOON + 45 * SECOND, NOON + 60 * SECOND])
def test_nobody_begins_with_a_base_backup_that_was_taken_out_as_bad(moment: datetime | None) -> None:
    """It is still at the second site, and CloudNativePG by itself would take the newest one there."""
    whole = archive(ranges=(Range(NOON, NOON + 60 * SECOND, 3, NOON + 50 * SECOND, "0/3000060"),))
    found = beginning(whole, [base_backup(0 * SECOND)], moment)
    assert target_of(found)["backupID"] == "0"
    with pytest.raises(NotRestorableError, match=r"^the base backup for 2026-12-01T12:0[01]:\d\dZ is gone$"):
        beginning(whole, [], moment)


def test_a_moment_that_nobody_can_reach_is_refused() -> None:
    whole = archive(ranges=(Range(NOON, NOON + 60 * SECOND, 3),))
    with pytest.raises(NotRestorableError, match="goes back to 2026-12-01T12:00:00Z"):
        beginning(whole, [base_backup(0 * SECOND)], NOON - SECOND)
    # It is too old by now, and the archive has not been told yet.
    with pytest.raises(NotRestorableError, match="the base backup for 2026-12-01T12:00:00Z is gone"):
        beginning(whole, [], NOON)


def log_files_after(*, first: int, last: int, is_partly_read: bool, written: int) -> list[str]:
    """What PostgreSQL has of its log when it has restored `last`, or the first part of it, and then written so many."""
    begins = last if is_partly_read else last + 1
    restored = [f"{file(number)}.partial" if number == begins else file(number) for number in range(first, last + 1)]
    own = [file(number, timeline=4) for number in range(begins, begins + written + 3)]
    # It keeps 16, whatever timeline they are of.
    oldest = begins + written - 16
    return ["archive_status", "00000004.history", *(each for each in restored + own if int(each[8:24], 16) >= oldest)]


@given(st.integers(1, 40), st.integers(0, 40), st.booleans(), st.integers(0, 12))
def test_the_files_of_a_restored_database_say_how_much_of_the_log_it_has_read(
    first: int, count: int, is_partly_read: bool, written: int
) -> None:
    last = first + count
    files = log_files_after(first=first, last=last, is_partly_read=is_partly_read, written=written)
    assert missing(files, file(last)) == 0
    assert missing(files, file(first)) == 0
    assert missing(files, file(last + 1)) == 1
    assert missing(files, file(last + 7)) == 7


def test_what_a_restored_database_has_thrown_away_by_now_is_not_missing() -> None:
    files = log_files_after(first=1, last=9, is_partly_read=False, written=30)
    assert file(9) not in files
    assert missing(files, file(9)) == 0
    # The first file of its own is the next one after those that it has read.
    own = [file(number, timeline=4) for number in (10, 11, 12)]
    assert [missing(own, file(number)) for number in (8, 9, 10, 11)] == [0, 0, 1, 2]


def test_a_check_restores_both_ways_until_the_newest_base_backup_was_complete() -> None:
    former = BaseBackup("one", NOON, NOON, file(7), "0/7000100", id="former")
    newest = BaseBackup("two", NOON, NOON, file(9), "0/9000100", id="newest")
    for begins_with in (former, newest):
        spec = scratch(archive(), begins_with, newest)["spec"]
        assert spec["bootstrap"]["recovery"]["recoveryTarget"] == {
            "backupID": begins_with.id,
            "targetTLI": "latest",
            "targetLSN": "0/9000100",
        }
        (origin,) = spec["externalClusters"]
        assert origin["plugin"]["parameters"]["serverName"] == "orders-0a1b2c3d"


def test_what_a_check_makes_writes_nothing_to_the_second_site_and_is_the_first_that_has_to_go() -> None:
    backup = BaseBackup("one", NOON, NOON, file(7), "0/7000100", id="one")
    cluster = scratch(archive(), backup, backup)
    assert (cluster["kind"], cluster["metadata"]["name"]) == ("Cluster", "check-uid-9")
    assert "plugins" not in cluster["spec"]
    assert cluster["spec"]["instances"] == 1
    assert cluster["spec"]["priorityClassName"] == "dbaas-check"
    # The restore runs in a pod of its own. Both are found by this.
    assert cluster["spec"]["inheritedMetadata"] == {"labels": {"dbaas.internal/check": "orders-0a1b2c3d"}}


def test_only_in_a_restored_database_the_platform_may_read_what_customers_have_written() -> None:
    backup = BaseBackup("one", NOON, NOON, file(7), "0/7000100", id="one")
    (reader,) = scratch(archive(), backup, backup)["spec"]["managed"]["roles"]
    assert {"app", "pg_read_all_data"} <= set(reader["inRoles"])
    assert reader["bypassrls"] is True
    (usual,) = cluster(ORDERS)["spec"]["managed"]["roles"]
    assert not {"app", "pg_read_all_data"} & set(usual["inRoles"])
    assert "bypassrls" not in usual


def test_the_password_of_a_restored_database_goes_with_it() -> None:
    backup = BaseBackup("one", NOON, NOON, file(7), "0/7000100", id="one")
    created = scratch(archive(), backup, backup)
    created["metadata"]["uid"] = "uid-of-the-cluster"
    secret = scratch_secret(archive(), created, "ours")
    assert secret["stringData"] == {"username": "dbaas_platform", "password": "ours"}
    assert identity(secret) == "v1 Secret shop/check-uid-9-platform"
    (reader,) = created["spec"]["managed"]["roles"]
    assert reader["passwordSecret"] == {"name": secret["metadata"]["name"]}
    assert secret["metadata"]["ownerReferences"] == [
        {
            "apiVersion": "postgresql.cnpg.io/v1",
            "kind": "Cluster",
            "name": "check-uid-9",
            "uid": "uid-of-the-cluster",
            "blockOwnerDeletion": True,
        }
    ]
    # Nobody who looks for the databases of a customer finds any of this.
    assert "labels" not in secret["metadata"]
    assert scratch_database(archive()).address == "check-uid-9-rw.shop.svc"
