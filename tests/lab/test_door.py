"""What happens to those who need the second site while it hangs."""

from lab.programs import run_as

from dbaas_lab import roles, second_site, servers
from dbaas_lab.customers import SHOP
from dbaas_lab.shell import wait_until

KNOCK = """
import socket, sys, time

begun = time.monotonic()
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=30).close()
    answer = "open"
except ConnectionRefusedError:
    answer = "refused"
print(answer, "at once" if time.monotonic() - begun < 1 else "after a while")
"""
# What a server calls before it becomes the primary, with a file that nobody has. Without an answer it ends with 4.
ASK_FOR_LOG = f"""
import os, time

from barman.clients.cloud_walrestore import main

os.environ.update(AWS_ACCESS_KEY_ID="nobody", AWS_SECRET_ACCESS_KEY="nothing")
begun = time.monotonic()
try:
    store = ["--endpoint-url=https://{second_site.ADDRESS}:{second_site.PORT}", "s3://{SHOP}/", "nobodys"]
    main(["--read-timeout=3", *store, "00000002.history", "/controller/00000002.history"])
except SystemExit as end:
    print(end.code, time.monotonic() - begun)
"""


def knock() -> str:
    return run_as(SHOP, KNOCK, second_site.DOOR, str(second_site.PORT))


def test_nobody_waits_for_a_second_site_that_hangs() -> None:
    assert knock() == "open at once"
    try:
        second_site.hang()
        wait_until(lambda: not second_site.is_reachable(), "the way to the second site is shut", 15)
        assert knock() == "refused at once"
    finally:
        second_site.go_on()
    assert knock() == "open at once"


def test_who_was_on_the_way_there_already_turns_back_after_three_seconds() -> None:
    """It has to be silent for two seconds until the way is shut, and just then a primary may have to move."""
    beside = ("exec", roles.primary("orders"), f"--namespace={SHOP}", "--container=plugin-barman-cloud")
    try:
        second_site.hang()
        code, seconds = servers.kubectl(*beside, "--", "/venv/bin/python", "-c", ASK_FOR_LOG, timeout_s=90).split()
    finally:
        second_site.go_on()
    assert code == "4"
    assert 2 < float(seconds) < 5
