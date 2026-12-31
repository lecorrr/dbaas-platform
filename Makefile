.DEFAULT_GOAL := help
.PHONY: help up status drill measure rebuild stop purge check lint test mutants test-lab

# A global PYTHONPATH, such as the one a sourced ROS 2 setup sets, would put its packages and pytest plugins ahead of
# the virtual environment's.
unexport PYTHONPATH

# --locked: exactly the versions in uv.lock, or an error.
RUN := uv run --locked
SCRIPTS := lab/server.sh lab/second-site.sh src/dbaas/check.sh \
	src/dbaas/pod/redis.sh src/dbaas/pod/sentinel.sh src/dbaas/pod/ready.sh

help:
	@echo "up                  build the lab, start it, or bring it up to date"
	@echo "status              one look at everything"
	@echo "drill               the list of drills"
	@echo "drill NAME=...      break something while customers write, and count what is lost"
	@echo "measure TIMES=3     all drills several times, and new tables in the README; after a power cut it goes on"
	@echo "rebuild             after all servers are lost: everything again, from the second site"
	@echo "stop                stop everything, which gives the memory back; the databases stay"
	@echo "purge               delete everything: servers, databases, images, keys"
	@echo
	@echo "check               lint, test, and look whether the tests notice faults that are made on purpose"
	@echo "test-lab            ask the running lab"

up status stop purge:
	$(RUN) dbaas-lab $@

drill:
	$(RUN) dbaas-lab drill $(NAME)

TIMES := 3
measure:
	$(RUN) dbaas-lab measure --times $(TIMES)

# FROM names a copy of what Kubernetes knew, if it should not be the newest one.
rebuild:
	$(RUN) dbaas-lab rebuild $(FROM)

check: lint test mutants

lint:
	$(RUN) ruff format --check .
	$(RUN) ruff check .
	$(RUN) mypy
	$(RUN) shellcheck -x $(SCRIPTS)
	@git ls-files '*.py' '*.sh' | xargs wc -l | awk '$$2 != "total" && $$1 > 500 {print $$2 " is too long:", $$1; long = 1} END {exit long}'

test:
	$(RUN) pytest

# From nothing each time: beside the results of an earlier run, mutmut leaves out the files that have changed since.
# It ends with 0 whatever survives, so the floor is checked here.
mutants:
	rm -rf mutants
	$(RUN) mutmut run
	$(RUN) mutmut export-cicd-stats
	$(RUN) python tests/mutants.py 0.99

test-lab:
	$(RUN) pytest tests/lab
