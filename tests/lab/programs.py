import asyncio
import json
import subprocess
import sys
from pathlib import Path

from dbaas.core.archive import Archive, parse_archive
from dbaas.core.model import parse_database
from dbaas.kubernetes import from_kubeconfig
from dbaas.orders import Orders
from dbaas_lab import customers, servers
from dbaas_lab.customers import SHOP
from dbaas_lab.shell import LabError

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


def archive_of(database: str) -> Archive:
    """What the second site has of a database of the shop."""
    name = parse_database(servers.read("database", database, f"--namespace={SHOP}")).archive
    return parse_archive(servers.read("archive", name, f"--namespace={SHOP}"))


def run_as(customer: str, program: str, *arguments: str) -> str:
    """What a program prints that runs in a pod of this customer."""
    pod = customers.program(customer, "lab-test", ["-c", program, *arguments])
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
