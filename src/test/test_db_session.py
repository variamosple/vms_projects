"""One database session per request (PRJ-10, PRJ-11).

A single session, opened at start-up and shared by every route, stayed in a
failed transaction after one SQL error: every route then answered 500 until
the service was restarted. Each request now gets its own session from
get_db, closed at its end and rolled back after an error.

The routes are called over HTTP with the client of test_project_writes.
"""
from uuid import uuid4

from fastapi.testclient import TestClient

from src.test.test_get_project import OTHER_ID
from src.test.test_project_writes import (  # noqa: F401 (fixtures)
    as_user,
    client,
    db,
    main_api,
    project,
    save,
)
from src.test.test_update_project import (  # noqa: F401 (fixture)
    USER_ID,
    feature_model,
    project_json,
    session_factory,
)


def new_project_request(model):
    return {
        "id": None,
        "name": "New",
        "template": False,
        "description": "",
        "author": "",
        "source": "",
        "project": project_json(model),
    }


def test_an_sql_error_does_not_break_the_next_requests(client, project):
    # model.id is a primary key over every project: a model id that another
    # project already uses makes the insert fail (PRJ-19)
    failing = TestClient(client.app, raise_server_exceptions=False)
    response = failing.post(
        "/saveProject",
        json=new_project_request(project.public),
        headers=as_user(OTHER_ID),
    )
    assert response.status_code == 500

    listed = client.get("/getProjects", headers=as_user(USER_ID))
    assert listed.status_code == 200
    assert [p["id"] for p in listed.json()["owned_projects"]] == [project.id]
    assert client.get("/getProjects", headers=as_user(OTHER_ID)).status_code == 200
    assert client.get(
        "/getProject", params={"project_id": project.id}, headers=as_user(USER_ID)
    ).status_code == 200
    created = save(client, OTHER_ID, new_project_request(feature_model(str(uuid4()), "M")))
    assert created.status_code == 200


def test_each_request_has_its_own_session_closed_at_its_end(client, main_api, db):
    sessions = []

    def recorded_session():
        session = db()
        sessions.append(session)
        try:
            yield session
        finally:
            session.close()

    main_api.app.dependency_overrides[main_api.get_db] = recorded_session
    for _ in range(2):
        assert client.get("/getProjects", headers=as_user(USER_ID)).status_code == 200
        assert client.get("/getTemplateProjects", headers=as_user(USER_ID)).status_code == 200

    assert len(sessions) == 4
    assert len({id(session) for session in sessions}) == 4
    assert all(not session.in_transaction() for session in sessions)

