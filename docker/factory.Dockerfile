# Sandbox image for the factory target: the generic image plus this repository's own dependencies, so its test_cmd
# needs no install step and no network. Rebuild it when the dependencies in pyproject.toml change.
# Build the generic image first, then: docker build -t factory-sandbox-self:latest -f docker/factory.Dockerfile .
FROM factory-sandbox:latest
COPY pyproject.toml /tmp/build/
RUN python -c "import tomllib; p = tomllib.load(open('/tmp/build/pyproject.toml', 'rb'))['project']; \
print(*p['dependencies'], *p['optional-dependencies']['dev'], sep='\n')" > /tmp/build/requirements.txt \
    && pip install --no-cache-dir -r /tmp/build/requirements.txt && rm -r /tmp/build
# What `pip install -e` would do, for the worktree that is mounted at run time.
RUN echo /work/src > "$(python -c 'import site; print(site.getsitepackages()[0])')/factory.pth"
