"""Breaks something while customers write, and counts afterwards what is missing."""

import time

from dbaas_lab import databases, servers
from dbaas_lab.faults import FAULTS
from dbaas_lab.rebuild import refuse_while_unfinished
from dbaas_lab.shell import LabError
from dbaas_lab.verdict import Verdict

DRILLS = FAULTS


def drill(name: str) -> dict[str, Verdict]:
    """By engine, what it has shown."""
    if servers.running() != list(servers.NAMES):
        raise LabError("a drill needs all three servers: make up")
    refuse_while_unfinished()
    started = time.monotonic()
    print(f"{name}: {DRILLS[name].text}")
    databases.order()
    return DRILLS[name].carry_out(lambda news: print(f"{time.monotonic() - started:4.0f} s  {news}", flush=True))
