# Generic sandbox image: Python + git, no project dependencies (this repo is a template).
# Agents install a target's dependencies themselves, into a virtualenv in the workspace (/work/.venv),
# which this image puts first on PATH. That needs network access: set `network` for the target.
# Build: docker build -t factory-sandbox:latest -f docker/sandbox.Dockerfile .
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
# Containers run as the host UID, so git needs a global identity and must trust /work.
RUN git config --system user.name factory && git config --system user.email factory@localhost \
    && git config --system --add safe.directory /work
ENV VIRTUAL_ENV=/work/.venv PATH=/work/.venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1
