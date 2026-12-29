.DEFAULT_GOAL := help
.PHONY: help lint test mutants check

# A global PYTHONPATH, such as the one a sourced ROS 2 setup sets, would put its packages and pytest plugins ahead of
# the virtual environment's.
unexport PYTHONPATH

# --locked: exactly the versions in uv.lock, or an error.
RUN := uv run --locked
SCRIPTS := lab/server.sh src/dbaas/pod/redis.sh src/dbaas/pod/sentinel.sh src/dbaas/pod/ready.sh

help:
	@echo "check      lint, test, and look whether the tests notice faults that are made on purpose"

lint:
	$(RUN) ruff format --check .
	$(RUN) ruff check .
	$(RUN) mypy
	$(RUN) shellcheck -x $(SCRIPTS)
	@git ls-files '*.py' '*.sh' | xargs wc -l | awk '$$2 != "total" && $$1 > 500 {print $$2 " is too long:", $$1; long = 1} END {exit long}'

test:
	$(RUN) pytest

# mutmut ends with 0 whatever survives, so the floor is checked here.
mutants:
	$(RUN) mutmut run
	$(RUN) mutmut export-cicd-stats
	$(RUN) python tests/mutants.py 0.99

check: lint test mutants
