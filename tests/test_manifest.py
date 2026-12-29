"""Manifest conformance checks for ZvukProvider."""

from __future__ import annotations

import json
from pathlib import Path

from subshim_provider_zvuk import __version__
from subshim_provider_zvuk.provider import ZvukProvider


def _manifest_path() -> Path:
    import subshim_provider_zvuk.provider as provider_module

    return Path(provider_module.__file__).resolve().parent / "manifest.json"


def test_manifest_file_exists_next_to_module() -> None:
    """manifest.json ships next to the provider module as package data."""
    assert _manifest_path().is_file()


def test_manifest_static_metadata() -> None:
    """The manifest has static metadata only and no capabilities key."""
    data = json.loads(_manifest_path().read_text(encoding="utf-8"))
    assert data["id"] == "zvuk"
    assert data["name"] == "Zvuk"
    assert data["version"] == __version__
    assert data["stage"] == "beta"
    assert data["requirements"] == [
        "zvuk-music[async]==0.6.6",
        "subshim>=1.3.0",
        "httpx>=0.27.0",
    ]
    assert "capabilities" not in data


def test_manifest_conformance_passes() -> None:
    """The testkit manifest check accepts the manifest when available."""
    try:
        from subshim.testkit.plugin import check_manifest
    except ImportError:
        return
    check_manifest(ZvukProvider)
