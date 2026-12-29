"""What happens to those who need the second site while it hangs."""

from lab.programs import run_as

from dbaas_lab import second_site
from dbaas_lab.customers import SHOP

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


def knock() -> str:
    return run_as(SHOP, KNOCK, second_site.DOOR, str(second_site.PORT))


def test_nobody_waits_for_a_second_site_that_hangs() -> None:
    assert knock() == "open at once"
    try:
        second_site.hang()
        assert knock() == "refused at once"
    finally:
        second_site.go_on()
    assert knock() == "open at once"
