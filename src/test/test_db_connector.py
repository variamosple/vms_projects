"""The service starts without credentials.json and without a database."""
import importlib
import sys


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
