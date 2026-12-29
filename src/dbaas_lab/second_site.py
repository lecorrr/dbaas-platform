"""The place where backups lie, and what the administrator of that place does there.

In the lab it is one more container. In a real cloud it is another building, and other people have its keys: whoever has
taken over the platform must not be able to delete the backups, too.
"""

import json
import secrets
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from dbaas_lab import certificates, servers
from dbaas_lab.shell import LabError, keep, run, wait_until

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

# compose.yaml says the same, and a test compares them.
ADDRESS, PORT = "10.79.0.20", 8443
CONTAINER = "dbaas-second-site"
# Under this address the databases know it. deploy/platform/second-site.yaml leads from here to there.
DOOR = "10.43.0.20"
# The account and the bucket for what belongs to no customer.
PLATFORM = "platform"

# For so many days nobody can delete or change what lies there, whoever asks.
LOCKED_DAYS = 8
# And then it goes by itself. The store looks once whether something is due, and does not come back to what was still
# locked then. So this has to be longer than the lock.
KEPT_DAYS = 9
_ADMINISTRATOR = "administrator"


def prepare(accounts: Sequence[str]) -> None:
    """A certificate and an account for each, before the store starts. What is there already stays as it is."""
    folder = _keys()
    folder.mkdir(exist_ok=True)
    # The store reads them as a user of its own. From this computer nobody gets here, because the folder above is shut.
    folder.chmod(0o755)
    certificate = folder / "tls.crt"
    if not certificate.exists() or certificates.is_due(certificate.read_text(), datetime.now(UTC)):
        # The store reads its certificate when it starts.
        run(["docker", "compose", "rm", "--stop", "--force", "second-site"])
        identity = certificates.issue("second-site", addresses=[ADDRESS, DOOR, "127.0.0.1"])
        keep(folder / "ca.crt", identity.authority, 0o644)
        keep(folder / "tls.key", identity.key, 0o644)
        keep(certificate, identity.certificate, 0o644)
    if not _accounts_file().exists():
        identities = [_account(_ADMINISTRATOR, rights=["Admin", "Read", "Write", "List", "Tagging"])]
        # These get their rights from the policy of their bucket.
        identities += [_account(name, rights=[]) for name in accounts]
        keep(_accounts_file(), json.dumps({"identities": identities}, indent=2) + "\n", 0o644)


def start() -> None:
    """Only this, without the servers. Returns when it answers."""
    _wake()
    run(["docker", "compose", "up", "--detach", "second-site"], timeout_s=600)

    def answers() -> bool:
        try:
            connect(_ADMINISTRATOR, credentials(_ADMINISTRATOR)["secret"]).list_buckets()
        except (BotoCoreError, ClientError) as error:
            raise LabError(f"the second site: {error}") from error
        return True

    wait_until(answers, "the second site answers", 60)


def exists() -> bool:
    return bool(run(["docker", "volume", "ls", "--quiet", "--filter", "name=^dbaas-platform_second-site$"]).strip())


def furnish(account: str) -> None:
    """A bucket for one account, in which it can write and read, and nothing else."""
    administrator = connect(_ADMINISTRATOR, credentials(_ADMINISTRATOR)["secret"])

    def is_furnished() -> bool:
        try:
            _make_bucket(administrator, account)
            _set_rules(administrator, account)
        except (BotoCoreError, ClientError) as error:
            raise LabError(f"the second site: {error}") from error
        return True

    wait_until(is_furnished, f"the second site has a bucket for {account}", 60)


def names(account: str) -> list[str]:
    """All that this account has there."""
    administrator = connect(_ADMINISTRATOR, credentials(_ADMINISTRATOR)["secret"])
    pages = administrator.get_paginator("list_objects_v2").paginate(Bucket=account)
    try:
        return [each["Key"] for page in pages for each in page.get("Contents", [])]
    except administrator.exceptions.NoSuchBucket:
        # Nobody has furnished it yet.
        return []
    except (BotoCoreError, ClientError) as error:
        raise LabError(f"the second site: {error}") from error


def credentials(account: str) -> dict[str, str]:
    """What somebody needs who writes there with this account."""
    identities = json.loads(_accounts_file().read_text())["identities"]
    (key,) = next(each["credentials"] for each in identities if each["name"] == account)
    return {"id": key["accessKey"], "secret": key["secretKey"], "ca.crt": authority().read_text()}


def connect(account: str, secret: str) -> "S3Client":
    # On a network of this computer, whatever proxy the shell has for the rest of the world.
    config = Config(proxies={}, connect_timeout=2, read_timeout=10, retries={"max_attempts": 0})
    return boto3.client(
        "s3",
        endpoint_url=f"https://{ADDRESS}:{PORT}",
        region_name="us-east-1",
        aws_access_key_id=account,
        aws_secret_access_key=secret,
        verify=str(authority()),
        config=config,
    )


def hang() -> None:
    """From now on it takes connections and never answers. Returns when nobody is led there any more."""
    run(["docker", "pause", CONTAINER])
    wait_until(lambda: not is_reachable(), "the way to the second site is shut", 15)


def go_on() -> None:
    """If it hangs. Returns when the databases get there again."""
    _wake()
    wait_until(is_reachable, "the way to the second site is open again", 30)


def _wake() -> None:
    if run(["docker", "ps", "--quiet", "--filter=status=paused", f"--filter=name=^{CONTAINER}$"]).strip():
        run(["docker", "unpause", CONTAINER])


def is_reachable() -> bool:
    """For the databases. The platform shuts the way there when the second site does not answer."""
    (endpoint,) = servers.read("endpointslice", "second-site", "--namespace=dbaas-system")["endpoints"]
    ready: bool = endpoint["conditions"]["ready"]
    return ready


def _make_bucket(administrator: "S3Client", name: str) -> None:
    try:
        administrator.create_bucket(Bucket=name, ObjectLockEnabledForBucket=True)
    except (administrator.exceptions.BucketAlreadyOwnedByYou, administrator.exceptions.BucketAlreadyExists):
        return


def _set_rules(administrator: "S3Client", bucket: str) -> None:
    administrator.put_object_lock_configuration(
        Bucket=bucket,
        ObjectLockConfiguration={
            "ObjectLockEnabled": "Enabled",
            # "COMPLIANCE" binds the administrator, too.
            "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": LOCKED_DAYS}},
        },
    )
    administrator.put_bucket_lifecycle_configuration(
        Bucket=bucket,
        LifecycleConfiguration={
            "Rules": [
                {
                    "ID": "too-old",
                    "Filter": {"Prefix": ""},
                    "Status": "Enabled",
                    "Expiration": {"Days": KEPT_DAYS},
                    # What is expired is only hidden at first, and gone a day later.
                    "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
                    "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1},
                },
                {
                    "ID": "marks-of-what-is-gone",
                    "Filter": {"Prefix": ""},
                    "Status": "Enabled",
                    "Expiration": {"ExpiredObjectDeleteMarker": True},
                },
            ]
        },
    )
    administrator.put_bucket_policy(Bucket=bucket, Policy=json.dumps(_policy(bucket)))


def _policy(account: str) -> dict[str, object]:
    """There is no right to delete. To write over something only hides what was there before."""
    objects = ["GetObject", "PutObject", "AbortMultipartUpload", "ListMultipartUploadParts"]
    bucket = ["ListBucket", "ListBucketMultipartUploads", "GetBucketLocation"]
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"AWS": [f"arn:aws:iam::000000000000:user/{account}"]},
                "Action": [f"s3:{action}" for action in actions],
                "Resource": f"arn:aws:s3:::{resource}",
            }
            for actions, resource in ((objects, f"{account}/*"), (bucket, account))
        ],
    }


def _account(name: str, *, rights: Sequence[str]) -> dict[str, object]:
    key = {"accessKey": name, "secretKey": secrets.token_hex(20)}
    return {"name": name, "credentials": [key], "actions": list(rights)}


def authority() -> Path:
    """The certificate of the one who signs for it."""
    return _keys() / "ca.crt"


def _keys() -> Path:
    return servers.state() / "second-site"


def _accounts_file() -> Path:
    return _keys() / "accounts.json"
