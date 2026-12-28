import asyncio

import pytest

from dbaas import sentinel


async def ask(answer: bytes, monkeypatch: pytest.MonkeyPatch) -> tuple[str | None, bytes]:
    heard = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        heard.append(await reader.readline() + await reader.readline())
        writer.write(answer)
        await writer.drain()
        await reader.read()
        writer.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        monkeypatch.setattr(sentinel, "SENTINEL_PORT", server.sockets[0].getsockname()[1])
        monkeypatch.setattr(sentinel, "_TIMEOUT_SECONDS", 0.2)
        return await sentinel.named_primary("127.0.0.1", "carts", "secret"), heard[0]


def test_a_sentinel_names_the_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = b"+OK\r\n*2\r\n$9\r\n10.43.0.1\r\n$4\r\n6379\r\n"
    primary, heard = asyncio.run(ask(answer, monkeypatch))
    assert primary == "10.43.0.1"
    assert heard == b"AUTH platform secret\r\nSENTINEL GET-MASTER-ADDR-BY-NAME carts\r\n"


@pytest.mark.parametrize(
    "answer",
    [
        b"",
        b"+OK\r\n*-1\r\n",
        b"-WRONGPASS invalid password\r\n-NOAUTH Authentication required.\r\n",
        b"-WRONGPASS invalid\r\n*2\r\n$9\r\n10.43.0.1\r\n",
    ],
)
def test_anything_else_is_a_vote_that_is_missing(answer: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    assert asyncio.run(ask(answer, monkeypatch))[0] is None


def test_a_dead_sentinel_is_a_vote_that_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sentinel, "SENTINEL_PORT", 1)
    assert asyncio.run(sentinel.named_primary("127.0.0.1", "carts", "secret")) is None
