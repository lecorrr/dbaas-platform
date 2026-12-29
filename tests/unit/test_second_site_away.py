"""What becomes of a PostgreSQL and its history while the second site is away."""

from collections.abc import Callable

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from unit.archives_on_fakes import HOURS, MINUTES, SECONDS, Site
from unit.fake_kubernetes import KilledError

LOST = "the second site does not take the log, and what is written now cannot be restored"


@pytest.fixture
def site() -> Site:
    """One with two base backups, of which the second one is a minute old."""
    site = Site()
    site.pass_time(13 * MINUTES, busy=True)
    assert len(site.kubernetes.names("backups")) == 2
    return site


def test_an_absence_of_a_few_minutes_costs_nothing(site: Site) -> None:
    before = site.range()
    site.is_reachable = False
    site.pass_time(10 * MINUTES, busy=True)
    assert site.status["delivery"] == "waits"
    assert site.range()[1] - before[1] < 1 * MINUTES
    site.is_reachable = True
    site.pass_time(2 * MINUTES, busy=True)
    # Every second of it can be restored.
    (one,) = site.status["ranges"]
    assert one["from"] == f"{before[0]:%Y-%m-%dT%H:%M:%SZ}"
    assert site.now - site.range()[1] < 80 * SECONDS
    assert {"delivery", "since", "message"}.isdisjoint(site.status)
    assert not site.missing()


def test_a_little_is_written_all_night_and_the_history_is_kept(site: Site) -> None:
    site.is_reachable = False
    site.pass_time(12 * HOURS, busy=True, step=1 * MINUTES)
    assert site.status["delivery"] == "waits"
    site.is_reachable = True
    site.pass_time(2 * MINUTES)
    assert len(site.status["ranges"]) == 1
    assert not site.missing()


def test_the_history_ends_before_the_disk_is_full_and_a_new_one_begins(site: Site) -> None:
    before, base_backups = site.range(), site.kubernetes.names("backups")
    site.is_reachable = False
    site.pass_time(2 * MINUTES, busy=True)
    assert site.status["delivery"] == "waits"
    site.primary.write_much(17)
    site.pass_time(10 * SECONDS)
    assert (site.status["delivery"], site.status["message"]) == ("given up", LOST)
    marks = site.primary.marks
    site.pass_time(3 * HOURS, busy=True, step=1 * MINUTES)
    assert site.primary.waiting == []
    # There is nothing that they could be good for.
    assert site.primary.marks == marks
    assert site.kubernetes.names("backups") == base_backups
    site.is_reachable, back = True, site.now
    site.pass_time(3 * MINUTES, busy=True)
    (new,) = site.kubernetes.names("backups") - base_backups
    assert site.kubernetes.get("backups", new)["spec"]["target"] == "primary"
    assert back < site.range(0)[0] < back + 1 * MINUTES
    assert site.now - site.range(0)[1] < 80 * SECONDS
    assert site.range(1)[0] == before[0]
    assert {"delivery", "since", "message"}.isdisjoint(site.status)
    assert not site.missing()


def test_after_a_failover_a_former_primary_has_to_wait_for_nothing(site: Site) -> None:
    site.is_reachable = False
    site.pass_time(5 * MINUTES, busy=True)
    assert site.status["delivery"] == "waits"
    site.move_primary()
    site.pass_time(40 * SECONDS, busy=True)
    assert site.status["delivery"] == "given up"


def test_a_second_site_that_answers_and_takes_nothing_is_tried_again_and_again(site: Site) -> None:
    site.is_full = True
    site.pass_time(1 * MINUTES)
    site.primary.write_much(17)
    seen = set()
    for _ in range(60):
        site.pass_time(10 * SECONDS, busy=True)
        seen.add(site.status.get("message"))
    assert LOST in seen
    assert "the last base backup failed: no space" in seen
    site.is_full = False
    site.pass_time(8 * MINUTES, busy=True)
    assert "message" not in site.status
    assert not site.missing()


def test_whoever_is_killed_on_the_way_is_followed_by_one_that_ends_the_same() -> None:
    def run(kill_after: int | None) -> Site:
        site = Site()

        def die() -> None:
            if site.kubernetes.changes == kill_after:
                raise KilledError

        site.pass_time(3 * MINUTES)
        site.kubernetes.changes, site.kubernetes.after_change = 0, die
        site.is_reachable = False
        site.primary.write_much(17)
        site.pass_time(1 * MINUTES, busy=True)
        site.is_reachable = True
        site.pass_time(5 * MINUTES, busy=True)
        return site

    unharmed = run(None)
    assert unharmed.kubernetes.changes > 5
    for change in range(1, unharmed.kubernetes.changes + 1):
        killed = run(change)
        assert len(killed.status["ranges"]) == 2, change
        assert "delivery" not in killed.status, change
        assert killed.now - killed.range()[1] <= 80 * SECONDS, change
        assert not killed.missing(), change


def _set(**state: bool) -> Callable[[Site], None]:
    def happen(site: Site) -> None:
        for name, value in state.items():
            setattr(site, name, value)

    return happen


def _restart(site: Site) -> None:
    site.archives = site.new_archives()


def _carry_out_an_old_decision(site: Site) -> None:
    site.primary.closes_after = 0


happenings: dict[str, Callable[[Site], None]] = {
    "it does not answer": _set(is_reachable=False),
    "it answers and takes nothing": _set(is_reachable=True, is_full=True),
    "it is back": _set(is_reachable=True, is_full=False),
    "the operator sleeps": _set(operator_sleeps=True),
    "the operator wakes up": _set(operator_sleeps=False),
    "an old decision is carried out": _carry_out_an_old_decision,
    "a failover": Site.move_primary,
    "somebody writes much": lambda site: site.primary.write_much(20),
    "a restart": _restart,
}
# What happens at the same time, and for how many tens of seconds nothing else does.
steps = st.lists(st.tuples(st.sets(st.sampled_from(sorted(happenings)), max_size=3), st.integers(1, 20)), max_size=8)


@settings(max_examples=30, deadline=None)
@given(steps)
def test_nothing_is_offered_that_the_second_site_does_not_have(steps: list[tuple[set[str], int]]) -> None:
    site = Site()
    site.pass_time(2 * MINUTES, busy=True)
    assert site.status["ranges"]
    for what, tens_of_seconds in steps:
        for each in sorted(what):
            happenings[each](site)
        for _ in range(tens_of_seconds):
            site.pass_time(10 * SECONDS, busy=True)
            assert not site.missing()
    # And it always gets back to work.
    happenings["it is back"](site)
    happenings["the operator wakes up"](site)
    site.pass_time(8 * MINUTES, busy=True)
    assert site.now - site.range()[1] <= 80 * SECONDS
    assert "delivery" not in site.status
    assert not site.missing()
