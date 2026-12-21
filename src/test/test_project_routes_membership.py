"""The routes of the configurations, the history, the annotations and the
conflicts of a project follow the rule of the other routes (PRJ-01, PRJ-03,
PRJ-07, PRJ-27): a member reads, the owner or an editor writes, a viewer
only reads, another account is refused (403), and a project deleted by the
administration is not found (404). The configurations and the annotations
are read by whoever may open the project (a template project for everyone,
without its private models).

The routes are called over HTTP with the client of test_project_writes.
"""
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import JSON, text

from src.model.modelDB import (
    ModelConfiguration,
    Project,
    ProjectAnnotation,
    ProjectConflict,
    ProjectConflictChange,
    ProjectHistory,
    User,
)
from src.test.test_get_project import MEMBER_ID, OTHER_ID, add_member, make_template
from src.test.test_project_writes import (  # noqa: F401 (fixtures)
    VIEWER_ID,
    as_user,
    client,
    configuration_names,
    db,
    main_api,
    project,
)
from src.test.test_update_project import (  # noqa: F401 (fixture)
    USER_ID,
    add_configuration,
    create_project,
    feature_model,
    session_factory,
)

NO_ROLE_ID = "user-no-role"


@pytest.fixture(autouse=True)
def conflicting_fields_as_json(monkeypatch):
    """SQLite has no ARRAY: project_conflict.conflicting_fields is stored as
    JSON during these tests (test_project_writes renders its DDL as JSON)."""
    column = ProjectConflict.__table__.c.conflicting_fields
    monkeypatch.setattr(column, "type", JSON())


def configuration_id(db, model_id, name):
    with db() as session:
        return session.query(ModelConfiguration).filter(
            ModelConfiguration.model_id == model_id, ModelConfiguration.name == name
        ).one().id


def delete_project(db, project_id):
    with db() as session:
        session.get(Project, project_id).is_deleted = True
        session.commit()


@pytest.fixture
def config(db, project):
    add_configuration(db, project.public["id"], "conf-public")
    return configuration_id(db, project.public["id"], "conf-public")


@pytest.fixture
def annotation(db, project):
    annotation_id = str(uuid4())
    with db() as session:
        session.add(ProjectAnnotation(
            id=annotation_id, project_id=project.id, model_id=project.public["id"],
            user_id=USER_ID, annotation={"text": "note"}, is_resolved=False,
            created_at=datetime.now(), updated_at=datetime.now(),
        ))
        session.commit()
    return annotation_id


@pytest.fixture
def conflict(db, project):
    conflict_id, change_id = str(uuid4()), str(uuid4())
    now = datetime.now()
    with db() as session:
        session.add(ProjectConflict(
            id=conflict_id, project_id=project.id, model_id=project.public["id"],
            entity_type="element", entity_id="e1", entity_name="E1", conflict_type="update",
            status="pending", base_value={"name": "a"}, conflicting_fields=["name"],
            created_at=now, expires_at=now + timedelta(days=1),
        ))
        session.add(ProjectConflictChange(
            id=change_id, conflict_id=conflict_id, user_id=USER_ID,
            proposed_value={"name": "b"}, operation={"type": "update"}, created_at=now,
        ))
        session.commit()
    return conflict_id, change_id


def history_rows(db, project_id):
    with db() as session:
        return session.query(ProjectHistory).filter(ProjectHistory.project_id == project_id).count()


def annotation_row(db, annotation_id):
    with db() as session:
        row = session.get(ProjectAnnotation, annotation_id)
        return None if row is None else (row.annotation, row.is_resolved)


def conflict_status(db, conflict_id):
    with db() as session:
        return session.get(ProjectConflict, conflict_id).status


# Configurations


def delete_config(client, user_id, project, config_id):
    return client.delete("/deleteConfiguration", params={
        "project_id": project.id, "model_id": project.public["id"], "configuration_id": config_id,
    }, headers=as_user(user_id))


def all_configurations(client, user_id, project_id, model_id):
    return client.get("/getAllConfigurations", params={
        "project_id": project_id, "model_id": model_id,
    }, headers=as_user(user_id))


def apply(client, user_id, project_id, model_id, config_id):
    return client.post("/applyConfiguration", params={"project_id": project_id},
                       json={"id_feature_model": model_id, "id": config_id}, headers=as_user(user_id))


def apply2(client, user_id, project_id, model_id, config_id):
    return client.post("/applyConfiguration2", params={
        "project_id": project_id, "model_id": model_id, "configuration_id": config_id,
    }, headers=as_user(user_id))


@pytest.mark.parametrize("user_id", [OTHER_ID, VIEWER_ID])
def test_another_account_or_a_viewer_cannot_delete_a_configuration(client, db, project, config, user_id):
    assert delete_config(client, user_id, project, config).status_code == 403
    assert configuration_names(db, project.public["id"]) == ["conf-public"]


def test_an_editor_deletes_a_configuration(client, db, project, config):
    assert delete_config(client, MEMBER_ID, project, config).status_code == 200
    assert configuration_names(db, project.public["id"]) == []


def test_a_configuration_of_a_deleted_project_is_not_deleted(client, db, project, config):
    delete_project(db, project.id)

    assert delete_config(client, USER_ID, project, config).status_code == 404
    assert configuration_names(db, project.public["id"]) == ["conf-public"]


def test_another_account_cannot_read_the_configurations(client, project, config):
    response = all_configurations(client, OTHER_ID, project.id, project.public["id"])

    assert response.status_code == 403


def test_another_account_cannot_apply_a_configuration(client, project, config):
    assert apply(client, OTHER_ID, project.id, project.public["id"], config).status_code == 403
    assert apply2(client, OTHER_ID, project.id, project.public["id"], config).status_code == 403


def test_a_viewer_reads_and_applies_the_configurations(client, project, config):
    listed = all_configurations(client, VIEWER_ID, project.id, project.public["id"])
    assert listed.status_code == 200
    assert [c["name"] for c in listed.json()["data"]] == ["conf-public"]
    assert apply(client, VIEWER_ID, project.id, project.public["id"], config).status_code == 200


def test_a_template_project_shows_no_private_model_to_another_account(client, db, project, config):
    make_template(db, project.id)
    private_config = configuration_id(db, project.private["id"], "conf-private")

    public = all_configurations(client, OTHER_ID, project.id, project.public["id"])
    private = all_configurations(client, OTHER_ID, project.id, project.private["id"])
    applied = apply(client, OTHER_ID, project.id, project.public["id"], config)
    applied_private = apply(client, OTHER_ID, project.id, project.private["id"], private_config)

    assert public.status_code == 200
    assert private.status_code == 404
    assert applied.status_code == 200
    assert project.private["id"] not in str(applied.json()["data"])
    assert applied_private.status_code == 404


# History


def add_history(client, user_id, project_id, model_id):
    return client.post("/projectHistory", json={
        "projectId": project_id, "modelId": model_id, "actionType": "update",
        "entityType": "element", "entityId": "e1", "entityName": "E1",
    }, headers=as_user(user_id))


@pytest.mark.parametrize("user_id", [OTHER_ID, VIEWER_ID])
def test_another_account_or_a_viewer_cannot_write_the_history(client, db, project, user_id):
    assert add_history(client, user_id, project.id, project.public["id"]).status_code == 403
    assert history_rows(db, project.id) == 0


def test_an_editor_writes_and_a_viewer_reads_the_history(client, db, project):
    assert add_history(client, MEMBER_ID, project.id, project.public["id"]).status_code == 200
    response = client.get("/projectHistory", params={"project_id": project.id}, headers=as_user(VIEWER_ID))

    assert response.status_code == 200
    assert len(response.json()["data"]) == 1


def test_the_history_of_a_deleted_project_is_not_found(client, db, project):
    delete_project(db, project.id)

    assert add_history(client, USER_ID, project.id, project.public["id"]).status_code == 404
    read = client.get("/projectHistory", params={"project_id": project.id}, headers=as_user(USER_ID))
    assert read.status_code == 404


# Annotations


def add_annotation(client, user_id, project_id, model_id):
    return client.post("/projectAnnotation", json={
        "projectId": project_id, "modelId": model_id, "annotation": {"text": "new"},
    }, headers=as_user(user_id))


def annotations(client, user_id, model_id):
    return client.get("/projectAnnotation", params={"model_id": model_id}, headers=as_user(user_id))


@pytest.mark.parametrize("user_id", [OTHER_ID, VIEWER_ID])
def test_another_account_or_a_viewer_cannot_annotate(client, project, user_id):
    assert add_annotation(client, user_id, project.id, project.public["id"]).status_code == 403


def test_an_annotation_needs_its_project(client, project):
    response = client.post("/projectAnnotation", json={
        "modelId": project.public["id"], "annotation": {"text": "new"},
    }, headers=as_user(USER_ID))

    assert response.status_code == 400


def test_an_annotation_cannot_go_to_the_model_of_another_project(client, db, project):
    second = create_project(db, feature_model(str(uuid4()), "Second"))

    # The owner of both projects sends a model of the first one with the
    # identifier of the second: the readers of the first would see it
    response = add_annotation(client, USER_ID, second, project.public["id"])

    assert response.status_code == 404


def test_an_editor_annotates_and_a_viewer_reads(client, project):
    assert add_annotation(client, MEMBER_ID, project.id, project.public["id"]).status_code == 200
    response = annotations(client, VIEWER_ID, project.public["id"])

    assert response.status_code == 200
    assert len(response.json()["data"]) == 1


def test_another_account_cannot_read_the_annotations(client, project, annotation):
    assert annotations(client, OTHER_ID, project.public["id"]).status_code == 403


def test_the_annotations_of_a_deleted_project_are_not_found(client, db, project, annotation):
    delete_project(db, project.id)

    assert annotations(client, USER_ID, project.public["id"]).status_code == 404


def test_the_annotations_of_a_model_not_saved_yet_are_read_by_the_members(client, db, project):
    # The database has no foreign key from project_annotation to model (the
    # ORM declares one): an annotation may name a model not saved yet.
    unsaved = str(uuid4())
    with db() as session:
        session.execute(text("PRAGMA foreign_keys = OFF"))
        session.add(ProjectAnnotation(
            id=str(uuid4()), project_id=project.id, model_id=unsaved, user_id=USER_ID,
            annotation={"text": "early"}, is_resolved=False,
            created_at=datetime.now(), updated_at=datetime.now(),
        ))
        session.commit()
        session.execute(text("PRAGMA foreign_keys = ON"))

    assert len(annotations(client, VIEWER_ID, unsaved).json()["data"]) == 1
    assert annotations(client, OTHER_ID, unsaved).status_code == 403
    assert annotations(client, OTHER_ID, str(uuid4())).json()["data"] == []


def change_annotation(client, action, user_id, annotation_id):
    params = {"annotation_id": annotation_id}
    headers = as_user(user_id)
    if action == "update":
        return client.put("/projectAnnotation", params=params, json={"annotation": {"text": "changed"}}, headers=headers)
    if action == "delete":
        return client.delete("/projectAnnotation", params=params, headers=headers)
    return client.put(f"/projectAnnotation/{action}", params=params, headers=headers)


@pytest.mark.parametrize("action", ["update", "delete", "resolve", "unresolve"])
@pytest.mark.parametrize("user_id", [OTHER_ID, VIEWER_ID])
def test_another_account_or_a_viewer_cannot_change_an_annotation(client, db, annotation, action, user_id):
    assert change_annotation(client, action, user_id, annotation).status_code == 403
    assert annotation_row(db, annotation) == ({"text": "note"}, False)


@pytest.mark.parametrize("action", ["update", "resolve", "unresolve", "delete"])
def test_an_editor_changes_an_annotation(client, annotation, action):
    assert change_annotation(client, action, MEMBER_ID, annotation).status_code == 200


# Conflicts


def propose(client, user_id, project, **extra):
    body = {
        "projectId": project.id, "modelId": project.public["id"], "entityType": "element",
        "entityId": "e2", "entityName": "E2", "conflictType": "update",
        "conflictingFields": ["name"], "proposedValue": {"name": "x"}, "operation": {"type": "update"},
    }
    body.update(extra)
    return client.post("/projectConflict", json=body, headers=as_user(user_id))


@pytest.mark.parametrize("user_id", [OTHER_ID, VIEWER_ID])
def test_another_account_or_a_viewer_cannot_open_a_conflict(client, project, user_id):
    assert propose(client, user_id, project).status_code == 403


def test_a_proposal_cannot_be_recorded_for_an_account_outside_the_project(client, project):
    response = propose(client, MEMBER_ID, project, remoteUserId=OTHER_ID,
                       remoteProposedValue={"name": "y"}, remoteOperation={"type": "update"})

    assert response.status_code == 403


def test_an_editor_records_a_proposal_of_the_owner(client, project):
    response = propose(client, MEMBER_ID, project, remoteUserId=USER_ID,
                       remoteProposedValue={"name": "y"}, remoteOperation={"type": "update"})

    assert response.status_code == 200


def test_a_viewer_cannot_propose_a_change(client, project, conflict):
    response = client.post("/projectConflict/change", params={"conflict_id": conflict[0]},
                           json={"proposedValue": {"name": "v"}, "operation": {}}, headers=as_user(VIEWER_ID))

    assert response.status_code == 403


@pytest.mark.parametrize("user_id", [VIEWER_ID, NO_ROLE_ID, OTHER_ID])
def test_a_viewer_a_member_without_a_role_or_another_account_cannot_vote(client, db, project, conflict, user_id):
    with db() as session:
        session.add(User(id=NO_ROLE_ID, user=NO_ROLE_ID, name=NO_ROLE_ID, email="no-role@example.org"))
        session.commit()
    add_member(db, project.id, NO_ROLE_ID, None)
    response = client.post("/projectConflict/vote", params={
        "conflict_id": conflict[0], "field_name": "name", "change_id": conflict[1],
    }, headers=as_user(user_id))

    assert response.status_code == 403


@pytest.mark.parametrize("user_id", [VIEWER_ID, OTHER_ID])
def test_a_viewer_or_another_account_cannot_resolve_a_conflict(client, db, conflict, user_id):
    response = client.put("/projectConflict/resolve", params={"conflict_id": conflict[0]}, headers=as_user(user_id))

    assert response.status_code == 403
    assert conflict_status(db, conflict[0]) == "pending"


def test_an_editor_resolves_a_conflict_and_a_viewer_reads_it(client, db, project, conflict):
    resolved = client.put("/projectConflict/resolve", params={"conflict_id": conflict[0]}, headers=as_user(MEMBER_ID))
    listed = client.get("/projectConflict", params={"project_id": project.id}, headers=as_user(VIEWER_ID))

    assert resolved.status_code == 200
    assert listed.status_code == 200
    assert [c["status"] for c in listed.json()["data"]] == ["resolved"]


def test_another_account_cannot_read_the_conflicts(client, project, conflict):
    response = client.get("/projectConflict", params={"project_id": project.id}, headers=as_user(OTHER_ID))

    assert response.status_code == 403


def test_the_conflicts_of_a_deleted_project_are_not_found(client, db, project, conflict):
    delete_project(db, project.id)

    response = client.get("/projectConflict", params={"project_id": project.id}, headers=as_user(USER_ID))
    assert response.status_code == 404
    assert propose(client, USER_ID, project).status_code == 404


# Members of a project


def test_another_account_cannot_list_the_members(client, project):
    response = client.get("/usersProject", params={"project_id": project.id}, headers=as_user(OTHER_ID))

    assert response.status_code == 403


def test_a_viewer_lists_the_members(client, project):
    response = client.get("/usersProject", params={"project_id": project.id}, headers=as_user(VIEWER_ID))

    assert response.status_code == 200
    assert {u["id"] for u in response.json()["data"]["users"]} == {USER_ID, MEMBER_ID, VIEWER_ID}


def test_the_members_of_an_unknown_project_are_not_found(client):
    response = client.get("/usersProject", params={"project_id": str(uuid4())}, headers=as_user(USER_ID))

    assert response.status_code == 404
