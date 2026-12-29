"""What happens to those who need the second site while it hangs."""

from lab.programs import run_as

from dbaas_lab import second_site, servers
from dbaas_lab.customers import SHOP
from dbaas_lab.shell import run, wait_until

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


def is_open() -> bool:
    (endpoint,) = servers.read("endpointslice", "second-site", "--namespace=dbaas-system")["endpoints"]
    ready: bool = endpoint["conditions"]["ready"]
    return ready


def knock() -> str:
    return run_as(SHOP, KNOCK, second_site.DOOR, str(second_site.PORT))


def test_nobody_waits_for_a_second_site_that_hangs() -> None:
    assert knock() == "open at once"
    run(["docker", "pause", second_site.CONTAINER])
    try:
        wait_until(lambda: not is_open(), "the way to the second site is shut", 10)
        assert knock() == "refused at once"
    finally:
        run(["docker", "unpause", second_site.CONTAINER])
    wait_until(is_open, "the way to the second site is open again", 30)
    assert knock() == "open at once"
