import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from dbaas_lab import measurements
from dbaas_lab.drills import DRILLS
from dbaas_lab.measurements import FILE, README, filled, table_of_faults, table_of_losses
from dbaas_lab.shell import LabError
from dbaas_lab.verdict import Restored, Verdict

EMPTY = "A.\n<!-- faults -->\n<!-- end -->\nB.\n<!-- losses -->\n<!-- end -->\nC.\n"


def broke(postgresql_s: float, redis_s: float, *, lost: int = 0) -> dict[str, Any]:
    """What one drill has shown in which something breaks."""

    def verdict(seconds: float) -> dict[str, Any]:
        return asdict(Verdict(seconds, confirmed=1000, confirmed_lost=lost, ok=1000, ok_lost=lost))

    return {"postgresql": verdict(postgresql_s), "redis": verdict(redis_s)}


def came_back(*, after_s: float, missing_s: float) -> dict[str, Any]:
    """And one in which something is lost."""
    each = asdict(Restored(after_s, confirmed=1000, confirmed_lost=1, missing_s=missing_s, may_miss_s=70))
    return {"postgresql": each, "redis": each | {"back_after_s": 20.4, "missing_s": 0.0}}


MEASURED = {
    "date": "2026-12-28",
    "computer": "24 threads and 30 GiB of memory",
    "runs": {
        "primary-dies": [broke(5.32, 8.2), broke(17.04, 7.5)],
        "blackout": [broke(38.5, 38.4), broke(37, 36, lost=2)],
        "all-servers-lost": [came_back(after_s=189.7, missing_s=41.2), came_back(after_s=171.0, missing_s=57.6)],
    },
}
WHERE = "The longest of 2 runs each, measured on 2026-12-28 with 24 threads and 30 GiB of memory."


def test_the_table_of_faults_shows_the_longest_time_and_the_sum_of_what_is_lost() -> None:
    lines = table_of_faults(MEASURED).splitlines()
    assert lines[2] == "| `primary-dies` | The main process of both primaries is killed | 17.0 s | 8.2 s | 0 of 4,000 |"
    assert lines[3].endswith("| 38.5 s | 38.4 s | 4 of 4,000 |")
    assert lines[4:] == ["", WHERE]


def test_the_table_of_losses_shows_the_longest_restore_and_the_most_that_was_missing() -> None:
    lines = table_of_losses(MEASURED).splitlines()
    text = DRILLS["all-servers-lost"].text
    assert lines[2] == f"| `all-servers-lost` | {text} | 190 s | 20 s | the last 58 s | nothing |"
    assert lines[3:] == ["", WHERE]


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
    page.write_text(EMPTY)
    monkeypatch.setattr(measurements, "DRILLS", {"primary-dies": DRILLS["primary-dies"]})
    monkeypatch.setattr(measurements, "drill", drill)
    monkeypatch.setattr(measurements, "run", lambda _: str(30 * 1024**3))
    monkeypatch.setattr(measurements, "README", page)
    monkeypatch.setattr(measurements, "FILE", tmp_path / "measurements.json")
    measurements.measure(2)
    assert "nobody could write for 1.0 s" in said[1]
    assert "| 2.0 s | 2.0 s | 0 of 4,000 |" in page.read_text()
    assert filled(page.read_text(), json.loads(measurements.FILE.read_text())) == page.read_text()


def test_new_tables_take_the_place_of_the_old_ones() -> None:
    page = EMPTY.replace("<!-- end -->", "old\ntable\n<!-- end -->")
    new = filled(page, MEASURED)
    faults, losses = table_of_faults(MEASURED), table_of_losses(MEASURED)
    assert new == f"A.\n<!-- faults -->\n{faults}<!-- end -->\nB.\n<!-- losses -->\n{losses}<!-- end -->\nC.\n"
    assert filled(new, MEASURED) == new


@pytest.mark.parametrize("name", ["faults", "losses"])
def test_a_page_without_a_place_for_a_table(name: str) -> None:
    with pytest.raises(LabError, match=f"one place for the table: <!-- {name} -->"):
        filled(EMPTY.replace(f"<!-- {name} -->", ""), MEASURED)


def test_the_readme_shows_what_was_measured() -> None:
    page = README.read_text()
    assert filled(page, json.loads(FILE.read_text())) == page
