import asyncio
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from unit.archiver.fakes import NOON, Pod

from dbaas import reports
from dbaas.core.archive import Range
from dbaas.core.redis_log import Report
from dbaas_archiver.worker import Worker


def ask(answer: Callable[[httpx.Request], httpx.Response]) -> Report | None:
    async def one_question() -> Report | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            return await reports.ask(http, "carts-0.shop.svc:8080")

    return asyncio.run(one_question())


def test_the_platform_reads_what_an_archiver_writes(tmp_path: Path) -> None:
    """They are two programs, and no type checker looks at both ends."""
    pod = Pod(tmp_path)
    pod.round()
    pod.round()
    first, last = NOON + timedelta(seconds=5), NOON + timedelta(seconds=7)

    def answer(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://carts-0.shop.svc:8080/"
        return httpx.Response(200, content=Worker(pod.archiver).report())

    assert ask(answer) == Report((Range(first, last, bases=(first,)),), "")
    pod.close()


def _nobody_there(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("", request=request)


@pytest.mark.parametrize("answer", [_nobody_there, lambda _: httpx.Response(503)], ids=["away", "stuck"])
def test_an_archiver_that_does_not_say_is_no_error(answer: Callable[[httpx.Request], httpx.Response]) -> None:
    assert ask(answer) is None
