"""The guard ships as one small wheel that brings nothing of the platform with it."""

from __future__ import annotations

import subprocess
import sys
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path

GUARD_PROJECT = Path(__file__).parents[2] / "packaging" / "guard"


def test_the_wheel_holds_the_guard_and_nothing_else(tmp_path: Path) -> None:
    subprocess.run(
        ["uv", "build", "--wheel", str(GUARD_PROJECT), "--out-dir", str(tmp_path)],
        check=True,
        capture_output=True,
        timeout=120,
    )
    [wheel] = tmp_path.glob("zeroth_guard-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        names = [name for name in archive.namelist() if ".dist-info/" not in name]
        [metadata] = [name for name in archive.namelist() if name.endswith("/METADATA")]
        needs = Parser().parsestr(archive.read(metadata).decode()).get_all("Requires-Dist")

    # No zeroth/__init__.py: the platform and the SDK share the namespace.
    assert sorted(names) == [
        "zeroth/guard/__init__.py",
        "zeroth/guard/_middleware.py",
        "zeroth/guard/_store.py",
        "zeroth/guard/py.typed",
    ]
    assert sorted(needs) == ["langchain<2,>=1.0.3", "langgraph<2,>=1.0.2"]


def test_importing_the_guard_loads_nothing_of_the_platform() -> None:
    listing = (
        "import sys, zeroth.guard; "
        "print(*sorted(name for name in sys.modules if name.startswith('zeroth')))"
    )
    loaded = subprocess.run(
        [sys.executable, "-c", listing],
        env={"PYTHONPATH": str(GUARD_PROJECT / "src")},
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.split()
    assert loaded == ["zeroth", "zeroth.guard", "zeroth.guard._middleware", "zeroth.guard._store"]


def test_the_guard_is_held_back_from_release() -> None:
    project = tomllib.loads((GUARD_PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["version"] == "0.1.0a1"
    release = project["tool"]["zeroth"]["release"]
    assert release["publish"] is False
    assert "not released" in release["reason"]
