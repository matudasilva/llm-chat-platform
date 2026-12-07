"""The image installs requirements.txt; it must agree with the lock."""

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "app"
PIN = re.compile(r"^([A-Za-z0-9_.-]+)(?:\[[A-Za-z0-9_,-]+\])?==([A-Za-z0-9_.]+)$")


def _name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw).lower()


def _lines(filename: str) -> list[str]:
    stripped = (line.strip() for line in (APP / filename).read_text().splitlines())
    return [line for line in stripped if line and not line.startswith("#")]


def _pins(lines: list[str]) -> dict[str, str]:
    matches = [PIN.match(line) for line in lines]
    assert all(matches), [line for line, m in zip(lines, matches) if not m]
    return {_name(m[1]): m[2] for m in matches}


def test_requirements_apply_the_lock_as_constraints() -> None:
    assert "-c requirements.lock" in _lines("requirements.txt")


def test_every_direct_dependency_is_pinned_to_the_locked_version() -> None:
    direct = _pins([x for x in _lines("requirements.txt") if not x.startswith("-c ")])
    locked = _pins(_lines("requirements.lock"))

    assert {name: locked.get(name) for name in direct} == direct


def test_dev_requirements_do_not_contradict_the_lock() -> None:
    locked = _pins(_lines("requirements.lock"))
    exact = [m for line in _lines("requirements-dev.txt") if (m := PIN.match(line))]

    assert all(locked.get(_name(m[1]), m[2]) == m[2] for m in exact)


ROOT = APP.parent
# The base image of the deployed build; change it only together with the lock.
BASE_IMAGE = (
    "python:3.13-slim@sha256:"
    "168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
)


def test_the_image_base_is_pinned_to_the_recorded_digest() -> None:
    lines = (ROOT / "Dockerfile").read_text().splitlines()

    assert [line.split()[1] for line in lines if line.startswith("FROM ")] == [BASE_IMAGE]


def test_ci_and_the_image_install_the_same_requirement_files() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()

    assert "COPY app/requirements.txt app/requirements.lock /app/" in dockerfile
    assert "pip install --no-cache-dir -r /app/requirements.txt" in dockerfile
    assert "pip install -r app/requirements.txt -r app/requirements-dev.txt" in workflow
