"""What somebody can do at the second site who has stolen the key of a customer. The platform has no better one."""

import base64
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError

from dbaas.core.model import SECOND_SITE
from dbaas_archiver.store import Store
from dbaas_lab import second_site, servers
from dbaas_lab.customers import CLINIC, SHOP

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

type Request = Callable[["S3Client"], object]
BACKUP = "lab-test/backup"


@dataclass(frozen=True)
class Caller:
    """Somebody who knows how to encrypt, and has a key to the store."""

    s3: "S3Client"
    encryption_key: bytes

    def write(self, content: bytes) -> str:
        """Returns the name of this version."""
        written = self.s3.put_object(
            Bucket=SHOP, Key=BACKUP, Body=content, SSECustomerAlgorithm="AES256", SSECustomerKey=self.encryption_key
        )
        return written["VersionId"]

    def read(self, version: str) -> bytes:
        found = self.s3.get_object(
            Bucket=SHOP,
            Key=BACKUP,
            VersionId=version,
            SSECustomerAlgorithm="AES256",
            SSECustomerKey=self.encryption_key,
        )
        return found["Body"].read()

    def delete(self, version: str) -> None:
        self.s3.delete_object(Bucket=SHOP, Key=BACKUP, VersionId=version)


def answer(work: Callable[[], object]) -> str:
    try:
        work()
    except ClientError as error:
        return error.response["Error"]["Code"]
    return "done"


@pytest.fixture(scope="module")
def thief() -> Caller:
    data = servers.read("secret", SECOND_SITE, f"--namespace={SHOP}")["data"]
    keys = {name: base64.b64decode(value).decode() for name, value in data.items()}
    return Caller(second_site.connect(keys["id"], keys["secret"]), base64.b64decode(keys["key"]))


@pytest.fixture(scope="module")
def administrator(thief: Caller) -> Caller:
    """The one of the second site. Once the customer has given away the encryption key."""
    keys = second_site.credentials("administrator")
    return Caller(second_site.connect(keys["id"], keys["secret"]), thief.encryption_key)


@pytest.fixture(scope="module")
def version(thief: Caller) -> str:
    """Of a backup of the shop. These tests cannot delete it either. It goes by itself after nine days."""
    return thief.write(b"everything")


def test_a_backup_cannot_be_read_without_the_encryption_key(administrator: Caller, version: str) -> None:
    assert administrator.read(version) == b"everything"
    without = Caller(administrator.s3, secrets.token_bytes(32))
    assert answer(lambda: without.read(version)) == "AccessDenied"
    assert answer(lambda: administrator.s3.get_object(Bucket=SHOP, Key=BACKUP)) == "InvalidArgument"


@pytest.mark.parametrize(
    "request_",
    [
        lambda s3: s3.delete_object(Bucket=SHOP, Key=BACKUP),
        lambda s3: s3.put_object_retention(
            Bucket=SHOP,
            Key=BACKUP,
            Retention={"Mode": "GOVERNANCE", "RetainUntilDate": datetime(2026, 1, 1, tzinfo=UTC)},
        ),
        lambda s3: s3.put_object_lock_configuration(
            Bucket=SHOP, ObjectLockConfiguration={"ObjectLockEnabled": "Enabled"}
        ),
        lambda s3: s3.delete_bucket_lifecycle(Bucket=SHOP),
        lambda s3: s3.delete_bucket_policy(Bucket=SHOP),
        lambda s3: s3.delete_bucket(Bucket=SHOP),
        lambda s3: s3.list_objects_v2(Bucket=CLINIC),
        lambda s3: s3.get_object(Bucket=CLINIC, Key=BACKUP),
        lambda s3: s3.put_object(Bucket=CLINIC, Key=BACKUP, Body=b"nothing"),
        lambda s3: s3.list_objects_v2(Bucket=second_site.PLATFORM),
        lambda s3: s3.create_bucket(Bucket="mine"),
    ],
    ids=[
        "delete a backup",
        "shorten its lock",
        "switch the lock off",
        "change how long it is kept",
        "take more rights",
        "delete everything at once",
        "see what the clinic has",
        "read from the clinic",
        "write to the clinic",
        "see what the platform has",
        "get a place of its own",
    ],
)
@pytest.mark.usefixtures("version")
def test_a_stolen_key_may_not(thief: Caller, request_: Request) -> None:
    assert answer(lambda: request_(thief.s3)) == "AccessDenied"


def test_what_a_thief_writes_over_a_backup_only_hides_it(thief: Caller, administrator: Caller, version: str) -> None:
    thief.write(b"nothing")
    assert answer(lambda: thief.delete(version)) == "AccessDenied"
    assert administrator.read(version) == b"everything"


def test_what_a_redis_sends_again_changes_nothing(
    thief: Caller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever gets no answer sends the same once more. The unit tests take it for granted that this does no harm."""
    monkeypatch.setenv("no_proxy", "*")
    for name, value in servers.read("secret", SECOND_SITE, f"--namespace={SHOP}")["data"].items():
        (tmp_path / name).write_bytes(base64.b64decode(value))
    store = Store(f"https://{second_site.ADDRESS}:{second_site.PORT}", SHOP, tmp_path)
    name = f"lab-test/{secrets.token_hex(8)}"
    store.put(name, b"first", {})
    store.put(name, b"second", {})
    found = thief.s3.get_object(
        Bucket=SHOP, Key=name, SSECustomerAlgorithm="AES256", SSECustomerKey=thief.encryption_key
    )
    assert found["Body"].read() == b"first"


def test_the_lock_binds_the_administrator_of_the_second_site_too(administrator: Caller, version: str) -> None:
    locked = administrator.s3.get_object_retention(Bucket=SHOP, Key=BACKUP, VersionId=version)
    assert locked["Retention"]["RetainUntilDate"] - datetime.now(UTC) > timedelta(days=second_site.LOCKED_DAYS - 1)
    assert answer(lambda: administrator.delete(version)) == "AccessDenied"
