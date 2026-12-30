import asyncio
import socket
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from dbaas import contents, marks
from dbaas.connection import Access, NoAnswerError

type Ask = Callable[[Access], Coroutine[Any, Any, object]]


@pytest.mark.parametrize("ask", [marks.look, marks.leave, marks.files, marks.order_checkpoint, contents.read])
def test_nobody_waits_for_ever_for_a_postgresql_that_hangs(ask: Ask, monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (marks, contents):
        monkeypatch.setattr(module, "_PATIENCE_SECONDS", 0.2)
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
