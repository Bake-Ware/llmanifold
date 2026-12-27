"""The admin site's Test page routes, and the check that keeps other sites' pages from using the admin site."""
import aiohttp
import pytest

from test_audio import CLIP, clip, settle

TWO = {"a": {"kind": "openai", "fake": {"text": "from a"}}, "b": {"kind": "openai", "fake": {"text": "from b"}}}


def chat(model="qwen"):
    return {"model": model, "messages": [{"role": "user", "content": "hi"}]}


async def test_a_test_request_needs_no_token_and_is_labelled(stack):
    s = await stack(TWO, {"qwen": {"pool": ["a"], "auth": "token"}})
    assert (await s.api.post("/v1/chat/completions", json=chat())).status == 401
    r = await s.admin.post("/api/test/chat", json=chat())
    assert r.status == 200 and (await r.json())["choices"][0]["message"]["content"] == "from a"
    await settle()
    assert s.core.recent[0]["client"] == "admin test" and s.core.recent[0]["model"] == "qwen"


async def test_a_test_request_can_go_to_one_endpoint(stack):
    s = await stack(TWO, {"qwen": {"pool": ["a"]}})
    r = await s.admin.post("/api/test/chat?endpoint=b", json=chat(""))
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "b"
    assert (await r.json())["choices"][0]["message"]["content"] == "from b"
    r = await s.admin.post("/api/test/chat?endpoint=nobody", json=chat())
    assert r.status == 404 and "unknown endpoint" in (await r.json())["error"]["message"]
    assert (await s.admin.post("/api/test/chat", json=chat("nobody"))).status == 404
    # the public API has no such switch
    assert (await s.api.post("/v1/chat/completions?endpoint=b", json=chat())).headers["X-LLManifold-Endpoint"] == "a"


async def test_speech_tests_use_the_same_routes(stack):
    s = await stack(TWO, {"listen": {"pool": ["a"], "auth": "token"}})
    r = await s.admin.post("/api/test/transcription", data=clip("listen"))
    assert r.status == 200 and (await r.json())["text"] == "from a" and s.fakes["a"].bodies[-1]["file"] == CLIP
    r = await s.admin.post("/api/test/transcription?endpoint=b", data=clip(None))
    assert r.status == 200 and (await r.json())["text"] == "from b"
    r = await s.admin.post("/api/test/speech?endpoint=b", json={"input": "hello"})
    assert r.status == 200 and len(await r.read()) == 4000
    async with s.admin.ws_connect("/api/test/realtime?endpoint=b") as ws:
        assert (await ws.receive_json())["type"] == "session.created"
    # which endpoint to try is llmanifold's business: the engine is not sent it
    assert [k for k, _ in s.fakes["b"].bodies[-1]["query"]] == ["model"]
    await settle()
    assert s.core.recent[0]["kind"] == "realtime" and s.core.recent[0]["client"] == "admin test"


@pytest.mark.parametrize("headers, allowed", [
    ({}, True),                                                     # a script or curl: no browser involved
    ({"Origin": "http://{host}"}, True),                            # the admin page itself
    ({"Origin": "http://evil.example"}, False),                     # another site's page, in the same browser
    ({"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"}, False),
    ({"Origin": "http://localhost:3000", "Sec-Fetch-Site": "same-site"}, False),
    # behind a proxy that rewrites Host, the browser's own verdict still holds
    ({"Origin": "https://admin.example", "Sec-Fetch-Site": "same-origin"}, True),
    ({"Origin": "https://admin.example", "X-Forwarded-Host": "admin.example"}, True),
])
async def test_other_sites_pages_cannot_use_the_admin_site(stack, headers, allowed):
    s = await stack(TWO, {"qwen": {"pool": ["a"]}})
    host = f"{s.admin.host}:{s.admin.port}"
    headers = {k: v.format(host=host) for k, v in headers.items()}
    # a form post is what a browser sends across sites without asking first
    r = await s.admin.post("/api/test/chat", data='{"model": "qwen", "messages": []}',
                           headers={"Content-Type": "text/plain", **headers})
    assert (r.status == 200) is allowed, await r.text()
    if not allowed:
        assert r.status == 403 and not s.fakes["a"].bodies
    r = await s.admin.post("/api/tokens", json={"label": "t"}, headers=headers)
    assert (r.status == 200) is allowed
    # reading can start something too (a scan, a CLI), but a link to the dashboard works from anywhere
    assert (await s.admin.get("/api/status", headers=headers)).status == (200 if allowed else 403)
    assert (await s.admin.get("/", headers=headers)).status == 200


async def test_other_sites_pages_cannot_open_a_live_session_here(stack):
    s = await stack(TWO, {"qwen": {"pool": ["a"]}})
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:
        await s.admin.ws_connect("/api/test/realtime?model=qwen", origin="http://evil.example")
    assert e.value.status == 403 and not s.fakes["a"].bodies
