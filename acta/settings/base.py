"""
Base settings shared between dev and prod.

Environment-specific overrides live in dev.py and prod.py.
"""

import os
from pathlib import Path
from urllib.parse import urlparse

from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _

BASE_DIR = Path(__file__).resolve().parent.parent.parent


# -----------------------------------------------------------------------------
# Core
# -----------------------------------------------------------------------------

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")

DEBUG = False

ALLOWED_HOSTS: list[str] = []

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

ROOT_URLCONF = "acta.urls"

ASGI_APPLICATION = "acta.asgi.application"

# SSE storage — see ADR 0015. Events are persisted so a reconnecting
# browser can replay what it missed by ``Last-Event-ID``. With Redis
# configured (below) they live in Redis Streams and SSE never touches
# Postgres; without it ``DjangoModelStorage`` keeps them in the DB, which
# costs several writes per event and is meant for minimal installs and
# the test suite only.
EVENTSTREAM_STORAGE_CLASS = "django_eventstream.storage.DjangoModelStorage"

# How long a reconnecting browser can still replay missed events; past
# that it gets ``stream-reset`` and refetches its page. ADR 0015: 24 h.
EVENTSTREAM_REPLAY_SECONDS = 24 * 60 * 60

# SSE channel authorization — restricts ``workspace-<id>`` channels
# to that workspace's members. See ``apps.workspaces.sse``.
EVENTSTREAM_CHANNELMANAGER_CLASS = "apps.workspaces.sse.WorkspaceChannelManager"

# -----------------------------------------------------------------------------
# Redis — fan-out bus and shared cache
# -----------------------------------------------------------------------------
# Two things in this app assumed there is exactly one web process, and
# neither said so out loud:
#
#   * ``send_event`` hands an event to the listeners held by the process
#     that wrote it. Anything written elsewhere — the qcluster jobs, a
#     ``manage.py`` command — lands in the event table and is only seen
#     by a client on its next reconnect, never live.
#   * ``django.core.cache`` with no ``CACHES`` is per-process memory, and
#     the MCP rate limiter counts in it (``apps.mcp.auth``). With two
#     workers the ceiling quietly doubles; with the stdio server running
#     too, it has a bucket of its own.
#
# Both are repaired by pointing them at the same Redis. It is optional
# on purpose: with ``REDIS_URL`` empty the app behaves exactly as it did
# before — correct for one worker, wrong for two — so a minimal install
# and the test suite need no broker.
REDIS_URL = os.environ.get("REDIS_URL", "").strip()

if REDIS_URL:
    _redis = urlparse(REDIS_URL)
    _redis_host = _redis.hostname or "redis"
    _redis_port = _redis.port or 6379

    # django_eventstream takes connection kwargs, not a URL, and uses the
    # connection for pub/sub only — where the database index is ignored.
    EVENTSTREAM_REDIS = {
        "host": _redis_host,
        "port": _redis_port,
    }

    # Event history for replay, in a database of its own (2) so flushing
    # the cache never drops it. See ``apps.workspaces.sse_storage``.
    EVENTSTREAM_STORAGE_CLASS = "apps.workspaces.sse_storage.RedisStreamStorage"
    EVENTSTREAM_STORAGE_URL = f"redis://{_redis_host}:{_redis_port}/2"

    # A database of its own, so flushing the cache can never take the
    # event bus with it.
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": f"redis://{_redis_host}:{_redis_port}/1",
        },
    }


# -----------------------------------------------------------------------------
# Applications
# -----------------------------------------------------------------------------

DJANGO_APPS = [
    # django-unfold replaces the look of django.contrib.admin and MUST be
    # listed before it so its templates take precedence.
    "unfold",
    "unfold.contrib.filters",
    "unfold.contrib.forms",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    # ``naturaltime`` for relative timestamps (e.g. "25 days ago") in the
    # activity log / comment timeline; ships uk translations.
    "django.contrib.humanize",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    "django_filters",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    # SSE real-time updates — see ADR 0015. Requires ASGI runtime.
    "django_eventstream",
    # Admin-managed scheduler for recurring jobs (archive / GC / cycle
    # notifications) — replaces host crontab. Runs via a ``qcluster``
    # process; schedules are editable in the admin. Uses the DB as broker
    # (no Redis). See ``Q_CLUSTER`` below and docs/operations.md.
    "django_q",
]

LOCAL_APPS = [
    "apps.accounts",
    "apps.workspaces",
    "apps.projects",
    "apps.tasks",
    "apps.cycles",
    "apps.milestones",
    "apps.recurring",
    "apps.meetings",
    "apps.labels",
    "apps.comments",
    "apps.activity",
    "apps.notifications",
    "apps.reactions",
    "apps.attachments",
    "apps.telegram",
    "apps.web",
    "apps.mcp",
    "apps.sync",
    "apps.agents",
    "apps.ai",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

# django-q2 — recurring-job scheduler. The DB doubles as the broker
# (``orm``), so there's no Redis to run; a single ``qcluster`` process polls
# it. ``catch_up`` False means jobs missed during downtime run once at the
# next tick, not all at once. Schedules live in the admin (Django Q →
# Scheduled tasks); seed them with ``manage.py setup_scheduled_jobs``.
Q_CLUSTER = {
    "name": "acta",
    "orm": "default",
    "workers": 2,
    # The ORM broker polls Postgres for queued tasks while idle; the default
    # 0.2 s is five queries a second around the clock. Two seconds is
    # unnoticeable for notifications and similarity rebuilds. The broker
    # stays on the ORM because Redis runs without persistence here, and a
    # queued notification must survive a Redis restart.
    "poll": 2,
    "timeout": 300,
    "retry": 600,
    "max_attempts": 1,
    "catch_up": False,
    "label": "Django Q",
}


# -----------------------------------------------------------------------------
# Middleware
# -----------------------------------------------------------------------------

MIDDLEWARE = [
    # GZip must sit at the top so it compresses the FINAL response after
    # every downstream middleware has had its say. Without it, dev shipped
    # /tasks/?view=table at 1.5 MB over the wire (vs ~250 KB gzipped); CSS
    # / JS bundles paid the same uncompressed tax. Sets ``Vary:
    # Accept-Encoding`` automatically. Note: BREACH-style attacks need a
    # reflected user-controlled string sharing a response with a secret —
    # Acta never echoes raw user input alongside CSRF tokens, so the risk
    # is theoretical for this app.
    #
    # ``GZipSkipSseMiddleware`` is a subclass that leaves
    # ``text/event-stream`` responses uncompressed — gzip's 32 KB window
    # was buffering individual SSE events, so peer kanban updates only
    # arrived on the next big payload (or page reload). The HTML / CSS /
    # JS compression behaviour is unchanged.
    "apps.web.middleware.GZipSkipSseMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # i18n: LocaleMiddleware reads cookie / Accept-Language; the custom
    # UserLanguageMiddleware after it overrides with User.language if set.
    # Both must run after AuthenticationMiddleware. See ADR 0018.
    "django.middleware.locale.LocaleMiddleware",
    "apps.accounts.middleware.UserLanguageMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    # Nudges legacy workspace-less page URLs to their canonical form
    # (ADR 0031). Must come after AuthenticationMiddleware — it needs
    # ``request.user`` to know which workspace is active.
    "apps.web.middleware.LegacyWorkspacePathRedirectMiddleware",
]


# -----------------------------------------------------------------------------
# Templates
# -----------------------------------------------------------------------------

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.web.context.workspace_nav",
                "acta.context_processors.app_version",
            ],
        },
    },
]


# -----------------------------------------------------------------------------
# Database — populated per environment
# -----------------------------------------------------------------------------

DATABASES: dict = {}


def postgres_pool_options(default_size: int) -> dict:
    """Return the ``OPTIONS`` that turn on psycopg's connection pool, or none.

    Django 5.1 keeps a per-process ``psycopg_pool.ConnectionPool`` when
    ``OPTIONS["pool"]`` is set. A request borrows a connection and hands it
    back when the request finishes, instead of opening a fresh one to
    Postgres every time, and the number of connections a process can open
    is capped at the pool size. ``CONN_MAX_AGE`` must stay ``0`` with it.

    Pair it with ``CONN_HEALTH_CHECKS = True``: with a pool Django turns
    that into a check on checkout, so a connection left dead by a Postgres
    restart is replaced instead of failing the request.

    The size comes from ``DB_POOL_SIZE`` (connections per process) and
    ``0`` turns the pool off. ``qcluster`` runs with it off: django-q forks
    its workers, and a pool's sockets and background threads do not survive
    a fork. Uvicorn starts its workers with ``spawn``, so each web worker
    builds a pool of its own.

    Args:
        default_size: Pool size used when ``DB_POOL_SIZE`` is not set.

    Returns:
        ``{"pool": {...}}`` for ``DATABASES[...]["OPTIONS"]``, or an empty
        dict when the pool is off.
    """
    size = int(os.environ.get("DB_POOL_SIZE", default_size))
    if size <= 0:
        return {}
    return {
        "pool": {
            "min_size": min(2, size),
            "max_size": size,
            # A request that finds every connection busy waits this long and
            # then fails with ``PoolTimeout`` rather than queueing forever.
            "timeout": float(os.environ.get("DB_POOL_TIMEOUT", "10")),
        },
    }


# -----------------------------------------------------------------------------
# Logging
# -----------------------------------------------------------------------------

# Django's built-in configuration hides its console handler behind
# ``require_debug_true`` and routes errors to ``mail_admins`` otherwise. With
# ``DEBUG = False`` and no ``ADMINS`` — which is production — the traceback of
# every 500 went nowhere at all: nothing in ``docker compose logs``, no mail,
# no file. Errors were only ever visible by reproducing them by hand against
# the live database, which is a bad way to run a service.
#
# So: one stderr handler, always on. The container log is the only sink we
# have, it is never shown to a user, and Django's traceback carries no local
# variables. ``django.request`` at ERROR gives unhandled exceptions with their
# full stack while leaving 4xx (logged there at WARNING) out — those are
# ordinary traffic and the proxy already records them.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "acta": {
            "format": "[{asctime}] {levelname} {name}: {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "acta",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
        # Uvicorn writes its own access line for every request; Django's
        # duplicate would double every entry in the container log.
        "django.server": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
    },
}


# -----------------------------------------------------------------------------
# Authentication
# -----------------------------------------------------------------------------

AUTH_USER_MODEL = "accounts.User"

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

SITE_ID = 1

# Password strength validation. allauth's signup form and the Settings
# password set/change views both delegate to Django's
# ``SetPasswordForm`` / ``PasswordChangeForm``, which run whatever
# validators are configured here — so this one list covers every path a
# password is set. Without it Django runs no checks at all (``123`` would
# be accepted).
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {
            "min_length": 8,
        },
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

LOGIN_REDIRECT_URL = "/"
ACCOUNT_LOGOUT_REDIRECT_URL = "/"

# Email — SMTP credentials supplied via env vars in prod (Gmail SMTP by
# default; swap for any provider by setting the four EMAIL_HOST_*
# variables). The dev settings module overrides to a console backend so
# local invite emails land in ``docker compose logs web`` instead of
# requiring SMTP credentials for every developer.
#
# Note the ``or`` pattern: ``os.environ.get("X", default)`` only honours
# the default when the var is *absent*, not when it's set to an empty
# string. Docker Compose's ``${EMAIL_PORT:-}`` pass-through passes ``""``
# when the .env doesn't define the var, so ``int("")`` would explode at
# import time. ``... or default`` collapses both cases into the same
# fallback.
EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND") or "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.environ.get("EMAIL_HOST") or "smtp.gmail.com"
EMAIL_PORT = int(os.environ.get("EMAIL_PORT") or "587")
EMAIL_USE_TLS = (os.environ.get("EMAIL_USE_TLS") or "true").lower() in {"1", "true", "yes"}
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER") or ""
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD") or ""
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL") or (EMAIL_HOST_USER or "no-reply@actaspace.com")
SERVER_EMAIL = DEFAULT_FROM_EMAIL

# Telegram bot — DM notification delivery (alternative to email, which
# nobody reads). All env-supplied; absent token = integration off (the
# settings UI shows a "not configured" state and nothing sends).
#   TELEGRAM_BOT_TOKEN     — from @BotFather.
#   TELEGRAM_BOT_USERNAME  — the bot's @handle (no @), for the t.me deep link.
#   TELEGRAM_WEBHOOK_SECRET — random string; guards the webhook path + header.
# Public base URL — absolute links built outside a request (Telegram DMs,
# invite emails, management commands). Empty falls back to relative / a
# provider default; set it in prod to the real https origin.
ACTA_PUBLIC_BASE_URL = os.environ.get("ACTA_PUBLIC_BASE_URL") or ""

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
TELEGRAM_BOT_USERNAME = os.environ.get("TELEGRAM_BOT_USERNAME") or ""
TELEGRAM_WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET") or ""

# Optional override for the ``notify_deploy`` heads-up (the ``make deploy``
# ~1-min warning). Empty (default) → the command fans the heads-up out to every
# linked ``TelegramAccount`` (enabled=True). Set to a single chat id (ops group
# or one person) to send only there instead.
TELEGRAM_DEPLOY_CHAT_ID = os.environ.get("TELEGRAM_DEPLOY_CHAT_ID") or ""

# Semantic neighbours — "this looks like a task you already have". Vectors
# come from an embedding host on the network (Ollama or an OpenAI-compatible
# gateway); with the URL empty the feature is
# simply off and every call site falls back to showing nothing (see
# docs/decisions/0034-task-similarity.md).
#
# The model matters more than it looks: Acta's tasks are written in
# Ukrainian, Russian and English at once, and an English-trained encoder
# cannot match a Russian question to a Ukrainian title. ``bge-m3`` was
# measured at 10/10 on that against ``nomic-embed-text``'s 3/10 — see
# ``scripts/eval_embedding_model.py``, which is how a replacement should be
# judged before it is set here. Changing the model invalidates every stored
# vector: rows embedded with another model are ignored until the backfill
# command rebuilds them.
ACTA_EMBEDDING_URL = os.environ.get("ACTA_EMBEDDING_URL") or ""
ACTA_EMBEDDING_MODEL = os.environ.get("ACTA_EMBEDDING_MODEL") or "bge-m3"
# Wire protocol: ``ollama`` (POST {url}/api/embed) or ``openai`` (POST
# {url}/embeddings, e.g. a LiteLLM gateway at http://host:4000/v1). Empty
# means "guess from the URL": one ending in ``/v1`` is OpenAI-compatible.
ACTA_EMBEDDING_API = os.environ.get("ACTA_EMBEDDING_API") or ""
# Sent as ``Authorization: Bearer <key>`` when set. A secret: lives only in
# the server's .env, never in the repo.
ACTA_EMBEDDING_API_KEY = os.environ.get("ACTA_EMBEDDING_API_KEY") or ""
# Seconds. The read path runs inside a user's request (the create dialog
# asks on every pause in typing), so it fails fast; the batch path is for
# the backfill command and may wait.
ACTA_EMBEDDING_TIMEOUT = float(os.environ.get("ACTA_EMBEDDING_TIMEOUT") or 5)
ACTA_EMBEDDING_BATCH_TIMEOUT = float(os.environ.get("ACTA_EMBEDDING_BATCH_TIMEOUT") or 120)

# Server-side chat model for the web UI's AI extras: TL;DR on tasks, epics
# and milestones, discussion summaries, create-dialog suggestions, search in
# plain words (apps/ai, docs/decisions/0047-server-ai.md). Optional in every
# sense: with ACTA_AI_MODEL empty, or ACTA_AI_ENABLED=0, every AI element is
# simply absent and nothing else changes. The URL and key fall back to the
# embedding gateway's, since one LiteLLM endpoint usually serves both. The
# embedding features above do not depend on any of this.
ACTA_AI_ENABLED = (os.environ.get("ACTA_AI_ENABLED") or "1").strip().lower() not in {"0", "false", "no", "off"}
ACTA_AI_URL = os.environ.get("ACTA_AI_URL") or ""
ACTA_AI_MODEL = os.environ.get("ACTA_AI_MODEL") or ""
ACTA_AI_API_KEY = os.environ.get("ACTA_AI_API_KEY") or ""
# Seconds per model call. Calls run on a background thread, never inside a
# request, so this bounds how long a panel can stay "thinking", not how
# long a page takes. A thinking model reading a long prompt (the dashboard
# and inbox insights) needs well over a minute on a shared gateway.
ACTA_AI_TIMEOUT = float(os.environ.get("ACTA_AI_TIMEOUT") or 150)
# Thinking models spend part of the budget on reasoning before the answer;
# with too little, the answer never starts and the panel fails.
ACTA_AI_MAX_TOKENS = int(os.environ.get("ACTA_AI_MAX_TOKENS") or 12288)
# Parallel model calls per web process; extra requests wait in a short queue.
ACTA_AI_CONCURRENCY = int(os.environ.get("ACTA_AI_CONCURRENCY") or 2)
# JSON merged into the request body of simple jobs (TL;DR, summaries, inbox
# and theme cards) to switch a thinking model's reasoning off, which makes
# them many times faster. Empty sends nothing. If the gateway rejects it,
# Acta retries with thinking on and stops sending it for a day.
ACTA_AI_NO_THINK_BODY = (
    os.environ.get("ACTA_AI_NO_THINK_BODY", '{"chat_template_kwargs": {"enable_thinking": false}}') or ""
)
# Optional JSON merged into every request body, for gateway-specific knobs
# such as '{"chat_template_kwargs": {"enable_thinking": false}}'.
ACTA_AI_EXTRA_BODY = os.environ.get("ACTA_AI_EXTRA_BODY") or ""
# Tests run jobs inline instead of on the background pool.
ACTA_AI_INLINE = False

# Project updates the AI writes and publishes on its own (apps/ai/project_updates.py,
# docs/decisions/0009-project-updates.md): a weekly one per active project once
# the slot below has passed, one per milestone that closes or slips, and a
# workspace round-up. Needs the chat model above; ACTA_AI_UPDATES_ENABLED=0
# stops the publishing without touching the other AI extras. The slot is read
# in ACTA_AI_UPDATES_TIME_ZONE; weekday 0 is Monday.
ACTA_AI_UPDATES_ENABLED = (os.environ.get("ACTA_AI_UPDATES_ENABLED") or "1").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}
ACTA_AI_UPDATES_TIME_ZONE = os.environ.get("ACTA_AI_UPDATES_TIME_ZONE") or "Europe/Kyiv"
ACTA_AI_UPDATES_WEEKDAY = int(os.environ.get("ACTA_AI_UPDATES_WEEKDAY") or 4)
ACTA_AI_UPDATES_HOUR = int(os.environ.get("ACTA_AI_UPDATES_HOUR") or 16)

# AI agent sessions (ADR 0045). A session nobody writes to for this long
# counts as finished: the next change opens a new one, and the scheduled
# sweep closes it.
ACTA_AGENT_SESSION_IDLE_MINUTES = int(os.environ.get("ACTA_AGENT_SESSION_IDLE_MINUTES") or 120)

# Local-first sync spike (PowerSync), docs/decisions/0040-local-first-sync.md.
# Off while the key is empty: the token and JWKS endpoints answer 404.
# ``manage.py powersync_keygen`` prints a key. ``POWERSYNC_URL`` is the
# public URL of the PowerSync service that browsers connect to.
POWERSYNC_URL = os.environ.get("POWERSYNC_URL") or ""
POWERSYNC_JWT_PRIVATE_KEY = os.environ.get("POWERSYNC_JWT_PRIVATE_KEY") or ""
POWERSYNC_JWT_AUDIENCE = os.environ.get("POWERSYNC_JWT_AUDIENCE") or "powersync"
# Seconds. Short on purpose: the client SDK refetches a token before expiry,
# and a leaked token is only good for this long.
POWERSYNC_JWT_TTL = int(os.environ.get("POWERSYNC_JWT_TTL") or 300)

# Public changelog link (sidebar version kicker). Override for forks.
CHANGELOG_URL = os.environ.get("ACTA_CHANGELOG_URL") or "https://github.com/voxquietam/acta/blob/master/CHANGELOG.md"

# allauth
ACCOUNT_LOGIN_METHODS = {"email", "username"}
# ``password1*`` is required — allauth 65 derives the LoginForm's
# password field from ``SIGNUP_FIELDS`` and silently drops it when
# ``password1`` isn't here. ``password2*`` keeps the confirm-on-signup.
ACCOUNT_SIGNUP_FIELDS = ["email*", "username*", "password1*", "password2*"]
ACCOUNT_EMAIL_VERIFICATION = "none"
# Signup is closed for v0.1.0 — admins create accounts via Django admin.
# See ``apps.accounts.adapters`` for the adapter implementation.
ACCOUNT_ADAPTER = "apps.accounts.adapters.NoSignupAccountAdapter"
SOCIALACCOUNT_ADAPTER = "apps.accounts.adapters.NoSignupSocialAccountAdapter"
SOCIALACCOUNT_AUTO_SIGNUP = True
# A Google login whose verified email matches an existing local account
# logs that user in (and links the social account) without requiring an
# invite. Google is a fully-trusted IdP for Acta (internal tool on Google
# Workspace), which is exactly the scenario these settings are meant for.
# First-time accounts still require a matching invite — see
# ``NoSignupSocialAccountAdapter``.
SOCIALACCOUNT_EMAIL_AUTHENTICATION = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = True
# Skip allauth's intermediate "You are about to sign in with Google"
# confirmation page (an unstyled GET interstitial) — clicking the button
# redirects straight to Google. Acceptable for an internal tool; the
# login-CSRF surface it guards against is negligible here.
SOCIALACCOUNT_LOGIN_ON_GET = True
SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "SCOPE": ["profile", "email"],
        "AUTH_PARAMS": {"access_type": "online"},
    },
}


# -----------------------------------------------------------------------------
# DRF
# -----------------------------------------------------------------------------

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        # ``ApiTokenAuthentication`` runs first so ``Authorization: Token
        # <secret>`` headers from programmatic clients (curl, scripts,
        # the planned MCP server) authenticate via the ``ApiToken``
        # model. SessionAuthentication remains the fallback for the
        # web UI (cookie-based) since it ignores Authorization headers
        # entirely.
        "apps.accounts.auth.ApiTokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination",
    "PAGE_SIZE": 50,
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
}


# -----------------------------------------------------------------------------
# Internationalization
# -----------------------------------------------------------------------------

LANGUAGE_CODE = "en"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

LANGUAGES = [
    ("en", _("English")),
    ("uk", _("Ukrainian")),
]
LOCALE_PATHS = [
    BASE_DIR / "locale",
]


# -----------------------------------------------------------------------------
# Static / media
# -----------------------------------------------------------------------------

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "static_collected"
STATICFILES_DIRS = [BASE_DIR / "static"]

# Uploaded files — attachments, inline editor images, user avatars. Stored
# on the local filesystem under MEDIA_ROOT (a folder on the VM, mounted to
# the ``acta-media`` Docker volume in production so files survive container
# rebuilds). The storage backend is chosen via ``STORAGES["default"]``
# (FileSystemStorage now, S3-compatible later) — see ADR 0025.
#
# Media is NOT served publicly: there is no ``/media/`` route in dev or
# prod. Every file is streamed by the auth-gated download view in
# ``apps.attachments`` after a workspace-membership check, so dev and prod
# behave identically. MEDIA_URL is nominal (Django wants a value for
# ``FieldFile.url``) and is not routed.
MEDIA_ROOT = Path(os.environ.get("DJANGO_MEDIA_ROOT", str(BASE_DIR / "media")))
MEDIA_URL = "/media/"


# -----------------------------------------------------------------------------
# File attachments (see docs/decisions/0025-file-storage.md)
# -----------------------------------------------------------------------------

# Per-category raw-upload size caps, in bytes. Images are re-encoded on
# upload, so their cap guards the *raw* upload, not the stored size;
# documents and archives are stored as-is and need more headroom. This is
# policy, not a DB constraint — change it with an edit + restart, no
# migration, and already-stored files are unaffected.
ATTACHMENT_MAX_UPLOAD_BYTES = {
    "image": 5 * 1024 * 1024,
    "document": 15 * 1024 * 1024,
    "archive": 15 * 1024 * 1024,
    # Generous: the avatar is downscaled to a 512px JPEG on upload anyway, so
    # we accept full-size phone photos and let the server compress them — the
    # cap only bounds Pillow's decode memory.
    "avatar": 20 * 1024 * 1024,
}

# Allowed upload types, grouped by category. The category selects the size
# cap above and whether the file is image-normalized. Extensions and the
# browser-supplied content type are advisory; the upload path sniffs the
# real content type and rejects mismatches. Category keys are internal
# codes and are never translated.
ATTACHMENT_ALLOWED_TYPES = {
    "image": {
        "extensions": [
            "png",
            "jpg",
            "jpeg",
            "gif",
            "webp",
            "svg",
        ],
        "content_types": [
            "image/png",
            "image/jpeg",
            "image/gif",
            "image/webp",
            "image/svg+xml",
        ],
    },
    "document": {
        "extensions": [
            "pdf",
            "txt",
            "md",
            "csv",
            "docx",
            "xlsx",
            "pptx",
            "ipynb",
        ],
        "content_types": [
            "application/pdf",
            "text/plain",
            "text/markdown",
            "text/csv",
            "application/x-ipynb+json",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ],
    },
    "archive": {
        "extensions": [
            "zip",
        ],
        "content_types": [
            "application/zip",
        ],
    },
}

# Image normalization bounds (Pillow). Uploaded raster images are
# downscaled so the long edge fits within the bound, re-encoded at
# ATTACHMENT_IMAGE_QUALITY, and stripped of EXIF (orientation applied
# first). SVG is vector and skips raster normalization. Avatars use the
# smaller square bound.
ATTACHMENT_IMAGE_MAX_EDGE = 2048
ATTACHMENT_AVATAR_MAX_EDGE = 512
ATTACHMENT_IMAGE_QUALITY = 85

# Serving offload backend for the auth-gated download view (ADR 0025):
#   "simple" — stream via Django's FileResponse. Correct on any proxy,
#              including the current Traefik-only prod stack and dev.
#   "nginx"  — return X-Accel-Redirect and let an nginx sidecar stream the
#              bytes (frees the ASGI worker). Requires that sidecar; the
#              admin's Traefik edge alone cannot do this.
# Switching backends never changes the view code — only this setting (and
# the deployment topology for "nginx").
ATTACHMENT_SENDFILE_BACKEND = os.environ.get("DJANGO_SENDFILE_BACKEND", "simple")
# Internal location prefix the nginx sidecar maps onto MEDIA_ROOT; only
# consulted when ATTACHMENT_SENDFILE_BACKEND == "nginx".
ATTACHMENT_SENDFILE_NGINX_LOCATION = "/media-internal/"


# -----------------------------------------------------------------------------
# django-unfold (admin theme)
# -----------------------------------------------------------------------------

UNFOLD = {
    "SITE_TITLE": "Acta",
    "SITE_HEADER": "Acta",
    "SITE_SUBHEADER": "task tracker · admin",
    "SITE_SYMBOL": "checklist",
    "SITE_URL": "/",
    "SHOW_HISTORY": True,
    "SHOW_VIEW_ON_SITE": False,
    "SHOW_BACK_BUTTON": True,
    "COLORS": {
        "primary": {
            "50": "250 245 255",
            "100": "243 232 255",
            "200": "233 213 255",
            "300": "216 180 254",
            "400": "192 132 252",
            "500": "168 85 247",
            "600": "147 51 234",
            "700": "126 34 206",
            "800": "107 33 168",
            "900": "88 28 135",
            "950": "59 7 100",
        },
    },
    "SIDEBAR": {
        "show_search": True,
        "show_all_applications": True,
        "navigation": [
            {
                "title": _("Workspace"),
                "separator": True,
                "items": [
                    {
                        "title": _("Workspaces"),
                        "icon": "domain",
                        "link": reverse_lazy("admin:workspaces_workspace_changelist"),
                    },
                    {
                        "title": _("Members"),
                        "icon": "group",
                        "link": reverse_lazy("admin:workspaces_workspacemember_changelist"),
                    },
                    {
                        "title": _("Invites"),
                        "icon": "mail",
                        "link": reverse_lazy("admin:workspaces_workspaceinvite_changelist"),
                    },
                ],
            },
            {
                "title": _("Projects"),
                "separator": True,
                "items": [
                    {
                        "title": _("Projects"),
                        "icon": "folder",
                        "link": reverse_lazy("admin:projects_project_changelist"),
                    },
                    {
                        "title": _("Project updates"),
                        "icon": "campaign",
                        "link": reverse_lazy("admin:projects_projectupdate_changelist"),
                    },
                ],
            },
            {
                "title": _("Tasks"),
                "separator": True,
                "items": [
                    {
                        "title": _("Tasks"),
                        "icon": "task",
                        "link": reverse_lazy("admin:tasks_task_changelist"),
                    },
                    {
                        "title": _("Comments"),
                        "icon": "chat",
                        "link": reverse_lazy("admin:comments_comment_changelist"),
                    },
                    {
                        "title": _("Labels"),
                        "icon": "sell",
                        "link": reverse_lazy("admin:labels_label_changelist"),
                    },
                    {
                        "title": _("Label groups"),
                        "icon": "category",
                        "link": reverse_lazy("admin:labels_labelgroup_changelist"),
                    },
                ],
            },
            {
                "title": _("Activity"),
                "separator": True,
                "items": [
                    {
                        "title": _("Activity log"),
                        "icon": "timeline",
                        "link": reverse_lazy("admin:activity_activitylog_changelist"),
                    },
                ],
            },
            {
                "title": _("System"),
                "separator": True,
                "collapsible": True,
                "items": [
                    {
                        "title": _("Users"),
                        "icon": "person",
                        "link": reverse_lazy("admin:accounts_user_changelist"),
                    },
                    {
                        "title": _("Groups"),
                        "icon": "shield_person",
                        "link": reverse_lazy("admin:auth_group_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("Sites"),
                        "icon": "public",
                        "link": reverse_lazy("admin:sites_site_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("Email addresses"),
                        "icon": "alternate_email",
                        "link": reverse_lazy("admin:account_emailaddress_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("Social apps"),
                        "icon": "key",
                        "link": reverse_lazy("admin:socialaccount_socialapp_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("Social accounts"),
                        "icon": "account_circle",
                        "link": reverse_lazy("admin:socialaccount_socialaccount_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                ],
            },
        ],
    },
}
