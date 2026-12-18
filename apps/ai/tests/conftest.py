"""Shared fixtures for the AI tests."""

import pytest

from apps.ai import client


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Make the client's retry and busy waits instant."""
    monkeypatch.setattr(client, "_sleep", lambda seconds: None)
