"""PowerSync token issuer and JWKS endpoint (local-first spike, ADR 0040)."""

import base64

from django.urls import reverse

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
import jwt
import pytest

from apps.accounts.tests.factories import UserFactory
from apps.sync import tokens


@pytest.fixture
def signing_key(settings):
    """Configure a fresh signing key for the test.

    Args:
        settings: pytest-django settings fixture.

    Returns:
        The PEM text set as ``POWERSYNC_JWT_PRIVATE_KEY``.
    """
    pem = tokens.generate_private_key_pem()
    settings.POWERSYNC_JWT_PRIVATE_KEY = pem
    settings.POWERSYNC_URL = "https://sync.example.test"
    return pem


def _public_key_from_jwks(document):
    """Rebuild the Ed25519 public key a JWKS document publishes.

    Args:
        document: Decoded JWKS.

    Returns:
        The public key.
    """
    raw = document["keys"][0]["x"]
    return Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))


@pytest.mark.django_db
class TestDisabled:
    def test_token_endpoint_is_404_without_key(self, client, settings):
        settings.POWERSYNC_JWT_PRIVATE_KEY = ""
        client.force_login(UserFactory())
        assert client.get(reverse("api_v1:sync-token")).status_code == 404

    def test_jwks_is_404_without_key(self, client, settings):
        settings.POWERSYNC_JWT_PRIVATE_KEY = ""
        assert client.get(reverse("api_v1:sync-jwks")).status_code == 404


@pytest.mark.django_db
class TestTokenEndpoint:
    def test_requires_authentication(self, client, signing_key):
        assert client.get(reverse("api_v1:sync-token")).status_code in {
            401,
            403,
        }

    def test_token_verifies_against_published_jwks(self, client, signing_key):
        user = UserFactory()
        client.force_login(user)
        response = client.get(reverse("api_v1:sync-token"))
        assert response.status_code == 200
        body = response.json()
        assert body["endpoint"] == "https://sync.example.test"

        document = client.get(reverse("api_v1:sync-jwks")).json()
        header = jwt.get_unverified_header(body["token"])
        assert header["kid"] == document["keys"][0]["kid"]
        claims = jwt.decode(
            body["token"],
            _public_key_from_jwks(document),
            algorithms=[
                "EdDSA",
            ],
            audience="powersync",
        )
        assert claims["sub"] == str(user.pk)
        assert claims["exp"] - claims["iat"] == 300

    def test_token_from_another_key_is_rejected(self, client, signing_key, settings):
        client.force_login(UserFactory())
        document = client.get(reverse("api_v1:sync-jwks")).json()
        settings.POWERSYNC_JWT_PRIVATE_KEY = tokens.generate_private_key_pem()
        foreign = client.get(reverse("api_v1:sync-token")).json()["token"]
        with pytest.raises(jwt.InvalidSignatureError):
            jwt.decode(
                foreign,
                _public_key_from_jwks(document),
                algorithms=[
                    "EdDSA",
                ],
                audience="powersync",
            )


class TestKeyLoading:
    def test_single_line_env_form_is_accepted(self, settings):
        pem = tokens.generate_private_key_pem()
        settings.POWERSYNC_JWT_PRIVATE_KEY = pem.strip().replace("\n", "\\n")
        assert tokens.jwks()["keys"][0]["crv"] == "Ed25519"

    def test_key_id_changes_with_the_key(self, settings):
        settings.POWERSYNC_JWT_PRIVATE_KEY = tokens.generate_private_key_pem()
        first = tokens.key_id()
        settings.POWERSYNC_JWT_PRIVATE_KEY = tokens.generate_private_key_pem()
        assert tokens.key_id() != first

    def test_non_ed25519_key_is_refused(self, settings):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        pem = (
            ec.generate_private_key(ec.SECP256R1())
            .private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            .decode()
        )
        settings.POWERSYNC_JWT_PRIVATE_KEY = pem
        with pytest.raises(TypeError):
            tokens.jwks()
