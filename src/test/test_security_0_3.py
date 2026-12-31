"""Security contract tests for variamos-security 0.3.0 in vms_projects.

Verifies with real ephemeral RSA keys (no mocked security guards):
- ``is_named_account`` guards all project write/management routes and ``/findUser``,
  refusing Guest-only sessions with 403 while accepting named accounts.
- Guest sessions can still reach read routes required by the editor (templates,
  project listing, current user).
- Optional two-key RS256 rotation via ``VARIAMOS_PREVIOUS_PUBLIC_KEY_PATH`` works
  when configured and is not required when omitted.
- Strict integer parity on ``exp`` and ``iat`` refuses floats, numeric strings,
  booleans, and nulls with 401.
"""
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from src.utils.health_service import HealthService
from variamos_security import load_keys


def _generate_rsa_pair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_key, public_pem


def _sign_token(
    private_key,
    *,
    roles: Optional[List[str]] = None,
    sub: str = "00000000-0000-4000-8000-000000000002",
    exp: Any = "default",
    iat: Any = "default",
) -> str:
    now = int(time.time())
    payload: Dict[str, Any] = {
        "sub": sub,
        "name": "Test Account",
        "userName": "tester",
        "email": "tester@example.org",
        "iss": "variamos_ms_admin",
        "aud": ["variamos-platform", "localhost"],
    }
    if roles is not None:
        payload["roles"] = roles
    payload["iat"] = now if iat == "default" else iat
    payload["exp"] = (now + 900) if exp == "default" else exp
    return jwt.encode(payload, private_key, algorithm="RS256")


@pytest.fixture
def rsa_keys(tmp_path):
    primary_priv, primary_pub = _generate_rsa_pair()
    previous_priv, previous_pub = _generate_rsa_pair()
    unknown_priv, _ = _generate_rsa_pair()

    primary_path = tmp_path / "primary.pub.pem"
    previous_path = tmp_path / "previous.pub.pem"
    primary_path.write_bytes(primary_pub)
    previous_path.write_bytes(previous_pub)

    return {
        "primary_priv": primary_priv,
        "previous_priv": previous_priv,
        "unknown_priv": unknown_priv,
        "primary_path": str(primary_path),
        "previous_path": str(previous_path),
    }


@pytest.fixture
def security_env(monkeypatch, rsa_keys):
    """Load only the primary public key (production default without rotation)."""
    monkeypatch.setenv("VARIAMOS_PUBLIC_KEY_PATH", rsa_keys["primary_path"])
    monkeypatch.delenv("VARIAMOS_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.delenv("VARIAMOS_PREVIOUS_PUBLIC_KEY_PATH", raising=False)
    monkeypatch.setenv("VARIAMOS_JWT_CLAIMS_MODE", "enforce")
    load_keys()
    yield rsa_keys


@pytest.fixture
def client(main_api, security_env):
    main_api.app.dependency_overrides.clear()
    try:
        yield TestClient(main_api.app)
    finally:
        main_api.app.dependency_overrides.clear()


EXPECTED_NAMED_ACCOUNT_ROUTES = {
    ("POST", "/saveProject"),
    ("POST", "/shareProject"),
    ("DELETE", "/removeCollaborator"),
    ("POST", "/changeUserRole"),
    ("POST", "/changeProjectCollaborative"),
    ("GET", "/findUser"),
    ("PUT", "/updateProjectName"),
    ("DELETE", "/deleteProject"),
    ("POST", "/addConfiguration"),
    ("DELETE", "/deleteConfiguration"),
    ("POST", "/projectHistory"),
    ("POST", "/projectAnnotation"),
    ("DELETE", "/projectAnnotation"),
    ("PUT", "/projectAnnotation/resolve"),
    ("PUT", "/projectAnnotation/unresolve"),
    ("PUT", "/projectAnnotation"),
    ("POST", "/projectConflict"),
    ("POST", "/projectConflict/change"),
    ("POST", "/projectConflict/vote"),
    ("PUT", "/projectConflict/resolve"),
}


def test_all_write_and_directory_routes_require_is_named_account(main_api):
    route_deps = {}
    for route in main_api.app.routes:
        if isinstance(route, APIRoute):
            deps = {dep.call for dep in route.dependant.dependencies}
            for method in route.methods:
                route_deps[(method, route.path)] = deps

    for key in EXPECTED_NAMED_ACCOUNT_ROUTES:
        assert key in route_deps, f"Missing route {key}"
        assert main_api.is_named_account in route_deps[key], (
            f"Route {key} must depend on is_named_account"
        )

    # Guest-accessible read routes stay on is_authenticated
    for key in (
        ("GET", "/getUser"),
        ("GET", "/getProjects"),
        ("GET", "/getTemplateProjects"),
        ("GET", "/getProject"),
    ):
        assert main_api.is_authenticated in route_deps[key]
        assert main_api.is_named_account not in route_deps[key]


@pytest.mark.parametrize("roles", [["Guest"], ["guest"], ["  GUEST  "]])
@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/saveProject", {"id": None, "name": "Guest attempt", "project": {}}),
        ("PUT", "/updateProjectName", {"id": "p1", "name": "Guest rename"}),
        ("DELETE", "/deleteProject", {"id": "p1"}),
        ("POST", "/shareProject", {"project_id": "p1", "user_email": "a@example.org", "user_role": "viewer"}),
        ("DELETE", "/removeCollaborator?project_id=p1&collaborator_id=u2", None),
        ("POST", "/changeUserRole", {"project_id": "p1", "collaborator_id": "u2", "role": "viewer"}),
        ("POST", "/changeProjectCollaborative", {"project_id": "p1"}),
        ("GET", "/findUser?user_mail=a@example.org", None),
        ("POST", "/projectHistory", {"projectId": "p1"}),
        ("POST", "/projectAnnotation", {"projectId": "p1", "modelId": "m1"}),
        ("POST", "/projectConflict", {"projectId": "p1"}),
    ],
)
def test_guest_only_session_is_refused_with_403_on_named_account_routes(
    client, security_env, roles, method, path, body
):
    token = _sign_token(security_env["primary_priv"], roles=roles)
    headers = {"Authorization": f"Bearer {token}"}

    response = client.request(method, path, json=body, headers=headers)

    assert response.status_code == 403
    assert response.json()["errorCode"] == 403


def test_guest_session_still_accesses_read_routes(client, security_env):
    token = _sign_token(security_env["primary_priv"], roles=["Guest"])
    headers = {"Authorization": f"Bearer {token}"}

    response = client.get("/getUser", headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["user"]["id"] == "00000000-0000-4000-8000-000000000002"


@pytest.mark.parametrize("roles", [["User"], ["Guest", "User"], []])
def test_named_account_passes_is_named_account_guard(client, security_env, monkeypatch, roles):
    token = _sign_token(security_env["primary_priv"], roles=roles)
    headers = {"Authorization": f"Bearer {token}"}
    fake_user = SimpleNamespace(id="u-found", name="Found User")
    monkeypatch.setattr("main_api.UserDao.get_by_email", lambda _self, _email: fake_user)

    response = client.get("/findUser?user_mail=found@example.org", headers=headers)

    assert response.status_code == 200
    assert response.json() == {"id": "u-found", "name": "Found User"}


def test_without_previous_key_env_only_primary_key_tokens_are_accepted(client, security_env):
    primary_token = _sign_token(security_env["primary_priv"], roles=["User"])
    previous_token = _sign_token(security_env["previous_priv"], roles=["User"])

    assert client.get("/getUser", headers={"Authorization": f"Bearer {primary_token}"}).status_code == 200
    assert client.get("/getUser", headers={"Authorization": f"Bearer {previous_token}"}).status_code == 401

    health_resp, status = HealthService().assess_health(MagicMock())
    assert status == 200
    assert health_resp.checks.security.status == "UP"


def test_two_key_rotation_accepts_primary_and_previous_and_rejects_unknown(
    client, security_env, monkeypatch
):
    monkeypatch.setenv("VARIAMOS_PREVIOUS_PUBLIC_KEY_PATH", security_env["previous_path"])
    load_keys()

    primary_token = _sign_token(security_env["primary_priv"], roles=["User"])
    previous_token = _sign_token(security_env["previous_priv"], roles=["User"])
    previous_guest = _sign_token(security_env["previous_priv"], roles=["Guest"])
    unknown_token = _sign_token(security_env["unknown_priv"], roles=["User"])

    fake_user = SimpleNamespace(id="u-rot", name="Rotated")
    monkeypatch.setattr("main_api.UserDao.get_by_email", lambda _self, _email: fake_user)

    assert client.get("/findUser?user_mail=rot@example.org", headers={"Authorization": f"Bearer {primary_token}"}).status_code == 200
    assert client.get("/findUser?user_mail=rot@example.org", headers={"Authorization": f"Bearer {previous_token}"}).status_code == 200
    # Guest role is still enforced to 403 even when verified via the previous key
    assert client.get("/findUser?user_mail=rot@example.org", headers={"Authorization": f"Bearer {previous_guest}"}).status_code == 403
    assert client.get("/findUser?user_mail=rot@example.org", headers={"Authorization": f"Bearer {unknown_token}"}).status_code == 401


@pytest.mark.parametrize(
    "claim_name,bad_value",
    [
        ("exp", str(int(time.time()) + 900)),
        ("exp", float(int(time.time()) + 900) + 0.5),
        ("exp", True),
        ("exp", None),
        ("iat", str(int(time.time()))),
        ("iat", float(int(time.time())) + 0.25),
        ("iat", False),
        ("iat", None),
    ],
)
def test_non_strict_integer_exp_or_iat_is_refused_with_401(
    client, security_env, claim_name, bad_value
):
    kwargs = {"roles": ["User"], claim_name: bad_value}
    token = _sign_token(security_env["primary_priv"], **kwargs)

    response = client.get("/getUser", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
