from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from unit.core import examples
from unit.core.examples import NOON, identity

from dbaas.core.archive import Archive, Delivery, Range
from dbaas.core.model import Manifest
from dbaas.core.postgres_log import (
    BaseBackup,
    LogState,
    Mark,
    comparable,
    extended,
    file_at,
    goes_on,
    is_checkpoint_old,
    is_file_overdue,
    is_mark_due,
    kept,
    last_archived,
    next_base_backup,
    parse_base_backup,
    silence,
    trouble,
    useless,
)

SECOND, MINUTE, HOUR = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
EMPTY = examples.archive()


def file(number: int, *, timeline: int = 3) -> str:
    return f"{timeline:08X}{number // 256:08X}{number % 256:08X}"


def mark(at: timedelta, number: int = 7, *, timeline: int = 3, silence: str = "") -> Mark:
    return Mark(NOON + at, f"0/{number:X}000060", file(number, timeline=timeline), silence)


def log(at: timedelta, number: int = 7, *, transactions: str = "900:900:", closes_after: int = 60) -> LogState:
    """The last file that has arrived is `number`, and PostgreSQL writes the one after it."""
    present, replicated = file(number + 1), f"0/{number + 1:X}000028"
    return LogState(NOON + at, transactions, file(number), present, 0, closes_after, replicated, checkpoint=NOON)


def base_backup(at: timedelta, number: int = 7, *, timeline: int = 3) -> BaseBackup:
    """One that was ordered then, and took a minute."""
    name, first = f"ordered-after-{at}", NOON + at + MINUTE
    return BaseBackup(name, NOON + at, first, file(number, timeline=timeline), id=f"{NOON + at:%Y%m%dT%H%M%S}")


def archive(*ranges: Range) -> Archive:
    return examples.archive(ranges=ranges)


def test_a_place_in_the_log_is_in_the_file_that_postgresql_names() -> None:
    assert file_at("1A/DAFFFFFF", 14) == "0000000E0000001A000000DA"


def test_nobody_writes_when_ours_was_the_last_transaction_and_none_was_going_on() -> None:
    assert silence("742:742:", 742) == "743:743:"
    # Somebody was at it, or was faster.
    assert silence("741:742:741", 742) == ""
    assert silence("742:742:", 743) == ""


def test_a_mark_has_arrived_with_the_file_that_it_is_in() -> None:
    marks = [mark(1 * MINUTE, 7), mark(2 * MINUTE, 8), mark(3 * MINUTE, 8), mark(4 * MINUTE, 9)]
    assert last_archived(marks, log(5 * MINUTE, 6)) is None
    assert last_archived(marks, log(5 * MINUTE, 7)) == marks[0]
    assert last_archived(marks, log(5 * MINUTE, 8)) == marks[2]
    assert last_archived(marks, replace(log(5 * MINUTE), archived="")) is None


def test_a_mark_that_no_replica_has_may_be_gone_after_a_failover() -> None:
    """The next primary writes something else at that place in the log. It may be hours before that is reached."""
    marks = [mark(1 * MINUTE, 0x0F), mark(2 * MINUTE, 0x10)]
    for replicated, expected in {
        "": None,
        "0/F00005F": None,
        "0/F000060": marks[0],
        "0/10000028": marks[0],
        "0/10000060": marks[1],
        "1/0": marks[1],
    }.items():
        assert last_archived(marks, replace(log(5 * MINUTE, 0x10), replicated=replicated)) == expected


def test_a_file_of_the_new_primary_does_not_say_that_the_old_one_had_sent_everything() -> None:
    of_the_old_one = mark(1 * MINUTE, 7, timeline=2)
    assert last_archived([of_the_old_one], log(5 * MINUTE, 9)) is None


def test_a_file_with_a_mark_in_it_should_be_closed_after_a_minute() -> None:
    marks = [mark(0 * MINUTE, 7), mark(1 * MINUTE, 8), mark(2 * MINUTE, 8)]
    assert not is_file_overdue(marks, log(135 * SECOND, 7))
    assert is_file_overdue(marks, log(136 * SECOND, 7))
    # It has been closed since.
    assert not is_file_overdue(marks, log(136 * SECOND, 8))
    # Or after an hour, while the second site is away.
    assert not is_file_overdue(marks, log(MINUTE + HOUR + 15 * SECOND, 7, closes_after=3600))
    assert is_file_overdue(marks, log(MINUTE + HOUR + 16 * SECOND, 7, closes_after=3600))
    assert not is_file_overdue([], log(136 * SECOND, 7))


def test_a_quiet_database_makes_no_checkpoint_that_a_base_backup_could_begin_with() -> None:
    assert [is_checkpoint_old(log(age)) for age in (10 * MINUTE, 10 * MINUTE + SECOND)] == [False, True]


def test_a_database_can_be_restored_since_its_first_base_backup() -> None:
    one = extended(EMPTY, [base_backup(0 * MINUTE)], mark(90 * SECOND), log(95 * SECOND))
    assert one.ranges == (Range(NOON + 60 * SECOND, NOON + 89 * SECOND, 3, NOON + 90 * SECOND, "0/7000060"),)
    two = extended(one, [base_backup(0 * MINUTE)], mark(150 * SECOND, 8), log(155 * SECOND, 8))
    assert two.ranges == (Range(NOON + 60 * SECOND, NOON + 149 * SECOND, 3, NOON + 150 * SECOND, "0/8000060"),)


def test_a_mark_that_came_before_the_base_backup_was_complete_says_nothing_about_it() -> None:
    unfinished = BaseBackup("one", NOON)
    assert extended(EMPTY, [unfinished], mark(90 * SECOND), log(95 * SECOND)) == EMPTY
    assert extended(EMPTY, [base_backup(0 * MINUTE)], mark(60 * SECOND), log(95 * SECOND)) == EMPTY
    assert extended(EMPTY, [base_backup(0 * MINUTE)], mark(61 * SECOND), log(95 * SECOND)).ranges
    # Not even if nobody has written since. PostgreSQL does not stop before the end of the base backup.
    quiet = mark(60 * SECOND, silence="743:743:")
    assert extended(EMPTY, [base_backup(0 * MINUTE)], quiet, log(3 * HOUR, transactions="743:743:")) == EMPTY


def test_a_mark_is_due_after_every_change_and_after_every_base_backup() -> None:
    quiet, still, busy = mark(90 * SECOND, silence="743:743:"), "743:743:", "743:744:743"
    assert is_mark_due([], [], log(2 * HOUR, transactions=still))
    assert is_mark_due([quiet], [], log(2 * HOUR, transactions=busy))
    # Nobody knows whether anybody has written since.
    assert is_mark_due([quiet, mark(95 * SECOND)], [], log(2 * HOUR, transactions=still))
    before, unfinished = base_backup(30 * SECOND), BaseBackup("one", NOON + HOUR)
    assert not is_mark_due([quiet], [before, unfinished], log(2 * HOUR, transactions=still))
    after = base_backup(31 * SECOND)
    assert is_mark_due([quiet], [before, after], log(2 * HOUR, transactions=still))


def test_as_long_as_nobody_writes_the_last_mark_is_good_for_the_present() -> None:
    quiet = mark(90 * SECOND, silence="743:743:")
    (one,) = extended(EMPTY, [base_backup(0 * MINUTE)], quiet, log(3 * HOUR, transactions="743:743:")).ranges
    assert (one.last, one.marked) == (NOON + 3 * HOUR - SECOND, NOON + 90 * SECOND)
    (one,) = extended(EMPTY, [base_backup(0 * MINUTE)], quiet, log(3 * HOUR, transactions="743:744:743")).ranges
    assert one.last == NOON + 89 * SECOND


def test_somebody_who_writes_takes_nothing_away_of_what_can_be_restored() -> None:
    quiet, base_backups = mark(90 * SECOND, silence="743:743:"), [base_backup(0 * MINUTE)]
    before = extended(EMPTY, base_backups, quiet, log(3 * HOUR, transactions="743:743:"))
    # Their own mark has not arrived yet.
    assert extended(before, base_backups, quiet, log(4 * HOUR, transactions="743:744:743")) == before
    (after,) = extended(before, base_backups, mark(4 * HOUR, 8), log(4 * HOUR + MINUTE, 8)).ranges
    assert (after.last, after.marked) == (NOON + 4 * HOUR - SECOND, NOON + 4 * HOUR)


def test_a_mark_that_is_older_than_the_newest_one_changes_nothing() -> None:
    """The note about a base backup is archived last, and it bears the name of an earlier file."""
    base_backups = [base_backup(0 * MINUTE)]
    before = extended(EMPTY, base_backups, mark(3 * MINUTE, 9), log(4 * MINUTE, 9))
    assert extended(before, base_backups, mark(2 * MINUTE, 8), log(5 * MINUTE, 8)) == before


def test_a_mark_of_a_former_primary_begins_no_range_of_its_own() -> None:
    """The present one still names a file from before its time, as the last that it has sent."""
    newest, former = Range(NOON + HOUR, NOON + 2 * HOUR, 4), Range(NOON, NOON + HOUR, 3)
    backups = [base_backup(-1 * MINUTE), base_backup(59 * MINUTE, timeline=4)]
    before = archive(newest, former)
    assert extended(before, backups, mark(30 * MINUTE), log(3 * HOUR)) == before


def test_with_a_new_primary_a_new_range_begins_when_it_has_a_base_backup_of_its_own() -> None:
    old = Range(NOON, NOON + HOUR, 2, NOON + HOUR + SECOND, "0/6000060")
    backups = [base_backup(-1 * MINUTE, 1, timeline=2)]
    new_mark = mark(3 * HOUR, 9, timeline=26)
    assert extended(archive(old), backups, new_mark, log(3 * HOUR, 9)) == archive(old)
    backups += [base_backup(2 * HOUR + shift, 8, timeline=26) for shift in (0 * MINUTE, 1 * MINUTE)]
    both = extended(archive(old), backups, new_mark, log(3 * HOUR, 9))
    new, untouched = both.ranges
    assert untouched == old
    assert (new.first, new.last, new.timeline) == (NOON + 2 * HOUR + MINUTE, NOON + 3 * HOUR - SECOND, 26)
    longer, untouched = extended(both, backups, mark(4 * HOUR, 9, timeline=26), log(4 * HOUR, 9)).ranges
    assert (longer.first, longer.last, untouched) == (new.first, NOON + 4 * HOUR - SECOND, old)


def test_after_log_was_thrown_away_a_new_range_begins_with_a_base_backup_made_since() -> None:
    """The timeline stays the same, so only the numbers of the files say it."""
    old = Range(NOON, NOON + 20 * MINUTE, 3, NOON + 20 * MINUTE, "0/14000060")
    whole = replace(archive(old), whole_from=file(0x15))
    before, after = base_backup(5 * MINUTE, 0x14), base_backup(30 * MINUTE, 0x15)
    latest, state = mark(32 * MINUTE, 0x15), log(33 * MINUTE, 0x15)
    assert not goes_on(whole, 3)
    assert extended(whole, [before], latest, state) == whole
    new, former = extended(whole, [before, after], latest, state).ranges
    assert (new.first, new.last, former) == (after.first, latest.at - SECOND, old)
    # Whoever has the first one goes on with it, and the old base backup does not count for the next one either.
    assert goes_on(replace(whole, ranges=(new, old)), 3)
    order = next_base_backup(whole, [before], file(0x15), NOON, NOON + 30 * MINUTE)
    assert order is not None
    assert order["spec"]["target"] == "primary"


def test_a_base_backup_that_was_taken_out_counts_again_when_it_is_put_back() -> None:
    one, two = base_backup(0 * MINUTE, 7), base_backup(20 * MINUTE, 8)
    both = extended(EMPTY, [one, two], mark(30 * MINUTE, 8), log(31 * MINUTE, 8))
    without = kept(both, [two])
    assert without.ranges[0].first == two.first
    latest, state = mark(40 * MINUTE, 9), log(41 * MINUTE, 9)
    assert extended(without, [one, two], latest, state).ranges[0].first == one.first
    # If something is missing in the log after the first one, only the second one leads to what comes later.
    with_a_gap = replace(without, whole_from=file(8))
    assert extended(with_a_gap, [one, two], latest, state).ranges[0].first == two.first


def test_a_range_goes_on_if_everything_after_its_last_mark_has_arrived() -> None:
    span = Range(NOON, NOON + 20 * MINUTE, 3, NOON + 20 * MINUTE, "1/14000060")
    last = f"{3:08X}{1:08X}{0x14:08X}"
    assert goes_on(archive(span), 3)
    assert not goes_on(archive(span), 4)
    assert not goes_on(archive(), 3)
    assert goes_on(replace(archive(span), whole_from=last), 3)
    assert not goes_on(replace(archive(span), whole_from=f"{3:08X}{1:08X}{0x15:08X}"), 3)


def test_a_range_begins_with_its_oldest_base_backup_and_goes_with_its_last_one() -> None:
    old, new = Range(NOON, NOON + HOUR, 2), Range(NOON + 2 * HOUR, NOON + 9 * HOUR, 3)
    first, second = base_backup(3 * HOUR), base_backup(5 * HOUR)
    unfinished = BaseBackup("one", NOON + 30 * MINUTE)
    left = kept(archive(new, old), [second, unfinished, first])
    assert left.ranges == (Range(NOON + 3 * HOUR + MINUTE, NOON + 9 * HOUR, 3),)
    assert kept(left, [first, second]) == left
    # One that is complete, and nothing that comes after it has arrived yet.
    assert kept(archive(new), [base_backup(9 * HOUR)]).ranges == ()
    assert kept(archive(new), [base_backup(9 * HOUR - MINUTE)]).ranges == (replace(new, first=new.last),)


def ordered(base_backups: list[BaseBackup], file: str, after: timedelta) -> str:
    """Which server shall make the next base backup, or nothing if it is not time for one."""
    order = next_base_backup(EMPTY, base_backups, file, NOON, NOON + after)
    return order["spec"]["target"] if order else ""


# A replica would begin with a checkpoint of the former primary.
PRIMARY, REPLICA = "primary", "prefer-standby"


@pytest.mark.parametrize(
    ("backups", "due"),
    [
        # Nothing is there: a minute after there was a primary.
        ([], {59 * SECOND: "", 60 * SECOND: PRIMARY}),
        # One is on its way, or somebody died who was at it.
        ([BaseBackup("one", NOON)], {61 * SECOND: "", HOUR - SECOND: "", HOUR: PRIMARY}),
        ([BaseBackup("one", NOON, error="no")], {61 * SECOND: "", 299 * SECOND: "", 300 * SECOND: PRIMARY}),
        # The first one gets one that it can be compared with.
        ([base_backup(0 * HOUR)], {10 * MINUTE - SECOND: "", 10 * MINUTE: REPLICA}),
        ([base_backup(-HOUR), base_backup(0 * HOUR)], {24 * HOUR - SECOND: "", 24 * HOUR: REPLICA}),
        # Those before the last failover are of no use.
        ([base_backup(0 * HOUR, 5, timeline=2)], {59 * SECOND: "", 60 * SECOND: PRIMARY}),
        (
            [base_backup(-HOUR, timeline=2), base_backup(0 * HOUR)],
            {10 * MINUTE - SECOND: "", 10 * MINUTE: REPLICA},
        ),
        # A failure does not make the good ones older.
        (
            [base_backup(-HOUR), base_backup(0 * HOUR), BaseBackup("one", NOON + HOUR, error="no")],
            {2 * HOUR: "", 24 * HOUR: REPLICA},
        ),
    ],
)
def test_a_base_backup_is_due(backups: list[BaseBackup], due: dict[timedelta, str]) -> None:
    assert {after: ordered(backups, file(7), after) for after in due} == due


@pytest.mark.parametrize("number", [5, 0xA1B2C3D4E5])
def test_a_busy_database_gets_its_next_base_backup_sooner(number: int) -> None:
    backups = [base_backup(0 * HOUR, number), base_backup(-HOUR, number)]
    assert not ordered(backups, file(number + 1439), HOUR)
    assert ordered(backups, file(number + 1440), HOUR) == REPLICA


def test_the_newest_two_base_backups_of_one_log_can_be_compared() -> None:
    first, second, third = (base_backup(hours * HOUR) for hours in (0, 1, 2))
    other = base_backup(3 * HOUR, timeline=4)

    def compared(marked: timedelta, *base_backups: BaseBackup) -> tuple[BaseBackup, BaseBackup] | None:
        ranges = (Range(NOON, NOON, timeline=4, marked=NOON + 9 * HOUR), Range(NOON, NOON, 3, marked=NOON + marked))
        return comparable(archive(*ranges), base_backups)

    assert compared(9 * HOUR, third, first, second) == (second, third)
    # Each of them took a minute, and something of ours has to come after it.
    assert compared(2 * HOUR + MINUTE, first, second, third) == (second, third)
    assert compared(2 * HOUR + MINUTE - SECOND, first, second, third) == (first, second)
    assert compared(9 * HOUR, first, BaseBackup("failed", NOON + HOUR, error="no"), third) == (first, third)
    # The log of another primary is another log.
    assert compared(9 * HOUR, first, second, other) == (first, second)
    assert compared(9 * HOUR, first, other) is None
    assert compared(9 * HOUR) is None


def test_nobody_compares_two_base_backups_with_a_gap_in_the_log_between_them() -> None:
    old = Range(NOON, NOON + 2 * HOUR, 3, marked=NOON + 2 * HOUR)
    new = Range(NOON + 5 * HOUR + MINUTE, NOON + 9 * HOUR, 3, marked=NOON + 9 * HOUR)
    first, second, third, fourth = (base_backup(hours * HOUR) for hours in (0, 1, 5, 6))
    assert comparable(archive(new, old), [first, second, third]) == (first, second)
    assert comparable(archive(new, old), [second, third]) is None
    assert comparable(archive(new, old), [first, second, third, fourth]) == (third, fourth)


def test_without_a_mark_after_them_two_base_backups_cannot_be_compared() -> None:
    both = [base_backup(0 * HOUR), base_backup(1 * HOUR)]
    assert comparable(archive(Range(NOON, NOON + 9 * HOUR, 3)), both) is None
    assert comparable(EMPTY, both) is None


def test_what_is_older_than_eight_days_goes_and_what_failed_before_the_last_try() -> None:
    old, good = base_backup(0 * HOUR), base_backup(5 * HOUR)
    failed, latest = (BaseBackup(f"at-{at}", NOON + at, error="no") for at in (6 * HOUR, 7 * HOUR))
    everything = [old, good, failed, latest]
    assert useless(everything, NOON + 8 * HOUR) == [failed]
    assert useless(everything, NOON + 8 * 24 * HOUR) == [failed]
    assert useless(everything, NOON + 8 * 24 * HOUR + SECOND) == [old, failed]
    assert useless([], NOON) == []


def test_the_customer_hears_what_is_wrong() -> None:
    fine = archive(Range(NOON, NOON + HOUR))
    assert trouble(fine, [base_backup(0 * HOUR)], NOON + HOUR) == ""
    assert trouble(fine, [base_backup(0 * HOUR)], NOON + 2 * HOUR) == "nothing has arrived since then"
    failed = BaseBackup("one", NOON + HOUR, error="no space")
    assert trouble(fine, [failed, base_backup(0 * HOUR)], NOON + HOUR) == "the last base backup failed: no space"
    assert trouble(replace(fine, delivery=Delivery.WAITS), [], NOON + HOUR) == ""
    for delivery in (Delivery.GIVEN_UP, Delivery.RESUMES):
        assert trouble(replace(fine, delivery=delivery), [failed], NOON + HOUR) == (
            "the second site does not take the log, and what is written now cannot be restored"
        )


def test_a_base_backup_belongs_to_the_archive() -> None:
    order = next_base_backup(EMPTY, [], file(7), NOON - HOUR, NOON)
    assert order
    assert identity(order) == "postgresql.cnpg.io/v1 Backup shop/orders-0a1b2c3d-261201120000"
    assert order["metadata"]["labels"] == {"dbaas.internal/archive": "orders-0a1b2c3d"}
    (owner,) = order["metadata"]["ownerReferences"]
    assert owner == {
        "apiVersion": "dbaas.internal/v1alpha1",
        "kind": "Archive",
        "name": "orders-0a1b2c3d",
        "uid": "uid-9",
    }
    assert order["spec"] == {
        "cluster": {"name": "orders"},
        "target": "primary",
        "method": "plugin",
        "pluginConfiguration": {"name": "barman-cloud.cloudnative-pg.io"},
    }
    # The longest name that a database can have. A label takes 63 characters.
    longest = next_base_backup(replace(EMPTY, name=f"{40 * 'x'}-0a1b2c3d"), [], file(7), NOON - HOUR, NOON)
    assert longest
    assert len(longest["metadata"]["name"]) <= 63


def in_kubernetes(**status: Any) -> Manifest:
    metadata = {"namespace": "shop", "name": "one", "creationTimestamp": "2026-12-01T12:00:00Z"}
    return {"metadata": metadata, **({"status": status} if status else {})}


def test_what_cloudnative_pg_says_about_a_base_backup() -> None:
    assert parse_base_backup(in_kubernetes()) == BaseBackup("one", NOON)
    assert parse_base_backup(in_kubernetes(phase="running")) == BaseBackup("one", NOON)
    found = {"stoppedAt": "2026-12-01T12:00:41Z", "beginWal": file(7), "endLSN": "0/8000158"}
    complete = parse_base_backup(in_kubernetes(phase="completed", backupId="20261201T120002", **found))
    assert complete == BaseBackup("one", NOON, NOON + 42 * SECOND, file(7), "0/8000158", id="20261201T120002")
    assert parse_base_backup(in_kubernetes(phase="failed", error="no space")).error == "no space"
    assert parse_base_backup(in_kubernetes(phase="failed")).error == "for no reason that is known"
