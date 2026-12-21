"""A database error reaches the log, never the client (PRJ-51).

The text of a SQLAlchemy error holds the SQL query and its values. The
configuration routes answered it as the detail of their 500; they now answer
a plain message and log the error. main_api is imported with a stand-in for
src.db_connector, as in test_routes_session: no key, no database.
"""
import logging
import sys
import types
from unittest.mock import MagicMock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, OperationalError

from src.model.modelDAO import ProjectDao

_SQL = "INSERT INTO variamos.model_configuration (id, name) VALUES (%(id)s, %(name)s)"
_VALUE = "secret-configuration-name"
_PROJECT = "00000000-0000-4000-8000-000000000001"
_MODEL = "00000000-0000-4000-8000-000000000002"
_CONFIGURATION = "00000000-0000-4000-8000-000000000003"


def _sql_error(kind=IntegrityError):
    return kind(_SQL, {"id": _CONFIGURATION, "name": _VALUE}, Exception("duplicate key value"))


@pytest.fixture(scope="module")
def main_api():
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


@pytest.fixture
def client(main_api):
    def session(request: Request):
        request.state.user = types.SimpleNamespace(id="user-1", permissions=[])
        return request.state.user

    main_api.app.dependency_overrides[main_api.is_authenticated] = session
    yield TestClient(main_api.app, raise_server_exceptions=False)
    main_api.app.dependency_overrides.pop(main_api.is_authenticated, None)


def _assert_hidden(response, caplog, detail):
    assert response.status_code == 500
    assert response.json() == {"detail": detail}
    assert _SQL not in response.text and _VALUE not in response.text
    assert _VALUE in caplog.text


def test_add_configuration_answers_a_plain_message_on_a_database_error(client, caplog):
    body = {"project_json": {}, "id_feature_model": _MODEL, "config_name": _VALUE, "id": _CONFIGURATION}
    with patch.object(ProjectDao, "add_configuration", side_effect=_sql_error()), \
            caplog.at_level(logging.ERROR):
        response = client.post(f"/addConfiguration?project_id={_PROJECT}", json=body)
    _assert_hidden(response, caplog, "The configuration could not be saved")


def test_delete_configuration_answers_a_plain_message_on_a_database_error(client, caplog):
    with patch.object(ProjectDao, "delete_configuration_from_project", side_effect=_sql_error()), \
            caplog.at_level(logging.ERROR):
        response = client.delete(
            f"/deleteConfiguration?project_id={_PROJECT}&model_id={_MODEL}&configuration_id={_CONFIGURATION}"
        )
    _assert_hidden(response, caplog, "The configuration could not be deleted")


def test_apply_configuration_answers_a_plain_message_on_a_database_error(client, caplog):
    model = types.SimpleNamespace(id=_MODEL, model={"elements": []}, product_line_id="pl", engineering_type="domainEngineering")
    project = types.SimpleNamespace(project={}, models=[])
    with patch.object(ProjectDao, "_require_reader", return_value=(project, True)), \
            patch.object(ProjectDao, "_readable_model", return_value=model), \
            patch.object(ProjectDao, "_rebuild_project", side_effect=_sql_error(OperationalError)), \
            caplog.at_level(logging.ERROR):
        response = client.post(
            f"/applyConfiguration2?project_id={_PROJECT}&model_id={_MODEL}&configuration_id={_CONFIGURATION}"
        )
    _assert_hidden(response, caplog, "The configuration could not be applied")


def test_a_refusal_keeps_its_own_status_and_message(client):
    from fastapi import HTTPException
    with patch.object(ProjectDao, "delete_configuration_from_project",
                      side_effect=HTTPException(status_code=403, detail="Forbidden")):
        response = client.delete(
            f"/deleteConfiguration?project_id={_PROJECT}&model_id={_MODEL}&configuration_id={_CONFIGURATION}"
        )
    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}
