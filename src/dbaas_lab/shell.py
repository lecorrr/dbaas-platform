"""Runs other programs, waits for what they do, and keeps files. What fails raises, and says why."""

import os
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class LabError(Exception):
    """The lab cannot go on. The message is for the person at the keyboard."""


def run(
    command: Sequence[str],
    *,
    stdin: str | None = None,
    timeout_s: float = 60,
    secrets: Mapping[str, str] | None = None,
) -> str:
    """The secrets go into the environment. Everybody on this computer can read a command line."""
    environment = {**os.environ, **(secrets or {})}
    try:
        result = subprocess.run(
            command,
            input=stdin,
            timeout=timeout_s,
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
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


def keep(file: Path, text: str, mode: int = 0o600) -> None:
    """Writes a file completely or not at all. The power may go at any moment."""
    new = file.with_name(f"{file.name}.new")
    with new.open("w") as writing:
        new.chmod(mode)
        writing.write(text)
        writing.flush()
        os.fsync(writing.fileno())
    new.replace(file)


def wait_until(done: Callable[[], bool], what: str, timeout_s: float = 90, *, steady_s: float = 0) -> None:
    """With `steady_s` it has to stay so for that long."""
    deadline = time.monotonic() + timeout_s
    since, reason = None, "no"
    while (now := time.monotonic()) < deadline:
        try:
            if not done():
                since = None
            elif since is None:
                since = now
        except LabError as error:
            # Kubernetes is not there for a moment, or not all of it. The wait goes on, and says so in the end.
            since, reason = None, str(error)
        if since is not None and now - since >= steady_s:
            return
        time.sleep(0.5)
    raise LabError(f"after {timeout_s:.0f} s still not: {what} ({reason})")
