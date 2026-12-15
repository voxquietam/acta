"""``postgres_pool_options``: the Postgres connection pool setting (S2)."""

import pytest

from acta.settings.base import postgres_pool_options


class TestPostgresPoolOptions:
    def test_uses_the_default_size_without_the_env_var(self, monkeypatch):
        """With ``DB_POOL_SIZE`` unset the caller's default sizes the pool."""
        monkeypatch.delenv("DB_POOL_SIZE", raising=False)
        monkeypatch.delenv("DB_POOL_TIMEOUT", raising=False)

        assert postgres_pool_options(10) == {
            "pool": {
                "min_size": 2,
                "max_size": 10,
                "timeout": 10.0,
            },
        }

    def test_env_var_overrides_the_default(self, monkeypatch):
        """``DB_POOL_SIZE`` and ``DB_POOL_TIMEOUT`` win over the defaults."""
        monkeypatch.setenv("DB_POOL_SIZE", "4")
        monkeypatch.setenv("DB_POOL_TIMEOUT", "2.5")

        pool = postgres_pool_options(10)["pool"]

        assert pool["max_size"] == 4
        assert pool["timeout"] == 2.5

    @pytest.mark.parametrize(
        "size",
        [
            "0",
            "-1",
        ],
    )
    def test_zero_or_less_turns_the_pool_off(self, monkeypatch, size):
        """qcluster sets ``DB_POOL_SIZE=0`` and must get plain connections."""
        monkeypatch.setenv("DB_POOL_SIZE", size)

        assert postgres_pool_options(10) == {}

    def test_min_size_never_exceeds_max_size(self, monkeypatch):
        """A pool of one keeps one connection, not a minimum of two."""
        monkeypatch.setenv("DB_POOL_SIZE", "1")

        pool = postgres_pool_options(10)["pool"]

        assert pool["min_size"] == 1
        assert pool["max_size"] == 1
