import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from botocore.exceptions import ConnectTimeoutError

from dbaas_lab import second_site, servers, snapshots
from dbaas_lab.shell import ROOT, LabError
from dbaas_lab.snapshots import Snapshot

NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)


class NoSuchBucketError(Exception):
    """boto3 makes the real one when it runs."""


class FakeStore:
    """What the second site says about the bucket of the platform, in pages."""

    exceptions = SimpleNamespace(NoSuchBucket=NoSuchBucketError)

    def __init__(self, *pages: list[str]) -> None:
        self.pages = pages
        self.is_away = False
        self.is_furnished = True

    def get_paginator(self, _: str) -> "FakeStore":
        return self

    def paginate(self, Bucket: str) -> Iterator[dict[str, Any]]:
        assert Bucket == "platform"
        if self.is_away:
            raise ConnectTimeoutError(endpoint_url="https://10.79.0.20:8443")
        if not self.is_furnished:
            raise NoSuchBucketError
        for names in self.pages:
            yield {"Contents": [{"Key": name} for name in names]} if names else {}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeStore:
    monkeypatch.setattr(servers, "STATE", tmp_path / "state")
    monkeypatch.setattr(second_site, "run", lambda _: "")
    second_site.prepare(["shop", "platform"])
    fake = FakeStore()

    def connect(account: str, secret: str) -> FakeStore:
        # The platform has no right to look before its bucket is furnished.
        assert (account, secret) == ("administrator", second_site.credentials("administrator")["secret"])
        return fake

    monkeypatch.setattr(second_site, "connect", connect)
    return fake


def name(at: datetime, server: str = "server1") -> str:
    return f"etcd-snapshot-{server}-{int(at.timestamp())}.zip"


def test_every_five_minutes_one_of_the_servers_makes_a_copy() -> None:
    services = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    minutes: list[int] = []
    for server in servers.NAMES:
        schedules = [each for each in services[server]["command"] if "schedule-cron" in each]
        match = re.fullmatch(r"--etcd-snapshot-schedule-cron=(\d+)-59/(\d+) \* \* \* \*", "".join(schedules))
        assert match
        minutes += range(int(match[1]), 60, int(match[2]))
    assert sorted(minutes) == list(range(0, 60, 5))


def test_the_newest_copy_comes_first_whichever_server_has_made_it(store: FakeStore) -> None:
    older, newer = name(NOON - timedelta(minutes=5), "server3"), name(NOON, "server1")
    by_hand = f"on-demand-server2-{int(NOON.timestamp()) - 60}.zip"
    store.pages = (
        ["etcd/.metadata/" + newer, "etcd/" + newer, "etcd/" + by_hand],
        [],
        ["etcd/" + older, "etcd/readme-1.txt", "something-else/" + older],
    )
    assert snapshots.found() == [
        Snapshot(NOON, newer),
        Snapshot(NOON - timedelta(minutes=1), by_hand),
        Snapshot(NOON - timedelta(minutes=5), older),
    ]


def test_a_second_site_that_nobody_has_furnished_yet_has_no_copy(store: FakeStore) -> None:
    """`make up` was stopped right after it had started for the first time, and has to be able to go on."""
    store.is_furnished = False
    assert snapshots.found() == []


def test_somebody_who_looks_sees_how_old_the_newest_copy_is(store: FakeStore) -> None:
    assert snapshots.in_words(NOON) == "none yet"
    store.pages = (["etcd/" + name(NOON)],)
    assert snapshots.in_words(NOON + timedelta(seconds=59)) == "the newest is 0 min old"
    assert snapshots.in_words(NOON + timedelta(minutes=11)) == "the newest is 11 min old"
    late = NOON + timedelta(minutes=11, seconds=1)
    assert snapshots.in_words(late) == "the newest is 11 min old, and that is too long ago"
    store.is_away = True
    assert snapshots.in_words(NOON).startswith("unknown; the second site: Connect timeout")
    with pytest.raises(LabError, match="the second site: Connect timeout on endpoint"):
        snapshots.found()


@pytest.mark.usefixtures("store")
def test_kubernetes_sends_its_copies_with_the_key_that_cannot_delete_any(monkeypatch: pytest.MonkeyPatch) -> None:
    applied: list[dict[str, Any]] = []
    monkeypatch.setattr(servers, "apply", applied.append)
    snapshots.prepare()
    (secret,) = applied
    settings = yaml.safe_load((ROOT / "lab" / "k3s.yaml").read_text())
    assert settings["etcd-s3"] is True
    assert secret["metadata"] == {"namespace": "kube-system", "name": settings["etcd-s3-config-secret"]}
    account = second_site.credentials("platform")
    assert secret["stringData"] == {
        "etcd-s3-endpoint": "10.79.0.20:8443",
        "etcd-s3-endpoint-ca": account["ca.crt"],
        "etcd-s3-access-key": "platform",
        "etcd-s3-secret-key": account["secret"],
        "etcd-s3-bucket": "platform",
        "etcd-s3-folder": "etcd",
        "etcd-s3-retention": "0",
        "etcd-s3-timeout": "20s",
    }


@pytest.mark.usefixtures("store")
def test_a_copy_is_read_with_keys_that_nobody_else_sees(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []
    given: dict[str, str] = {}

    def run(command: list[str], *, secrets: dict[str, str], timeout_s: float) -> str:
        commands.append(command)
        given.update(secrets)
        return ""

    monkeypatch.setattr(snapshots, "run", run)
    servers.make_token()
    snapshots.load("etcd-snapshot-server1-1.zip")
    (command,) = commands
    assert "--cluster-reset-restore-path=etcd-snapshot-server1-1.zip" in command
    assert given == {
        "K3S_TOKEN": servers.token().read_text(),
        "AWS_ACCESS_KEY_ID": "platform",
        "AWS_SECRET_ACCESS_KEY": second_site.credentials("platform")["secret"],
    }
    assert {f"--env={name}" for name in given} <= set(command)
    assert not [value for value in given.values() if value != "platform" and value in " ".join(command)]


@pytest.mark.parametrize("there", [[], ["etcd/" + name(NOON)]], ids=["none yet", "an old one"])
def test_a_copy_that_did_not_get_there_is_none(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch, there: list[str]
) -> None:
    """K3s keeps it on its own disk then, and says that all is well."""
    store.pages = (there,)
    monkeypatch.setattr(servers, "running", lambda: ["server2", "server3"])
    monkeypatch.setattr(servers, "on", lambda *_: "Snapshot on-demand-server2-1796126460 saved.")
    with pytest.raises(LabError, match="the second site has not got a copy of what Kubernetes knows"):
        snapshots.make()

    def save(server: str, *command: str) -> str:
        assert (server, *command) == ("server2", "k3s", "etcd-snapshot", "save")
        store.pages = ([*there, "etcd/on-demand-server2-1796126460.zip"],)
        return ""

    monkeypatch.setattr(servers, "on", save)
    assert snapshots.make() == "on-demand-server2-1796126460.zip"
