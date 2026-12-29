"""What a customer can do with databases. Kubernetes decides whether this customer may."""

import asyncio
import base64
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from dbaas.core.model import API_VERSION, Engine, Manifest, newest_version
from dbaas.core.state import Phase
from dbaas.kubernetes import Kubernetes, KubernetesError, NotFoundError

_KIND = "Database"


class NotReadyError(Exception):
    """It takes longer than the customer wanted to wait."""


@dataclass(frozen=True)
class Order:
    name: str
    engine: Engine
    version: str | None
    plan: str
    highly_available: bool


class Orders:
    def __init__(self, api: Kubernetes, customer: str) -> None:
        self._api, self._customer = api, customer

    async def create(self, order: Order) -> None:
        spec = {
            "engine": order.engine.value,
            "version": order.version or newest_version(order.engine),
            "plan": order.plan,
            "highlyAvailable": order.highly_available,
        }
        metadata = {"namespace": self._customer, "name": order.name}
        await self._api.create({"apiVersion": API_VERSION, "kind": _KIND, "metadata": metadata, "spec": spec})

    async def wait_until_ready(self, name: str, tell: Callable[[str], None], timeout_s: float = 300) -> float:
        """Tells every change on the way, and returns how many seconds it took."""
        started, news = time.monotonic(), ""
        while (waited := time.monotonic() - started) < timeout_s:
            status = (await self._look_at(name)).get("status", {})
            if status and f"{status['phase']}, {status['message']}" != news:
                news = f"{status['phase']}, {status['message']}"
                tell(news)
            if status.get("phase") == Phase.READY:
                return waited
            await asyncio.sleep(0.5)
        raise NotReadyError(f"{name} is not ready after {timeout_s:.0f} s. It goes on without you: dbaas list")

    async def all(self) -> list[Manifest]:
        return await self._api.list(API_VERSION, _KIND, namespace=self._customer)

    async def uri(self, name: str) -> str:
        database = await self._api.get(API_VERSION, _KIND, self._customer, name)
        secret = database.get("status", {}).get("secret", "")
        if not secret:
            raise NotReadyError(f"{name} has no address yet")
        data = (await self._api.get("v1", "Secret", self._customer, secret))["data"]
        return base64.b64decode(data["uri"]).decode()

    async def set_protection(self, name: str, *, protected: bool) -> None:
        change = {"spec": {"deletionProtection": protected}}
        await self._api.merge(API_VERSION, _KIND, self._customer, name, change)

    async def delete(self, name: str, timeout_s: float = 300) -> float:
        """Returns how many seconds it took until nothing was left and the name was free again."""
        started = time.monotonic()
        await self._api.delete(API_VERSION, _KIND, self._customer, name)
        while (waited := time.monotonic() - started) < timeout_s:
            try:
                await self._look_at(name)
            except NotFoundError:
                return waited
            await asyncio.sleep(0.5)
        raise NotReadyError(f"{name} is not gone after {timeout_s:.0f} s. It goes on without you: dbaas list")

    async def _look_at(self, name: str) -> Manifest:
        """Nothing, if Kubernetes has no answer just now. One of its servers may have died, and that passes."""
        try:
            return await self._api.get(API_VERSION, _KIND, self._customer, name)
        except KubernetesError as error:
            if 400 <= error.status < 500:
                raise
            return {}


def table(databases: Sequence[Manifest]) -> str:
    rows = [["NAME", "ENGINE", "PLAN", "PHASE", "PRIMARY", "MESSAGE"]]
    for each in databases:
        spec, status = each["spec"], each.get("status", {})
        if "deletionTimestamp" in each["metadata"]:
            status = {"phase": "Deleting"}
        ordered = [each["metadata"]["name"], f"{spec['engine']} {spec['version']}", spec["plan"]]
        rows.append(ordered + [status.get(key, "") for key in ("phase", "primary", "message")])
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows
    )
