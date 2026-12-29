import asyncio
import socket
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from dbaas import marks
from dbaas.marks import Access, NoAnswerError


@pytest.mark.parametrize("ask", [marks.look, marks.leave])
def test_nobody_waits_for_ever_for_a_postgresql_that_hangs(
    ask: Callable[[Access], Coroutine[Any, Any, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(marks, "_PATIENCE_SECONDS", 0.2)
    # The kernel takes the connection, and nobody ever reads from it.
    with socket.create_server(("127.0.0.1", 0)) as server:
        monkeypatch.setenv("PGPORT", str(server.getsockname()[1]))
        with pytest.raises(NoAnswerError, match=r"127\.0\.0\.1: TimeoutError"):
            asyncio.run(ask(Access("127.0.0.1", "ours")))


def test_one_that_is_away_is_no_bug(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        monkeypatch.setenv("PGPORT", str(server.getsockname()[1]))
    with pytest.raises(NoAnswerError, match="refused"):
        asyncio.run(marks.look(Access("127.0.0.1", "ours")))


def test_the_password_is_in_no_log() -> None:
    assert "ours" not in str(Access("orders-rw.shop.svc", "ours"))
