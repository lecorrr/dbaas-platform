"""Asks the Redis beside it, in the same pod."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry


@dataclass(frozen=True)
class State:
    # Another one after every start, and whenever it has become the primary.
    run: str
    is_primary: bool
    # How many seconds ago the best replica said last that it follows. None if there is no replica.
    lag_seconds: int | None
    # Whether its files surely have all that is in its memory. After a full copy from a primary they are those from
    # before it, until the first rewrite has ended, and INFO does not tell that rewrite from any other.
    has_files: bool
    # Not when the disk is full or broken. The last writes that it has confirmed can be only in its memory then.
    can_write: bool


class Server:
    def __init__(self, password: str, port: int = 6379) -> None:
        self._redis = redis.Redis(
            host="127.0.0.1",
            port=port,
            username="platform",
            password=password,
            socket_timeout=2,
            socket_connect_timeout=2,
            # The next round asks again. When Redis has ended, nobody has the time to wait.
            retry=Retry(NoBackoff(), 0),
        )

    def look(self) -> State | None:
        """None when it does not answer, or is still reading its files."""
        try:
            return state_in(self._redis.info("server", "replication", "persistence"))
        except redis.RedisError:
            return None

    def rewrite_log(self) -> None:
        """Begins with it. If there is no memory for it, or one is going on, Redis says so in its own log."""
        try:
            self._redis.bgrewriteaof()
        except redis.RedisError:
            return


def state_in(info: Mapping[str, Any]) -> State | None:
    if info["loading"]:
        return None
    replicas = [info[f"slave{number}"] for number in range(info["connected_slaves"])]
    return State(
        run=f"{info['run_id']}/{info['master_replid2']}",
        is_primary=info["role"] == "master",
        lag_seconds=min((each["lag"] for each in replicas if each["state"] == "online"), default=None),
        has_files=info["aof_enabled"] == 1 and not (info["aof_rewrite_in_progress"] or info["aof_rewrite_scheduled"]),
        can_write=info["aof_last_write_status"] == "ok",
    )
