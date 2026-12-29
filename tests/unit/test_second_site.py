import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from botocore.exceptions import EndpointConnectionError

from dbaas_lab import certificates, second_site, servers


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    said: list[str] = []
    monkeypatch.setattr(servers, "STATE", tmp_path / "state")
    monkeypatch.setattr(second_site, "run", lambda command: said.append(" ".join(command)))
    return said


def test_what_is_prepared_once_stays(commands: list[str]) -> None:
    """With other keys the platform would knock in vain, and with another certificate it would not trust the store."""
    second_site.prepare(["shop", "platform"])
    before = {name: second_site.credentials(name) for name in ("administrator", "shop", "platform")}
    commands.clear()
    second_site.prepare(["shop", "platform"])
    assert {name: second_site.credentials(name) for name in before} == before
    assert commands == []
    assert len({keys["secret"] for keys in before.values()}) == 3
    accounts = json.loads((servers.STATE / "second-site" / "accounts.json").read_text())["identities"]
    assert [each["name"] for each in accounts if each["actions"]] == ["administrator"]


def test_a_certificate_that_ends_soon_is_replaced_and_the_store_reads_it(
    commands: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    second_site.prepare(["shop"])
    old, account = second_site.credentials("shop")["ca.crt"], second_site.credentials("shop")["secret"]
    commands.clear()
    is_due = certificates.is_due

    def in_eleven_months(certificate: str, now: datetime) -> bool:
        return is_due(certificate, now + timedelta(days=340))

    monkeypatch.setattr(certificates, "is_due", in_eleven_months)
    second_site.prepare(["shop"])
    assert commands == ["docker compose rm --stop --force second-site"]
    assert second_site.credentials("shop")["ca.crt"] != old
    assert second_site.credentials("shop")["secret"] == account


def test_a_backup_is_due_only_after_its_lock_has_ended() -> None:
    """The store looks once, and what is still locked then stays for ever."""
    assert second_site.KEPT_DAYS > second_site.LOCKED_DAYS


def test_it_can_be_started_without_the_servers(commands: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    second_site.prepare(["platform"])
    commands.clear()

    class Store:
        def __init__(self) -> None:
            self.is_up = False

        def list_buckets(self) -> None:
            if not self.is_up:
                raise EndpointConnectionError(endpoint_url="https://10.79.0.20:8443")

    def run(command: list[str], **_: float) -> str:
        commands.append(" ".join(command))
        return "0a1b2c3d\n" if "--filter=status=paused" in command else ""

    store = Store()
    monkeypatch.setattr(second_site, "run", run)
    monkeypatch.setattr(second_site, "connect", lambda *_: store)
    monkeypatch.setattr(time, "sleep", lambda _: setattr(store, "is_up", True))
    second_site.start()
    assert store.is_up
    # An interrupted drill leaves it like that, and Docker does not start what is not off.
    assert commands[1:] == ["docker unpause dbaas-second-site", "docker compose up --detach second-site"]
