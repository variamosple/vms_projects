"""The /api/ai routes refuse a request without a session (PRJ-28).

Without a session, anybody could spend the AI keys of the service through
/api/ai/chat. main_api is imported with a stand-in for src.db_connector, as
in test_routes_session: no key, no database, no call to an AI provider.
"""
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

_CHAT = "/api/ai/chat"
_BODY = {"primaryModelId": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}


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
def client(main_api):
    return TestClient(main_api.app)


@pytest.fixture
def signed_in(main_api):
    """A valid session, without the session service."""
    def session(request: Request):
        request.state.user = types.SimpleNamespace(id="user-1")
        return request.state.user

    main_api.app.dependency_overrides[main_api.is_authenticated] = session
    yield
    main_api.app.dependency_overrides.pop(main_api.is_authenticated, None)


def test_chat_without_a_session_is_refused_before_any_provider_call(main_api, client):
    with patch.object(main_api, "_call_provider", new=AsyncMock()) as provider:
        response = client.post(_CHAT, json=_BODY)
    assert response.status_code == 401
    provider.assert_not_called()


def test_chat_with_an_invalid_token_is_refused(client):
    response = client.post(_CHAT, json=_BODY, headers={"Authorization": "Bearer not-a-token"})
    assert response.status_code == 401


def test_chat_without_a_session_is_refused_even_with_an_invalid_body(client):
    # Before the fix, the body was checked first: 422 showed the route open.
    assert client.post(_CHAT, json={}).status_code == 401


def test_debug_route_without_a_session_is_refused(client):
    assert client.get("/api/ai/_debug/openrouter").status_code == 401


def test_chat_with_a_session_reaches_the_provider_with_the_account(main_api, client, signed_in):
    answer = {"choices": [{"message": {"content": "hello"}}], "model": "openai/gpt-4o-mini"}
    with patch.object(main_api, "_openrouter_has_available_keys", new=AsyncMock(return_value=True)), \
            patch.object(main_api, "_call_provider", new=AsyncMock(return_value=answer)) as provider:
        response = client.post(_CHAT, json=_BODY)
    assert response.status_code == 200
    assert response.json()["content"] == "hello"
    payload = provider.call_args.args[0]
    assert payload["user"] == "user-1"


def test_chat_with_a_session_still_checks_the_body(client, signed_in):
    assert client.post(_CHAT, json={}).status_code == 422
