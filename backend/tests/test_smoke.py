"""Smoke test: proves the package is installed and pytest is wired up."""

import app


def test_package_has_version() -> None:
    assert app.__version__ == "0.1.0"
