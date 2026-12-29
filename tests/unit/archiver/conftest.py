from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path

import pytest
from unit.archiver.fakes import Pod


@pytest.fixture
def new_pod(tmp_path: Path) -> Iterator[Callable[..., Pod]]:
    with ExitStack() as pods:
        yield lambda **settings: pods.enter_context(Pod(tmp_path, **settings))


@pytest.fixture
def pod(new_pod: Callable[..., Pod]) -> Pod:
    return new_pod()
