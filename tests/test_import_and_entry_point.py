"""Smoke tests: package imports, metadata, and declared entry point."""

from __future__ import annotations

import importlib.metadata

from subshim_provider_zvuk import __version__
from subshim_provider_zvuk.provider import ZvukProvider


def test_package_imports() -> None:
    """The provider package exposes its version."""
    import subshim_provider_zvuk

    assert subshim_provider_zvuk.__version__ == "0.2.0"


def test_distribution_version_matches_package() -> None:
    """The built distribution metadata matches the package version."""
    dist = importlib.metadata.distribution("subshim-provider-zvuk")
    assert dist.version == __version__


def test_entry_point_declared() -> None:
    """The subshim.providers entry point resolves to ZvukProvider."""
    dist = importlib.metadata.distribution("subshim-provider-zvuk")
    matches = [
        ep
        for ep in dist.entry_points
        if ep.group == "subshim.providers" and ep.name == "zvuk"
    ]
    assert len(matches) == 1
    assert matches[0].value == "subshim_provider_zvuk.provider:ZvukProvider"
    assert matches[0].load() is ZvukProvider


def test_provider_identity() -> None:
    """The provider advertises the expected id and human-readable name."""
    assert ZvukProvider.id == "zvuk"
    assert ZvukProvider.name == "Zvuk"
