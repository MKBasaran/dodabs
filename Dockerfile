FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ARG VCS_REF=uncommitted
ARG SOURCE_SHA=not-recorded
LABEL org.opencontainers.image.revision=$VCS_REF
LABEL org.cs4295.source-sha256=$SOURCE_SHA
LABEL org.cs4295.agent-name="DoDa"

ENV HOME=/tmp/home \
    XDG_CACHE_HOME=/tmp/cache \
    PIP_CACHE_DIR=/tmp/pip-cache \
    PYTHONPYCACHEPREFIX=/tmp/pycache \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
# Tests of challenge code run inside the image. No runtime installations.
COPY requirements-image.txt /app/requirements-image.txt
RUN python -m pip install --no-cache-dir -r /app/requirements-image.txt
COPY harness /app/harness
COPY tests /app/tests
COPY devtools /app/devtools
COPY Dockerfile .dockerignore /app/build-inputs/

USER 10001:10001
ENTRYPOINT ["python", "-m", "harness"]
