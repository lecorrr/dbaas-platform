"""What is in the copies of all that Kubernetes knows. Whoever has stolen the platform's key can read them."""

import base64
import io
import zipfile

from dbaas_lab import second_site, servers, snapshots
from dbaas_lab.customers import SHOP

# What a customer's Secrets hold beside secrets.
_OPEN = {"ca.crt", "tls.crt", "host", "port", "dbname", "user", "username", "id"}


def test_a_copy_has_the_orders_and_shows_no_password() -> None:
    servers.on("server1", "k3s", "etcd-snapshot", "save")
    newest = snapshots.found()[0]
    account = second_site.credentials(second_site.PLATFORM)
    store = second_site.connect(account["id"], account["secret"])
    packed = store.get_object(Bucket=second_site.PLATFORM, Key=f"{snapshots.FOLDER}/{newest.name}")["Body"].read()
    with zipfile.ZipFile(io.BytesIO(packed)) as archive:
        (file,) = archive.namelist()
        content = archive.read(file)
    assert b'"kind":"Database","metadata"' in content
    items = servers.read("secrets", f"--namespace={SHOP}")["items"]
    values = [(name, base64.b64decode(value)) for each in items for name, value in each["data"].items()]
    secrets = [(name, value) for name, value in values if name not in _OPEN]
    assert {"password", "uri", "tls.key", "ca.key", "secret", "key"} <= {name for name, _ in secrets}
    assert [name for name, value in secrets if value in content] == []
