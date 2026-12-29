import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from unit.archiver.fakes import NOON, snapshot

from dbaas_archiver.aof import Files, Log, MissedError, NoFilesError, created, find, open_all

# Of a Redis 8.12.2, while it was rewriting its log.
MANIFEST = """\
file appendonly.aof.6.base.rdb seq 6 type b
file appendonly.aof.4.incr.aof seq 4 type h startoffset 0 endoffset 1947043
file appendonly.aof.6.incr.aof seq 6 type i startoffset 1947044
file appendonly.aof.7.incr.aof seq 7 type i startoffset 1950000
"""


def files_with(folder: Path, contents: dict[int, bytes]) -> Files:
    for number, content in contents.items():
        (folder / f"{number}.aof").write_bytes(content)
    return Files(folder, "base", {number: f"{number}.aof" for number in contents})


def log_of(files: Files) -> Log:
    return Log(files, open_all(files.folder, files.log.values()))


def test_the_manifest_names_the_base_and_the_log(tmp_path: Path) -> None:
    (tmp_path / "appendonly.aof.manifest").write_text(MANIFEST)
    log = {6: "appendonly.aof.6.incr.aof", 7: "appendonly.aof.7.incr.aof"}
    assert find(tmp_path) == Files(tmp_path, "appendonly.aof.6.base.rdb", log)


def test_the_log_is_in_the_order_of_its_numbers(tmp_path: Path) -> None:
    lines = MANIFEST.splitlines()
    (tmp_path / "appendonly.aof.manifest").write_text("# written by Redis\n\n" + "\n".join(reversed(lines)))
    assert list(find(tmp_path).log) == [6, 7]


def test_a_manifest_that_says_something_else_is_not_guessed_at(tmp_path: Path) -> None:
    (tmp_path / "appendonly.aof.manifest").write_text(MANIFEST.replace("type b", "type b compressed"))
    with pytest.raises(ValueError, match="argument 2 is shorter"):
        find(tmp_path)


@pytest.mark.parametrize("missing", ["type b", "type i"])
def test_without_a_base_or_a_log_there_is_nothing_to_send(tmp_path: Path, missing: str) -> None:
    lines = [line for line in MANIFEST.splitlines() if missing not in line]
    (tmp_path / "appendonly.aof.manifest").write_text("\n".join(lines))
    with pytest.raises(NoFilesError, match=r"^there is no base yet, or no log$"):
        find(tmp_path)


def test_a_redis_that_has_not_started_yet_has_no_files(tmp_path: Path) -> None:
    with pytest.raises(NoFilesError, match=r"there is no appendonly\.aof\.manifest"):
        find(tmp_path)


def test_a_snapshot_says_when_it_was_made(tmp_path: Path) -> None:
    (tmp_path / "base.rdb").write_bytes(snapshot(NOON, writes=3))
    with (tmp_path / "base.rdb").open("rb") as base:
        base.seek(9)
        assert created(base) == NOON


def test_the_time_of_a_snapshot_may_contain_the_byte_of_a_new_line(tmp_path: Path) -> None:
    moment = datetime.fromtimestamp(0x6A0A0A0A, UTC)
    (tmp_path / "base.rdb").write_bytes(snapshot(moment, writes=3))
    with (tmp_path / "base.rdb").open("rb") as base:
        assert created(base) == moment


def test_another_file_is_not_taken_for_a_snapshot(tmp_path: Path) -> None:
    (tmp_path / "base.rdb").write_bytes(b"*1\r\n$4\r\nPING\r\n")
    with (tmp_path / "base.rdb").open("rb") as base, pytest.raises(ValueError, match="does not say when it was made"):
        created(base)


def test_all_files_are_opened_or_none(tmp_path: Path) -> None:
    (tmp_path / "there").write_bytes(b"")
    with pytest.raises(NoFilesError, match=re.escape(f"{tmp_path}/missing is gone")):
        open_all(tmp_path, ["there", "missing"])


def test_the_log_is_one_stream_over_its_files(tmp_path: Path) -> None:
    log = log_of(files_with(tmp_path, {3: b"abc", 4: b"de", 5: b"f"}))
    assert [log.read(4), log.read(4), log.read(4)] == [b"abcd", b"ef", b""]
    log.close()


def test_what_redis_adds_is_read_the_next_time(tmp_path: Path) -> None:
    log = log_of(files_with(tmp_path, {3: b"abc"}))
    assert log.read(9) == b"abc"
    files = files_with(tmp_path, {3: b"abcd", 4: b"e"})
    log.follow(files)
    log.follow(files)
    assert log.read(9) == b"de"
    assert log.read(9) == b""
    log.close()


def test_a_deleted_file_is_read_to_its_end(tmp_path: Path) -> None:
    log = log_of(files_with(tmp_path, {3: b"abc", 4: b"de"}))
    (tmp_path / "3.aof").unlink()
    assert log.held_bytes == 3
    assert log.read(9) == b"abcde"
    assert log.held_bytes == 0
    log.close()


def test_a_file_that_nobody_has_read_is_noticed(tmp_path: Path) -> None:
    log = log_of(files_with(tmp_path, {3: b"abc"}))
    with pytest.raises(MissedError, match="file 4 of the log has come and gone"):
        log.follow(files_with(tmp_path, {5: b"f"}))
    log.close()


@pytest.mark.parametrize("already_read", [0, 2, 4, 9])
def test_it_knows_where_each_file_begins(tmp_path: Path, already_read: int) -> None:
    log = log_of(files_with(tmp_path, {3: b"abc", 4: b"de", 5: b"f"}))
    for _ in range(already_read):
        log.read(1)
    assert [log.position(number) for number in (3, 4, 5)] == [0, 3, 5]
    log.close()
