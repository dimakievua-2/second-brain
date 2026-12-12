import json
import logging

import httpx
import pytest

from secondbrain.modules.ai.ollama import (
    ExtractionFailed,
    OllamaClient,
    OllamaTimeout,
    OllamaUnavailable,
)

SECRET = "SENTINEL-MESSAGE-TEXT"
OUT = "SENTINEL-MODEL-OUTPUT"
MSGS = [{"role": "system", "content": "sys"}, {"role": "user", "content": SECRET}]
GOOD = json.dumps({"intent": "new_event", "title": "Zahnarzt"})


def client(handler):
    return OllamaClient(
        "http://ollama.test", timeout=5, num_ctx=2048, transport=httpx.MockTransport(handler)
    )


def reply(content, **extra):
    return httpx.Response(
        200,
        json={"message": {"content": content}, "prompt_eval_count": 10, "eval_count": 5, **extra},
    )


def test_request_body():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return reply(GOOD)

    res = client(handler).chat_extract("m1", MSGS)
    body = seen[0]
    assert body["model"] == "m1" and body["stream"] is False and body["think"] is False
    assert body["options"] == {"temperature": 0, "num_ctx": 2048, "seed": 42}
    assert body["format"]["required"] == ["intent"]
    assert (res.first_try_valid, res.prompt_tokens, res.eval_tokens) == (True, 10, 5)
    assert res.extraction.title == "Zahnarzt"


def test_keep_alive_sent_only_when_set():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return reply(GOOD)

    client(handler).chat_extract("m", MSGS)
    assert "keep_alive" not in seen[0]
    for given, sent in (("30m", "30m"), ("-1", -1)):
        c = OllamaClient(
            "http://ollama.test", transport=httpx.MockTransport(handler), keep_alive=given
        )
        c.chat_extract("m", MSGS)
        assert seen[-1]["keep_alive"] == sent


def test_retry_appends_error_then_succeeds():
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return reply("not json" if len(bodies) == 1 else GOOD)

    res = client(handler).chat_extract("m", MSGS)
    assert res.first_try_valid is False and len(bodies) == 2
    assert res.prompt_tokens == 20
    tail = bodies[1]["messages"][-2:]
    assert tail[0] == {"role": "assistant", "content": "not json"}
    assert "invalid" in tail[1]["content"]


def test_second_failure_carries_no_model_output():
    c = client(lambda req: reply(json.dumps({"intent": "dance", "x": OUT})))
    with pytest.raises(ExtractionFailed) as err:
        c.chat_extract("m", MSGS)
    assert not hasattr(err.value, "raw")
    assert OUT not in str(err.value) and OUT not in repr(err.value.args)
    assert OUT not in repr(vars(err.value))


def test_timeout_and_connection_error():
    def slow(req):
        raise httpx.ReadTimeout("t", request=req)

    def down(req):
        raise httpx.ConnectError("refused", request=req)

    with pytest.raises(OllamaTimeout):
        client(slow).chat_extract("m", MSGS)
    with pytest.raises(OllamaUnavailable):
        client(down).chat_extract("m", MSGS)


def test_http_error_status():
    with pytest.raises(OllamaUnavailable, match="404"):
        client(lambda req: httpx.Response(404, json={"error": "model not found"})).chat_extract(
            "m", MSGS
        )


def test_unload_and_ps():
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, req.content))
        if req.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "m1", "size": 123}]})
        return httpx.Response(200, json={})

    c = client(handler)
    c.unload("m1")
    assert c.ps() == {"m1": 123}
    assert json.loads(seen[0][2]) == {"model": "m1", "keep_alive": 0}
    assert seen[0][1] == "/api/generate"


def test_logs_hold_no_text_or_output(caplog):
    caplog.set_level(logging.DEBUG)
    bodies = []

    def handler(req):
        bodies.append(1)
        return reply(f"{OUT} bad" if len(bodies) == 1 else GOOD)

    client(handler).chat_extract("m", MSGS)
    with pytest.raises(ExtractionFailed):
        client(lambda req: reply(OUT)).chat_extract("m", MSGS)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "ollama_chat" in text
    assert SECRET not in text and OUT not in text
