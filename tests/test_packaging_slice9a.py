"""Verify pyproject optional dependency groups for Slice 9A."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_optional_dependency_groups_layout() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    core_deps = " ".join(project["dependencies"]).lower()
    assert "pyarrow" not in core_deps
    assert "zstandard" not in core_deps

    groups = project["optional-dependencies"]
    assert any("curl" in d for d in groups["http"]), "http group must include curl_cffi"
    assert any("httpx" in d for d in groups["http"])

    lake = groups["lake"]
    assert any(d.startswith("pyarrow>=15") for d in lake)
    assert any(d.startswith("zstandard>=0.22") for d in lake)

    all_group = " ".join(groups["all"]).lower()
    for needle in ("httpx", "curl", "openpyxl", "pyarrow", "zstandard", "pytest", "ruff"):
        assert needle in all_group, f"missing {needle} in [all]"
    # [all] deliberately excludes heavy browser/media packages.
    assert "playwright" not in all_group and "yt-dlp" not in all_group


def test_environment_yml_declares_yggdrasil_py311() -> None:
    text = (REPO_ROOT / "environment.yml").read_text(encoding="utf-8")
    assert "name: Yggdrasil" in text
    assert "python=3.11" in text
    assert ".[all]" in text
