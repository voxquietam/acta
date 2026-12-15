# Acta — common dev shortcuts.
#
# Usage: `make <target>`.  Most targets run inside the `web` service
# of docker-compose.  Don't add anything destructive without explicit
# user intent — see CLAUDE.md "Don't run on the user's behalf".

COMPOSE       := docker compose
COMPOSE_DEV   := docker compose -f docker-compose.yml -f docker-compose.dev.yml
EXEC          := $(COMPOSE) exec web
MANAGE        := $(EXEC) python manage.py

NODE_RUN      := docker run --rm -v "$(PWD):/work" -w /work node:20-alpine

# Minutes between the ``deploy`` Telegram heads-up and the disruptive
# rebuild. Override per run: ``make deploy WAIT=3`` (risky migration) /
# ``make deploy WAIT=1`` (quiet window). Fed to ``sleep <WAIT>m`` and the
# heads-up ETA so the two never drift.
WAIT          ?= 2

.PHONY: help up down restart logs build rebuild ps shell dbshell migrate \
	makemigrations createsuperuser test test-fast format lint pre-commit \
	i18n-extract i18n-compile build-js watch-js install-js ci-check deploy \
	backup-prerelease backup-daily restore show-pending-migrations bench \
	release release-patch release-minor release-major

help:
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
	  | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

# ---- Docker lifecycle ----------------------------------------------

up: ## start dev stack in background
	$(COMPOSE_DEV) up -d

down: ## stop stack (keep data volume)
	$(COMPOSE) down

restart: ## restart web only (templates pick up; venv state intact)
	$(COMPOSE) restart web

build: ## rebuild image without starting
	$(COMPOSE_DEV) build

rebuild: ## rebuild + start (after requirements/Dockerfile changes)
	$(COMPOSE_DEV) up -d --build

ps: ## show running containers
	$(COMPOSE) ps

logs: ## tail web logs
	$(COMPOSE) logs -f web

# ---- Django shortcuts ----------------------------------------------

shell: ## open a Django shell (IPython)
	$(MANAGE) shell

dbshell: ## open psql attached to the dev DB
	$(MANAGE) dbshell

migrate: ## apply pending migrations
	$(MANAGE) migrate

makemigrations: ## auto-generate migrations from model changes
	$(MANAGE) makemigrations

createsuperuser: ## create an admin user
	$(MANAGE) createsuperuser

# ---- Tests + formatting --------------------------------------------

test: ## run full pytest suite
	$(EXEC) pytest

test-fast: ## skip slow markers (when we have them)
	$(EXEC) pytest -m "not slow"

test-js: ## run vitest unit suite (static_src/js/lib/**/*.test.js)
	$(NODE_RUN) npm test

test-js-watch: ## vitest in watch mode for active TDD on frontend libs
	$(NODE_RUN) -it npm run test:watch

format: ## run black + isort over the repo
	$(EXEC) black .
	$(EXEC) isort .

lint: ## run flake8
	$(EXEC) flake8

pre-commit: ## run pre-commit on every file
	pre-commit run --all-files

# ---- i18n ----------------------------------------------------------

i18n-extract: ## scan code/templates for translatable strings
	$(MANAGE) makemessages -l uk

i18n-compile: ## compile .po into .mo for runtime
	$(MANAGE) compilemessages

# ---- Frontend bundle (description editor) --------------------------
# Runs Node in a throwaway container so the host doesn't need Node
# installed. See docs/decisions/0014-frontend-architecture.md for the
# bundling rationale (the editor is the only piece of the app that
# needs a build step; the rest stays on CDN).

install-js: ## install npm dependencies for the editor bundle
	$(NODE_RUN) npm install --no-audit --no-fund

build-js: ## bundle static_src/js/description_editor.js -> static/js/*.bundle.js
	$(NODE_RUN) npm run build:js

watch-js: ## rebuild the bundle on every save (Ctrl-C to stop)
	$(NODE_RUN) -it npm run watch:js

# ---- Frontend bundle (Tailwind CSS) --------------------------------
# Compiles ``static_src/css/main.css`` (with @tailwind directives) into
# a static stylesheet. Replaces the Tailwind Play CDN — pre-compiled
# CSS loads instantly with no in-browser JIT pass, so the dashboard
# no longer flashes unstyled HTML for ~200-500ms on cold load.

build-css: ## compile static_src/css/main.css -> static/css/main.bundle.css
	$(NODE_RUN) npm run build:css

watch-css: ## rebuild the stylesheet on every template/CSS save
	$(NODE_RUN) -it npm run watch:css

build-front: build-js build-css ## compile both bundles in one go

# ---- Lucide icon library -------------------------------------------
# Snapshots ``lucide-static``'s SVG files into a JSON manifest that
# ``apps/web/templatetags/lucide.py`` reads at import. The manifest is
# committed so deploy doesn't need ``node_modules``. Re-run when
# bumping the lucide-static version.

extract-icons: ## rebuild apps/web/lucide_icons.json from node_modules/lucide-static
	$(NODE_RUN) node -e "process.exit(0)" >/dev/null  # ensure docker is warm
	python3 scripts/extract_lucide.py

build-sprite: ## rebuild static/sprites/lucide.svg from referenced icons
	python3 scripts/build_lucide_sprite.py

.PHONY: build-sprite

# ---- CI-equivalent shortcuts ---------------------------------------
# Local analogue of ``.github/workflows/ci.yml``. ``make deploy`` is
# what the Deploy workflow runs on the prod VM; it still works by hand
# over SSH. See docs/deployment.md "CI/CD".

ci-check: ## lint + tests + frontend build + django check --deploy
	pre-commit run --all-files
	$(EXEC) pytest --create-db --tb=short -q
	$(NODE_RUN) npm ci --no-audit --no-fund
	$(NODE_RUN) npm run build:css
	$(NODE_RUN) npm run build:js
	$(EXEC) env DJANGO_SETTINGS_MODULE=acta.settings.prod \
		DJANGO_ALLOWED_HOSTS=actaspace.com \
		DJANGO_CSRF_TRUSTED_ORIGINS=https://actaspace.com \
		python manage.py check --deploy

# Branch to deploy. Defaults to ``master`` (the prod release branch);
# override with ``make deploy BRANCH=dev`` while gating a feature on
# the prod VM before it's merged. ``git reset --hard`` makes the call
# idempotent and tolerant of force-pushes.
BRANCH ?= master

deploy: ## (on prod VM) backup, fetch + reset to BRANCH (default master), rebuild
	@echo "[deploy] Telegram heads-up (branch $(BRANCH)) — restart in ~$(WAIT) min"
	@$(COMPOSE) exec -T web python manage.py notify_deploy --branch "$(BRANCH)" --commit "$$(git rev-parse --short HEAD)" --eta "~$(WAIT) min" || true
	@sleep $(WAIT)m
	@if [ -z "$$SKIP_BACKUP" ]; then \
		if [ "$(BRANCH)" = "master" ]; then \
			$(MAKE) backup-prerelease MODE=full KEEP=14 BRANCH=$(BRANCH); \
		else \
			$(MAKE) backup-prerelease MODE=db-only KEEP=7 BRANCH=$(BRANCH); \
		fi; \
	else \
		echo "[deploy] SKIP_BACKUP set — pre-deploy backup skipped"; \
	fi
	git fetch --tags origin $(BRANCH)
	git reset --hard origin/$(BRANCH)
	$(COMPOSE) up -d --build
	$(COMPOSE) exec -T web python manage.py setup_scheduled_jobs
	$(COMPOSE) exec -T web python manage.py telegram_set_webhook || true
	$(COMPOSE) ps

# ---- Releases ------------------------------------------------------
# Cut from dev: checks, bump pyproject + CHANGELOG, tag vX.Y.Z, push dev,
# fast-forward master, push the tag. No deploy. See scripts/release.sh
# and docs/release-playbook.md. SKIP_CHECKS=1 skips ``ci-check`` when CI
# is already green on the commit; YES=1 skips the prompt.

release: ## release an exact version: ``make release V=1.2.3``
	@test -n "$(V)" || { echo "usage: make release V=X.Y.Z  (or release-patch / release-minor / release-major)"; exit 2; }
	bash scripts/release.sh "$(V)"

release-patch: ## release X.Y.Z+1 (fixes only)
	bash scripts/release.sh patch

release-minor: ## release X.Y+1.0 (features, migrations)
	bash scripts/release.sh minor

release-major: ## release X+1.0.0 (breaking changes)
	bash scripts/release.sh major

# ---- Backups -------------------------------------------------------
# Pre-deploy snapshots live under ``$$ACTA_BACKUP_DIR`` (default
# ``/var/backups/acta``); see ``scripts/backup.sh`` for layout +
# manifest contents and ``docs/operations.md`` for the restore drill.
#
# ``deploy`` calls ``backup-prerelease`` itself, with MODE=full for
# master and MODE=db-only for any other branch. Run it manually before
# any risky migration or one-off DB change. Override the defaults via:
#   make backup-prerelease MODE=full KEEP=14
#   make backup-prerelease MODE=db-only KEEP=7

MODE ?= full
KEEP ?= 14

backup-prerelease: ## snapshot DB (+ media when MODE=full) into pre-deploy/
	bash scripts/backup.sh \
		--tag pre-deploy \
		--mode $(MODE) \
		--keep $(KEEP) \
		--target-sha "$$(git rev-parse origin/$(BRANCH) 2>/dev/null || echo unknown)"

bench: ## performance bench (server, concurrency, SSE) in the web container; see docs/operations.md
	$(EXEC) env DJANGO_SETTINGS_MODULE=acta.settings.bench python scripts/perf/run.py --skip-browser $(ARGS)

backup-daily: ## cron-ready snapshot: DB only into daily/ (retention 7)
	bash scripts/backup.sh --tag daily --mode db-only --keep 7

restore: ## restore a backup bundle: ``make restore FROM=/path/to/<ts>-<sha>``
	@test -n "$(FROM)" || { echo "usage: make restore FROM=<bundle-dir>"; exit 2; }
	bash scripts/restore.sh "$(FROM)"

show-pending-migrations: ## list migration files origin/$(BRANCH) introduces vs current HEAD
	@git fetch origin $(BRANCH) >/dev/null 2>&1 || true
	@diff_out="$$(git diff --name-only HEAD..origin/$(BRANCH) -- 'apps/*/migrations/*.py' | sort)"; \
	if [ -z "$$diff_out" ]; then \
		echo "(no migration changes between HEAD and origin/$(BRANCH))"; \
	else \
		echo "$$diff_out"; \
	fi
