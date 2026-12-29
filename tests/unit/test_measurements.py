import json
from pathlib import Path
from typing import Any

import pytest

from dbaas_lab import measurements
from dbaas_lab.drills import DRILLS
from dbaas_lab.measurements import FILE, README, filled, table
from dbaas_lab.shell import LabError
from dbaas_lab.verdict import Verdict


def run(postgresql_s: float, redis_s: float, *, lost: int = 0) -> dict[str, Any]:
    """What one drill has shown."""

    def verdict(seconds: float) -> dict[str, Any]:
        return {"nobody_could_write_s": seconds, "confirmed": 1000, "confirmed_lost": lost, "ok": 1000, "ok_lost": lost}

    return {"postgresql": verdict(postgresql_s), "redis": verdict(redis_s)}


MEASURED = {
    "date": "2026-12-28",
    "computer": "24 threads and 30 GiB of memory",
    "runs": {"primary-dies": [run(5.32, 8.2), run(17.04, 7.5)], "blackout": [run(38.5, 38.4), run(37, 36, lost=2)]},
}


def test_the_table_shows_the_longest_time_and_the_sum_of_what_is_lost() -> None:
    lines = table(MEASURED).splitlines()
    assert lines[2] == "| `primary-dies` | The main process of both primaries is killed | 17.0 s | 8.2 s | 0 of 4,000 |"
    assert lines[3].endswith("| 38.5 s | 38.4 s | 4 of 4,000 |")
    assert "The longest of 2 runs each, measured on 2026-12-28 with 24 threads and 30 GiB of memory." in lines


def test_whoever_measures_sees_each_result_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """All of them take most of an hour, and the power may go before the end."""
    said: list[str] = []

    def drill(_: str) -> dict[str, Verdict]:
        said.append(capsys.readouterr().out)
        shown = Verdict(len(said), confirmed=1000, confirmed_lost=0, ok=1000, ok_lost=0)
        return {"postgresql": shown, "redis": shown}

    page = tmp_path / "README.md"
    page.write_text("<!-- measured -->\n<!-- end -->\n")
    monkeypatch.setattr(measurements, "DRILLS", {"primary-dies": DRILLS["primary-dies"]})
    monkeypatch.setattr(measurements, "drill", drill)
    monkeypatch.setattr(measurements, "run", lambda _: str(30 * 1024**3))
    monkeypatch.setattr(measurements, "README", page)
    monkeypatch.setattr(measurements, "FILE", tmp_path / "measurements.json")
    measurements.measure(2)
    assert "nobody could write for 1.0 s" in said[1]
    assert "| 2.0 s | 2.0 s | 0 of 4,000 |" in page.read_text()
    assert filled(page.read_text(), json.loads(measurements.FILE.read_text())) == page.read_text()


def test_a_new_table_takes_the_place_of_the_old_one() -> None:
    page = "Before.\n<!-- measured -->\nold\ntable\n<!-- end -->\nAfter.\n"
    new = filled(page, MEASURED)
    assert new == f"Before.\n<!-- measured -->\n{table(MEASURED)}<!-- end -->\nAfter.\n"
    assert filled(new, MEASURED) == new


def test_a_page_without_a_place_for_the_table() -> None:
    with pytest.raises(LabError, match="one place for the table"):
        filled("No place here.\n", MEASURED)


def test_the_readme_shows_what_was_measured() -> None:
    page = README.read_text()
    assert filled(page, json.loads(FILE.read_text())) == page
