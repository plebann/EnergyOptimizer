"""Tests for the virtualenv discovery in scripts/_lib.sh."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[1]
_LIB = _ROOT / "scripts" / "_lib.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="bash is not installed"
)


def _fake_venv(
    path: Path,
    *,
    version: str = "3.14",
    tools: tuple[str, ...] = ("ruff", "mypy", "pytest"),
    plugin: bool = True,
) -> Path:
    """A directory shaped like a virtualenv whose python answers the two questions asked."""
    bin_dir = path / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        f"  *version_info*) echo {version} ;;\n"
        f"  *metadata*) exit {0 if plugin else 1} ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    for tool in tools:
        executable = bin_dir / tool
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    return path


def _project(tmp_path: Path, python: str = "3.14") -> Path:
    """A project root whose workflow names the Python version the tests need."""
    workflow = tmp_path / "project" / ".github" / "workflows" / "test.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        f'steps:\n  - uses: actions/setup-python@v7\n    with:\n      python-version: "{python}"\n',
        encoding="utf-8",
    )
    return tmp_path / "project"


def _bash(
    script: str, *, root: Path | None = None, cwd: Path | None = None, **env: str
) -> subprocess.CompletedProcess[str]:
    """Run ``script`` after sourcing _lib.sh, with git out of the picture."""
    set_root = f'ROOT="{root}"; ' if root else ""
    environment = {k: v for k, v in os.environ.items() if k != "VENV_DIR"}
    environment.update(env)
    return subprocess.run(
        ["bash", "-c", f'. "{_LIB}"; GIT_MODE=none; {set_root}{script}'],
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_required_python_is_read_from_the_workflow() -> None:
    workflow = (_ROOT / ".github" / "workflows" / "test.yml").read_text(
        encoding="utf-8"
    )
    expected = re.search(r'python-version:\s*"?(\d+\.\d+)', workflow)
    assert expected

    result = _bash("required_python")

    assert result.stdout.strip() == expected[1]


@pytest.mark.parametrize("version", ["3.14", "3.15", "3.100"])
def test_venv_problem_accepts_the_ci_python_or_a_newer_one(
    tmp_path: Path, version: str
) -> None:
    venv = _fake_venv(tmp_path / "venv", version=version)

    result = _bash(f'venv_problem "{venv}" ruff mypy pytest', root=_project(tmp_path))

    assert result.stdout == ""


@pytest.mark.parametrize("version", ["3.12", "3.9", "3.13"])
def test_venv_problem_rejects_an_older_python(tmp_path: Path, version: str) -> None:
    venv = _fake_venv(tmp_path / "venv", version=version)

    result = _bash(f'venv_problem "{venv}" ruff mypy pytest', root=_project(tmp_path))

    assert result.stdout.strip() == f"Python {version}, the tests need 3.14 or newer"


def test_venv_problem_skips_the_version_check_without_a_workflow(
    tmp_path: Path,
) -> None:
    venv = _fake_venv(tmp_path / "venv", version="3.9")

    result = _bash(f'venv_problem "{venv}" ruff', root=tmp_path / "no-project")

    assert result.stdout == ""


def test_venv_problem_names_the_missing_tools(tmp_path: Path) -> None:
    venv = _fake_venv(tmp_path / "venv", tools=("ruff",))

    result = _bash(f'venv_problem "{venv}" ruff mypy pytest', root=_project(tmp_path))

    assert result.stdout.strip() == "missing mypy pytest"


def test_venv_problem_requires_the_home_assistant_pytest_plugin(tmp_path: Path) -> None:
    venv = _fake_venv(tmp_path / "venv", plugin=False)

    result = _bash(f'venv_problem "{venv}" ruff mypy pytest', root=_project(tmp_path))

    assert (
        result.stdout.strip()
        == "pytest-homeassistant-custom-component is not installed"
    )


def test_venv_problem_reports_a_directory_without_python(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()

    result = _bash(f'venv_problem "{tmp_path / "empty"}" ruff', root=_project(tmp_path))

    assert result.stdout.strip() == "no bin/python"


def test_find_venv_returns_a_relative_override_as_an_absolute_path(
    tmp_path: Path,
) -> None:
    _fake_venv(tmp_path / "venv")

    result = _bash(
        "find_venv ruff mypy pytest",
        root=_project(tmp_path),
        cwd=tmp_path,
        VENV_DIR="venv",
    )

    printed = Path(result.stdout.strip())
    assert result.returncode == 0
    assert printed.is_absolute()
    assert printed.resolve() == (tmp_path / "venv").resolve()


def test_find_venv_refuses_an_unusable_override_and_says_why(tmp_path: Path) -> None:
    _fake_venv(tmp_path / "venv", version="3.12")

    result = _bash(
        "find_venv ruff mypy pytest",
        root=_project(tmp_path),
        VENV_DIR=str(tmp_path / "venv"),
    )

    assert result.returncode == 1
    assert "cannot be used: Python 3.12, the tests need 3.14 or newer" in result.stderr


def test_find_venv_uses_the_venv_of_the_project_and_names_what_it_skips(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path)
    venv = root / ".venv-wsl"
    _fake_venv(venv, version="3.12")

    old = _bash("find_venv ruff mypy pytest", root=root)

    assert old.returncode == 1
    assert "No usable virtualenv." in old.stderr
    assert f"{venv}: Python 3.12, the tests need 3.14 or newer" in old.stderr

    (venv / "bin" / "python").write_text(
        '#!/usr/bin/env bash\ncase "$*" in *version_info*) echo 3.14 ;; esac\n',
        encoding="utf-8",
    )

    current = _bash("find_venv ruff mypy pytest", root=root)

    assert current.returncode == 0
    assert current.stdout.strip() == str(venv)
