"""Runs other programs. One that fails raises, and the message carries what it said."""

import subprocess
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class LabError(Exception):
    """The lab cannot go on. The message is for the person at the keyboard."""


def run(command: Sequence[str], *, stdin: str | None = None, timeout_s: float = 60) -> str:
    try:
        result = subprocess.run(
            command, input=stdin, timeout=timeout_s, cwd=ROOT, capture_output=True, text=True, check=False
        )
    except FileNotFoundError as error:
        raise LabError(f"'{command[0]}' is not installed") from error
    except subprocess.TimeoutExpired as error:
        raise LabError(f"no answer within {timeout_s:.0f} s from: {' '.join(command)}") from error
    if result.returncode != 0:
        said = (result.stderr.strip() or result.stdout.strip())[-1500:]
        raise LabError(f"exit code {result.returncode} from: {' '.join(command)}\n{said}")
    return result.stdout


def pipe(source: Sequence[str], target: Sequence[str], *, timeout_s: float) -> None:
    """What the first program prints goes into the second, without a stop on the disk."""
    with subprocess.Popen(source, stdout=subprocess.PIPE, cwd=ROOT) as sender:
        try:
            result = subprocess.run(
                target, stdin=sender.stdout, timeout=timeout_s, capture_output=True, text=True, check=False
            )
        except subprocess.TimeoutExpired as error:
            sender.kill()
            raise LabError(f"no answer within {timeout_s:.0f} s from: {' '.join(target)}") from error
    if result.returncode != 0 or sender.returncode != 0:
        raise LabError(f"{' '.join(source)} | {' '.join(target)}: {result.stderr.strip()[-1500:]}")
