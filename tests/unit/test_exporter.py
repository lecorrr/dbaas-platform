import asyncio

import httpx
import pytest

from dbaas import exporter

# As CloudNativePG 1.30 writes it. The second replica has just connected and receives nothing yet.
METRICS = """\
# TYPE cnpg_pg_replication_streaming_replicas gauge
cnpg_pg_replication_streaming_replicas 3
# TYPE cnpg_pg_stat_replication_flush_diff_bytes gauge
cnpg_pg_stat_replication_flush_diff_bytes{application_name="orders-1",client_addr="10.42.0.19/32",client_port="33240",usename="streaming_replica"} 1.6777216e+07
cnpg_pg_stat_replication_flush_diff_bytes{application_name="orders-3",client_addr="10.42.2.35/32",client_port="47074",usename="streaming_replica"} NaN
cnpg_pg_stat_replication_flush_diff_bytes{application_name="orders-4",client_addr="10.42.2.36/32",client_port="47076",usename="streaming_replica"} 0
cnpg_pg_stat_replication_write_diff_bytes{application_name="orders-5",client_addr="10.42.2.37/32",client_port="47078",usename="streaming_replica"} 0
# TYPE cnpg_last_error gauge
cnpg_last_error 0
"""  # noqa: E501
# When the customer's programs hold every connection that PostgreSQL has for them and for whoever counts.
CANNOT_ASK = """\
cnpg_collector_up{cluster="orders"} 0
cnpg_last_error 1
"""


def ask(answer: httpx.Response | httpx.HTTPError) -> tuple[set[str] | None, list[str]]:
    asked = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if isinstance(answer, httpx.HTTPError):
            raise answer
        return answer

    async def one_question() -> set[str] | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            return await exporter.followers(http, "10.42.3.13")

    return asyncio.run(one_question()), asked


def test_the_primary_names_the_servers_that_receive_its_log() -> None:
    followers, asked = ask(httpx.Response(200, text=METRICS))
    assert followers == {"orders-1", "orders-4"}
    assert asked == ["http://10.42.3.13:9187/metrics"]


def test_a_primary_that_nobody_follows_says_so() -> None:
    assert ask(httpx.Response(200, text="cnpg_last_error 0\n"))[0] == set()


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ConnectTimeout("nobody there"),
        httpx.ReadTimeout("silence"),
        httpx.Response(500),
        httpx.Response(200, text=CANNOT_ASK),
    ],
    ids=["nobody there", "silence", "an error", "no connection left"],
)
def test_no_answer_is_not_the_same_as_no_followers(answer: httpx.Response | httpx.HTTPError) -> None:
    assert ask(answer)[0] is None
