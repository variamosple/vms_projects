"""Routes that read accounts or projects refuse a request without a session.

main_api is imported with a stand-in for src.db_connector, which connects to
the database when it is imported. The application is not started (no
TestClient context): no key, no database, no background task.
"""
import sys
import types
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client():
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
        yield TestClient(main_api.app)
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


@pytest.mark.parametrize("path", [
    "/findUser?user_mail=someone@example.org",
    "/permissionProject?project_id=p1",
    "/getProject?project_id=p1",
])
def test_a_request_without_a_session_is_refused(client, path):
    assert client.get(path).status_code == 401


@pytest.mark.parametrize("path", [
    "/findUser?user_mail=someone@example.org",
    "/permissionProject?project_id=p1",
])
def test_a_request_with_an_invalid_token_is_refused(client, path):
    response = client.get(path, headers={"Authorization": "Bearer not-a-token"})
    assert response.status_code == 401
