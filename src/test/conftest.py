"""Fixtures shared by the tests. A test file may define its own main_api."""
import sys
import types
from unittest.mock import MagicMock

import pytest


@pytest.fixture(scope="module")
def main_api():
    """main_api, imported with a stand-in for src.db_connector: no database."""
    stand_in = types.ModuleType("src.db_connector")
    stand_in.SessionLocal = MagicMock()

    def get_db():
        yield MagicMock()

    stand_in.get_db = get_db
    saved = {name: sys.modules.get(name) for name in ("src.db_connector", "main_api")}
    sys.modules["src.db_connector"] = stand_in
    sys.modules.pop("main_api", None)
    try:
        import main_api
        yield main_api
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
