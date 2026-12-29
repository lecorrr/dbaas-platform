"""Gets every image onto every server: downloaded or built once, then loaded into all three."""

import re
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version

from dbaas_lab import servers
from dbaas_lab.shell import ROOT, LabError, pipe, run

OWN = ("operator", "archiver", "customer")
_PINNED = re.compile(r"(?P<image>[^:@\s]+:[^@\s]+)@(?P<digest>sha256:[0-9a-f]{64})")
# On every image in a server: what Docker calls it here. The name alone does not say whether it is still the same one.
_ID = "dbaas.internal/id"


def pinned() -> dict[str, str]:
    """name:version, and the digest that goes with it."""
    images = {}
    for line in (ROOT / "lab" / "images.txt").read_text().splitlines():
        if line and not line.startswith("#"):
            match = _PINNED.fullmatch(line)
            if match is None:
                raise LabError(f"lab/images.txt: '{line}' is not name:version@digest")
            images[match["image"]] = match["digest"]
    return images


def missing() -> list[str]:
    """What is not here yet, or is here under this name with another digest."""
    here = run(["docker", "image", "ls", "--digests", "--format", "{{.Repository}}:{{.Tag}}@{{.Digest}}"]).split()
    return [image for image, digest in pinned().items() if f"{image}@{digest}" not in here]


def download() -> list[str]:
    """What is missing. Returns all that there are then."""
    images = pinned()

    def fetch(image: str) -> None:
        by_digest = f"{image.rpartition(':')[0]}@{images[image]}"
        run(["docker", "pull", "--quiet", by_digest], timeout_s=600)
        run(["docker", "tag", by_digest, image])

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(fetch, missing()))
    return list(images)


def build() -> dict[str, str]:
    """Our own images, by their name in OWN."""
    # Docker would add a note with the time of the build. Then every build has a new id, and "make up" starts everything
    # anew that has not changed. compose.yaml has a word for it, too, but a Compose before 2.39 stops at that word.
    without_note = ["env", "BUILDX_NO_DEFAULT_ATTESTATIONS=1"]
    run([*without_note, "docker", "compose", "build", "--quiet", *OWN], timeout_s=600)
    tags = {name: built(name) for name in OWN}
    for name, tag in tags.items():
        run(["docker", "tag", f"dbaas-platform/{name}", tag])
    return tags


def built(name: str) -> str:
    """The image as it was built last. Its tag ends with its id, so that a changed program is a changed deployment."""
    repository = f"dbaas-platform/{name}"
    image_id = run(["docker", "image", "inspect", "--format", "{{.Id}}", repository]).strip()
    tag = image_id.removeprefix("sha256:")[:12]
    # When the archiver has another name, every Redis starts anew. A new version alone is no reason for that.
    return f"{repository}:{tag}" if name == "archiver" else f"{repository}:{version('dbaas-platform')}-{tag}"


def load(images: list[str]) -> int:
    """Loads what a server does not have yet, into all servers at once. Returns how many images that were."""
    platform = "linux/" + run(["docker", "version", "--format", "{{.Server.Arch}}"]).strip()
    ids = run(["docker", "image", "inspect", "--format={{.Id}}", *images]).split()
    labels = {image: f"{_ID}={each}" for image, each in zip(images, ids, strict=True)}
    ctr = ("ctr", "--namespace=k8s.io", "images")

    def load_into(server: str) -> int:
        # The name comes first in every line, and the labels come last.
        there = {
            (line.split()[0], label)
            for line in servers.on(server, *ctr, "list").splitlines()
            for label in line.split()[-1].split(",")
        }
        missing = [image for image in images if (full_name(image), labels[image]) not in there]
        if missing:
            target = ["docker", "exec", "-i", servers.container(server), *ctr, "import", "--local", "-"]
            pipe(["docker", "save", "--platform", platform, *missing], target, timeout_s=600)
        for image in missing:
            servers.on(server, *ctr, "label", full_name(image), labels[image])
        return len(missing)

    with ThreadPoolExecutor() as pool:
        return max(pool.map(load_into, servers.NAMES))


def full_name(image: str) -> str:
    """The name that Kubernetes uses: redis is docker.io/library/redis."""
    registry, slash, _ = image.partition("/")
    if not slash:
        return f"docker.io/library/{image}"
    return image if "." in registry else f"docker.io/{image}"


def delete_own() -> None:
    for name in OWN:
        images = run(["docker", "image", "ls", "--quiet", "--filter", f"reference=dbaas-platform/{name}"]).split()
        if images:
            run(["docker", "image", "rm", "--force", *set(images)])
