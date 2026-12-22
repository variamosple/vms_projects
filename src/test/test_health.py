import logging

import pytest
from unittest.mock import MagicMock
from src.utils.health_service import HealthService
from src.model.health import HealthResponse


@pytest.fixture(autouse=True)
def public_key(monkeypatch):
    """The public key, loaded unless a test takes it away."""
    keys = {"public": object()}
    monkeypatch.setattr("src.utils.health_service.get_public_key", lambda: keys["public"])
    return keys


def test_health_service_database_up():
    mock_db = MagicMock()
    mock_db.execute.return_value = None

    service = HealthService(service_name="vms_projects", version="1.2.3")
    response, status_code = service.assess_health(mock_db)

    assert status_code == 200
    assert response.status == "UP"
    assert response.serviceName == "vms_projects"
    assert response.version == "1.2.3"
    assert response.checks.database.status == "UP"
    assert response.checks.database.latencyMs >= 0
    assert response.checks.memory.percentage >= 0

def test_health_service_database_down(caplog):
    mock_db = MagicMock()
    mock_db.execute.side_effect = Exception("Database connection refused")

    service = HealthService(service_name="vms_projects")
    with caplog.at_level(logging.WARNING):
        response, status_code = service.assess_health(mock_db)

    assert status_code == 503
    assert response.status == "DEGRADED"
    assert response.checks.database.status == "DOWN"
    # /health is public: the error text (host, port, user) stays in the log.
    assert response.checks.database.message == "Database unavailable"
    assert "Database connection refused" not in response.model_dump_json()
    assert "Database connection refused" in caplog.text
    assert response.checks.security.status == "UP"


def test_health_service_public_key_missing(public_key, caplog):
    public_key["public"] = None

    service = HealthService(service_name="vms_projects")
    with caplog.at_level(logging.WARNING):
        response, status_code = service.assess_health(MagicMock())

    assert status_code == 503
    assert response.status == "DEGRADED"
    assert response.checks.database.status == "UP"
    assert response.checks.security.status == "DOWN"
    # The client learns neither which key nor which variable.
    assert response.checks.security.message == "Authentication unavailable"
    assert "KEY" not in response.model_dump_json().upper()
    assert "VARIAMOS_PUBLIC_KEY_PATH" in caplog.text


def test_health_service_public_key_loaded():
    response, status_code = HealthService().assess_health(MagicMock())

    assert status_code == 200
    assert response.checks.security.status == "UP"
    assert response.checks.security.message is None
