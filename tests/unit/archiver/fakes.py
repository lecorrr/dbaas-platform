"""A Redis that only writes files, and a second site that only keeps them."""

from datetime import UTC, datetime

NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)
ARCHIVE, SERVER = "carts-0a1b2c3d", "carts-1"


def snapshot(created: datetime, writes: int) -> bytes:
    """It begins like one of Redis 8.12."""
    second = int(created.timestamp()).to_bytes(4, "little")
    return b"REDIS0017\xfa\x09redis-ver\x068.12.2\xfa\x0aredis-bits\xc0@\xfa\x05ctime\xc2" + second + b"\n%d" % writes
