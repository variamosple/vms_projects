"""A project deleted by the administration (project.is_deleted) is no longer
listed (GET /getProjects, GET /getTemplateProjects) and no longer opens
(GET /getProject answers 404), for its owner, its members and the
administrators alike.

The same in-memory SQLite database as the tests of POST /saveProject.
"""
import pytest
from fastapi import HTTPException

from src.model.modelDAO import ProjectDao, UserDao
from src.model.modelDB import Project
from src.test.test_get_project import (  # noqa: F401 (fixtures)
    ADMIN_ID,
    MEMBER_ID,
    accounts,
    add_member,
    make_template,
    open_project,
)
from src.test.test_update_project import (  # noqa: F401 (fixture)
    USER_ID,
    create_project,
    feature_model,
    session_factory,
)


def mark_deleted(session_factory, project_id):
    with session_factory() as db:
        db.get(Project, project_id).is_deleted = True
        db.commit()


def listed_ids(session_factory, user_id):
    with session_factory() as db:
        projects = UserDao(db).get_projects(user_id)["data"]["projects"]
    return {project["id"] for project in projects}


def template_ids(session_factory):
    with session_factory() as db:
        projects = ProjectDao(db).get_template_projects()["data"]["projects"]
    return {project["id"] for project in projects}


@pytest.fixture
def shared_projects(accounts):
    kept = create_project(accounts, feature_model("m-kept", "Kept"))
    deleted = create_project(accounts, feature_model("m-deleted", "Deleted"))
    for project_id in (kept, deleted):
        add_member(accounts, project_id, MEMBER_ID)
    mark_deleted(accounts, deleted)
    return kept, deleted


def test_a_deleted_project_leaves_the_list_of_its_owner(accounts, shared_projects):
    kept, deleted = shared_projects
    assert listed_ids(accounts, USER_ID) == {kept}


def test_a_deleted_project_leaves_the_list_of_its_members(accounts, shared_projects):
    kept, deleted = shared_projects
    assert listed_ids(accounts, MEMBER_ID) == {kept}


def test_a_deleted_template_project_leaves_the_public_list(accounts):
    kept = create_project(accounts, feature_model("t-kept", "Kept"))
    deleted = create_project(accounts, feature_model("t-deleted", "Deleted"))
    for project_id in (kept, deleted):
        make_template(accounts, project_id)
    mark_deleted(accounts, deleted)

    assert template_ids(accounts) == {kept}


@pytest.mark.parametrize("user_id, is_admin", [
    (USER_ID, False),
    (MEMBER_ID, False),
    (ADMIN_ID, True),
])
def test_a_deleted_project_does_not_open(accounts, shared_projects, user_id, is_admin):
    kept, deleted = shared_projects

    with pytest.raises(HTTPException) as refused:
        open_project(accounts, user_id, deleted, is_admin)

    assert refused.value.status_code == 404
    assert open_project(accounts, user_id, kept, is_admin)["id"] == kept


def test_a_deleted_template_project_does_not_open(accounts):
    project_id = create_project(accounts, feature_model("t1", "T1"))
    make_template(accounts, project_id)
    mark_deleted(accounts, project_id)

    with pytest.raises(HTTPException) as refused:
        open_project(accounts, MEMBER_ID, project_id)

    assert refused.value.status_code == 404
