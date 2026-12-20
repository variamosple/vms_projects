"""Sharing a project (POST /shareProject), removing a member
(DELETE /removeCollaborator) and changing a member's role
(POST /changeUserRole): only the owner of the project (project.owner_id)
may do it, the owner keeps their place, and the role given is editor or
viewer. A project deleted by the administration can no longer be saved,
configured or shared.

The routes are called over HTTP with the client of test_project_writes.
"""
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.model.modelDAO import UserDao
from src.model.modelDB import Project, User, user_project_association
from src.test.test_get_project import MEMBER_ID, OTHER_ID
from src.test.test_project_writes import (  # noqa: F401 (fixtures)
    VIEWER_ID,
    add_config,
    as_user,
    client,
    configuration_names,
    db,
    main_api,
    project,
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

NEWCOMER_ID = "user-newcomer"


@pytest.fixture(autouse=True)
def user_dao(main_api, client, db):
    """The account DAO, made at start-up like project_DAO: before the owner
    check, /shareProject looked the account up through it."""
    main_api.user_DAO = UserDao(db())
    yield
    del main_api.user_DAO


def email(user_id):
    # The owner of the projects of test_update_project has its own address
    return "kit@example.org" if user_id == USER_ID else f"{user_id}@example.org"


@pytest.fixture
def newcomer(db):
    with db() as session:
        session.add(User(id=NEWCOMER_ID, user=NEWCOMER_ID, name=NEWCOMER_ID, email=email(NEWCOMER_ID)))
        session.commit()
    return NEWCOMER_ID


def share(client, user_id, project_id, to_user_id, role="editor"):
    body = {"project_id": project_id, "user_email": email(to_user_id), "user_role": role}
    return client.post("/shareProject", json=body, headers=as_user(user_id))


def remove(client, user_id, project_id, collaborator_id):
    params = {"project_id": project_id, "collaborator_id": collaborator_id}
    return client.delete("/removeCollaborator", params=params, headers=as_user(user_id))


def change_role(client, user_id, project_id, collaborator_id, role):
    body = {"project_id": project_id, "collaborator_id": collaborator_id, "role": role}
    return client.post("/changeUserRole", json=body, headers=as_user(user_id))


def members(db, project_id):
    with db() as session:
        rows = session.execute(
            select(user_project_association.c.user_id, user_project_association.c.role)
            .where(user_project_association.c.project_id == project_id)
        )
        return dict(rows.all())


def mark_deleted(db, project_id):
    with db() as session:
        session.get(Project, project_id).is_deleted = True
        session.commit()


# Refusals: one test per case, the members unchanged


def test_another_account_cannot_add_itself_to_a_project(client, db, project):
    before = members(db, project.id)

    response = share(client, OTHER_ID, project.id, OTHER_ID)

    assert response.status_code == 403
    assert members(db, project.id) == before


def test_an_editor_cannot_share_the_project(client, db, project, newcomer):
    before = members(db, project.id)

    response = share(client, MEMBER_ID, project.id, newcomer)

    assert response.status_code == 403
    assert members(db, project.id) == before


def test_a_viewer_cannot_make_itself_an_editor(client, db, project):
    response = share(client, VIEWER_ID, project.id, VIEWER_ID, "editor")

    assert response.status_code == 403
    assert members(db, project.id)[VIEWER_ID] == "viewer"


def test_a_non_owner_learns_nothing_about_an_unknown_address(client, project):
    body = {"project_id": project.id, "user_email": "nobody@example.org", "user_role": "viewer"}

    response = client.post("/shareProject", json=body, headers=as_user(OTHER_ID))

    assert response.status_code == 403


def test_a_member_cannot_remove_another_member(client, db, project):
    response = remove(client, MEMBER_ID, project.id, VIEWER_ID)

    assert response.status_code == 403
    assert VIEWER_ID in members(db, project.id)


def test_a_member_cannot_change_a_role(client, db, project):
    response = change_role(client, MEMBER_ID, project.id, VIEWER_ID, "editor")

    assert response.status_code == 403
    assert members(db, project.id)[VIEWER_ID] == "viewer"


def test_the_owner_cannot_remove_itself(client, db, project):
    response = remove(client, USER_ID, project.id, USER_ID)

    assert response.status_code == 400
    assert members(db, project.id)[USER_ID] == "owner"


def test_the_owner_cannot_change_its_own_role(client, db, project):
    response = change_role(client, USER_ID, project.id, USER_ID, "viewer")

    assert response.status_code == 400
    assert members(db, project.id)[USER_ID] == "owner"


def test_the_owner_cannot_share_the_project_with_itself(client, db, project):
    response = share(client, USER_ID, project.id, USER_ID, "viewer")

    assert response.status_code == 400
    assert members(db, project.id)[USER_ID] == "owner"


def test_the_owner_role_cannot_be_given_by_sharing(client, db, project, newcomer):
    response = share(client, USER_ID, project.id, newcomer, "owner")

    assert response.status_code == 422
    assert newcomer not in members(db, project.id)


def test_the_owner_role_cannot_be_given_to_a_member(client, db, project):
    response = change_role(client, USER_ID, project.id, MEMBER_ID, "owner")

    assert response.status_code == 422
    assert members(db, project.id)[MEMBER_ID] == "editor"


# Unknown projects, accounts and members: 404, never 500


def test_sharing_an_unknown_project_is_not_found(client, newcomer):
    assert share(client, USER_ID, str(uuid4()), newcomer).status_code == 404


def test_sharing_with_an_unknown_address_is_not_found(client, project):
    body = {"project_id": project.id, "user_email": "nobody@example.org", "user_role": "viewer"}

    response = client.post("/shareProject", json=body, headers=as_user(USER_ID))

    assert response.status_code == 404


def test_removing_an_account_that_is_not_a_member_is_not_found(client, project):
    assert remove(client, USER_ID, project.id, OTHER_ID).status_code == 404


def test_changing_the_role_of_an_account_that_is_not_a_member_is_not_found(client, project):
    assert change_role(client, USER_ID, project.id, OTHER_ID, "viewer").status_code == 404


# A project deleted by the administration, for an editor still open on it


def test_a_deleted_project_cannot_be_saved(client, db, project):
    mark_deleted(db, project.id)
    before = stored_project(db, project.id)

    response = save(client, USER_ID, save_request(project.id, feature_model(str(uuid4()), "Late")))

    assert response.status_code == 404
    assert stored_project(db, project.id) == before
    assert set(stored_models(db, project.id)) == {project.public["id"], project.private["id"]}


def test_a_deleted_project_cannot_be_configured(client, db, project):
    mark_deleted(db, project.id)

    response = add_config(client, USER_ID, project.id, project.public)

    assert response.status_code == 404
    assert configuration_names(db, project.public["id"]) == []


def test_a_deleted_project_cannot_be_shared(client, db, project, newcomer):
    mark_deleted(db, project.id)

    assert share(client, USER_ID, project.id, newcomer).status_code == 404
    assert newcomer not in members(db, project.id)


# What keeps working


def test_the_owner_shares_changes_the_role_and_removes_a_member(client, db, project, newcomer):
    shared = share(client, USER_ID, project.id, newcomer, "viewer")

    assert shared.status_code == 200
    assert shared.json()["data"]["role"] == "viewer"
    assert members(db, project.id)[newcomer] == "viewer"

    assert change_role(client, USER_ID, project.id, newcomer, "editor").status_code == 200
    assert members(db, project.id)[newcomer] == "editor"

    assert share(client, USER_ID, project.id, newcomer, "viewer").status_code == 200
    assert members(db, project.id)[newcomer] == "viewer"

    assert remove(client, USER_ID, project.id, newcomer).status_code == 200
    assert newcomer not in members(db, project.id)
