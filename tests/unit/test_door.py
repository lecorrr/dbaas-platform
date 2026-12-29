import asyncio

import pytest
from unit.fake_kubernetes import FakeKubernetes

from dbaas.door import SLICE, Door, NoAnswerError


class SecondSite:
    """A store that answers or not, and the way to it."""

    def __init__(self) -> None:
        self.kubernetes = FakeKubernetes()
        self.kubernetes.add_door("10.79.0.20", 8443)
        self.answers = True
        self.now = 1000.0
        self.door = self.new_door()

    def new_door(self) -> Door:
        async def ask(url: str) -> None:
            assert url == "https://10.79.0.20:8443"
            if not self.answers:
                raise NoAnswerError("nothing")

        return Door(self.kubernetes.api(), ask, lambda: self.now)

    def is_open_after(self, seconds: int) -> bool:
        """The platform looks once a second."""
        for _ in range(seconds):
            self.now += 1
            asyncio.run(self.door.look())
        (endpoint,) = self.kubernetes.get("endpointslices", SLICE[3], SLICE[2])["endpoints"]
        assert endpoint["addresses"] == ["10.79.0.20"]
        is_open: bool = endpoint["conditions"]["ready"]
        # Whoever asks us hears the same.
        assert self.door.is_open == is_open
        return is_open


@pytest.fixture
def second_site() -> SecondSite:
    return SecondSite()


def test_the_way_is_shut_at_the_first_question_without_an_answer(second_site: SecondSite) -> None:
    assert second_site.is_open_after(60)
    assert second_site.kubernetes.changes == 0
    second_site.answers = False
    assert not second_site.is_open_after(1)
    assert not second_site.is_open_after(60)
    assert second_site.kubernetes.changes == 1


def test_it_opens_when_the_store_has_answered_for_ten_seconds(second_site: SecondSite) -> None:
    second_site.answers = False
    second_site.is_open_after(1)
    second_site.answers = True
    assert not second_site.is_open_after(10)
    assert second_site.is_open_after(1)


def test_a_store_that_answers_now_and_then_stays_out(second_site: SecondSite) -> None:
    for _ in range(5):
        second_site.answers = False
        assert not second_site.is_open_after(1)
        second_site.answers = True
        assert not second_site.is_open_after(9)


def test_whoever_starts_anew_does_not_open_it_at_once(second_site: SecondSite) -> None:
    second_site.answers = False
    second_site.is_open_after(1)
    second_site.answers = True
    second_site.is_open_after(9)
    second_site.door = second_site.new_door()
    assert not second_site.is_open_after(10)
    assert second_site.is_open_after(1)
