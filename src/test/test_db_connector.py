"""The service starts without credentials.json and without a database, and
get_db gives each request a session it closes, rolled back after an error."""
import importlib
import sys
from unittest.mock import MagicMock

import pytest


def test_the_connector_imports_without_a_settings_file_or_a_database(tmp_path, monkeypatch):
    # An empty working directory, and a database that does not answer
    monkeypatch.chdir(tmp_path)
    for name, value in {
        "VARIAMOS_MS_LANGUAGES_DB_USER": "nobody",
        "VARIAMOS_MS_LANGUAGES_DB_PASSWORD": "unused",
        "VARIAMOS_MS_LANGUAGES_DB_DATABASE": "none",
        "VARIAMOS_MS_LANGUAGES_DB_HOST": "127.0.0.1",
        "VARIAMOS_MS_LANGUAGES_DB_PORT": "9",
    }.items():
        monkeypatch.setenv(name, value)
    saved = sys.modules.pop("src.db_connector", None)
    try:
        connector = importlib.import_module("src.db_connector")
        assert not (tmp_path / "credentials.json").exists()
        assert callable(connector.get_db)
    finally:
        sys.modules.pop("src.db_connector", None)
        if saved is not None:
            sys.modules["src.db_connector"] = saved


def _connector(monkeypatch):
    for name in (
        "VARIAMOS_MS_LANGUAGES_DB_USER",
        "VARIAMOS_MS_LANGUAGES_DB_PASSWORD",
        "VARIAMOS_MS_LANGUAGES_DB_DATABASE",
        "VARIAMOS_MS_LANGUAGES_DB_HOST",
    ):
        monkeypatch.setenv(name, "unused")
    monkeypatch.setenv("VARIAMOS_MS_LANGUAGES_DB_PORT", "9")
    saved = sys.modules.pop("src.db_connector", None)
    connector = importlib.import_module("src.db_connector")
    sys.modules.pop("src.db_connector", None)
    if saved is not None:
        sys.modules["src.db_connector"] = saved
    session = MagicMock()
    monkeypatch.setattr(connector, "SessionLocal", lambda: session)
    return connector, session


def test_get_db_closes_the_session_of_a_request(monkeypatch):
    connector, session = _connector(monkeypatch)
    requests = connector.get_db()

    assert next(requests) is session
    requests.close()

    session.rollback.assert_not_called()
    session.close.assert_called_once()


def test_get_db_rolls_back_the_session_after_an_error(monkeypatch):
    connector, session = _connector(monkeypatch)
    requests = connector.get_db()
    next(requests)

    with pytest.raises(RuntimeError):
        requests.throw(RuntimeError("an SQL error"))

    session.rollback.assert_called_once()
    session.close.assert_called_once()
