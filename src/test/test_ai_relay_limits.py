"""The AI relay limits what an account can spend, and tells the client and the
log nothing of the provider's answer or of the conversation (PRJ-29 to PRJ-31).

main_api is imported with a stand-in for src.db_connector, as in
test_ai_routes_session. The providers are httpx mock transports with fake
keys: no call leaves the machine.
"""
import logging
import re
import sys
import types
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient

_CHAT = "/api/ai/chat"
_FREE = "google/gemma-4-31b-it:free"
_PAID = "deepseek/deepseek-flash"
_PROMPT = "prompt-of-the-user"
_SECRET = "detail-of-the-provider"
# What makes the editor call the same model again (Chatbot.tsx)
_EDITOR_RETRIES = re.compile(r"timeout|network|temporar|socket|ECONN|429|rate limit|Too Many", re.I)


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
def relay(main_api, monkeypatch):
    """A signed-in client, and providers that answer what the test decides."""
    state = types.SimpleNamespace(account="user-1", calls=[], answer=None)

    def session(request: Request):
        request.state.user = types.SimpleNamespace(id=state.account)
        return request.state.user

    def handler(request):
        state.calls.append(request)
        if isinstance(state.answer, Exception):
            raise state.answer
        return state.answer or httpx.Response(
            200, json={"choices": [{"message": {"content": "hello"}}], "model": "used-model"})

    for name in ("openrouter", "deepseek"):
        monkeypatch.setattr(main_api, f"_{name}_keys", [f"fake-key-of-{name}"])
        monkeypatch.setattr(main_api, f"_{name}_key_state", {})
        monkeypatch.setattr(main_api, f"_{name}_client",
                            httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(main_api, "_ai_account_calls", {})
    # The free models wait beyond 10 calls a minute per key: not in the tests
    monkeypatch.setattr(main_api, "_free_rpm_limiters", {})
    monkeypatch.setattr(main_api, "_free_global_limiter", main_api.SlidingWindowRateLimiter(1000, 60.0))
    monkeypatch.setitem(main_api.app.dependency_overrides, main_api.is_authenticated, session)
    client = TestClient(main_api.app)
    state.ask = lambda model=_PAID: client.post(
        _CHAT, json={"primaryModelId": model, "messages": [{"role": "user", "content": _PROMPT}]})
    state.client = client
    return state


def _message(response):
    return response.json()["detail"]["error"]["message"]


def test_the_debug_route_is_gone(relay):
    assert relay.client.get("/api/ai/_debug/openrouter").status_code == 404


@pytest.mark.parametrize("model", [_PAID, "deepseek/deepseek-v4-pro", _FREE])
def test_a_model_of_the_editor_is_relayed(relay, model):
    response = relay.ask(model)
    assert response.status_code == 200
    assert response.json() == {"content": "hello", "usedModelId": "used-model"}
    assert len(relay.calls) == 1


@pytest.mark.parametrize("model", [
    "openai/gpt-4o-mini",
    "openrouter/auto",
    "deepseek/deepseek-chat",
    "deepseek/anything:free",
    "google/gemma-4-31b-it:free:online",
    ":free",
])
def test_another_model_is_refused_without_a_call(main_api, relay, model):
    response = relay.ask(model)
    assert response.status_code == 400
    assert _message(response) == "This AI model is not available"
    assert relay.calls == []
    assert main_api._ai_account_calls == {}


def test_an_account_is_limited_per_minute_and_the_others_are_not(main_api, relay, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(main_api.time, "monotonic", lambda: now[0])
    for _ in range(30):
        main_api._count_account_call("user-1")
    now[0] += 10

    response = relay.ask()
    assert response.status_code == 429
    assert _message(response) == "AI request limit reached for this account"
    assert response.headers["retry-after"] == "50"
    assert response.json()["detail"]["error"]["retryAfter"] == 50
    assert relay.calls == []

    relay.account = "user-2"
    assert relay.ask().status_code == 200


def test_the_minute_passes_and_refused_calls_do_not_count(main_api, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(main_api, "_ai_account_calls", {})
    monkeypatch.setattr(main_api.time, "monotonic", lambda: now[0])
    for _ in range(30):
        main_api._count_account_call("user-1")
    for _ in range(5):
        with pytest.raises(main_api.HTTPException):
            main_api._count_account_call("user-1")
    now[0] += 60
    for _ in range(30):
        main_api._count_account_call("user-1")


def test_an_account_is_limited_per_day(main_api, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(main_api, "_ai_account_calls", {})
    monkeypatch.setattr(main_api.time, "monotonic", lambda: now[0])
    for _ in range(300):
        main_api._count_account_call("user-1")
        now[0] += 10
    with pytest.raises(main_api.HTTPException) as refusal:
        main_api._count_account_call("user-1")
    assert refusal.value.status_code == 429
    assert refusal.value.headers["Retry-After"] == str(86400 - 3000)

    # A day later, the forgotten accounts leave the memory too
    now[0] += 86400
    main_api._count_account_call("user-2")
    assert list(main_api._ai_account_calls) == ["user-2"]


@pytest.mark.parametrize("model", [_PAID, _FREE])
@pytest.mark.parametrize("answer, status, message", [
    (httpx.ReadTimeout(_SECRET), 504, "The AI provider did not answer in time"),
    (httpx.ConnectError(_SECRET), 502, "The AI provider could not be reached"),
    (429, 429, "The AI model is busy, try again later"),
    (400, 502, "The AI provider could not process the request"),
    (401, 502, "The AI provider could not process the request"),
    (402, 502, "The AI provider could not process the request"),
    (403, 502, "The AI provider could not process the request"),
    (500, 502, "The AI provider could not process the request"),
])
def test_a_provider_error_stays_in_the_log(relay, caplog, model, answer, status, message):
    if isinstance(answer, int):
        answer = httpx.Response(answer, json={"error": {"code": answer, "message": _SECRET}},
                                headers={"retry-after": "12"})
    relay.answer = answer
    with caplog.at_level(logging.INFO):
        response = relay.ask(model)
    assert response.status_code == status
    assert _message(response) == message
    assert not _EDITOR_RETRIES.search(message)
    assert _SECRET not in response.text
    assert _SECRET in caplog.text
    if status == 429:
        assert response.headers["retry-after"] == "12"


def test_an_error_inside_a_200_stays_in_the_log(relay, caplog):
    relay.answer = httpx.Response(200, json={"error": {"code": 500, "message": _SECRET}})
    with caplog.at_level(logging.INFO):
        response = relay.ask(_FREE)
    assert response.status_code == 502
    assert _message(response) == "The AI provider could not process the request"
    assert _SECRET not in response.text
    assert _SECRET in caplog.text


@pytest.mark.parametrize("status, disabled", [(401, True), (402, False), (403, False), (400, False)])
def test_only_a_401_disables_a_key(main_api, relay, status, disabled):
    # A 400 whose text speaks of an invalid token used to disable the key too
    relay.answer = httpx.Response(status, json={"error": {"code": status, "message": "invalid max token"}})
    relay.ask(_FREE)
    state = main_api._openrouter_key_state["fake-key-of-openrouter"]
    assert ("disabled_until" in state) is disabled


def test_a_free_model_is_not_replaced_by_a_paid_one(main_api, relay, monkeypatch):
    monkeypatch.setattr(main_api, "_openrouter_keys", [])
    response = relay.ask(_FREE)
    assert response.status_code == 503
    assert _message(response) == "No AI providers available"
    assert relay.calls == []


def test_without_a_deepseek_key_the_answer_is_503(main_api, relay, monkeypatch):
    monkeypatch.setattr(main_api, "_deepseek_keys", [])
    monkeypatch.setattr(main_api, "_load_deepseek_keys", lambda: [])
    response = relay.ask()
    assert response.status_code == 503
    assert _message(response) == "No AI providers available"


@pytest.mark.parametrize("model", [_PAID, _FREE])
def test_the_conversation_is_not_logged(relay, caplog, model):
    relay.answer = httpx.Response(200, json={"choices": [{"message": {"content": "answer-of-the-ai"}}]})
    with caplog.at_level(logging.DEBUG):
        assert relay.ask(model).status_code == 200
    assert _PROMPT not in caplog.text
    assert "answer-of-the-ai" not in caplog.text
    assert f"messages=1 chars={len(_PROMPT)}" in caplog.text
