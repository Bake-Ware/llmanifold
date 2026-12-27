"""Speech routes: transcription, translation, speech and live sessions go through flows like chat does."""
import asyncio
import sqlite3

import aiohttp
import pytest

from llmanifold import audio as A
from llmanifold.apps import end_live_sessions
from llmanifold.store import Store

CLIP = bytes(range(256)) * 40       # stands in for audio: any bytes must arrive unchanged
EAR = {"a": {"kind": "openai", "model": "engine-stt", "fake": {"text": "ask not"}}}
FLOW = {"listen": {"pool": ["a"], "aliases": ["whisper-1"]}}


def clip(model="listen", **fields):
    form = aiohttp.FormData()
    form.add_field("file", CLIP, filename="note.wav", content_type="audio/wav")
    if model is not None:
        form.add_field("model", model)
    for k, v in fields.items():
        form.add_field(k, v)
    return form


async def settle():
    await asyncio.sleep(0.05)       # history rows are written just after the reply


# ---------------------------------------------------------------- transcription

async def test_transcription_goes_to_the_flows_endpoint_untouched(stack):
    s = await stack(EAR, FLOW)
    r = await s.api.post("/v1/audio/transcriptions", data=clip("whisper-1", language="en", prompt="a speech"))
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "a"
    assert (await r.json())["text"] == "ask not"
    got = s.fakes["a"].bodies[-1]
    assert got["file"] == CLIP and got["filename"] == "note.wav" and got["content_type"] == "audio/wav"
    # the endpoint hears its own model name, and every other field as the client sent it
    assert dict(got["fields"]) == {"model": "engine-stt", "language": "en", "prompt": "a speech"}
    await settle()
    row = s.core.recent[0]
    assert row["kind"] == "transcription" and row["model"] == "listen" and row["endpoint"] == "a"
    assert (row["tokens_in"], row["tokens_out"], row["ok"]) == (12, 5, 1)
    assert s.core.store.recent(1)[0]["kind"] == "transcription"


async def test_a_reply_that_is_not_json_keeps_its_own_format(stack):
    s = await stack(EAR, FLOW)
    r = await s.api.post("/v1/audio/transcriptions", data=clip(response_format="text"))
    assert r.status == 200 and r.content_type == "text/plain" and await r.text() == "ask not"


async def test_translation_has_its_own_path(stack):
    s = await stack(EAR, FLOW)
    r = await s.api.post("/audio/translations", data=clip())
    assert r.status == 200 and s.fakes["a"].bodies[-1]["path"] == "/v1/audio/translations"
    await settle()
    assert s.core.recent[0]["kind"] == "translation"


async def test_transcription_falls_back_when_the_pool_fails(stack):
    s = await stack({"a": {"kind": "openai", "fake": {"mode": "500"}},
                     "b": {"kind": "openai", "fake": {"text": "from the spare"}}},
                    {"listen": {"pool": ["a"], "fallback": ["b"]}})
    r = await s.api.post("/v1/audio/transcriptions", data=clip())
    assert r.status == 200 and (await r.json())["text"] == "from the spare"
    assert r.headers["X-LLManifold-Endpoint"] == "b" and s.fakes["b"].bodies[-1]["file"] == CLIP
    await settle()
    assert s.core.recent[0]["fallback"] == 1


async def test_the_endpoints_own_refusal_reaches_the_client(stack):
    s = await stack({"a": {"kind": "openai", "fake": {"mode": "badreq"}}}, FLOW)
    r = await s.api.post("/v1/audio/transcriptions", data=clip(response_format="verbose_json"))
    assert r.status == 400 and "response_format" in (await r.json())["error"]["message"]


@pytest.mark.parametrize("send, status, word", [
    (lambda: {"data": clip("nobody")}, 404, "unknown model"),
    (lambda: {"json": {"model": "listen"}}, 400, "multipart"),
    (lambda: {"data": {"model": "listen"}}, 400, "multipart"),
])
async def test_bad_transcription_requests(stack, send, status, word):
    s = await stack(EAR, FLOW)
    r = await s.api.post("/v1/audio/transcriptions", **send())
    assert r.status == status and word in (await r.json())["error"]["message"]
    assert not s.fakes["a"].bodies


async def test_a_form_without_audio_is_refused(stack):
    s = await stack(EAR, FLOW)
    form = aiohttp.FormData()
    form.add_field("model", "listen")
    form.add_field("note", b"x", filename="x.txt")       # a file, but not in the field named file
    r = await s.api.post("/v1/audio/transcriptions", data=form)
    assert r.status == 400 and "file" in (await r.json())["error"]["message"]


async def test_no_model_named_uses_the_default_flow(stack):
    s = await stack(EAR, FLOW, default_model="listen")
    r = await s.api.post("/v1/audio/transcriptions", data=clip(None))
    assert r.status == 200
    # but a name nobody has is an error, not a silent switch to the default
    assert (await s.api.post("/v1/audio/transcriptions", data=clip("typo"))).status == 404


async def test_speech_routes_need_the_flows_token(stack):
    s = await stack(EAR, {"listen": {"pool": ["a"], "auth": "token"}})
    assert (await s.api.post("/v1/audio/transcriptions", data=clip())).status == 401
    tok = (await (await s.admin.post("/api/tokens", json={"label": "mic", "models": "listen"})).json())["token"]
    r = await s.api.post("/v1/audio/transcriptions", data=clip(), headers={"Authorization": f"Bearer {tok}"})
    assert r.status == 200
    await settle()
    assert s.core.recent[0]["client"] == "mic"


async def test_an_endpoint_with_no_speech_api_says_so(stack):
    s = await stack({"c": {"kind": "anthropic"}}, {"claude": {"pool": ["c"]}})
    r = await s.api.post("/v1/audio/transcriptions", data=clip("claude"))
    assert r.status == 400
    msg = (await r.json())["error"]["message"]
    assert "cannot do transcription" in msg and "anthropic" in msg


# ---------------------------------------------------------------- speech

async def test_speech_is_relayed_as_the_endpoint_sends_it(stack):
    s = await stack({"a": {"kind": "openai", "model": "engine-tts"}}, {"say": {"pool": ["a"], "aliases": ["tts-1"]}})
    r = await s.api.post("/v1/audio/speech", json={"model": "tts-1", "input": "hello there", "voice": "male",
                                                   "response_format": "pcm"})
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "a"
    # the sample rate travels in the content type, so it has to arrive whole
    assert r.headers["Content-Type"] == "audio/pcm;rate=24000;encoding=signed-int;bits=16"
    assert await r.read() == b"".join(bytes([i]) * 1000 for i in range(4))
    assert s.fakes["a"].bodies[-1] == {"model": "engine-tts", "input": "hello there", "voice": "male",
                                       "response_format": "pcm"}
    await settle()
    row = s.core.recent[0]
    assert row["kind"] == "speech" and row["ok"] == 1 and row["ttft_ms"] is not None


async def test_slow_speech_is_not_padded_with_keepalives(stack):
    s = await stack({"a": {"kind": "openai", "fake": {"chunk_delay": 0.15}}}, {"say": {"pool": ["a"]}},
                    keepalive_after=0.05)
    r = await s.api.post("/v1/audio/speech", json={"model": "say", "input": "hello"})
    assert await r.read() == b"".join(bytes([i]) * 1000 for i in range(4))


async def test_speech_that_breaks_part_way_does_not_look_complete(stack):
    s = await stack({"a": {"kind": "openai", "fake": {"mode": "midfail"}}}, {"say": {"pool": ["a"]}})
    r = await s.api.post("/v1/audio/speech", json={"model": "say", "input": "hello"})
    assert r.status == 200
    with pytest.raises(aiohttp.ClientError):
        await r.read()
    await settle()
    assert s.core.recent[0]["ok"] == 0


@pytest.mark.parametrize("body, word", [({"model": "say"}, "input"), ({"model": "say", "input": ""}, "input"),
                                         (["say"], "object")])
async def test_bad_speech_requests(stack, body, word):
    s = await stack({"a": {"kind": "openai"}}, {"say": {"pool": ["a"]}})
    r = await s.api.post("/v1/audio/speech", json=body)
    assert r.status == 400 and word in (await r.json())["error"]["message"]


# ---------------------------------------------------------------- live sessions

async def test_a_live_session_is_carried_both_ways(stack):
    s = await stack({"a": {"kind": "openai", "model": "engine-voice", "fake": {"text": "Paris."}}},
                    {"talk": {"pool": ["a"]}})
    async with s.api.ws_connect("/v1/realtime?model=talk&intent=transcription") as ws:
        first = await ws.receive_json()
        assert first == {"type": "session.created", "session": {"model": "engine-voice"}}
        # the rest of the query reaches the endpoint; the lane is taken while the session lasts
        assert s.fakes["a"].bodies[-1]["query"] == [("model", "engine-voice"), ("intent", "transcription")]
        assert s.core.router.states["a"].inflight == 1
        await ws.send_json({"type": "input_audio_buffer.append", "audio": "AAAA"})
        assert (await ws.receive_json())["of"]["audio"] == "AAAA"
        await ws.send_bytes(b"\x01\x02\x03")
        assert await ws.receive_bytes() == b"\x03\x02\x01"
        await ws.send_json({"type": "response.create"})
        assert (await ws.receive_json())["delta"] == "Paris."
        assert (await ws.receive_json())["type"] == "response.done"
    await settle()
    assert s.core.router.states["a"].inflight == 0 and s.fakes["a"].active == 0
    row = s.core.recent[0]
    assert row["kind"] == "realtime" and row["ok"] == 1 and (row["tokens_in"], row["tokens_out"]) == (3, 4)


async def test_stopping_ends_live_sessions_instead_of_waiting_for_them(stack):
    s = await stack({"a": {"kind": "openai"}}, {"talk": {"pool": ["a"]}})
    async with s.api.ws_connect("/v1/realtime?model=talk") as ws:
        await ws.receive_json()
        assert len(s.core.live) == 1
        await end_live_sessions(s.api.app)
        assert (await ws.receive()).data == 1001
    await settle()
    assert not s.core.live and s.core.router.states["a"].inflight == 0


async def test_the_endpoint_ending_a_session_ends_it_for_the_client(stack):
    s = await stack({"a": {"kind": "openai"}}, {"talk": {"pool": ["a"]}})
    async with s.api.ws_connect("/realtime?model=talk") as ws:
        await ws.receive_json()
        await ws.send_json({"type": "hangup"})
        assert (await ws.receive()).type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING,
                                              aiohttp.WSMsgType.CLOSED)
    await settle()
    assert s.core.router.states["a"].inflight == 0


async def test_a_browser_passes_its_token_as_a_subprotocol(stack):
    s = await stack({"a": {"kind": "openai", "key": "sk-upstream"}}, {"talk": {"pool": ["a"], "auth": "token"}})
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:
        await s.api.ws_connect("/v1/realtime?model=talk")
    assert e.value.status == 401
    tok = (await (await s.admin.post("/api/tokens", json={"label": "tab", "models": "talk"})).json())["token"]
    async with s.api.ws_connect("/v1/realtime?model=talk",
                                protocols=["realtime", A.KEY_PROTOCOL + tok]) as ws:
        assert ws.protocol == "realtime"
        await ws.receive_json()
    seen = s.fakes["a"].headers[-1]
    # the endpoint gets its own key, and never the client's
    assert seen["Authorization"] == "Bearer sk-upstream" and tok not in seen.get("Sec-WebSocket-Protocol", "")


async def test_a_client_that_offers_subprotocols_is_always_answered_with_one(stack):
    s = await stack({"a": {"kind": "openai", "fake": {"mode": "plain"}}}, {"talk": {"pool": ["a"]}})   # picks none
    async with s.api.ws_connect("/v1/realtime?model=talk", protocols=["realtime"]) as ws:
        assert ws.protocol == "realtime" and (await ws.receive_json())["type"] == "session.created"
    async with s.api.ws_connect("/v1/realtime?model=talk") as ws:
        assert ws.protocol is None


async def test_a_live_session_that_cannot_open_fails_before_the_upgrade(stack):
    s = await stack({"a": {"kind": "openai", "fake": {"mode": "500"}}, "b": {"kind": "openai"}},
                    {"talk": {"pool": ["a"]}, "spare": {"pool": ["a"], "fallback": ["b"]}})
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:
        await s.api.ws_connect("/v1/realtime?model=talk")
    assert e.value.status == 502
    async with s.api.ws_connect("/v1/realtime?model=spare") as ws:      # with a fallback, it opens there
        assert (await ws.receive_json())["type"] == "session.created"
        assert ws._response.headers["X-LLManifold-Endpoint"] == "b"


async def test_realtime_over_plain_http_explains_itself(stack):
    s = await stack({"a": {"kind": "openai"}}, {"talk": {"pool": ["a"]}})
    r = await s.api.get("/v1/realtime?model=talk")
    assert r.status == 426 and "WebSocket" in (await r.json())["error"]["message"]


# ---------------------------------------------------------------- pieces

def test_usage_is_read_in_either_naming():
    assert A.usage({"usage": {"input_tokens": 3, "output_tokens": 4}}) == (3, 4)
    assert A.usage({"usage": {"prompt_tokens": 5, "completion_tokens": 6}}) == (5, 6)
    assert A.usage({"text": "none reported"}) == (0, 0) and A.usage("not an object") == (0, 0)
    assert A.document_usage(b'{"usage": {"input_tokens": 1, "output_tokens": 2}}', "application/json; charset=utf-8") == (1, 2)
    assert A.document_usage(b"plain words", "text/plain") == (0, 0)
    assert A.event_usage('{"type": "response.done", "response": {"usage": {"output_tokens": 66}}}') == (0, 66)
    assert A.event_usage('{"type": "response.output_audio.delta", "delta": "response.done"}') == (0, 0)


def test_what_is_read_whole_and_what_is_relayed():
    assert A.is_document("application/json; charset=utf-8") and A.is_document("text/plain")
    assert not A.is_document("audio/wav") and not A.is_document("text/event-stream")
    assert not A.is_document("audio/pcm;rate=24000;encoding=signed-int;bits=16")


def test_history_from_before_speech_routes_still_opens(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE requests (id TEXT PRIMARY KEY, ts REAL NOT NULL, model TEXT, endpoint TEXT, client TEXT,"
               " priority TEXT, dialect_in TEXT, dialect_out TEXT, stream INTEGER, status INTEGER, ok INTEGER,"
               " attempts TEXT, fallback INTEGER, metered INTEGER, tokens_in INTEGER, tokens_out INTEGER,"
               " queued_ms INTEGER, ttft_ms INTEGER, duration_ms INTEGER, tps REAL, error TEXT)")
    db.execute("INSERT INTO requests(id, ts, model, ok) VALUES('old', 1.0, 'qwen', 1)")
    db.commit()
    db.close()
    store = Store(path)
    try:
        store.record({"id": "new", "ts": 2.0, "model": "listen", "ok": 1, "kind": "speech"})
        rows = {r["id"]: r["kind"] for r in store.recent(10)}
        assert rows == {"old": None, "new": "speech"}
    finally:
        store.close()
