import asyncio
import base64
import json
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from dbaas.core.model import SECOND_SITE
from dbaas.kubernetes import from_kubeconfig
from dbaas.orders import Orders
from dbaas_lab import customers, second_site, servers
from dbaas_lab.customers import SHOP
from dbaas_lab.shell import LabError

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

# In front of the name of every database that the tests order. Others may belong to whoever tries out the lab.
OURS = "lab-test-"


def dbaas(kubeconfig: Path, *arguments: str) -> str:
    """The customer's command line, the way a customer starts it."""
    program = str(Path(sys.executable).with_name("dbaas"))
    command = [program, f"--kubeconfig={kubeconfig}", *arguments]
    result = subprocess.run(command, capture_output=True, text=True, timeout=300, check=False)
    return (result.stdout if result.returncode == 0 else f"refused: {result.stderr}").strip()


def delete_ours(kubeconfig: Path) -> None:
    """Also what a test has left behind that failed, or was interrupted."""
    api, customer = from_kubeconfig(kubeconfig)
    orders = Orders(api, customer)

    async def delete() -> None:
        async with api:
            names = [each["metadata"]["name"] for each in await orders.all()]
            ours = [name for name in names if name.startswith(OURS)]
            await asyncio.gather(*(orders.set_protection(name, protected=False) for name in ours))
            await asyncio.gather(*(orders.delete(name) for name in ours))

    asyncio.run(delete())


@dataclass(frozen=True)
class Caller:
    """Somebody at the second site who has a key to the bucket of the shop, and knows how the shop encrypts."""

    s3: "S3Client"
    encryption_key: bytes

    def write(self, name: str, content: bytes, notes: Mapping[str, str] | None = None) -> str:
        """Returns the name of this version."""
        written = self.s3.put_object(
            Bucket=SHOP,
            Key=name,
            Body=content,
            Metadata=notes or {},
            SSECustomerAlgorithm="AES256",
            SSECustomerKey=self.encryption_key,
        )
        return written["VersionId"]

    def read(self, name: str) -> tuple[bytes, Mapping[str, str]]:
        """The content and the notes of the newest version. A customer sees no other."""
        found = self.s3.get_object(
            Bucket=SHOP, Key=name, SSECustomerAlgorithm="AES256", SSECustomerKey=self.encryption_key
        )
        return found["Body"].read(), found["Metadata"]


def shop_at_second_site() -> Caller:
    """With the key that the databases of the shop have."""
    data = servers.read("secret", SECOND_SITE, f"--namespace={SHOP}")["data"]
    keys = {name: base64.b64decode(value).decode() for name, value in data.items()}
    return Caller(second_site.connect(keys["id"], keys["secret"]), base64.b64decode(keys["key"]))


def run_as(customer: str, program: str, *arguments: str, database: str = "") -> str:
    """What a program prints that runs in a pod of this customer. It finds the address of the database in URI."""
    pod = customers.program(customer, "lab-test", ["-c", program, *arguments])
    if database:
        # Not as an argument. Kubernetes encrypts Secrets and not pods, and a copy of both goes to the second site.
        secret = {"name": f"{database}-app", "key": "uri"}
        pod["spec"]["containers"][0]["env"] = [{"name": "URI", "valueFrom": {"secretKeyRef": secret}}]
    # It takes up to two seconds until a new pod is let through to the databases. So the first try may fail.
    pod["spec"]["restartPolicy"] = "OnFailure"
    where = f"--namespace={customer}"
    servers.kubectl("apply", "--server-side", "--filename=-", stdin=json.dumps(pod))
    try:
        servers.kubectl("wait", "pod/lab-test", where, "--for=jsonpath={.status.phase}=Succeeded", "--timeout=50s")
        return servers.kubectl("logs", "lab-test", where).strip()
    except LabError as error:
        raise LabError(f"{error}\n{servers.kubectl('logs', 'lab-test', where)}") from error
    finally:
        servers.kubectl("delete", "pod", "lab-test", where)
