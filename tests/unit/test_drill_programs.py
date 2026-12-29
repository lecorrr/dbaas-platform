import json
import socket
import struct
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from hypothesis import given
from hypothesis import strategies as st

from dbaas_lab import customer
from dbaas_lab.customer import CONFIRMED, FAILED, OK
from dbaas_lab.verdict import Note, verdict


@contextmanager
def fake_redis(*connections: dict[str, bytes]) -> Iterator[str]:
    """Answers commands by their name. A command without an answer ends the connection, and the next one begins."""
    with socket.create_server(("127.0.0.1", 0)) as server:

        def serve() -> None:
            for answers in connections:
                connection, _ = server.accept()
                with connection:
                    while command := connection.recv(4096):
                        names = [each for each in command.split(b"\r\n") if each[:1].isalpha()]
                        answer = answers.get(names[0].decode().upper())
                        if answer is None:
                            break
                        connection.sendall(answer * command.count(b"*"))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        yield f"redis://127.0.0.1:{server.getsockname()[1]}/0?protocol=2"
        thread.join(timeout=5)


GOOD = {"CLIENT": b"+OK\r\n", "SET": b"+OK\r\n", "WAIT": b":1\r\n"}


@pytest.mark.parametrize(("replicas", "expected"), [(b":2\r\n", CONFIRMED), (b":1\r\n", CONFIRMED), (b":0\r\n", OK)])
def test_redis_confirms_a_write_when_a_second_server_has_it(replicas: bytes, expected: str) -> None:
    with fake_redis(GOOD | {"WAIT": replicas}) as uri:
        store = customer.Redis(uri)
        assert store.write("run", "1") == expected
        store.disconnect()


def test_a_new_connection_cannot_confirm_what_was_written_on_the_old_one() -> None:
    """On a new connection WAIT answers at once with the number of replicas, whatever became of the write before."""
    breaks_after_set = {name: answer for name, answer in GOOD.items() if name != "WAIT"}
    with fake_redis(breaks_after_set, GOOD) as uri:
        store = customer.Redis(uri)
        assert store.write("run", "1") == OK
        assert store.write("run", "2") == CONFIRMED
        store.disconnect()


@contextmanager
def hanging_postgres() -> Iterator[str]:
    """Lets a customer in, and then never says anything again. The connection stays alive."""
    logged_in = b"R" + struct.pack("!ii", 8, 0) + b"Z" + struct.pack("!i", 5) + b"I"
    with socket.create_server(("127.0.0.1", 0)) as server:

        def serve() -> None:
            connection, _ = server.accept()
            with connection:
                connection.recv(4096)
                connection.sendall(logged_in)
                while connection.recv(4096):
                    pass

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        yield f"postgresql://app@127.0.0.1:{server.getsockname()[1]}/app?sslmode=disable"
        thread.join(timeout=5)


def test_nobody_waits_for_ever_for_a_postgresql_that_hangs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(customer, "_TIMEOUT_SECONDS", 1)
    with hanging_postgres() as uri:
        store = customer.Postgres(uri)
        with pytest.raises(TimeoutError):
            store.write("run", "1")
        store.disconnect()


def test_the_program_notes_every_answer_and_goes_on_after_an_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Stopped(Exception):
        pass

    answers: Iterator[str | Exception] = iter([CONFIRMED, OSError("gone"), OK])
    disconnected = []

    class Store:
        def write(self, _run: str, _key: str) -> str:
            answer = next(answers, Stopped())
            if isinstance(answer, Exception):
                raise answer
            return answer

        def disconnect(self) -> None:
            disconnected.append(True)

    monkeypatch.setattr(customer, "_PAUSE_SECONDS", 0)
    with pytest.raises(Stopped):
        customer._write_for_ever(Store(), "run")
    notes = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [note["answer"] for note in notes] == [CONFIRMED, FAILED, OK]
    assert notes[1]["error"] == "OSError: gone"
    assert len({note["key"] for note in notes}) == 3
    assert disconnected == [True]


def test_a_verdict() -> None:
    notes = [
        Note("a", CONFIRMED, 10.0),
        Note("b", OK, 10.5),
        Note("c", FAILED, 11.0),
        Note("e", CONFIRMED, 25.5),
        # Another program, which came back a little earlier.
        Note("d", CONFIRMED, 25.0),
        Note("f", CONFIRMED, 26.0),
    ]
    result = verdict(notes, {"a", "c", "d", "f"})
    assert result.nobody_could_write_s == 15.0
    assert (result.confirmed, result.confirmed_lost) == (4, 1)
    assert (result.ok, result.ok_lost) == (5, 2)


NOTES = st.lists(
    st.builds(Note, st.integers(0, 50).map(str), st.sampled_from([CONFIRMED, OK, FAILED]), st.floats(0, 1000)),
    unique_by=lambda note: note.key,
)


@given(NOTES, st.sets(st.integers(0, 50).map(str)))
def test_only_what_was_promised_can_be_lost(notes: list[Note], found: set[str]) -> None:
    result = verdict(notes, found)
    promised = {note.key: note.answer for note in notes if note.answer != FAILED}
    assert result.ok == len(promised)
    assert result.ok_lost == sum(key not in found for key in promised)
    assert result.confirmed_lost == sum(key not in found for key, answer in promised.items() if answer == CONFIRMED)


@pytest.mark.parametrize("notes", [[], [Note("a", CONFIRMED, 1.0)], [Note("a", OK, 1.0), Note("b", OK, 2.0)]])
def test_without_two_confirmed_writes_nobody_ever_could(notes: list[Note]) -> None:
    assert verdict(notes, set()).nobody_could_write_s == float("inf")
