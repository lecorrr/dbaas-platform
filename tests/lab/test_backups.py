"""What arrives at the second site while the databases work."""

from datetime import UTC, datetime, timedelta

from dbaas.core.model import DATABASE_LABEL
from dbaas.core.postgres_log import new_base_backup
from dbaas_lab import roles, second_site, servers
from dbaas_lab.customers import SHOP
from dbaas_lab.databases import archive_of
from dbaas_lab.shell import wait_until


def names_in(archive: str) -> list[str]:
    """Everything that the second site has of one database."""
    administrator = second_site.connect("administrator", second_site.credentials("administrator")["secret"])
    pages = administrator.get_paginator("list_objects_v2").paginate(Bucket=SHOP, Prefix=f"{archive}/")
    return [each["Key"] for page in pages for each in page.get("Contents", [])]


def test_postgresql_sends_each_file_of_its_log_as_soon_as_it_is_full() -> None:
    archive = archive_of("orders").name
    close = ("SELECT pg_logical_emit_message(false, 'lab-test', '')", "SELECT pg_walfile_name(pg_switch_wal())")
    file = roles.psql(roles.primary("orders"), *close).split()[-1]
    assert len(file) == 24
    arrived = f"{archive}/wals/{file[:16]}/{file}.zst"
    wait_until(lambda: arrived in names_in(archive), f"{arrived} is at the second site", 20)


def test_any_second_can_be_restored_until_just_now_although_nobody_writes() -> None:
    """The first base backup is made a minute after there was a primary. It takes another one until a mark arrives."""
    name = archive_of("orders").name

    def is_up_to_date() -> bool:
        ranges = archive_of("orders").ranges
        return bool(ranges) and datetime.now(UTC) - ranges[0].last < timedelta(seconds=20)

    wait_until(is_up_to_date, f"{name} has everything until 20 seconds ago", 200)
    before = [name for name in names_in(name) if "/wals/" in name]
    first = archive_of("orders").ranges[0].last
    wait_until(lambda: archive_of("orders").ranges[0].last > first, f"{name} goes on", 20)
    # And that costs nothing.
    assert [name for name in names_in(name) if "/wals/" in name] == before


def test_a_write_to_a_redis_can_be_restored_a_few_seconds_later() -> None:
    before = names_in(archive_of("carts").name)
    roles.redis_cli(roles.primary("carts"), "SET", "lab-test", "written", "EX", "60")
    written = datetime.now(UTC)
    wait_until(lambda: archive_of("carts").ranges[0].last >= written, "the write can be restored", 30)
    assert len(names_in(archive_of("carts").name)) > len(before)


def test_a_base_backup_goes_through_while_much_is_written() -> None:
    """One container beside PostgreSQL does both. If it runs out of memory, the server is without an address, too."""
    primary, many = roles.primary("orders"), "SELECT md5(n::text) AS text FROM generate_series(1, 3000000) n"
    order = new_base_backup(archive_of("orders"), datetime.now(UTC), "primary")
    name = order["metadata"]["name"]

    def restarts() -> int:
        beside = servers.read("pod", primary, f"--namespace={SHOP}")["status"]["initContainerStatuses"]
        return sum(int(each["restartCount"]) for each in beside)

    def has_ended() -> bool:
        status = servers.read("backup", name, f"--namespace={SHOP}").get("status", {})
        assert status.get("phase") != "failed", status["error"]
        return bool(status.get("phase") == "completed")

    before = restarts()
    try:
        roles.psql(primary, f"CREATE TABLE lab_test_much AS {many}")
        servers.apply(order)
        roles.psql(primary, f"CREATE TABLE lab_test_more AS {many}")
        wait_until(has_ended, f"the base backup {name} is there", 60)
        assert restarts() == before
    finally:
        roles.psql(primary, "DROP TABLE IF EXISTS lab_test_much, lab_test_more")


def test_kubernetes_ends_everything_else_first_when_memory_runs_out() -> None:
    """It is about whole pods, so it takes one container that reserves less than it may use to lose this."""
    pods = servers.read("pods", "--all-namespaces", f"--selector={DATABASE_LABEL}")["items"]
    assert len(pods) >= 6
    assert {pod["status"]["qosClass"] for pod in pods} == {"Guaranteed"}
