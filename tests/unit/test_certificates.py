"""Both sides are the ones that Python brings along. The programs on the servers are at least as strict."""

import socket
import ssl
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dbaas_lab import certificates
from dbaas_lab.certificates import Identity


def greet(folder: Path, server: Identity, client: Identity, *, asked_for: str) -> str:
    """Both show a certificate, and each looks at that of the other. Returns the name that the client has seen."""
    for name, identity in (("server", server), ("client", client)):
        (folder / f"{name}.pem").write_text(identity.key + identity.certificate)
    answering = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cadata=client.authority)
    answering.load_cert_chain(folder / "server.pem")
    answering.verify_mode = ssl.CERT_REQUIRED
    asking = ssl.create_default_context(cadata=server.authority)
    asking.load_cert_chain(folder / "client.pem")
    here, there = socket.socketpair()

    def answer() -> None:
        with there, answering.wrap_socket(there, server_side=True) as connection:
            connection.sendall(b"hello")

    thread = threading.Thread(target=answer)
    thread.start()
    try:
        with here, asking.wrap_socket(here, server_hostname=asked_for) as connection:
            assert connection.recv(5) == b"hello"
            return str(connection.getpeercert())
    finally:
        thread.join()


@pytest.mark.parametrize("asked_for", ["store", "10.43.0.20"])
def test_both_sides_know_whom_they_talk_to(tmp_path: Path, asked_for: str) -> None:
    store, client = certificates.issue("store", addresses=["10.43.0.20"]), certificates.issue("client")
    assert "store" in greet(tmp_path, store, client, asked_for=asked_for)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_another_name_or_authority_is_refused(tmp_path: Path) -> None:
    store, client = certificates.issue("store", addresses=["10.43.0.20"]), certificates.issue("client")
    with pytest.raises(ssl.SSLCertVerificationError, match="IP address mismatch"):
        greet(tmp_path, store, client, asked_for="10.43.0.21")
    # The same name, and somebody else has signed it.
    another = Identity(certificates.issue("store").authority, store.certificate, store.key)
    with pytest.raises(ssl.SSLCertVerificationError, match="certificate verify failed"):
        greet(tmp_path, another, client, asked_for="store")


def test_a_certificate_is_renewed_a_month_before_it_ends() -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    certificate = certificates.issue("store", now=now).certificate
    assert not certificates.is_due(certificate, now + timedelta(days=334))
    assert certificates.is_due(certificate, now + timedelta(days=336))
