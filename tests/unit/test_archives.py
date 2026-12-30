import pytest
from unit.archives_on_fakes import DAYS, HOURS, MINUTES, NOON, SECONDS, Site
from unit.fake_kubernetes import KilledError


@pytest.fixture
def site() -> Site:
    return Site()


def test_a_minute_after_its_creation_a_database_gets_a_base_backup_and_can_be_restored_since(site: Site) -> None:
    site.round()
    assert site.kubernetes.names("archives") == {"orders-0a1b2c3d"}
    site.pass_time(50 * SECONDS)
    assert site.kubernetes.names("backups") == set()
    assert site.status == {"message": "nothing can be restored yet"}
    site.pass_time(10 * SECONDS)
    assert site.kubernetes.names("backups") == {"orders-0a1b2c3d-261201120100"}
    site.pass_time(3 * MINUTES)
    first, last = site.range()
    assert first == NOON + 61 * SECONDS
    assert last >= site.now - 11 * SECONDS
    assert "message" not in site.status


def test_as_long_as_a_database_may_begin_anew_nothing_of_it_counts(site: Site) -> None:
    """The next try sends something else under the same names."""
    metadata = site.kubernetes.get("clusters", "orders")["metadata"]
    metadata["annotations"] = {"dbaas.internal/new": "true"}
    site.pass_time(5 * MINUTES, busy=True)
    assert site.primary.marks == 0
    assert site.kubernetes.names("backups") == set()
    del metadata["annotations"]
    site.pass_time(5 * MINUTES)
    assert site.range()[0] > NOON + 5 * MINUTES


def test_the_second_base_backup_can_be_compared_with_the_first_one(site: Site) -> None:
    site.pass_time(9 * MINUTES)
    assert "comparable" not in site.status
    site.pass_time(5 * MINUTES)
    _, second = sorted(site.kubernetes.names("backups"))
    assert site.status["comparable"] == second


def test_nothing_is_written_for_a_database_that_nobody_uses(site: Site) -> None:
    # By then it has two base backups, and its last checkpoint has arrived.
    site.pass_time(20 * MINUTES)
    marks, files = site.primary.marks, site.primary.archived
    site.pass_time(3 * HOURS, step=1 * MINUTES)
    assert (site.primary.marks, site.primary.archived) == (marks, files)
    assert site.range()[1] >= site.now - 61 * SECONDS


def test_what_is_written_can_be_restored_after_a_minute(site: Site) -> None:
    site.pass_time(10 * MINUTES, busy=True)
    assert site.now - site.range()[1] <= 80 * SECONDS


def test_what_could_be_restored_before_somebody_wrote_still_can(site: Site) -> None:
    site.pass_time(15 * MINUTES)
    site.pass_time(3 * HOURS, step=1 * MINUTES)
    before = site.range()[1]
    site.primary.write()
    for _ in range(12):
        site.pass_time(10 * SECONDS)
        assert site.range()[1] >= before
        assert "message" not in site.status


def test_a_postgresql_that_was_restarted_is_reminded_to_close_its_files(site: Site) -> None:
    """By itself it would think of that after five minutes. If the site is lost meanwhile, so are they."""
    site.pass_time(3 * MINUTES, busy=True)
    assert site.primary.checkpoints == 0
    site.primary.overlooks_the_minute = True
    for _ in range(4 * 6):
        site.pass_time(10 * SECONDS, busy=True)
        assert site.now - site.range()[1] < 2 * MINUTES
    assert site.primary.checkpoints == 1


def test_while_a_primary_is_alone_nothing_new_can_be_restored(site: Site) -> None:
    """It sends its log all the same. But when it is lost, too, a replica goes on from where it was left behind."""
    site.pass_time(5 * MINUTES, busy=True)
    before, archived = site.range(), site.primary.archived
    site.primary.has_replicas = False
    site.pass_time(3 * MINUTES, busy=True)
    assert site.primary.archived > archived
    assert site.range() == before
    site.primary.has_replicas = True
    site.pass_time(10 * SECONDS)
    assert site.now - site.range()[1] <= 80 * SECONDS


def test_an_archive_that_gets_nothing_any_more_says_so(site: Site) -> None:
    site.pass_time(5 * MINUTES)
    site.primary.answers = False
    site.pass_time(5 * MINUTES + 20 * SECONDS)
    assert site.status["message"] == "nothing has arrived since then"
    site.primary.answers = True
    site.pass_time(1 * MINUTES)
    assert "message" not in site.status


def test_as_long_as_a_base_backup_is_offered_the_second_site_has_its_log(site: Site) -> None:
    """It drops every file after nine days, and nobody makes a checkpoint for a database that nobody uses."""
    site.pass_time(1 * HOURS)
    # A long weekend, and the whole computer was switched off.
    site.now += 3 * DAYS
    for _ in range(10):
        site.pass_time(1 * DAYS, step=10 * MINUTES)
        assert site.missing() == set()


def test_a_failover_begins_a_new_range_with_a_base_backup_of_the_new_primary(site: Site) -> None:
    site.pass_time(10 * MINUTES, busy=True)
    old, since = site.range(), site.now
    site.move_primary()
    site.pass_time(50 * SECONDS, busy=True)
    assert len(site.kubernetes.names("backups")) == 1
    site.pass_time(4 * MINUTES, busy=True)
    assert len(site.kubernetes.names("backups")) == 2
    assert site.range(1) == old
    assert old[1] < since < site.range(0)[0] < site.range(0)[1]


def test_a_deleted_database_can_be_restored_for_eight_days(site: Site) -> None:
    site.pass_time(1 * DAYS + 1 * HOURS, step=10 * MINUTES)
    assert len(site.kubernetes.names("backups")) == 3
    site.kubernetes.objects.pop(("databases", "shop", "orders"))
    site.kubernetes.objects.pop(("clusters", "shop", "orders"))
    deleted = site.now
    site.pass_time(7 * DAYS + 23 * HOURS, step=1 * HOURS)
    assert site.status["message"] == "its database is deleted"
    first, last = site.range()
    # The first base backup is gone by now, and with it the first day.
    assert NOON + 1 * DAYS < first < last <= deleted
    assert len(site.kubernetes.names("backups")) == 1
    site.pass_time(2 * HOURS, step=1 * HOURS)
    assert site.kubernetes.names("backups") == set()
    assert site.kubernetes.names("archives") == set()


@pytest.mark.parametrize("is_deleted", [False, True])
def test_only_a_database_that_grows_is_checked_every_day(site: Site, is_deleted: bool) -> None:
    site.pass_time(15 * MINUTES)
    checked = {"at": f"{site.now:%Y-%m-%dT%H:%M:%SZ}", "backup": site.status["comparable"], "result": "equal"}
    site.kubernetes.get("archives", "orders-0a1b2c3d")["status"]["check"] = checked
    if is_deleted:
        site.kubernetes.objects.pop(("databases", "shop", "orders"))
        site.kubernetes.objects.pop(("clusters", "shop", "orders"))
    site.pass_time(2 * DAYS + 1 * HOURS, step=10 * MINUTES)
    assert site.status["check"]["result"] == "equal"
    assert site.status["message"] == ("its database is deleted" if is_deleted else "no backup was checked for two days")


def test_a_database_that_is_deleted_before_anything_can_be_restored_leaves_nothing_behind(site: Site) -> None:
    site.pass_time(1 * MINUTES + 10 * SECONDS)
    # It is complete. But none of our marks has arrived behind it, and from now on nobody leaves one.
    (backup,) = site.kubernetes.names("backups")
    assert site.kubernetes.get("backups", backup)["status"]["phase"] == "completed"
    assert "ranges" not in site.status
    site.kubernetes.objects.pop(("databases", "shop", "orders"))
    site.kubernetes.objects.pop(("clusters", "shop", "orders"))
    site.round()
    assert site.kubernetes.names("archives") == set()


def test_the_next_database_of_the_same_name_has_an_archive_of_its_own(site: Site) -> None:
    site.pass_time(5 * MINUTES)
    old = site.range()
    site.kubernetes.get("databases", "orders")["metadata"]["uid"] = "99999999-4e5f"
    site.pass_time(5 * MINUTES)
    assert site.kubernetes.names("archives") == {"orders-0a1b2c3d", "orders-99999999"}
    assert (site.range(), site.status["message"]) == (old, "its database is deleted")


def test_the_log_goes_on_while_nobody_takes_orders_for_base_backups(site: Site) -> None:
    site.pass_time(5 * MINUTES)
    site.kubernetes.broken = {"POST backups": 500}
    site.pass_time(1 * HOURS, busy=True)
    assert len(site.kubernetes.names("backups")) == 1
    assert site.now - site.range()[1] <= 80 * SECONDS
    assert "message" not in site.status


def test_a_base_backup_that_fails_is_tried_again_after_five_minutes(site: Site) -> None:
    site.pass_time(50 * SECONDS)
    site.now += 10 * SECONDS
    site.round()
    (name,) = site.kubernetes.names("backups")
    site.kubernetes.get("backups", name)["status"] = {"phase": "failed", "error": "no space"}
    site.pass_time(4 * MINUTES + 50 * SECONDS)
    assert site.kubernetes.names("backups") == {name}
    assert site.status["message"] == "the last base backup failed: no space"
    site.pass_time(4 * MINUTES)
    assert len(site.kubernetes.names("backups")) == 1
    assert site.kubernetes.names("backups") != {name}
    assert site.range()[0] > NOON + 6 * MINUTES


def test_a_primary_from_before_the_backups_is_not_asked_for_one(site: Site) -> None:
    """It has nobody beside it who sends anything. An update replaces it last, after both replicas."""
    site.kubernetes.get("pods", "orders-1")["spec"] = {}
    site.pass_time(5 * MINUTES)
    assert not site.kubernetes.names("backups")
    assert site.status["message"] == "nothing can be restored yet"
    site.move_primary()
    site.pass_time(4 * MINUTES)
    assert len(site.kubernetes.names("backups")) == 1
    assert site.range()[0] <= NOON + 6 * MINUTES + 10 * SECONDS


def test_whoever_is_killed_after_any_change_is_followed_by_one_that_ends_the_same() -> None:
    def run(kill_after: int | None) -> Site:
        site = Site()

        def die() -> None:
            if site.kubernetes.changes == kill_after:
                raise KilledError

        site.kubernetes.after_change = die
        site.pass_time(5 * MINUTES)
        return site

    unharmed = run(None)
    assert unharmed.kubernetes.changes > 20
    for change in range(1, unharmed.kubernetes.changes + 1):
        killed = run(change)
        for plural in ("archives", "backups"):
            assert killed.kubernetes.names(plural) == unharmed.kubernetes.names(plural), change
        first, last = killed.range()
        assert first == unharmed.range()[0], change
        # The next one waits until its own first mark has arrived.
        assert killed.now - last <= 80 * SECONDS, change


@pytest.fixture
def carts(site: Site) -> str:
    """The name of the archive of a Redis database."""
    site.kubernetes.order("carts", "redis", "8")
    site.kubernetes.get("databases", "carts")["metadata"]["uid"] = "5e6f7a8b-4e5f"
    site.pass_time(10 * SECONDS)
    return "carts-5e6f7a8b"


def test_of_a_redis_can_be_restored_what_its_archivers_have_delivered(site: Site, carts: str) -> None:
    site.pass_time(10 * SECONDS)
    assert site.status_of(carts) == {"message": "nothing can be restored yet"}
    site.deliver(0, 10 * SECONDS, 1 * MINUTES)
    # The new primary after a failover.
    site.deliver(2, 80 * SECONDS, 2 * MINUTES)
    site.pass_time(10 * SECONDS)
    times = ("2026-12-01T12:01:20Z", "2026-12-01T12:02:00Z"), ("2026-12-01T12:00:10Z", "2026-12-01T12:01:00Z")
    ranges = [{"from": first, "until": last, "bases": [first]} for first, last in times]
    assert site.status_of(carts) == {"ranges": ranges}


def test_a_deleted_redis_can_be_restored_for_eight_days_after_its_last_base(site: Site, carts: str) -> None:
    site.deliver(0, 10 * SECONDS, 1 * MINUTES)
    site.pass_time(10 * SECONDS)
    before = site.status_of(carts)
    site.kubernetes.objects.pop(("databases", "shop", "carts"))
    site.pass_time(8 * DAYS - 1 * HOURS, step=1 * HOURS)
    assert site.status_of(carts) == before | {"message": "its database is deleted"}
    site.pass_time(1 * HOURS, step=1 * HOURS)
    assert carts not in site.kubernetes.names("archives")
