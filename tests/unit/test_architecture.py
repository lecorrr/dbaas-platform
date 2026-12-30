"""Which part may use which. ARCHITECTURE.md says the same in words."""

import ast
from pathlib import Path

SOURCE = Path(__file__).parents[2] / "src"


def imported(folder: str) -> set[str]:
    names = set()
    for file in (SOURCE / folder).rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Import):
                names |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
    return names


def test_the_core_decides_and_touches_nothing_outside() -> None:
    harmless = {
        "base64",
        "collections",
        "collections.abc",
        "dataclasses",
        "datetime",
        "enum",
        "hashlib",
        "json",
        "re",
        "typing",
    }
    assert {name for name in imported("dbaas/core") if not name.startswith("dbaas.core")} <= harmless


def test_the_product_knows_nothing_of_the_lab() -> None:
    assert not {name for name in imported("dbaas") if name.startswith("dbaas_lab")}


def test_what_runs_beside_every_redis_changes_only_with_itself() -> None:
    """When it does, each of them starts anew."""
    assert {name for name in imported("dbaas_archiver") if name.startswith("dbaas")} == {
        "dbaas_archiver",
        "dbaas_archiver.aof",
        "dbaas_archiver.archiver",
        "dbaas_archiver.fetching",
        "dbaas_archiver.layout",
        "dbaas_archiver.server",
        "dbaas_archiver.session",
        "dbaas_archiver.store",
    }
