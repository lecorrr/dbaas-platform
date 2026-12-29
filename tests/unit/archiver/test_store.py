import base64
import hashlib
import shutil
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import certifi
import pytest

from dbaas_archiver.store import Store, StoreError

KEY = bytes(range(32))


class S3(HTTPServer):
    """As much of one as this needs. `tests/lab` has a real one."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Request)
        self.contents: dict[str, bytes] = {}
        self.headers: list[dict[str, str]] = []
        self.refuses = False


class _Request(BaseHTTPRequestHandler):
    server: S3

    def do_PUT(self) -> None:
        if self.headers.get("Expect"):
            self.send_response_only(100)
            self.end_headers()
        content = self._content()
        self.server.headers.append({name.lower(): value for name, value in self.headers.items()})
        if self.server.refuses:
            self._answer(403, "AccessDenied")
        elif self.path in self.server.contents:
            self._answer(412, "PreconditionFailed")
        else:
            self.server.contents[self.path] = content
            self._answer(200)

    def _content(self) -> bytes:
        if "aws-chunked" not in self.headers.get("Content-Encoding", ""):
            return self.rfile.read(int(self.headers["Content-Length"]))
        content = b""
        while size := int(self.rfile.readline().split(b";")[0], 16):
            content += self.rfile.read(size)
            self.rfile.readline()
        while self.rfile.readline().strip():
            """A checksum."""
        return content

    def _answer(self, status: int, code: str = "") -> None:
        body = f"<Error><Code>{code}</Code><Message>{code}</Message></Error>".encode() if code else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing."""


@pytest.fixture
def s3() -> Iterator[S3]:
    with S3() as server:
        Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def keys(tmp_path: Path) -> Path:
    for name, content in {"id": "shop", "secret": "theirs", "key": base64.b64encode(KEY).decode()}.items():
        (tmp_path / name).write_text(content)
    shutil.copy(certifi.where(), tmp_path / "ca.crt")
    return tmp_path


@pytest.fixture
def store(s3: S3, keys: Path, monkeypatch: pytest.MonkeyPatch) -> Store:
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    return Store(f"http://127.0.0.1:{s3.server_port}", "shop", keys)


def test_everything_is_encrypted_with_the_customers_key(store: Store, s3: S3) -> None:
    store.put("carts/log-1", b"SET a 1", {"follows": "another"})
    assert s3.contents == {"/shop/carts/log-1": b"SET a 1"}
    (headers,) = s3.headers
    assert headers["x-amz-server-side-encryption-customer-algorithm"] == "AES256"
    assert base64.b64decode(headers["x-amz-server-side-encryption-customer-key"]) == KEY
    checksum = base64.b64decode(headers["x-amz-server-side-encryption-customer-key-md5"])
    assert checksum == hashlib.md5(KEY, usedforsecurity=False).digest()
    assert headers["x-amz-meta-follows"] == "another"
    assert headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=shop/")


def test_a_file_is_sent_from_where_it_is_open(store: Store, s3: S3, tmp_path: Path) -> None:
    (tmp_path / "base.rdb").write_bytes(b"REDIS" * 100_000)
    with (tmp_path / "base.rdb").open("rb") as file:
        store.put("carts/base", file, {})
    assert s3.contents == {"/shop/carts/base": b"REDIS" * 100_000}


def test_a_name_is_written_once_and_sending_it_again_is_no_error(store: Store, s3: S3) -> None:
    store.put("carts/log-1", b"SET a 1", {})
    store.put("carts/log-1", b"SET a 1 again", {})
    assert s3.contents == {"/shop/carts/log-1": b"SET a 1"}
    assert [headers["if-none-match"] for headers in s3.headers] == ["*", "*"]


def test_a_refusal_is_an_error_which_says_what_could_not_be_sent(store: Store, s3: S3) -> None:
    s3.refuses = True
    with pytest.raises(StoreError, match=r"^carts/log-1: .*AccessDenied"):
        store.put("carts/log-1", b"SET a 1", {})


def test_after_an_error_the_keys_are_read_anew(store: Store, s3: S3, keys: Path) -> None:
    s3.refuses = True
    with pytest.raises(StoreError):
        store.put("carts/log-1", b"SET a 1", {})
    s3.refuses = False
    (keys / "id").write_text("replaced")
    store.put("carts/log-1", b"SET a 1", {})
    assert "Credential=replaced/" in s3.headers[-1]["authorization"]


def test_a_second_site_that_is_away_is_an_error(keys: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with pytest.raises(StoreError, match="Could not connect"):
        Store("http://127.0.0.1:9", "shop", keys).put("carts/log-1", b"SET a 1", {})


def test_a_customer_without_a_key_has_no_second_site(tmp_path: Path) -> None:
    with pytest.raises(StoreError, match=r"No such file or directory: '.*/id'"):
        Store("http://127.0.0.1:9", "shop", tmp_path).put("carts/log-1", b"SET a 1", {})
