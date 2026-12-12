"""Lets pytest run the unittest suite in place.

The repository root is itself a ComfyUI package: its ``__init__.py`` is the entry point ComfyUI
imports, and its relative import only works inside ComfyUI. pytest would treat the root as a
package and import that file, so the root is collected as a plain directory instead. A conftest
cannot change how its own directory is collected, hence the small global plugin.
"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent


class _RootIsADirectory:
    @pytest.hookimpl(tryfirst=True)
    def pytest_collect_directory(self, path, parent):
        if Path(path).resolve() == ROOT:
            return pytest.Dir.from_parent(parent, path=path)
        return None


def pytest_configure(config):
    config.pluginmanager.register(_RootIsADirectory(), "sparkray-root-is-a-directory")
