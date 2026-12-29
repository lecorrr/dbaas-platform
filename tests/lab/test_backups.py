"""What arrives at the second site while the databases work."""

from datetime import UTC, datetime, timedelta

from dbaas.core.archive import Archive, parse_archive
from dbaas.core.model import DATABASE_LABEL, parse_database
from dbaas_lab import roles, second_site, servers
from dbaas_lab.customers import SHOP
from dbaas_lab.shell import wait_until


def names_in(archive: str) -> list[str]:
    """Everything that the second site has of one database."""
    administrator = second_site.connect("administrator", second_site.credentials("administrator")["secret"])
    pages = administrator.get_paginator("list_objects_v2").paginate(Bucket=SHOP, Prefix=f"{archive}/")
    return [each["Key"] for page in pages for each in page.get("Contents", [])]


def test_postgresql_sends_each_file_of_its_log_as_soon_as_it_is_full() -> None:
    archive = parse_database(servers.read("database", "orders", f"--namespace={SHOP}")).archive
    close = ("SELECT pg_logical_emit_message(false, 'lab-test', '')", "SELECT pg_walfile_name(pg_switch_wal())")
    file = roles.psql(roles.primary("orders"), *close).split()[-1]
    assert len(file) == 24
    arrived = f"{archive}/wals/{file[:16]}/{file}.zst"
    wait_until(lambda: arrived in names_in(archive), f"{arrived} is at the second site", 20)


def test_any_second_can_be_restored_until_just_now_although_nobody_writes() -> None:
    """The first base backup is made a minute after there was a primary. It takes another one until a mark arrives."""
    name = parse_database(servers.read("database", "orders", f"--namespace={SHOP}")).archive

    def look() -> Archive:
        return parse_archive(servers.read("archive", name, f"--namespace={SHOP}"))

    def is_up_to_date() -> bool:
        ranges = look().ranges
        return bool(ranges) and datetime.now(UTC) - ranges[0].last < timedelta(seconds=20)

    wait_until(is_up_to_date, f"{name} has everything until 20 seconds ago", 200)
    before = [name for name in names_in(name) if "/wals/" in name]
    first = look().ranges[0].last
    wait_until(lambda: look().ranges[0].last > first, f"{name} goes on", 20)
    # And that costs nothing.
    assert [name for name in names_in(name) if "/wals/" in name] == before


def test_kubernetes_ends_everything_else_first_when_memory_runs_out() -> None:
    """It is about whole pods, so it takes one container that reserves less than it may use to lose this."""
    pods = servers.read("pods", "--all-namespaces", f"--selector={DATABASE_LABEL}")["items"]
    assert len(pods) >= 6
    assert {pod["status"]["qosClass"] for pod in pods} == {"Guaranteed"}
