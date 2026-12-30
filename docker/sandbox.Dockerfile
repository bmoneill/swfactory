# Generic sandbox image: Python, git and pytest, no project dependencies (this repo is a template).
# A target's test_cmd also runs in a fresh checkout when its branch is merged, so whatever it needs must be in the
# image. For a project with dependencies, build an image of your own on top of this one (factory.Dockerfile is an
# example) and name it in the target's `sandbox`.
# With network access (`network`), agents can also install packages into a virtualenv in the workspace (/work/.venv),
# which this image puts first on PATH. It lasts only as long as that workspace.
# Build: docker build -t factory-sandbox:latest -f docker/sandbox.Dockerfile .
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pytest
# Containers run as the host UID, so git needs a global identity and must trust /work.
RUN git config --system user.name factory && git config --system user.email factory@localhost \
    && git config --system --add safe.directory /work
ENV VIRTUAL_ENV=/work/.venv PATH=/work/.venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1
