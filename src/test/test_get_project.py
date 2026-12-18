"""Opening a project (GET /getProject): who may read it, and which models.

The same in-memory SQLite database as the tests of POST /saveProject.
"""
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.model.modelDAO import ProjectDao
from src.model.modelDB import Model, Project, User, user_project_association
from src.test.test_update_project import (  # noqa: F401 (fixture)
    USER_ID,
    add_configuration,
    create_project,
    feature_model,
    save_request,
    session_factory,
    update_project,
)

MEMBER_ID = "user-member"
OTHER_ID = "user-other"
ADMIN_ID = "user-admin"


@pytest.fixture
def accounts(session_factory):
    with session_factory() as db:
        for user_id in (MEMBER_ID, OTHER_ID, ADMIN_ID):
            db.add(User(id=user_id, user=user_id, name=user_id, email=f"{user_id}@example.org"))
        db.commit()
    return session_factory


def add_member(session_factory, project_id, user_id, role="editor"):
    with session_factory() as db:
        db.execute(user_project_association.insert().values(
            user_id=user_id, project_id=project_id, role=role,
        ))
        db.commit()


def set_model(session_factory, model_id, **columns):
    with session_factory() as db:
        model = db.get(Model, model_id)
        for name, value in columns.items():
            setattr(model, name, value)
        db.commit()


def make_template(session_factory, project_id):
    with session_factory() as db:
        db.get(Project, project_id).template = True
        db.commit()


def open_project(session_factory, user_id, project_id, is_admin=False):
    with session_factory() as db:
        return ProjectDao(db).get_by_id(user_id, project_id, is_admin)["data"]["project"]


def model_ids(project):
    return {
        model["id"]
        for product_line in project["project"]["productLines"]
        for engineering in ("scope", "domainEngineering", "applicationEngineering")
        for model in product_line[engineering]["models"]
    }


def test_another_account_cannot_open_a_project(accounts):
    project_id = create_project(accounts, feature_model(str(uuid4()), "M1"))

    with pytest.raises(HTTPException) as refused:
        open_project(accounts, OTHER_ID, project_id)

    assert refused.value.status_code == 403


def test_an_unknown_project_is_not_found(accounts):
    with pytest.raises(HTTPException) as refused:
        open_project(accounts, USER_ID, str(uuid4()))

    assert refused.value.status_code == 404


def test_the_owner_a_member_and_an_administrator_open_the_project(accounts):
    m1 = feature_model(str(uuid4()), "M1")
    project_id = create_project(accounts, m1)
    add_member(accounts, project_id, MEMBER_ID)

    owner_view = open_project(accounts, USER_ID, project_id)
    member_view = open_project(accounts, MEMBER_ID, project_id)
    admin_view = open_project(accounts, ADMIN_ID, project_id, is_admin=True)

    assert owner_view["role"] == "owner"
    assert member_view["role"] == "editor"
    for view in (owner_view, member_view, admin_view):
        assert model_ids(view) == {m1["id"]}


def test_a_member_receives_the_private_models_of_the_project(accounts):
    private = feature_model(str(uuid4()), "Private")
    project_id = create_project(accounts, private)
    add_member(accounts, project_id, MEMBER_ID)
    set_model(accounts, private["id"], is_public=False)

    assert model_ids(open_project(accounts, MEMBER_ID, project_id)) == {private["id"]}


def test_a_template_project_is_open_without_its_private_models(accounts):
    public = feature_model(str(uuid4()), "Public")
    private = feature_model(str(uuid4()), "Private")
    project_id = create_project(accounts, public, private)
    make_template(accounts, project_id)
    set_model(accounts, private["id"], is_public=False)
    add_configuration(accounts, private["id"], "conf-private")
    add_configuration(accounts, public["id"], "conf-public")

    other_view = open_project(accounts, OTHER_ID, project_id)
    admin_view = open_project(accounts, ADMIN_ID, project_id, is_admin=True)

    assert model_ids(other_view) == {public["id"]}
    assert set(other_view["configuration"]["modelConfigurations"]) == {public["id"]}
    assert model_ids(admin_view) == {public["id"], private["id"]}


def test_a_deleted_model_is_sent_to_nobody(accounts):
    kept = feature_model(str(uuid4()), "Kept")
    deleted = feature_model(str(uuid4()), "Deleted")
    project_id = create_project(accounts, kept, deleted)
    set_model(accounts, deleted["id"], is_deleted=True)
    add_configuration(accounts, deleted["id"], "conf-deleted")

    for view in (
        open_project(accounts, USER_ID, project_id),
        open_project(accounts, ADMIN_ID, project_id, is_admin=True),
    ):
        assert model_ids(view) == {kept["id"]}
        assert deleted["id"] not in view["configuration"]["modelConfigurations"]


def test_saving_without_a_deleted_model_keeps_it(accounts):
    kept = feature_model(str(uuid4()), "Kept")
    deleted = feature_model(str(uuid4()), "Deleted")
    project_id = create_project(accounts, kept, deleted)
    set_model(accounts, deleted["id"], is_deleted=True)

    # The editor saves what it received: the deleted model is not in it
    update_project(accounts, save_request(project_id, kept))

    with accounts() as db:
        stored = db.get(Model, deleted["id"])
        assert stored is not None
        assert stored.is_deleted is True
