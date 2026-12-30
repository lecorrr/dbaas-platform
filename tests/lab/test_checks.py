"""A backup that is no good is noticed on the day on which it is made, and not on the day on which it is needed."""

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest
from lab.programs import dbaas, delete_ours, shop_at_second_site
from lab.test_backups import names_in

from dbaas.core.archive import Check, Result
from dbaas.core.postgres_log import new_base_backup
from dbaas_lab import roles, servers
from dbaas_lab.customers import CLINIC, SHOP
from dbaas_lab.databases import archive_of
from dbaas_lab.shell import LabError, wait_until

NAME = "lab-test-checked"


@pytest.fixture(autouse=True)
def clean_up(shop: Path) -> Iterator[None]:
    yield
    delete_ours(shop)


def next_check(back_up: Callable[[], object], prepare: Callable[[str], None] = lambda _: None) -> Check:
    """The platform would do both by itself, but only once a day. `prepare` gets the name of the backup."""
    wait_until(lambda: bool(archive_of(NAME).ranges), "the first backup is there", 200)
    before = archive_of(NAME).comparable
    back_up()
    wait_until(lambda: archive_of(NAME).comparable != before, "the next backup and all of the log are there", 200)
    archive = archive_of(NAME)
    prepare(archive.comparable)
    change = json.dumps({"status": {"check": None}})
    patch = ("patch", "archive", archive.name, f"--namespace={SHOP}", "--subresource=status", "--type=merge")
    servers.kubectl(*patch, f"--patch={change}")
    wait_until(lambda: archive_of(NAME).check is not None, "the backup is checked", 600)
    check = archive_of(NAME).check
    assert check is not None
    assert check.backup == archive.comparable
    return check


def test_what_is_wrong_with_the_backups_of_a_redis(shop: Path) -> None:
    dbaas(shop, "create", NAME, "--engine=redis", "--single")
    redis = partial(roles.redis_cli, roles.primary(NAME))
    back_up = partial(redis, "BGREWRITEAOF")
    redis("SET", "lab-test", "in the log")
    good = next_check(back_up)
    assert (good.result, good.message) == (Result.EQUAL, "")

    past_the_log = "redis.set_repl(redis.REPL_NONE) return redis.call('SET', KEYS[1], 'not in the log')"
    redis("EVAL", past_the_log, "1", "lab-test-2")
    lost = next_check(back_up)
    assert (lost.result, lost.message) == (Result.DIFFERENT, "keys: 2 by itself, 1 with the log")
    wait_until(lambda: lost.message in dbaas(shop, "backups"), "the customer hears of it", 20)

    unreadable = next_check(back_up, damage_the_base)
    assert unreadable.result is Result.FAILED
    # Then come the words of Redis.
    assert unreadable.message.startswith("compare: ")


def damage_the_base(session: str) -> None:
    """One byte of it, the way a bad disk would. It still has the right length."""
    second_site = shop_at_second_site()
    (base,) = (name for name in names_in(archive_of(NAME).name) if f"/{session}/base-" in name)
    content, notes = second_site.read(base)
    changed = bytearray(content)
    changed[len(changed) // 2] ^= 1
    second_site.write(base, bytes(changed), notes)


def test_a_postgresql_with_a_damaged_block_on_its_disk(shop: Path) -> None:
    dbaas(shop, "create", NAME, "--engine=postgresql", "--single")
    pod = roles.primary(NAME)
    # Of the damaged table PostgreSQL has no reason to write the first block once more.
    roles.psql(
        pod,
        "CREATE TABLE lab_big AS SELECT generate_series(1, 300000)",
        "CREATE TABLE lab_test AS SELECT generate_series(1, 1000)",
        "VACUUM (FREEZE) lab_test",
        "CHECKPOINT",
    )
    # The check comes to the damage all the same: it gets in, and has more time than the first table needs.
    roles.psql(pod, "REVOKE CONNECT ON DATABASE app FROM PUBLIC", "ALTER DATABASE app SET statement_timeout = '20ms'")
    file = roles.psql(pod, "SELECT current_setting('data_directory') || '/' || pg_relation_filepath('lab_test')")
    damage = ("sh", "-c", 'printf damaged | dd of="$0" bs=1 seek=8000 conv=notrunc', file)
    servers.kubectl("exec", pod, f"--namespace={SHOP}", "--container=postgres", "--", *damage)
    # It still has the block in its memory, and so nobody notices.
    assert roles.psql(pod, "SELECT count(*) FROM lab_test") == "1000"
    found = next_check(lambda: servers.apply(new_base_backup(archive_of(NAME), datetime.now(UTC), "primary")))
    assert found.result is Result.FAILED
    base_backup, _, reason = found.message.partition(": ")
    assert base_backup.startswith(archive_of(NAME).name)
    assert reason.startswith("public.lab_test: invalid page in block 0 of relation")


def test_what_looks_after_the_backups_reaches_into_the_namespaces_of_customers_and_no_others() -> None:
    def ask(*arguments: str) -> str:
        try:
            servers.kubectl("get", *arguments, "--as=system:serviceaccount:dbaas-system:backups")
        except LabError as error:
            return "refused" if "is forbidden" in str(error) else str(error)
        return "allowed"

    for customer in (SHOP, CLINIC):
        assert ask("secret", "second-site", f"--namespace={customer}") == "allowed"
        assert ask("pods", f"--namespace={customer}") == "allowed"
    for namespace in ("kube-system", "dbaas-system", "cnpg-system"):
        assert ask("pods", f"--namespace={namespace}") == "refused"
        assert ask("secret", "second-site", f"--namespace={namespace}") == "refused"
    assert ask("secrets", "--all-namespaces") == "refused"
