"""Short-lived JWTs that let a browser connect to the PowerSync service.

PowerSync never sees a Django session. The browser asks Django for a token
(``GET /api/v1/sync/token/``), Django signs one for ``request.user`` with an
Ed25519 key, and PowerSync checks the signature against the public key it
reads from ``GET /api/v1/sync/jwks.json``. The token's ``sub`` is the user's
primary key, which the sync streams read as ``auth.user_id()`` to decide
which workspaces' rows to send. See docs/decisions/0040-local-first-sync.md.

The feature is off while ``POWERSYNC_JWT_PRIVATE_KEY`` is empty: both
endpoints answer 404 and nothing else in Acta changes.
"""

import base64
import datetime
from functools import lru_cache
import hashlib

from django.conf import settings
from django.utils import timezone

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import jwt

ALGORITHM = "EdDSA"


def is_enabled() -> bool:
    """Tell whether a signing key is configured.

    Returns:
        ``True`` when ``POWERSYNC_JWT_PRIVATE_KEY`` holds a key.
    """
    return bool(settings.POWERSYNC_JWT_PRIVATE_KEY.strip())


@lru_cache(maxsize=4)
def _load_private_key(pem: str) -> Ed25519PrivateKey:
    """Parse and cache the PEM-encoded Ed25519 signing key.

    Args:
        pem: PKCS#8 PEM text. Literal ``\\n`` sequences are accepted so the
            key can live on one line of an ``.env`` file.

    Returns:
        The private key.

    Raises:
        TypeError: If the PEM holds a key that is not Ed25519.
    """
    key = serialization.load_pem_private_key(
        pem.replace("\\n", "\n").encode(),
        password=None,
    )
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError("POWERSYNC_JWT_PRIVATE_KEY must be an Ed25519 key")
    return key


def _b64url(raw: bytes) -> str:
    """Encode bytes as unpadded base64url, as JWK fields require.

    Args:
        raw: Bytes to encode.

    Returns:
        The encoded text.
    """
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _public_raw() -> bytes:
    """Return the raw 32-byte public key of the configured signing key.

    Returns:
        The public key bytes.
    """
    return (
        _load_private_key(settings.POWERSYNC_JWT_PRIVATE_KEY)
        .public_key()
        .public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    )


def key_id() -> str:
    """Derive a stable key id from the public key.

    Rotating the key changes the id, so PowerSync picks the matching key
    out of the JWKS while old and new keys are both published.

    Returns:
        The first 16 hex characters of the public key's SHA-256.
    """
    return hashlib.sha256(_public_raw()).hexdigest()[:16]


def jwks() -> dict:
    """Build the JSON Web Key Set PowerSync verifies tokens against.

    Returns:
        A JWKS document with the one public key.
    """
    return {
        "keys": [
            {
                "kty": "OKP",
                "crv": "Ed25519",
                "alg": ALGORITHM,
                "use": "sig",
                "kid": key_id(),
                "x": _b64url(_public_raw()),
            },
        ],
    }


def issue_token(user) -> tuple[str, datetime.datetime]:
    """Sign a PowerSync token for ``user``.

    The token carries no workspace list on purpose: membership is read by
    the sync streams from ``workspaces_workspacemember`` at sync time, so
    removing a member takes effect on the next checkpoint rather than when
    the token expires.

    Args:
        user: The authenticated user the token is for.

    Returns:
        The encoded JWT and the moment it expires.
    """
    now = timezone.now()
    expires_at = now + datetime.timedelta(
        seconds=settings.POWERSYNC_JWT_TTL,
    )
    token = jwt.encode(
        {
            "sub": str(user.pk),
            "aud": settings.POWERSYNC_JWT_AUDIENCE,
            "iat": int(now.timestamp()),
            "exp": int(expires_at.timestamp()),
        },
        _load_private_key(settings.POWERSYNC_JWT_PRIVATE_KEY),
        algorithm=ALGORITHM,
        headers={
            "kid": key_id(),
        },
    )
    return token, expires_at


def generate_private_key_pem() -> str:
    """Generate a fresh Ed25519 signing key.

    Returns:
        The key as PKCS#8 PEM text.
    """
    return (
        Ed25519PrivateKey.generate()
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode()
    )
