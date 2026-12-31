"""What the drills have measured: one file with every run, and the tables in the README that are made from it."""

import json
import os
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import version
from typing import Any

from dbaas_lab.drills import DRILLS, drill
from dbaas_lab.faults import FAULTS
from dbaas_lab.losses import LOSSES
from dbaas_lab.servers import STATE
from dbaas_lab.shell import ROOT, LabError, keep, run
from dbaas_lab.verdict import in_words

FILE = ROOT / "measurements.json"
README = ROOT / "README.md"
UNFINISHED = STATE / "measurements.json"
_END = "<!-- end -->"
_ENGINES = ("postgresql", "redis")


def measure(times: int) -> None:
    """All drills, several times. The computer should have nothing else to do meanwhile.

    That takes more than an hour. If something interrupts it, the same command goes on after the last finished drill.
    """
    memory_gib = int(run(["docker", "info", "--format", "{{.MemTotal}}"])) / 1024**3
    computer = f"{os.process_cpu_count()} threads and {memory_gib:.0f} GiB of memory"
    same = {"version": version("dbaas-platform"), "computer": computer, "times": times}
    runs = _finished_before(same)
    for name in DRILLS:
        while len(runs[name]) < times:
            runs[name].append(_as_json(name))
            keep(UNFINISHED, json.dumps(same | {"runs": runs}))
    measured = {"date": datetime.now(UTC).date().isoformat(), "computer": computer, "runs": runs}
    FILE.write_text(json.dumps(measured, indent=2) + "\n")
    README.write_text(filled(README.read_text(), measured))
    UNFINISHED.unlink()


def _finished_before(same: Mapping[str, Any]) -> dict[str, list[Any]]:
    """What is left of an interrupted measurement. It counts if that was of the same version on the same computer."""
    before = json.loads(UNFINISHED.read_text()) if UNFINISHED.exists() else {}
    runs: dict[str, list[Any]] = {name: [] for name in DRILLS} | before.pop("runs", {})
    if before != same:
        return {name: [] for name in DRILLS}
    print(f"goes on after {sum(map(len, runs.values()))} finished drills, which are in {UNFINISHED}\n", flush=True)
    return runs


def _as_json(name: str) -> dict[str, Any]:
    results = drill(name)
    print(f"{in_words(results)}\n", flush=True)
    return {engine: asdict(verdict) for engine, verdict in results.items()}


def filled(page: str, measured: Mapping[str, Any]) -> str:
    """The page with the tables of these measurements in it."""
    for name, table in (("faults", table_of_faults(measured)), ("losses", table_of_losses(measured))):
        before, begins, rest = page.partition(f"<!-- {name} -->\n")
        _, ends, after = rest.partition(_END)
        if not ends:
            raise LabError(f"the page needs one place for the table: <!-- {name} --> and below it {_END}")
        page = before + begins + table + ends + after
    return page


def table_of_faults(measured: Mapping[str, Any]) -> str:
    rows = []
    for name, runs in _runs_of(FAULTS, measured).items():
        verdicts = [verdict for each in runs for verdict in each.values()]
        lost, confirmed = (sum(each[what] for each in verdicts) for what in ("confirmed_lost", "confirmed"))
        seconds = [f"{_longest(runs, engine, 'nobody_could_write_s'):.1f} s" for engine in _ENGINES]
        rows.append([f"`{name}`", FAULTS[name].text, *seconds, f"{lost} of {confirmed:,}"])
    head = ["Drill", "What happens", "Nobody could write: PostgreSQL", "Redis", "Confirmed writes lost"]
    return _table(head, rows, measured)


def table_of_losses(measured: Mapping[str, Any]) -> str:
    rows = []
    for name, runs in _runs_of(LOSSES, measured).items():
        back = [f"{_longest(runs, engine, 'back_after_s'):.0f} s" for engine in _ENGINES]
        missing = [_longest(runs, engine, "missing_s") for engine in _ENGINES]
        last = [f"the last {seconds:.0f} s" if seconds else "nothing" for seconds in missing]
        rows.append([f"`{name}`", LOSSES[name].text, *back, *last])
    head = ["Drill", "What happens", "Back after: PostgreSQL", "Redis", "Missing: PostgreSQL", "Redis"]
    return _table(head, rows, measured)


def _runs_of(drills: Collection[str], measured: Mapping[str, Any]) -> dict[str, Any]:
    return {name: runs for name, runs in measured["runs"].items() if name in drills}


def _longest(runs: Sequence[Mapping[str, Any]], engine: str, what: str) -> float:
    values: list[float] = [each[engine][what] for each in runs]
    return max(values)


def _table(head: Sequence[str], rows: Sequence[Sequence[str]], measured: Mapping[str, Any]) -> str:
    if not rows:
        return ""
    times = max(len(runs) for runs in measured["runs"].values())
    lines = [f"| {' | '.join(row)} |" for row in (head, ["---"] * len(head), *rows)]
    where = f"The longest of {times} runs each, measured on {measured['date']} with {measured['computer']}."
    return "\n".join([*lines, "", where, ""])
