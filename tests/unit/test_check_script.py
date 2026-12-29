"""The script that has Redis read a backup, run by a real shell. The Redis is a stand-in."""

import os
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest

# Knows what is in each folder, and works until somebody ends it. A folder without that cannot be read.
REDIS_SERVER = """#!/bin/sh
folder=$(echo "$*" | sed "s/.*--appenddirname \\([^ ]*\\).*/\\1/")
echo "$*" >>"$ROOT/started"
echo "1:S 01 Dec 2026 12:00:00.000 * Reading" >"$ROOT/run/redis/log"
if [ ! -e "$ROOT/data/$folder" ]; then
  echo "1:S 01 Dec 2026 12:00:00.000 # Bad file format in $folder" >>"$ROOT/run/redis/log"
  exit 1
fi
cp "$ROOT/data/$folder" "$ROOT/run/redis/contents"
while [ -e "$ROOT/run/redis/contents" ]; do sleep 0.01; done
"""
REDIS_CLI = """#!/bin/sh
[ "$1 $2 $3" = "-e -s $ROOT/run/redis/socket" ] || exit 2
[ -e "$ROOT/run/redis/contents" ] || exit 1
case "$4 $5" in
  "ping ") echo PONG ;;
  "info keyspace") grep -v checksum "$ROOT/run/redis/contents" ;;
  "debug digest") sed -n "s/checksum //p" "$ROOT/run/redis/contents" ;;
  "shutdown nosave") rm "$ROOT/run/redis/contents" ;;
esac
"""
# The script waits a second between two looks. The stand-in is faster.
SLEEP = """#!/bin/sh
exec /bin/sleep 0.01
"""


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    for name in ("bin", "data", "run/redis"):
        (tmp_path / name).mkdir(parents=True)
    for name, text in {"redis-server": REDIS_SERVER, "redis-cli": REDIS_CLI, "sleep": SLEEP}.items():
        (tmp_path / "bin" / name).write_text(text)
        (tmp_path / "bin" / name).chmod(0o755)
    return tmp_path


def run(folder: Path) -> tuple[int, str]:
    """How it ends, and its last words."""
    script = files("dbaas").joinpath("check.sh").read_text()
    script = script.replace("/run/redis", f"{folder}/run/redis").replace("/dev/termination-log", f"{folder}/words")
    environment = {"PATH": f"{folder / 'bin'}:{os.environ['PATH']}", "ROOT": str(folder)}
    command = ["/bin/sh", "-c", script]
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=20, check=False)
    assert result.stderr == ""
    return result.returncode, (folder / "words").read_text()


def test_the_keys_of_all_databases_are_counted_and_have_a_checksum(folder: Path) -> None:
    several = "# Keyspace\ndb0:keys=30,expires=4,avg_ttl=0\ndb3:keys=12,expires=0,avg_ttl=0\nchecksum abc\n"
    (folder / "data" / "by-itself").write_text(several)
    (folder / "data" / "with-the-log").write_text("# Keyspace\nchecksum 000\n")
    assert run(folder) == (0, "by-itself 42 abc\nwith-the-log 0 000\n")


def test_redis_deletes_nothing_by_itself_and_listens_to_nobody_else(folder: Path) -> None:
    for name in ("by-itself", "with-the-log"):
        (folder / "data" / name).write_text("checksum abc\n")
    run(folder)
    for started in (folder / "started").read_text().splitlines():
        # A replica waits until its primary says that a key is too old. This one has no primary.
        assert "--replicaof 127.0.0.1 1 " in started
        assert "--port 0 " in started


@pytest.mark.parametrize("missing", ["by-itself", "with-the-log"])
def test_why_redis_cannot_read_a_backup_is_the_last_thing_that_is_said(folder: Path, missing: str) -> None:
    (folder / "data" / ({"by-itself", "with-the-log"} - {missing}).pop()).write_text("checksum abc\n")
    code, words = run(folder)
    assert code == 1
    assert words.splitlines()[-1] == f"Bad file format in {missing}"
