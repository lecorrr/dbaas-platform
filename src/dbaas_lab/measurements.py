"""What the drills have measured: one file with every run, and the table in the README that is made from it."""

import json
import os
import re
from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from dbaas_lab.drills import DRILLS, drill
from dbaas_lab.shell import ROOT, LabError, run
from dbaas_lab.verdict import in_words

FILE = ROOT / "measurements.json"
README = ROOT / "README.md"
_TABLE = re.compile(r"(<!-- measured -->\n).*?(<!-- end -->)", re.DOTALL)


def measure(times: int) -> None:
    """All drills, several times. The computer should have nothing else to do meanwhile."""
    runs = {name: [_as_json(name) for _ in range(times)] for name in DRILLS}
    memory_gib = int(run(["docker", "info", "--format", "{{.MemTotal}}"])) / 1024**3
    measured = {
        "date": datetime.now(UTC).date().isoformat(),
        "computer": f"{os.process_cpu_count()} threads and {memory_gib:.0f} GiB of memory",
        "runs": runs,
    }
    FILE.write_text(json.dumps(measured, indent=2) + "\n")
    README.write_text(filled(README.read_text(), measured))


def _as_json(name: str) -> dict[str, Any]:
    results = drill(name)
    print(f"{in_words(results)}\n", flush=True)
    return {engine: asdict(verdict) for engine, verdict in results.items()}


def filled(page: str, measured: Mapping[str, Any]) -> str:
    """The page with the table of these measurements in it."""
    new, count = _TABLE.subn(lambda match: f"{match[1]}{table(measured)}{match[2]}", page)
    if count != 1:
        raise LabError("the page needs one place for the table: <!-- measured --> and below it <!-- end -->")
    return new


def table(measured: Mapping[str, Any]) -> str:
    lines = [
        "| Drill | What happens | Nobody could write: PostgreSQL | Redis | Confirmed writes lost |",
        "| --- | --- | --- | --- | --- |",
    ]
    for name, runs in measured["runs"].items():
        verdicts = [verdict for each in runs for verdict in each.values()]
        lost, confirmed = (sum(each[what] for each in verdicts) for what in ("confirmed_lost", "confirmed"))
        cells = [
            f"`{name}`",
            DRILLS[name].text,
            *(
                f"{max(each[engine]['nobody_could_write_s'] for each in runs):.1f} s"
                for engine in ("postgresql", "redis")
            ),
            f"{lost} of {confirmed:,}",
        ]
        lines.append(f"| {' | '.join(cells)} |")
    times = max(len(runs) for runs in measured["runs"].values())
    lines += [
        "",
        f"The longest of {times} runs each, measured on {measured['date']} with {measured['computer']}.",
        "",
    ]
    return "\n".join(lines)
