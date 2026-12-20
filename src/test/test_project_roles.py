"""The roles of a project (user_project.role): a viewer opens the project
but does not save, rename or configure it (403); an editor does all of it,
but neither deletes nor shares the project. A member without a role (NULL
or empty) is a reader too, and a member that holds the "owner" role
without being project.owner_id writes like an editor.

The routes are called over HTTP with the client of test_project_writes.
"""
from uuid import uuid4

import pytest
from sqlalchemy import update

from src.model.modelDB import user_project_association
from src.test.test_get_project import MEMBER_ID, OTHER_ID, add_member, model_ids, open_project
from src.test.test_project_sharing import members, share
from src.test.test_project_writes import (  # noqa: F401 (fixtures)
    VIEWER_ID,
    add_config,
    client,
    configuration_names,
    db,
    delete,
    main_api,
    project,
    rename,
    save,
    stored_models,
    stored_project,
)
from src.test.test_update_project import (  # noqa: F401 (fixture)
    USER_ID,
    feature_model,
    save_request,
    session_factory,
)


def set_role(db, project_id, user_id, role):
    with db() as session:
        session.execute(
            update(user_project_association)
            .where(
                user_project_association.c.project_id == project_id,
                user_project_association.c.user_id == user_id,
            )
            .values(role=role)
        )
        session.commit()


# A viewer: one refusal per route, the project unchanged


def test_a_viewer_cannot_save_the_project(client, db, project):
    before = stored_project(db, project.id)

    response = save(client, VIEWER_ID, save_request(project.id, feature_model(str(uuid4()), "By the viewer")))

    assert response.status_code == 403
    assert stored_project(db, project.id) == before
    assert set(stored_models(db, project.id)) == {project.public["id"], project.private["id"]}


def test_a_viewer_cannot_rename_the_project(client, db, project):
    response = rename(client, VIEWER_ID, project.id, "By the viewer")

    assert response.status_code == 403
    assert stored_project(db, project.id)[0] == "Project"


def test_a_viewer_cannot_configure_the_project(client, db, project):
    response = add_config(client, VIEWER_ID, project.id, project.public)

    assert response.status_code == 403
    assert configuration_names(db, project.public["id"]) == []


@pytest.mark.parametrize("role", [None, ""])
def test_a_member_without_a_role_cannot_save_the_project(client, db, project, role):
    set_role(db, project.id, VIEWER_ID, role)
    before = stored_project(db, project.id)

    response = save(client, VIEWER_ID, save_request(project.id, feature_model(str(uuid4()), "No role")))

    assert response.status_code == 403
    assert stored_project(db, project.id) == before


# What a viewer keeps


def test_a_viewer_still_opens_the_project_with_its_private_models(db, project):
    opened = open_project(db, VIEWER_ID, project.id)

    assert model_ids(opened) == {project.public["id"], project.private["id"]}


def test_a_viewer_still_creates_its_own_projects(client):
    response = save(client, VIEWER_ID, save_request(None, feature_model(str(uuid4()), "Mine")))

    assert response.status_code == 200


# An editor: everything but deleting and sharing


def test_an_editor_saves_renames_and_configures(client, db, project):
    edited = dict(project.public, name="By the editor")

    assert save(client, MEMBER_ID, save_request(project.id, edited, project.private)).status_code == 200
    assert rename(client, MEMBER_ID, project.id, "Renamed by the editor").status_code == 200
    assert add_config(client, MEMBER_ID, project.id, project.public).status_code == 200

    assert stored_project(db, project.id)[0] == "Renamed by the editor"
    assert configuration_names(db, project.public["id"]) == ["conf-new"]


def test_an_editor_neither_deletes_nor_shares(client, db, project):
    assert delete(client, MEMBER_ID, project.id).status_code == 403
    assert share(client, MEMBER_ID, project.id, OTHER_ID).status_code == 403
    assert OTHER_ID not in members(db, project.id)


def test_a_member_with_the_owner_role_writes_like_an_editor(client, db, project):
    add_member(db, project.id, OTHER_ID, "owner")

    assert rename(client, OTHER_ID, project.id, "By the other owner").status_code == 200
    assert delete(client, OTHER_ID, project.id).status_code == 403
