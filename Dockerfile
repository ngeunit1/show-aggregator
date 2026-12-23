# syntax=docker/dockerfile:1
FROM python:3.14-slim

# WITH_BROWSER=0 builds a much smaller image without headless Chromium;
# venues that set `fetch: browser` then fail with a clear message.
ARG WITH_BROWSER=1

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright

RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client ca-certificates libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

WORKDIR /app

# Dependencies first, so editing the source does not rebuild this layer.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$WITH_BROWSER" = "1" ]; then EXTRA="--extra browser"; else EXTRA=""; fi \
    && uv sync --frozen --no-dev --no-install-project $EXTRA

RUN if [ "$WITH_BROWSER" = "1" ]; then \
        /app/.venv/bin/playwright install --with-deps --only-shell chromium \
        && rm -rf /var/lib/apt/lists/*; \
    fi

COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$WITH_BROWSER" = "1" ]; then EXTRA="--extra browser"; else EXTRA=""; fi \
    && uv sync --frozen --no-dev $EXTRA

RUN useradd --create-home --uid 1000 shows \
    && mkdir -p /config /data/state /data/out \
    && chown -R shows:shows /data

USER shows
ENV PATH=/app/.venv/bin:$PATH \
    HOME=/home/shows \
    SHOWS_SPEC=/config/venues.yaml \
    SHOWS_STATE=/data/state \
    SHOWS_OUT=/data/out

VOLUME ["/data"]
ENTRYPOINT ["shows"]
CMD ["run"]
