"""What the pages name has to exist: links, commands, drills and files."""

import re
import tomllib
from pathlib import Path

import pytest

from dbaas.cli import _parser
from dbaas_lab.drills import DRILLS
from dbaas_lab.losses import MAY_MISS_S

ROOT = Path(__file__).parents[2]
PAGES = [*ROOT.glob("*.md"), *ROOT.glob("docs/*.md")]
LINK = re.compile(r"\]\((?!https?://)([^)#]*)(?:#([^)]*))?\)")
CODE = re.compile(r"```.*?```|`[^`\n]+`", re.DOTALL)
OUR_PATHS = re.compile(r"(?<![\w./-])(?:src|tests|lab|deploy|docs)/[\w./-]*\w")


def named(pattern: str, page: Path) -> set[str]:
    """What a pattern finds in the code of a page. In its sentences "make sure" is no command."""
    return {name for code in CODE.findall(page.read_text()) for name in re.findall(pattern, code)}


def anchors(page: Path) -> set[str]:
    """The way GitHub makes them out of headings."""
    headings = re.findall(r"^#+ (.+)$", re.sub(r"```.*?```", "", page.read_text(), flags=re.DOTALL), re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


@pytest.fixture(params=PAGES, ids=lambda page: str(page.relative_to(ROOT)))
def page(request: pytest.FixtureRequest) -> Path:
    path: Path = request.param
    return path


def test_every_link_leads_somewhere(page: Path) -> None:
    for path, anchor in LINK.findall(page.read_text()):
        target = (page.parent / path).resolve() if path else page
        assert target.exists(), path
        assert not anchor or anchor in anchors(target), f"{path}#{anchor}"


def test_every_command_exists(page: Path) -> None:
    makefile = (ROOT / "Makefile").read_text()
    targets = set(re.findall(r"^([a-z][a-z -]*):", makefile, re.MULTILINE))
    assert named(r"\bmake ([a-z][a-z-]*)", page) <= {name for line in targets for name in line.split()}
    assert named(r"NAME=([a-z-]+)", page) <= DRILLS.keys()
    commands = next(action.choices for action in _parser()._actions if action.choices)
    assert named(r"\bdbaas ([a-z]+)", page) <= set(commands or [])


@pytest.mark.parametrize("name", ["README.md", "README.uk.md", "docs/backups.md", "docs/for-customers.md"])
def test_the_pages_promise_what_the_drills_hold_to(name: str) -> None:
    promised = re.findall(r"(?:last|up to|останніх)\s+(\d+)", (ROOT / name).read_text())
    assert {f"{seconds:.0f}" for seconds in MAY_MISS_S.values()} <= set(promised)


def test_the_pipeline_runs_every_drill() -> None:
    pipeline = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert re.findall(r"make drill NAME=([a-z-]+)", pipeline) == list(DRILLS)


def test_the_changelog_begins_with_this_version() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    versions = re.findall(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text(), re.MULTILINE)
    assert versions[0] == project["version"]


def test_every_file_exists(page: Path) -> None:
    for path in named(OUR_PATHS.pattern, page):
        assert (ROOT / path).exists(), path
