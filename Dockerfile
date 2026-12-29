# Two images: the operator, and a customer's program for the drills.
ARG PYTHON=python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

FROM ${PYTHON} AS packages
COPY --from=ghcr.io/astral-sh/uv:0.11.32@sha256:df4cae8f3a96d175e2e5f992e597550000edbe78fdc2594d5cd8de1a217f504c /uv /usr/local/bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/packages
WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --no-default-groups

FROM packages AS customer-packages
RUN uv sync --locked --no-install-project --no-default-groups --group customer

FROM ${PYTHON} AS program
ENV PATH=/packages/bin:$PATH PYTHONPATH=/program PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001

FROM program AS operator
COPY --from=packages /packages /packages
COPY src/dbaas /program/dbaas
CMD ["python", "-m", "dbaas.operator"]

FROM program AS customer
COPY --from=customer-packages /packages /packages
COPY src/dbaas_lab /program/dbaas_lab
CMD ["python", "-m", "dbaas_lab.customer"]
