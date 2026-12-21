"""Changing a project (save, rename, delete, add a configuration): only its
owner or a member may do it, and only the owner may delete it.

The routes are called over HTTP. main_api is imported with a stand-in for
src.db_connector, as in test_routes_session, and its project DAO works on
the in-memory SQLite database of the tests of POST /saveProject. The session
check is replaced by one that reads the account from a test header.
"""
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import ARRAY
from sqlalchemy.ext.compiler import compiles

from src.model.modelDB import Base, Model, ModelConfiguration, Project, User
from src.test.test_get_project import MEMBER_ID, OTHER_ID, add_member, set_model
from src.test.test_update_project import (  # noqa: F401 (fixture)
    USER_ID,
    add_configuration,
    create_project,
    feature_model,
    project_json,
    save_request,
    session_factory,
)

VIEWER_ID = "user-viewer"


@compiles(ARRAY, "sqlite")
def array_as_json(_type, _compiler, **_kw):
    """SQLite has no ARRAY (project_conflict.conflicting_fields)."""
    return "JSON"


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
def db(session_factory):
    with session_factory() as session:
        # Deleting a project also deletes its history, its annotations and
        # its conflicts: the other tables are created here.
        Base.metadata.create_all(session.get_bind(), checkfirst=True)
        for user_id in (MEMBER_ID, OTHER_ID, VIEWER_ID):
            session.add(User(id=user_id, user=user_id, name=user_id, email=f"{user_id}@example.org"))
        session.commit()
    return session_factory


@pytest.fixture
def client(main_api, db):
    def signed_in(request: Request):
        request.state.user = SimpleNamespace(
            id=request.headers["X-Test-User"], permissions=[]
        )

    def request_session():
        # As get_db: one session per request, rolled back after an error
        session = db()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    main_api.app.dependency_overrides[main_api.is_authenticated] = signed_in
    main_api.app.dependency_overrides[main_api.get_db] = request_session
    try:
        yield TestClient(main_api.app)
    finally:
        main_api.app.dependency_overrides.clear()


def as_user(user_id):
    return {"X-Test-User": user_id}


def save(client, user_id, request):
    return client.post("/saveProject", json=request, headers=as_user(user_id))


def rename(client, user_id, project_id, name="Renamed"):
    return client.put(
        "/updateProjectName", json={"id": project_id, "name": name}, headers=as_user(user_id)
    )


def delete(client, user_id, project_id):
    return client.request(
        "DELETE", "/deleteProject", json={"id": project_id}, headers=as_user(user_id)
    )


def add_config(client, user_id, project_id, model):
    body = {
        "project_json": project_json(model),
        "id_feature_model": model["id"],
        "config_name": "conf-new",
        "id": str(uuid4()),
    }
    return client.post(
        "/addConfiguration", params={"project_id": project_id}, json=body, headers=as_user(user_id)
    )


def stored_project(db, project_id):
    with db() as session:
        project = session.get(Project, project_id)
        return None if project is None else (project.name, project.project)


def stored_models(db, project_id):
    with db() as session:
        return {
            model.id: model.name
            for model in session.query(Model).filter(Model.project_id == project_id)
        }


def configuration_names(db, model_id):
    with db() as session:
        return sorted(
            configuration.name
            for configuration in session.query(ModelConfiguration).filter(
                ModelConfiguration.model_id == model_id
            )
        )


@pytest.fixture
def project(db):
    """A project of USER_ID, shared with MEMBER_ID (editor) and VIEWER_ID
    (viewer), with a public and a private model."""
    public = feature_model(str(uuid4()), "Public")
    private = feature_model(str(uuid4()), "Private")
    project_id = create_project(db, public, private)
    set_model(db, private["id"], is_public=False)
    add_configuration(db, private["id"], "conf-private")
    add_member(db, project_id, MEMBER_ID, "editor")
    add_member(db, project_id, VIEWER_ID, "viewer")
    return SimpleNamespace(id=project_id, public=public, private=private)


# Refusals: another account, one test per route


def test_another_account_cannot_save_the_project(client, db, project):
    before = stored_project(db, project.id)

    response = save(client, OTHER_ID, save_request(project.id, feature_model(str(uuid4()), "Intruder")))

    assert response.status_code == 403
    assert stored_project(db, project.id) == before
    assert stored_models(db, project.id) == {
        project.public["id"]: "Public",
        project.private["id"]: "Private",
    }
    assert configuration_names(db, project.private["id"]) == ["conf-private"]


def test_another_account_cannot_rename_the_project(client, db, project):
    response = rename(client, OTHER_ID, project.id)

    assert response.status_code == 403
    assert stored_project(db, project.id)[0] == "Project"


def test_another_account_cannot_delete_the_project(client, db, project):
    response = delete(client, OTHER_ID, project.id)

    assert response.status_code == 403
    assert stored_project(db, project.id) is not None


def test_another_account_cannot_add_a_configuration(client, db, project):
    response = add_config(client, OTHER_ID, project.id, project.public)

    assert response.status_code == 403
    assert configuration_names(db, project.public["id"]) == []


def test_a_member_cannot_delete_the_project(client, db, project):
    assert delete(client, MEMBER_ID, project.id).status_code == 403
    assert stored_project(db, project.id) is not None


def test_saving_a_template_project_under_its_own_id_is_refused(client, db, project):
    with db() as session:
        session.get(Project, project.id).template = True
        session.commit()

    # What a non-member receives: the public model only
    response = save(client, OTHER_ID, save_request(project.id, project.public, template=True))

    assert response.status_code == 403
    assert project.private["id"] in stored_models(db, project.id)


# Unknown projects


def test_an_unknown_project_is_not_found_on_every_route(client, project):
    unknown = str(uuid4())
    assert save(client, USER_ID, save_request(unknown)).status_code == 404
    assert rename(client, USER_ID, unknown).status_code == 404
    assert delete(client, USER_ID, unknown).status_code == 404
    assert add_config(client, USER_ID, unknown, project.public).status_code == 404


# What keeps working


def test_any_account_creates_a_new_project(client, db):
    response = save(client, OTHER_ID, save_request(None, feature_model(str(uuid4()), "M1")))

    assert response.status_code == 200
    with db() as session:
        created = session.get(Project, response.json()["data"]["id"])
        assert created.owner_id == OTHER_ID


@pytest.mark.parametrize("user_id", [USER_ID, MEMBER_ID])
def test_the_owner_and_an_editor_save_and_rename(client, db, project, user_id):
    edited = dict(project.public, name="Public edited")

    assert save(client, user_id, save_request(project.id, edited, project.private)).status_code == 200
    assert rename(client, user_id, project.id, f"By {user_id}").status_code == 200

    assert stored_project(db, project.id)[0] == f"By {user_id}"
    assert stored_models(db, project.id)[project.public["id"]] == "Public edited"
    assert configuration_names(db, project.private["id"]) == ["conf-private"]


@pytest.mark.parametrize("user_id", [USER_ID, MEMBER_ID])
def test_the_owner_and_a_member_add_a_configuration(client, db, project, user_id):
    response = add_config(client, user_id, project.id, project.public)

    assert response.status_code == 200
    assert configuration_names(db, project.public["id"]) == ["conf-new"]


def test_the_owner_deletes_the_project(client, db, project):
    assert delete(client, USER_ID, project.id).status_code == 200
    assert stored_project(db, project.id) is None
