"""Shared pytest fixtures for the Zvuk provider tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clear_zvuk_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests isolated from a real token in the environment."""
    monkeypatch.delenv("SUBSHIM_ZVUK_TOKEN", raising=False)
    monkeypatch.delenv("SUBSHIM_ZVUK_QUALITY", raising=False)
