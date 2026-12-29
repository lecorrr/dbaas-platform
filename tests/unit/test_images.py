from collections.abc import Sequence

import pytest

from dbaas_lab import images, servers

REDIS, PAUSE = "redis:8.12.2-alpine", "rancher/mirrored-pause:3.10.2"


def test_the_images_name_their_registry_the_way_kubernetes_does() -> None:
    assert images.full_name("redis:8") == "docker.io/library/redis:8"
    assert images.full_name("rancher/pause:3") == "docker.io/rancher/pause:3"
    assert images.full_name("ghcr.io/a/b:1") == "ghcr.io/a/b:1"


def test_an_image_with_the_right_name_and_another_content_is_downloaded_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same version of Redis is published again and again, with newer libraries around it."""
    pinned = images.pinned()
    here = [f"{image}@{digest}" for image, digest in pinned.items() if image != REDIS]
    here += [f"{REDIS}@sha256:{'0' * 64}", "<none>:<none>@<none>"]
    changed = []

    def docker(command: Sequence[str], **_: float) -> str:
        if command[1:3] == ["image", "ls"]:
            return "\n".join(here)
        changed.append(" ".join(command))
        return ""

    monkeypatch.setattr(images, "run", docker)
    assert images.download() == list(pinned)
    by_digest = f"redis@{pinned[REDIS]}"
    assert changed == [f"docker pull --quiet {by_digest}", f"docker tag {by_digest} {REDIS}"]


def test_a_server_gets_what_it_has_not_or_has_in_another_version(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = {REDIS: "sha256:new", PAUSE: "sha256:same", "dbaas-platform/operator:1": "sha256:own"}
    there = """\
REF                                      TYPE         DIGEST      SIZE     PLATFORMS   LABELS
docker.io/library/redis:8.12.2-alpine    application  sha256:a    43.9 MiB linux/amd64 dbaas.internal/id=sha256:old
docker.io/rancher/mirrored-pause:3.10.2  application  sha256:b    300 KiB  linux/amd64 a=b,dbaas.internal/id=sha256:same
"""
    sent, noted = [], []

    def on(server: str, *command: str) -> str:
        if "label" in command:
            noted.append((server, *command[-2:]))
        return there

    def docker(command: Sequence[str]) -> str:
        return "amd64" if "version" in command else "\n".join(ids[image] for image in command[4:])

    monkeypatch.setattr(images, "run", docker)
    monkeypatch.setattr(images, "pipe", lambda source, *_, **__: sent.append(source[4:]))
    monkeypatch.setattr(servers, "on", on)
    assert images.load(list(ids)) == 2
    assert sent == [[REDIS, "dbaas-platform/operator:1"]] * 3
    assert sorted(noted)[:2] == [
        ("server1", "docker.io/dbaas-platform/operator:1", "dbaas.internal/id=sha256:own"),
        ("server1", "docker.io/library/redis:8.12.2-alpine", "dbaas.internal/id=sha256:new"),
    ]
