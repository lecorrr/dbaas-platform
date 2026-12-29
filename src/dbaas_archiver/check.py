"""Fetches a base, and what has to lead to the same data: the base before it, and the log from there on.

`src/dbaas/check.sh` then has Redis read both.
"""

import logging
import os
import sys
from dataclasses import replace
from pathlib import Path

from dbaas_archiver import layout
from dbaas_archiver.fetching import LOG, NothingThereError, Source, fetch_files
from dbaas_archiver.layout import Session
from dbaas_archiver.store import Store, StoreError


def fetch(source: Source, archive: str, session: str, data: Path) -> None:
    there = {each.name: each for each in layout.sessions(source.names(archive))}
    if session not in there:
        raise NothingThereError(f"the second site has no base of {session}")
    notes = fetch_files(source, _without_log(there[session]), data / "by-itself")
    former, size = notes.get("follows", ""), int(notes.get("follows-bytes", 0))
    before = layout.up_to(there[former], size) if former in there else None
    if before is None:
        raise NothingThereError(f"the second site has no log up to the base of {session}")
    fetch_files(source, before, data / "with-the-log")
    os.truncate(data / "with-the-log" / LOG, size)


def _without_log(session: Session) -> Session:
    return replace(session, pieces=())


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    settings = os.environ
    store = Store(settings["SECOND_SITE_URL"], settings["BUCKET"], Path("/second-site"), tries=5)
    try:
        fetch(store, settings["ARCHIVE"], settings["SESSION"], Path("/data"))
    except (StoreError, NothingThereError, OSError) as error:
        # Customers read this, too.
        sys.exit(str(error))


if __name__ == "__main__":
    main()
