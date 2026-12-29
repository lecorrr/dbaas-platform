"""Fetches what the first server of a restored Redis begins with: a base, and the log up to the wanted second.

It runs before Redis, whenever a pod of such a database starts, and finds nothing to do except the first time.
`src/dbaas/pod/redis.sh` then cuts the log at that second, and puts the files where Redis looks for them.
"""

import logging
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

from dbaas_archiver import layout
from dbaas_archiver.fetching import NothingThereError, Source, fetch_files
from dbaas_archiver.store import Store, StoreError

log = logging.getLogger("dbaas.restore")

# Kubernetes shows what stands in there to whoever asks why the pod does not start.
TERMINATION_LOG = Path("/dev/termination-log")


def is_needed(server: str, data: Path, platform: Path) -> bool:
    """The other servers copy from the first one. And once it is a database, it goes on with what it has."""
    there = (data / "appendonlydir", data / "restored", platform / "initialised")
    return server.endswith("-0") and not any(path.exists() for path in there)


def fetch(source: Source, archive: str, moment: datetime | None, data: Path) -> None:
    """Everything until the end of this second, and what was written soon after. Without a moment, all that there is.

    It can be killed anywhere. The files have their final place only when all of them are complete.
    """
    session = layout.leading_to(layout.sessions(source.names(archive)), moment)
    if session is None:
        raise NothingThereError(
            f"the second site has nothing of {archive}" + (f" for {moment:%Y-%m-%dT%H:%M:%SZ}" if moment else "")
        )
    log.info("%s: %s, and %d pieces of the log", session.name, session.base, len(session.pieces))
    unfinished = data / "restoring"
    if unfinished.exists():
        shutil.rmtree(unfinished)
    fetch_files(source, session, unfinished, moment)
    if moment:
        (unfinished / "until").write_text(f"{int(moment.timestamp())}\n")
    # Without this a power cut can leave the names, and empty files behind them.
    for path in (*unfinished.iterdir(), unfinished):
        _write_to_disk(path)
    unfinished.rename(data / "restored")
    _write_to_disk(data)


def _write_to_disk(path: Path) -> None:
    opened = os.open(path, os.O_RDONLY)
    try:
        os.fsync(opened)
    finally:
        os.close(opened)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    settings, data = os.environ, Path("/data")
    if not is_needed(settings["SERVER"], data, Path("/platform")):
        return
    moment = datetime.fromisoformat(settings["RESTORE_UNTIL"]) if "RESTORE_UNTIL" in settings else None
    # Whoever restores a day can bridge some seconds without the second site. After that Kubernetes starts this again.
    store = Store(settings["SECOND_SITE_URL"], settings["BUCKET"], Path("/second-site"), tries=5)
    try:
        fetch(store, settings["RESTORE_FROM"], moment, data)
    except (StoreError, NothingThereError, OSError) as error:
        TERMINATION_LOG.write_text(str(error))
        sys.exit(str(error))


if __name__ == "__main__":
    main()
