"""What the notes of the customers' programs say, and what they do not."""

import pytest

from dbaas_lab import images, servers, writers
from dbaas_lab.customer import CONFIRMED, FAILED, OK
from dbaas_lab.shell import LabError
from dbaas_lab.verdict import Note
from dbaas_lab.writers import Writer, parse_log

NOW = 100.0
EVERY_HALF_SECOND = [NOW - 5 + 0.5 * number for number in range(11)]


def notes(*times: float, answer: str = CONFIRMED) -> list[Note]:
    return [Note(str(at), answer, at) for at in times]


def test_steady_means_five_seconds_without_a_pause() -> None:
    assert writers._is_steady(notes(*EVERY_HALF_SECOND), NOW)
    # Several customers, whose notes come one after the other.
    assert writers._is_steady(notes(*reversed(EVERY_HALF_SECOND)), NOW)


@pytest.mark.parametrize(
    "noted",
    [
        [],
        notes(*(at for at in EVERY_HALF_SECOND if at != 97.0)),
        notes(*EVERY_HALF_SECOND[:-2]),
        notes(*EVERY_HALF_SECOND[2:]),
        notes(*EVERY_HALF_SECOND, answer=OK),
        notes(*EVERY_HALF_SECOND, answer=FAILED),
    ],
    ids=["nothing", "a pause", "silent since a second", "only just begun", "not confirmed", "errors"],
)
def test_not_steady(noted: list[Note]) -> None:
    assert not writers._is_steady(noted, NOW)


def line(text: str, stream: str = "stdout") -> str:
    return f"2026-12-28T18:28:25.268043Z {stream} F {text}"


NOTED = line('{"key": "a-1", "answer": "confirmed", "at": 1.5}')


def test_the_notes_of_a_program_that_was_started_twice() -> None:
    second = line('{"key": "b-1", "answer": "failed", "error": "OSError: gone", "at": 9.5}')
    assert parse_log(f"{NOTED}\n\n{second}\n\n") == [Note("a-1", CONFIRMED, 1.5), Note("b-1", FAILED, 9.5)]


@pytest.mark.parametrize("length", range(len(NOTED)))
def test_half_a_line_is_no_note(length: int) -> None:
    assert parse_log(f"{NOTED}\n{NOTED[:length]}\n") == [Note("a-1", CONFIRMED, 1.5)]


def test_a_program_that_crashed_is_no_witness() -> None:
    crash = [line("Traceback (most recent call last):", "stderr"), line("KeyError: 'x'", "stderr")]
    with pytest.raises(LabError, match="not complete: KeyError: 'x'"):
        parse_log("\n".join([NOTED, *crash]))


def test_the_notes_of_a_server_that_is_off_are_on_its_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []

    def run(command: list[str]) -> str:
        commands.append(command)
        return "rancher/k3s:v1\n" if command[1] == "inspect" else NOTED

    monkeypatch.setattr(servers, "run", run)
    crew = [Writer("redis", "server2", "run")]
    assert writers.last_notes(crew) == {"postgresql": [], "redis": [Note("a-1", CONFIRMED, 1.5)]}
    beside = commands[1]
    # Only to look, and without the server's address, which only one container can have.
    assert {"--volumes-from=dbaas-server2:ro", "--network=none", "--rm", "rancher/k3s:v1"} < set(beside)
    assert "/var/log/pods/shop_writer-redis-server2-run_*/program/*.log" in beside[-1]


def test_programs_go_with_their_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a server nobody can delete them, and nobody has to."""
    done: list[str] = []
    running = ["server1"]
    monkeypatch.setattr(images, "built", lambda name: name)
    monkeypatch.setattr(servers, "running", lambda: running)
    monkeypatch.setattr(servers, "kubectl", lambda verb, *_, **__: done.append(verb))
    with writers.at_work([Writer("redis", "server2", "run")]):
        running.clear()
    assert done == ["delete", "apply", "wait"]
