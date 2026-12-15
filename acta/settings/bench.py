"""Performance-bench settings (S0).

Production-like where it matters for the numbers and relaxed where the
bench runs on plain HTTP on localhost:

* ``DEBUG = False`` and the default cached template loader, as in prod.
* ``CONN_MAX_AGE = 0``, as in prod, so connection counts are comparable.
  The prod connection pool is off unless ``DB_POOL_SIZE`` is set, so runs
  stay comparable with earlier reports; ``DB_POOL_SIZE=10`` measures the
  production setup.
* WhiteNoise serves static files straight from the finders, so the browser
  bench needs no ``collectstatic`` run.
* Cookies are not ``Secure`` and there is no HSTS, because the bench talks
  to ``http://127.0.0.1``.

Never deploy with this module. See docs/operations.md, "Performance bench".
"""

import os
import warnings

from .base import *  # noqa: F401,F403

DEBUG = False

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "bench-insecure-not-for-deploy")

ALLOWED_HOSTS = [
    "localhost",
    "127.0.0.1",
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "acta"),
        "USER": os.environ.get("POSTGRES_USER", "acta"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", "acta"),
        "HOST": os.environ.get("POSTGRES_HOST", "localhost"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": postgres_pool_options(0),  # noqa: F405
    }
}

MIDDLEWARE.insert(  # noqa: F405 — MIDDLEWARE comes from ``base.py``
    MIDDLEWARE.index("django.middleware.security.SecurityMiddleware") + 1,  # noqa: F405
    "whitenoise.middleware.WhiteNoiseMiddleware",
)
WHITENOISE_USE_FINDERS = True
WHITENOISE_AUTOREFRESH = False

EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

# WhiteNoise warns once per process that ``STATIC_ROOT`` is missing. The bench
# serves from the finders on purpose, so the warning is noise in every report.
warnings.filterwarnings(
    "ignore",
    message="No directory at",
)
