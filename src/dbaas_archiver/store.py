"""The second site, as far as one customer reaches there."""

import base64
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, TypedDict

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client


_CHUNK_BYTES = 1024 * 1024


class StoreError(Exception):
    """The second site is away, or refuses."""


class _Encryption(TypedDict):
    SSECustomerAlgorithm: str
    SSECustomerKey: bytes


class Store:
    def __init__(self, url: str, bucket: str, keys: Path, *, tries: int = 1) -> None:
        """`keys` is a folder with the files id, secret, ca.crt, and key, with which everything there is encrypted."""
        self._url = url
        self._bucket = bucket
        self._keys = keys
        self._tries = tries
        self._connected: tuple[S3Client, _Encryption] | None = None

    def put(self, name: str, content: bytes | BinaryIO, notes: Mapping[str, str]) -> None:
        """Every name is written once. Whoever does not know whether it has arrived can send it again."""
        with self._reach(name) as (s3, encryption):
            try:
                s3.put_object(
                    Bucket=self._bucket, Key=name, Body=content, Metadata=notes, IfNoneMatch="*", **encryption
                )
            except ClientError as error:
                if error.response["Error"]["Code"] != "PreconditionFailed":
                    raise

    def names(self, folder: str) -> list[str]:
        """Everything that lies in there, in the order of the names."""
        with self._reach(folder) as (s3, _):
            pages = s3.get_paginator("list_objects_v2").paginate(Bucket=self._bucket, Prefix=f"{folder}/")
            return [each["Key"] for page in pages for each in page.get("Contents", [])]

    def fetch(self, name: str, into: BinaryIO) -> Mapping[str, str]:
        """Returns the notes that were left with it."""
        with self._reach(name) as (s3, encryption):
            found = s3.get_object(Bucket=self._bucket, Key=name, **encryption)
            for chunk in found["Body"].iter_chunks(_CHUNK_BYTES):
                into.write(chunk)
            return found["Metadata"]

    @contextmanager
    def _reach(self, name: str) -> "Iterator[tuple[S3Client, _Encryption]]":
        try:
            if self._connected is None:
                self._connected = self._connect()
            yield self._connected
        except (BotoCoreError, ClientError, OSError) as error:
            # The keys are read anew then. They may have been replaced.
            self._connected = None
            raise StoreError(f"{name}: {error}") from error

    def _connect(self) -> "tuple[S3Client, _Encryption]":
        key_id, secret, key = ((self._keys / name).read_text() for name in ("id", "secret", "key"))
        s3 = boto3.client(
            "s3",
            endpoint_url=self._url,
            region_name="us-east-1",
            aws_access_key_id=key_id,
            aws_secret_access_key=secret,
            verify=str(self._keys / "ca.crt"),
            config=Config(
                connect_timeout=2, read_timeout=10, retries={"mode": "standard", "total_max_attempts": self._tries}
            ),
        )
        return s3, {"SSECustomerAlgorithm": "AES256", "SSECustomerKey": base64.b64decode(key)}
