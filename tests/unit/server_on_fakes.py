"""One server of a Redis database: its scripts, run by a real shell, and stand-ins for the programs that they call."""

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from importlib.resources import files
from pathlib import Path

from unit.archiver.fakes import NOON

ADDRESSES = ("10.0.0.1", "10.0.0.2", "10.0.0.3")
FIRST, SECOND, THIRD = ADDRESSES
LATER = NOON + timedelta(seconds=5)

PRIMARY = "role:master\r\n"


def replica(link: str = "up", down_since: int | None = None, priority: int = 100, **persistence: int) -> str:
    """What it says about itself, as far as somebody looks at it."""
    fields: dict[str, object] = {"role": "slave", "master_link_status": link, "master_sync_in_progress": 0}
    if down_since is not None:
        fields["master_link_down_since_seconds"] = down_since
    fields |= {"slave_priority": priority, "aof_enabled": 1, "aof_rewrite_in_progress": 0, "aof_rewrite_scheduled": 0}
    return "".join(f"{name}:{value}\r\n" for name, value in (fields | persistence).items())


IN_SYNC = replica()
LOST_ITS_PRIMARY = replica("down", 4)
RESTARTED_WITHOUT_PRIMARY = replica("down", -1, priority=0)
# Its log is written here, until the first snapshot after a full copy is complete.
UNFINISHED = "appendonlydir/temp-appendonly.aof.incr"

# Answers from a folder. An address without a file there is a dead server. Some answers are for one look only: before
# the first sleep, after it, and so on. What somebody sets is written down.
REDIS_CLI = """#!/bin/sh
while [ "$1" != -h ]; do shift; done
case "$5 $6" in *" set") echo "$7 $8 $9" >>"$ANSWERS/settings"; echo OK; exit ;; esac
for file in "$ANSWERS/$2-$4-$5.$(cat "$ANSWERS/slept")" "$ANSWERS/$2-$4-$5"; do
  [ -e "$file" ] && exec cat "$file"
done
"""
# A script that waits would wait for ever. The sleep after the last look ends it, the way Kubernetes would.
SLEEP = """#!/bin/sh
slept=$(($(cat "$ANSWERS/slept") + 1))
echo "$slept" >"$ANSWERS/slept"
[ "$slept" -lt "$LOOKS" ] || kill -TERM $PPID
"""
# It has nothing to say about a log that is whole. The rest of its real answer does not matter here.
CHECK_AOF = """#!/bin/sh
read -r answer
echo "$* ($answer)" >>"$ANSWERS/checks"
[ $# -eq 1 ] && [ -s "$ANSWERS/complaint" ] || exit 0
cat "$ANSWERS/complaint"
exit 1
"""
SHOW_CONFIG = """#!/bin/sh
echo "== started with"
cat "$1"
"""


@dataclass
class Server:
    """One server of a Redis database, on a disk of its own."""

    root: Path
    name: str = "carts-0"
    addresses: tuple[str, ...] = ADDRESSES
    sentinels: dict[str, str] = field(default_factory=dict)
    redis: dict[str, str] = field(default_factory=dict)
    # What this Redis says about itself and its clients, each time that somebody looks.
    looks: list[tuple[str, str]] = field(default_factory=list)
    initialised: bool = True
    has_data: bool = True
    # Puts something on the disk before the start.
    prepare: Callable[[Path], None] = lambda _: None
    # What Sentinel wrote down before it was stopped.
    remembered: str = ""
    # What redis-check-aof says about a restored log.
    complaint: str = ""

    def run(self, script: str) -> str:
        for folder in ("platform", "secrets", "data", "run/redis", "bin", "answers"):
            (self.root / folder).mkdir(parents=True)
        for each in files("dbaas").joinpath("pod").iterdir():
            (self.root / "platform" / each.name).write_text(self._moved(each.read_text()))
        (self.root / "platform" / "redis.conf").write_text("appendonly yes\n")
        (self.root / "secrets" / "platform").write_text("of-the-platform")
        (self.root / "secrets" / "customer").write_text("of-the-customer")
        if self.initialised:
            (self.root / "platform" / "initialised").touch()
        if self.has_data:
            (self.root / "data" / "appendonlydir").mkdir()
        self.prepare(self.root / "data")
        if self.remembered:
            (self.root / "data" / "sentinel.conf").write_text(self.remembered)
        for address, primary in self.sentinels.items():
            (self.root / "answers" / f"{address}-26379-sentinel").write_text(f"{primary}\r\n6379\r\n")
        for address, info in self.redis.items():
            (self.root / "answers" / f"{address}-6379-info").write_text(info)
            (self.root / "answers" / f"{address}-6379-ping").write_text("PONG\r\n")
        for number, (info, clients) in enumerate(self.looks):
            (self.root / "answers" / f"127.0.0.1-6379-info.{number}").write_text(info)
            (self.root / "answers" / f"127.0.0.1-6379-client.{number}").write_text(clients)
        (self.root / "answers" / "127.0.0.1-6379-shutdown").write_text("(Redis stops)\r\n")
        (self.root / "answers" / "slept").write_text("0")
        (self.root / "answers" / "complaint").write_text(self.complaint)
        programs = {
            "redis-check-aof": CHECK_AOF,
            "redis-cli": REDIS_CLI,
            "redis-sentinel": SHOW_CONFIG,
            "redis-server": SHOW_CONFIG,
            "sleep": SLEEP,
        }
        for name, text in programs.items():
            program = self.root / "bin" / name
            program.write_text(text)
            program.chmod(0o755)
        environment = {
            "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
            "ANSWERS": str(self.root / "answers"),
            "LOOKS": str(len(self.looks)),
            "SERVER": self.name,
            "SERVERS": " ".join(self.addresses),
        }
        command = ["/bin/sh", str(self.root / "platform" / script)]
        result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=20, check=False)
        self.code = result.returncode
        self.settings, self.checks = self._written("settings"), self._written("checks")
        self.last_words = self._written("last-words")
        return result.stdout

    def _written(self, name: str) -> list[str]:
        file = self.root / "answers" / name
        return file.read_text().replace(str(self.root), "").splitlines() if file.exists() else []

    def _moved(self, script: str) -> str:
        for folder in ("/platform/", "/secrets/", "/data/", "/run/redis/"):
            script = script.replace(folder, f"{self.root}{folder}")
        return script.replace("/dev/termination-log", f"{self.root}/answers/last-words")


def all_name(primary: str) -> dict[str, str]:
    return dict.fromkeys(ADDRESSES, primary)
