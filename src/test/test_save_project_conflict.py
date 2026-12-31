"""Optimistic conflict detection on POST /saveProject.

Clients that do not send ``expected_date`` keep the legacy last-write-wins
behavior. Clients that pass ``expected_date`` receive a 409 Conflict without
overwriting the project, its models, or its configurations when the server
copy has moved ahead.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from src.model.modelDAO import ProjectDao
from src.model.modelDB import (
    Base,
    Language,
    ModelConfiguration,
    Project,
    User,
    user_project_association,
)
from src.test.test_get_project import MEMBER_ID
from src.test.test_project_writes import (  # noqa: F401 (fixtures)
    as_user,
    client,
    configuration_names,
    db,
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
from src.utils.project_version import (
    format_project_date,
    next_project_date,
    parse_expected_date,
)


def _get_project(client, user_id, project_id):
    return client.get(
        "/getProject", params={"project_id": project_id}, headers=as_user(user_id)
    )


# Timestamp helper invariants


def test_parse_expected_date_accepts_canonical_utc_offsets_and_fractional_digits():
    canonical = parse_expected_date("2026-12-30T10:15:32.123456Z")
    with_offset = parse_expected_date("2026-12-30T12:15:32.123456+02:00")
    naive = parse_expected_date("2026-12-30T10:15:32.123456")
    millis = parse_expected_date("2026-12-30T10:15:32.123Z")

    assert canonical == with_offset == naive
    assert canonical.tzinfo == timezone.utc
    assert millis.microsecond == 123000


@pytest.mark.parametrize("bad_value", ["", "   ", "not-a-date", "2026-13-40T00:00:00Z", 12345, True, {}])
def test_parse_expected_date_rejects_malformed_values(bad_value):
    with pytest.raises(ValueError):
        parse_expected_date(bad_value)


def test_next_project_date_is_strictly_monotonic_even_when_clock_is_behind():
    future = datetime.now(timezone.utc) + timedelta(hours=1)

    advanced_pg = next_project_date(future, dialect_name="postgresql")
    advanced_sqlite = next_project_date(future.replace(tzinfo=None), dialect_name="sqlite")

    assert advanced_pg == future + timedelta(microseconds=1)
    assert advanced_pg.tzinfo == timezone.utc
    assert advanced_sqlite == future.replace(tzinfo=None) + timedelta(microseconds=1)
    assert advanced_sqlite.tzinfo is None


# Backward compatibility when expected_date is omitted


def test_create_and_get_project_return_the_same_canonical_utc_date(client):
    created = save(client, USER_ID, save_request(None, feature_model(str(uuid4()), "M1")))

    assert created.status_code == 200
    created_data = created.json()["data"]
    assert created_data["date"].endswith("Z")

    opened = _get_project(client, USER_ID, created_data["id"])
    assert opened.status_code == 200
    assert opened.json()["data"]["project"]["date"] == created_data["date"]


def test_saving_without_expected_date_keeps_legacy_200_and_returns_new_date(client, db, project):
    opened = _get_project(client, USER_ID, project.id)
    initial_date = opened.json()["data"]["project"]["date"]

    # Current production clients send the stale ``date`` field from ProjectInformation
    # without ``expected_date`` on repeated saves: both must still succeed.
    first_body = save_request(project.id, project.public, project.private, name="First", date=initial_date)
    first = save(client, USER_ID, first_body)
    assert first.status_code == 200
    first_date = first.json()["data"]["date"]
    assert first_date > initial_date

    second_body = save_request(
        project.id, project.public, project.private, name="Second", date=initial_date, expected_date=None
    )
    second = save(client, USER_ID, second_body)
    assert second.status_code == 200
    second_date = second.json()["data"]["date"]
    assert second_date > first_date
    assert stored_project(db, project.id)[0] == "Second"


# Opt-in optimistic conflict detection


def test_saving_with_current_expected_date_succeeds_and_advances_the_token(client, db, project):
    opened = _get_project(client, USER_ID, project.id)
    t0 = opened.json()["data"]["project"]["date"]

    r1 = save(
        client,
        USER_ID,
        save_request(project.id, project.public, project.private, name="Rev 1", expected_date=t0),
    )
    assert r1.status_code == 200
    t1 = r1.json()["data"]["date"]
    assert t1 > t0

    r2 = save(
        client,
        MEMBER_ID,
        save_request(project.id, project.public, project.private, name="Rev 2", expected_date=t1),
    )
    assert r2.status_code == 200
    t2 = r2.json()["data"]["date"]
    assert t2 > t1
    assert stored_project(db, project.id)[0] == "Rev 2"


def test_saving_with_stale_expected_date_returns_409_without_overwriting(client, db, project):
    t0 = _get_project(client, USER_ID, project.id).json()["data"]["project"]["date"]

    edited_public = dict(project.public, name="Winner model")
    winner = save(
        client,
        USER_ID,
        save_request(project.id, edited_public, project.private, name="Winner", expected_date=t0),
    )
    assert winner.status_code == 200
    t1 = winner.json()["data"]["date"]

    stale_body = save_request(
        project.id,
        feature_model(str(uuid4()), "Stale intruder model"),
        name="Stale overwrite",
        expected_date=t0,
    )
    loser = save(client, MEMBER_ID, stale_body)

    assert loser.status_code == 409
    detail = loser.json()["detail"]
    assert detail["code"] == "PROJECT_CONFLICT"
    assert detail["current_date"] == t1
    assert stored_project(db, project.id)[0] == "Winner"
    assert stored_models(db, project.id) == {
        project.public["id"]: "Winner model",
        project.private["id"]: "Private",
    }
    assert configuration_names(db, project.private["id"]) == ["conf-private"]


def test_saving_with_malformed_expected_date_returns_400_without_writing(client, db, project):
    before = stored_project(db, project.id)

    response = save(
        client,
        USER_ID,
        save_request(project.id, project.public, project.private, name="Bad token", expected_date="not-a-timestamp"),
    )

    assert response.status_code == 400
    assert stored_project(db, project.id) == before


def test_saving_a_legacy_project_with_null_date_conflicts_when_expected_date_is_sent(client, db, project):
    with db() as session:
        session.get(Project, project.id).date = None
        session.commit()

    stale = save(
        client,
        USER_ID,
        save_request(
            project.id,
            project.public,
            project.private,
            name="Should fail",
            expected_date="2026-12-30T10:00:00.000000Z",
        ),
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["current_date"] is None
    assert stored_project(db, project.id)[0] == "Project"

    healed = save(
        client,
        USER_ID,
        save_request(project.id, project.public, project.private, name="Healed"),
    )
    assert healed.status_code == 200
    assert healed.json()["data"]["date"].endswith("Z")


# Concurrency: two simultaneous saves with the same expected_date


def test_simultaneous_saves_interleaved_before_cas_update_yield_one_200_and_one_409(
    client, db, project, monkeypatch
):
    """Deterministically exercises the database compare-and-swap race:
    both writers pass the initial version check on t0; the first commits t1
    before the second reaches the conditional UPDATE, so the second rolls back
    and returns 409 without touching models or configurations.
    """
    t0 = _get_project(client, USER_ID, project.id).json()["data"]["project"]["date"]
    original_extract = ProjectDao._extract_models
    interleaved = {"done": False}
    winner_date = {"value": None}

    def extract_with_concurrent_winner(self, payload):
        result = original_extract(self, payload)
        if not interleaved["done"]:
            interleaved["done"] = True
            # Another transaction commits while this request is between its
            # initial read and its conditional UPDATE.
            with db() as other_session:
                winner_resp = ProjectDao(other_session).update_project(
                    save_request(
                        project.id,
                        dict(project.public, name="Concurrent winner"),
                        project.private,
                        name="Concurrent winner",
                        expected_date=t0,
                    ),
                    USER_ID,
                )
                assert winner_resp.status_code == 200
                winner_date["value"] = winner_resp.body
        return result

    monkeypatch.setattr(ProjectDao, "_extract_models", extract_with_concurrent_winner)

    loser = save(
        client,
        MEMBER_ID,
        save_request(
            project.id,
            feature_model(str(uuid4()), "Lost race model"),
            name="Lost race",
            expected_date=t0,
        ),
    )

    assert loser.status_code == 409
    assert loser.json()["detail"]["code"] == "PROJECT_CONFLICT"
    with db() as session:
        current_date = format_project_date(session.get(Project, project.id).date)
    assert loser.json()["detail"]["current_date"] == current_date
    assert stored_project(db, project.id)[0] == "Concurrent winner"
    assert stored_models(db, project.id) == {
        project.public["id"]: "Concurrent winner",
        project.private["id"]: "Private",
    }
    assert configuration_names(db, project.private["id"]) == ["conf-private"]


def test_two_concurrent_http_saves_with_same_expected_date_produce_one_200_and_one_409(
    main_api, tmp_path
):
    """Two concurrent HTTP threads save the same project with the same
    ``expected_date`` against a file-backed SQLite database (one connection per
    thread, rather than StaticPool's single shared connection): exactly one
    wins with 200 and the other loses cleanly with 409.
    """
    db_path = tmp_path / "concurrent.db"
    schema_path = tmp_path / "variamos.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 10},
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection, _record):
        dbapi_connection.isolation_level = None
        dbapi_connection.execute(f"ATTACH DATABASE '{schema_path}' AS variamos")
        dbapi_connection.execute("PRAGMA foreign_keys = ON")
        dbapi_connection.execute("PRAGMA busy_timeout = 10000")

    @event.listens_for(engine, "begin")
    def _begin_immediate(conn):
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    tables = [
        Base.metadata.tables[f"variamos.{name}"]
        for name in ("user", "language", "project", "user_project", "model")
    ]
    Base.metadata.create_all(engine, tables=tables)
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE variamos.model_configuration ("
            " id VARCHAR PRIMARY KEY,"
            " model_id VARCHAR NOT NULL REFERENCES model (id) ON DELETE CASCADE,"
            " name VARCHAR NOT NULL,"
            " configuration JSON NOT NULL)"
        ))

    factory = sessionmaker(bind=engine, autoflush=False)
    public_model = feature_model(str(uuid4()), "Public")
    private_model = feature_model(str(uuid4()), "Private")
    with factory() as session:
        session.add(User(id=USER_ID, user="kit", name="Kit", email="kit@example.org"))
        session.add(User(id=MEMBER_ID, user=MEMBER_ID, name=MEMBER_ID, email=f"{MEMBER_ID}@example.org"))
        session.add(Language(id=1, name="Feature model"))
        session.commit()
    with factory() as session:
        resp = ProjectDao(session).create_project(save_request(None, public_model, private_model), USER_ID)
        project_id = resp.body
    import json
    project_id = json.loads(project_id)["data"]["id"]
    with factory() as session:
        session.execute(user_project_association.insert().values(
            user_id=MEMBER_ID, project_id=project_id, role="editor",
        ))
        session.add(ModelConfiguration(
            id=str(uuid4()), model_id=private_model["id"], name="conf-private", configuration={"features": []},
        ))
        session.commit()

    def signed_in(request: Request):
        request.state.user = SimpleNamespace(id=request.headers["X-Test-User"], permissions=[])

    def request_session():
        session = factory()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    main_api.app.dependency_overrides[main_api.is_authenticated] = signed_in
    main_api.app.dependency_overrides[main_api.is_named_account] = signed_in
    main_api.app.dependency_overrides[main_api.get_db] = request_session
    try:
        t0 = _get_project(TestClient(main_api.app), USER_ID, project_id).json()["data"]["project"]["date"]
        barrier = threading.Barrier(2)

        def send_save(user_id, label):
            thread_client = TestClient(main_api.app)
            body = save_request(
                project_id,
                dict(public_model, name=label),
                private_model,
                name=label,
                expected_date=t0,
            )
            barrier.wait(timeout=5)
            return save(thread_client, user_id, body)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(send_save, USER_ID, "Save A")
            f2 = pool.submit(send_save, MEMBER_ID, "Save B")
            responses = [f1.result(timeout=10), f2.result(timeout=10)]

        statuses = sorted(r.status_code for r in responses)
        assert statuses == [200, 409]
        winner = next(r for r in responses if r.status_code == 200)
        loser = next(r for r in responses if r.status_code == 409)
        assert loser.json()["detail"]["code"] == "PROJECT_CONFLICT"
        assert loser.json()["detail"]["current_date"] == winner.json()["data"]["date"]
        assert stored_project(factory, project_id)[0] in ("Save A", "Save B")
        assert configuration_names(factory, private_model["id"]) == ["conf-private"]
    finally:
        main_api.app.dependency_overrides.clear()
        engine.dispose()


# Secondary writers that modify variamos.project also advance date


def test_rename_advances_date_so_stale_save_conflicts(client, db, project):
    t0 = _get_project(client, USER_ID, project.id).json()["data"]["project"]["date"]

    renamed = rename(client, USER_ID, project.id, "Renamed concurrently")
    assert renamed.status_code == 200
    t1 = renamed.json()["data"]["date"]
    assert t1 > t0

    stale = save(
        client,
        MEMBER_ID,
        save_request(project.id, project.public, project.private, name="Old name", expected_date=t0),
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["current_date"] == t1
    assert stored_project(db, project.id)[0] == "Renamed concurrently"


def test_admin_update_project_advances_date_and_returns_404_when_unknown(client, db, project):
    from src.infrastructure.entry_points.projects_admin_controller_v1 import (
        ProjectDTO,
        update_project as admin_update_project,
    )

    t0 = _get_project(client, USER_ID, project.id).json()["data"]["project"]["date"]

    with db() as session:
        missing = admin_update_project(
            str(uuid4()),
            ProjectDTO(name="Missing", template=False),
            session,
        )
        assert missing.errorCode == 404

        updated = admin_update_project(
            project.id,
            ProjectDTO(
                name="Edited by admin",
                template=False,
                author="Admin",
                description="Updated",
                source="Admin UI",
            ),
            session,
        )
        assert updated.errorCode is None
        t1 = format_project_date(session.get(Project, project.id).date)
        assert t1 > t0

    stale = save(
        client,
        USER_ID,
        save_request(project.id, project.public, project.private, name="Stale PLE", expected_date=t0),
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["current_date"] == t1
    assert stored_project(db, project.id)[0] == "Edited by admin"
