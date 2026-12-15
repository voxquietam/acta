# syntax=docker/dockerfile:1.7

# --- Stage 1: frontend bundle ---------------------------------------------
# Compiles Tailwind (``static/css/main.bundle.css``) and bundles TipTap
# (``static/js/description_editor.bundle.js``). Runs in node:20-alpine so
# the final python image stays slim. Outputs are COPY'd into the python
# stage below, overwriting anything pre-built in the repo — CI is the
# source of truth for shipped assets.
FROM node:20-alpine AS frontend
WORKDIR /build

COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm \
    npm ci --no-audit --no-fund

# Sources Tailwind's content scanner needs to find used classes.
# Keep this list aligned with ``content:`` in tailwind.config.js. The
# prose config is a sibling build that compiles the editor stylesheet
# (``static/css/prose.bundle.css``); ``npm run build:css`` chains both
# tailwindcss invocations so the image needs both configs to be present.
COPY tailwind.config.js ./
COPY tailwind.prose.config.js ./
# Post-build steps: the prose bundle drops its ``not-prose`` guard, and
# the local-first bundle trims PowerSync's worker assets (ADR 0042).
COPY scripts/strip_not_prose.js scripts/copy_powersync_worker.js ./scripts/
COPY static_src/ ./static_src/
COPY templates/ ./templates/
COPY apps/ ./apps/
COPY static/ ./static/

RUN npm run build:css && npm run build:js

# --- Stage 2: python runtime ----------------------------------------------
FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    PATH="/root/.local/bin:${PATH}"

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
      curl build-essential libpq-dev gettext \
    && rm -rf /var/lib/apt/lists/* \
    && curl -LsSf https://astral.sh/uv/install.sh | sh

COPY requirements/ /app/requirements/
ARG REQUIREMENTS=requirements/prod.txt
RUN --mount=type=cache,target=/root/.cache/uv,sharing=locked \
    uv pip install --system -r ${REQUIREMENTS}

COPY . /app/

# Overwrite repo-committed bundles with the freshly built ones from the
# frontend stage. The committed copies in git stay as a fallback for
# dev environments that skip the docker build.
COPY --from=frontend /build/static/css/main.bundle.css /app/static/css/main.bundle.css
COPY --from=frontend /build/static/css/prose.bundle.css /app/static/css/prose.bundle.css
COPY --from=frontend /build/static/js/description_editor.bundle.js /app/static/js/description_editor.bundle.js
COPY --from=frontend /build/static/js/reactions.bundle.js /app/static/js/reactions.bundle.js
# Local-first All Tasks prototype (ADR 0041): not committed, built only here.
COPY --from=frontend /build/static/js/local_first.bundle.js /app/static/js/local_first.bundle.js
COPY --from=frontend /build/static/local_first/ /app/static/local_first/
COPY --from=frontend /build/static/js/acta.min.js /app/static/js/acta.min.js

RUN chmod +x /app/docker-entrypoint.sh

EXPOSE 8000

# The entrypoint runs migrations, compiles translations, and collects static
# assets before exec'ing CMD. ``docker-compose.dev.yml`` overrides CMD with
# ``runserver`` for local development — the entrypoint still runs first so
# dev containers also get a fresh migrate / compilemessages / collectstatic.
ENTRYPOINT ["/app/docker-entrypoint.sh"]
# Worker count is env-driven (``UVICORN_WORKERS``, default 3). Shell form so
# the var expands at runtime — the entrypoint ``exec "$@"``s this, so the
# inner ``sh`` reads it from the container env. NB: each worker is a full
# Django process (~300–400 MB) with its own Postgres pool of
# ``DB_POOL_SIZE`` connections; SSE fans out across workers over Redis.
# Watch RAM and the ``max_connections`` budget in docker-compose.yml when
# changing it.
CMD ["sh", "-c", "uvicorn acta.asgi:application --host 0.0.0.0 --port 8000 --workers ${UVICORN_WORKERS:-3}"]
