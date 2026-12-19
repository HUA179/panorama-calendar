"""Packaging filter checks to prevent leaking local state or secrets."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


def _load_build_snapshot() -> ModuleType:
    """Load ``scripts/build_snapshot.py`` without running ``main()``."""
    script = Path(__file__).parents[2] / "scripts" / "build_snapshot.py"
    spec = importlib.util.spec_from_file_location("build_snapshot", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "relative_path",
    [
        ".env",
        ".env.local",
        ".state/config",
        "public/index.html",
        "foo.ics.tmp",
        "00-给审阅者-Gemini-先读我.md",
    ],
)
def test_should_skip_sensitive_and_temp_paths(relative_path: str) -> None:
    """Local secrets, build output dirs, temp files and review notes are excluded."""
    module = _load_build_snapshot()
    assert module.should_skip(Path(relative_path)) is True


def test_should_keep_shipping_source_files() -> None:
    """Real source files remain included in snapshot archives."""
    module = _load_build_snapshot()
    assert module.should_skip(Path("src/panorama_calendar/cli.py")) is False
