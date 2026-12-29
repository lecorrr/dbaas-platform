import json

from dbaas_lab import customers, servers
from dbaas_lab.shell import LabError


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
