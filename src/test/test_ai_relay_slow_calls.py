"""One slow, long or refused call of the AI relay does not spend the service
nor stop the calls of the others, and the log holds nothing of a key (PRJ-29,
PRJ-33, PRJ-34).

The providers are httpx mock transports with fake keys: no call leaves the
machine.
"""
import asyncio
import json
import logging
import time
import types

import httpx
import pytest
from fastapi import Request

_CHAT = "/api/ai/chat"
_FREE = "google/gemma-4-31b-it:free"
_PAID = "deepseek/deepseek-flash"
_KEYS = ["sk-first-abcdefghijkl-1111", "sk-second-mnopqrstuvwx-2222"]


def _run(coroutine):
    """asyncio.run, but Python 3.9 keeps its current loop for the next imports."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


@pytest.fixture
def relay(main_api, monkeypatch):
    """A signed-in client, and providers that answer what the test decides."""
    state = types.SimpleNamespace(calls=[], answer=None)

    def session(request: Request):
        request.state.user = types.SimpleNamespace(id="user-1")
        return request.state.user

    async def handler(request):
        state.calls.append(request)
        answer = state.answer
        if callable(answer):
            answer = await answer(request)
        if isinstance(answer, Exception):
            raise answer
        return answer or _answer("hello")

    for name in ("openrouter", "deepseek"):
        monkeypatch.setattr(main_api, f"_{name}_keys", list(_KEYS))
        monkeypatch.setattr(main_api, f"_{name}_last_idx", 0)
        monkeypatch.setattr(main_api, f"_{name}_client",
                            httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(main_api, "_openrouter_key_state", {})
    monkeypatch.setattr(main_api, "_ai_account_calls", {})
    monkeypatch.setattr(main_api, "_free_rpm_limiters", {})
    monkeypatch.setattr(main_api, "_free_global_limiter", main_api.SlidingWindowRateLimiter(20, 60.0))
    monkeypatch.setitem(main_api.app.dependency_overrides, main_api.is_authenticated, session)

    async def ask(client, model=_PAID, content="hi", **more):
        return await client.post(_CHAT, json={
            "primaryModelId": model, "messages": [{"role": "user", "content": content}], **more})

    def run(scenario):
        async def go():
            transport = httpx.ASGITransport(app=main_api.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await scenario(client)
        return _run(go())

    state.ask, state.run = ask, run
    state.one = lambda *args, **more: run(lambda client: ask(client, *args, **more))
    return state


def _answer(content, **choice):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, **choice}], "model": "m"})


def _message(response):
    return response.json()["detail"]["error"]["message"]


def _sent(relay):
    return json.loads(relay.calls[-1].content)


# --- length of the answer and of the request

def test_a_paid_model_has_a_token_limit_and_a_free_one_keeps_its_own(relay):
    relay.one(_PAID)
    assert _sent(relay)["max_tokens"] == 32768
    relay.one(_FREE)
    assert "max_tokens" not in _sent(relay)


@pytest.mark.parametrize("model", [_PAID, _FREE])
def test_a_long_answer_comes_back_whole(relay, model):
    # The largest model of the copy of production, written as a patch: 197 KB
    ops = [{"op": "createElement", "type": "ConcreteFeature", "name": f"élément {i}"} for i in range(3000)]
    text = json.dumps({"ops": ops}, ensure_ascii=False)
    assert len(text) > 197_000
    relay.answer = _answer(text, finish_reason="stop")
    response = relay.one(model)
    assert response.status_code == 200
    assert json.loads(response.json()["content"]) == {"ops": ops}


@pytest.mark.parametrize("model", [_PAID, _FREE])
def test_a_cut_answer_is_an_error_not_a_broken_json(relay, model):
    relay.answer = _answer('{"ops":[{"op":"crea', finish_reason="length")
    response = relay.one(model)
    assert response.status_code == 502
    assert _message(response) == "The AI answer was too long and was cut"


def test_a_request_too_large_is_refused_without_a_call(main_api, relay):
    # Bytes, not characters: "é" takes two
    assert relay.one(content="é" * 250_000).status_code == 200
    relay.calls.clear()
    main_api._ai_account_calls.clear()
    response = relay.one(content="é" * 250_000 + "a")
    assert response.status_code == 413
    assert _message(response) == "The request to the AI is too large"
    assert relay.calls == []
    assert main_api._ai_account_calls == {}


# --- slow calls

def test_three_slow_calls_do_not_hold_the_fourth(relay):
    async def scenario(client):
        slow_ones, release = [], asyncio.Event()

        async def answer(request):
            if b"slow" in request.content:
                slow_ones.append(request)
                await release.wait()
            return _answer("hello")

        relay.answer = answer
        slow = [asyncio.create_task(relay.ask(client, _FREE, "slow")) for _ in range(3)]
        while len(slow_ones) < 3:
            await asyncio.sleep(0.01)
        fourth = await asyncio.wait_for(relay.ask(client, _FREE, "fast"), 2)
        assert not any(task.done() for task in slow)
        release.set()
        return [fourth, *await asyncio.gather(*slow)]

    assert [r.status_code for r in relay.run(scenario)] == [200] * 4


@pytest.mark.parametrize("model", [_PAID, _FREE])
def test_a_call_ends_at_its_deadline_and_leaves_the_key_usable(main_api, relay, monkeypatch, model):
    monkeypatch.setattr(main_api, "AI_CALL_SECONDS", 0.05)
    cancelled = []

    async def answer(request):
        if b"slow" not in request.content:
            return _answer("hello")
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def scenario(client):
        return await relay.ask(client, model, "slow"), await relay.ask(client, model, "fast")

    relay.answer = answer
    slow, fast = relay.run(scenario)
    assert slow.status_code == 504
    assert _message(slow) == "The AI provider did not answer in time"
    assert cancelled == [True]
    assert fast.status_code == 200


# proxy_read_timeout of /vms_projects/api/ai/ in nginx.conf of variamos_server.
_PROXY_SECONDS = 270


def test_the_deadline_comes_before_the_one_of_the_proxy(main_api):
    assert main_api.AI_MAX_QUEUE_SECONDS < main_api.AI_CALL_SECONDS < _PROXY_SECONDS


@pytest.mark.parametrize("answer", [
    httpx.ReadTimeout("slow"),
    httpx.Response(400, json={"error": {"code": 400, "message": "too long"}}),
    httpx.Response(404, json={"error": {"code": 404, "message": "no such model"}}),
])
def test_a_failed_call_does_not_pause_the_key_for_the_others(main_api, relay, monkeypatch, answer):
    monkeypatch.setattr(main_api, "_openrouter_keys", _KEYS[:1])
    relay.answer = answer
    assert relay.one(_FREE).status_code in (502, 504)
    relay.answer = None
    assert relay.one(_FREE).status_code == 200


# --- free calls beyond the limit of a minute

def test_a_free_call_beyond_the_limit_is_refused_at_once(main_api, relay, monkeypatch):
    monkeypatch.setattr(main_api, "_openrouter_keys", _KEYS[:1])

    async def scenario(client):
        accepted = [await relay.ask(client, _FREE) for _ in range(10)]
        start = time.monotonic()
        refused = await relay.ask(client, _FREE)
        return accepted, refused, time.monotonic() - start, await relay.ask(client, _PAID)

    accepted, refused, waited, paid = relay.run(scenario)
    assert [r.status_code for r in accepted] == [200] * 10
    assert refused.status_code == 429
    assert _message(refused) == "The AI model is busy, try again later"
    assert 50 <= int(refused.headers["retry-after"]) <= 60
    assert waited < 2
    assert paid.status_code == 200


def test_a_short_wait_for_a_place_is_waited(main_api):
    async def go():
        limiter = main_api.SlidingWindowRateLimiter(1, 0.1)
        first = await limiter.acquire(1.0)
        return await limiter.acquire(1.0) - first

    assert _run(go()) >= 0.1


def test_a_refused_free_call_takes_no_place(main_api, relay, monkeypatch):
    monkeypatch.setattr(main_api, "_free_global_limiter", main_api.SlidingWindowRateLimiter(1, 60.0))
    assert relay.one(_FREE).status_code == 200
    assert relay.one(_FREE).status_code == 429
    places = [len(limiter._calls) for limiter in main_api._free_rpm_limiters.values()]
    assert sorted(places) == [0, 1]


# --- log and provider

def _pieces(key, size=4):
    return {key[i:i + size] for i in range(3, len(key) - size + 1)}


@pytest.mark.parametrize("model", [_PAID, _FREE])
@pytest.mark.parametrize("answer", [
    None,
    httpx.ReadTimeout("slow"),
    httpx.ConnectError("down"),
    httpx.LocalProtocolError(f"Illegal header value b'Bearer {_KEYS[0]}\\n'"),
    httpx.Response(401, json={"error": {"code": "invalid_request_error",
                                        "message": f"Your api key: ****{_KEYS[0][-4:]} is invalid"}}),
    httpx.Response(200, json={"error": {"code": 401, "message": f"bad key {_KEYS[0]}"}}),
    httpx.Response(429, json={"error": {"code": 429, "message": "slow down"}}),
    httpx.Response(500, json={"error": {"code": 500, "message": "oops"}}),
])
def test_no_part_of_a_key_reaches_the_log_or_the_client(relay, caplog, model, answer):
    relay.answer = answer
    with caplog.at_level(logging.DEBUG):
        response = relay.one(model)
    for piece in _pieces(_KEYS[0]):
        assert piece not in caplog.text
        assert piece not in response.text
    assert "key=1/2" in caplog.text


@pytest.mark.parametrize("name", ["openrouter", "deepseek"])
def test_loading_the_keys_logs_their_number_only(main_api, monkeypatch, caplog, name):
    monkeypatch.setattr(main_api, f"_{name}_keys", [])
    monkeypatch.setattr(main_api, f"_{name}_client", None)
    monkeypatch.setattr(main_api, f"_load_{name}_keys", lambda: list(_KEYS))
    with caplog.at_level(logging.DEBUG):
        _run(getattr(main_api, f"_ensure_{name}_initialized")())
    assert "keys loaded: 2" in caplog.text
    assert not any(piece in caplog.text for key in _KEYS for piece in _pieces(key))


def test_the_origin_of_the_client_is_not_sent_to_the_provider(relay):
    async def scenario(client):
        client.headers["Origin"] = "https://somewhere.example"
        return await relay.ask(client, _FREE)

    assert relay.run(scenario).status_code == 200
    assert "somewhere.example" not in str(relay.calls[-1].headers)
    assert relay.calls[-1].headers["http-referer"] == "https://app.variamos.com"


def test_the_paid_calls_take_the_keys_in_turn(relay):
    for _ in range(3):
        relay.one(_PAID)
    assert [c.headers["authorization"][len("Bearer "):] for c in relay.calls] == [_KEYS[0], _KEYS[1], _KEYS[0]]


def test_the_fallback_models_of_the_editor_are_still_accepted_and_ignored(relay):
    response = relay.one(_FREE, fallbackModelIds=[_PAID, "openai/gpt-4o-mini"])
    assert response.status_code == 200
    assert len(relay.calls) == 1
    assert _sent(relay)["model"] == _FREE
    assert "fallback" not in relay.calls[-1].content.decode()
