"""Adapters (whisper.cpp's form, voice names) and chain endpoints: steps that each go to a flow."""
import asyncio
import base64
import copy
import json
from pathlib import Path

import pytest
import yaml

from llmanifold import chain as C
from llmanifold.config import ConfigError, Step, parse

from test_audio import CLIP, clip, settle

SPEECH = b"".join(bytes([i]) * 1000 for i in range(4))      # what the fake engine says


def heard(text="what is two plus two"):
    return {"kind": "openai", "fake": {"text": text}}


def parts(model="voice", **extra):
    return {"model": model, **extra, "messages": [
        {"role": "system", "content": "be kind"},
        {"role": "user", "content": [{"type": "input_audio", "input_audio": {
            "data": base64.b64encode(CLIP).decode(), "format": "wav"}}]}]}


def voice_stack(**brain):
    eps = {"w": heard(), "c": {"kind": "openai", "fake": {"text": "four", **brain}}, "s": {"kind": "openai"},
           "talker": {"kind": "raw", "chain": [{"transcribe": "ear", "language": "en"},
                                               {"chat": "brain", "system": "answer briefly"},
                                               {"speak": "mouth", "voice": "male"}]}}
    flows = {"ear": {"pool": ["w"]}, "brain": {"pool": ["c"]}, "mouth": {"pool": ["s"]}, "voice": {"pool": ["talker"]}}
    return eps, flows


# ---------------------------------------------------------------- whisper.cpp and voice names

async def test_whisper_cpp_is_sent_its_own_form_and_answers_like_openai(stack):
    s = await stack({"w": {"kind": "openai", "dialect": "whisper-cpp", "fake": {"text": "ask not what you can"}}},
                    {"listen": {"pool": ["w"], "aliases": ["whisper-1"]}})
    r = await s.api.post("/v1/audio/transcriptions",
                         data=clip("whisper-1", language="en", prompt="a speech", timestamp_granularities="word"))
    assert r.status == 200 and await r.json() == {"text": "ask not what you can"}
    got = s.fakes["w"].bodies[-1]
    assert got["path"] == "/inference" and got["file"] == CLIP
    # no model name there, and only the fields it knows
    assert got["fields"] == {"response_format": "json", "language": "en", "prompt": "a speech"}

    r = await s.api.post("/v1/audio/transcriptions", data=clip(response_format="text"))
    assert r.content_type == "text/plain" and await r.text() == "ask not\n what you can\n"

    r = await s.api.post("/v1/audio/transcriptions", data=clip(response_format="verbose_json"))
    j = await r.json()
    assert j["text"] == "ask not what you can" and j["language"] == "english" and j["segments"]
    assert j["words"][0] == {"word": "ask", "start": 0, "end": 0.5} and j["usage"] == {"type": "duration", "seconds": 11}

    await s.api.post("/v1/audio/translations", data=clip())
    assert s.fakes["w"].bodies[-1]["fields"]["translate"] == "true"


async def test_whisper_cpp_does_not_speak(stack):
    s = await stack({"w": {"kind": "openai", "dialect": "whisper-cpp"}}, {"listen": {"pool": ["w"]}})
    r = await s.api.post("/v1/audio/speech", json={"model": "listen", "input": "hello"})
    assert r.status == 400 and "cannot do speech" in (await r.json())["error"]["message"]


@pytest.mark.parametrize("asked, sent", [("alloy", "female"), ({"id": "alloy"}, "female"), ("nova", "male"),
                                         ("female", "female"), (None, "male")])
async def test_voice_names_are_mapped_to_the_engines(stack, asked, sent):
    s = await stack({"s": {"kind": "openai", "voices": {"alloy": "female", "*": "male"}}}, {"say": {"pool": ["s"]}})
    body = {"model": "say", "input": "hello"} | ({"voice": asked} if asked is not None else {})
    assert (await s.api.post("/v1/audio/speech", json=body)).status == 200
    assert s.fakes["s"].bodies[-1]["voice"] == sent


async def test_without_a_map_the_voice_is_left_alone(stack):
    s = await stack({"s": {"kind": "openai"}}, {"say": {"pool": ["s"]}})
    await s.api.post("/v1/audio/speech", json={"model": "say", "input": "hello", "voice": "alloy"})
    await s.api.post("/v1/audio/speech", json={"model": "say", "input": "hello"})
    assert s.fakes["s"].bodies[-2]["voice"] == "alloy" and "voice" not in s.fakes["s"].bodies[-1]


# ---------------------------------------------------------------- chains: speech in, speech out

async def test_a_voice_chain_hears_thinks_and_speaks(stack):
    s = await stack(*voice_stack())
    r = await s.api.post("/v1/chat/completions", json=parts(modalities=["text", "audio"],
                                                            audio={"voice": "female", "format": "pcm"}))
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "talker"
    j = await r.json()
    msg = j["choices"][0]["message"]
    assert msg["content"] == "four" and msg["audio"]["transcript"] == "four" and j["model"] == "voice"
    assert base64.b64decode(msg["audio"]["data"]) == SPEECH
    # ear: the clip, with the step's own setting
    ear = s.fakes["w"].bodies[-1]
    assert ear["file"] == CLIP and dict(ear["fields"])["language"] == "en"
    # brain: the conversation, with the speech as words and the step's instruction first
    asked = s.fakes["c"].bodies[-1]
    assert [m["role"] for m in asked["messages"]] == ["system", "system", "user"]
    assert asked["messages"][0]["content"] == "answer briefly"
    assert asked["messages"][2]["content"] == [{"type": "text", "text": "what is two plus two"}]
    assert "modalities" not in asked and "audio" not in asked
    # mouth: the answer, in the voice and format the client asked for
    said = s.fakes["s"].bodies[-1]
    assert said["input"] == "four" and said["voice"] == "female" and said["response_format"] == "pcm"
    await settle()
    rows = {r["model"]: r for r in s.core.recent}
    assert set(rows) == {"voice", "ear", "brain", "mouth"}
    assert rows["voice"]["endpoint"] == "talker" and rows["voice"]["tokens_out"] == 0     # counted on the steps
    assert rows["brain"]["client"].endswith("via talker") and rows["ear"]["kind"] == "transcription"
    assert j["usage"]["prompt_tokens"] == 12 + 7 and j["usage"]["completion_tokens"] == 5 + 1


async def test_a_voice_chain_only_speaks_when_asked(stack):
    s = await stack(*voice_stack())
    r = await s.api.post("/v1/chat/completions", json=parts())
    msg = (await r.json())["choices"][0]["message"]
    assert msg["content"] == "four" and "audio" not in msg and not s.fakes["s"].bodies
    # typed in, nothing to transcribe
    r = await s.api.post("/v1/chat/completions", json={"model": "voice", "messages": [{"role": "user", "content": "hi"}]})
    assert (await r.json())["choices"][0]["message"]["content"] == "four" and len(s.fakes["w"].bodies) == 1


async def test_a_chain_answers_in_the_clients_own_shape(stack):
    s = await stack(*voice_stack())
    r = await s.api.post("/v1/chat/completions", json=parts(stream=True))
    assert r.status == 200 and r.content_type == "text/event-stream"
    events = [json.loads(b[6:]) for b in (await r.text()).split("\n\n") if b.startswith("data: {")]
    assert "".join(e["choices"][0]["delta"].get("content") or "" for e in events if e["choices"]) == "four"
    r = await s.api.post("/v1/messages", json={"model": "voice", "max_tokens": 50,
                                               "messages": [{"role": "user", "content": "hi"}]})
    j = await r.json()
    assert j["type"] == "message" and j["content"][0]["text"] == "four"


async def test_the_step_setting_is_used_when_the_client_names_no_voice(stack):
    s = await stack(*voice_stack())
    await s.api.post("/v1/chat/completions", json=parts(modalities=["audio"]))
    said = s.fakes["s"].bodies[-1]
    assert said["voice"] == "male" and said["response_format"] == "wav"


async def test_bad_speech_in_a_chat_is_the_clients_mistake(stack):
    s = await stack(*voice_stack())
    body = parts()
    body["messages"][1]["content"][0]["input_audio"]["data"] = "not base64 !!"
    r = await s.api.post("/v1/chat/completions", json=body)
    assert r.status == 400 and "base64" in (await r.json())["error"]["message"]


# ---------------------------------------------------------------- chains: the other doors

async def test_a_chain_can_be_asked_for_a_transcript(stack):
    eps, flows = voice_stack()
    eps["notes"] = {"kind": "raw", "chain": [{"transcribe": "ear"}, {"chat": "brain", "system": "tidy this up"}]}
    eps["plain"] = {"kind": "raw", "chain": [{"transcribe": "ear"}]}
    flows.update(notes={"pool": ["notes"]}, plain={"pool": ["plain"]})
    s = await stack(eps, flows)
    r = await s.api.post("/v1/audio/transcriptions", data=clip("notes", prompt="names: Ada"))
    j = await r.json()
    assert r.status == 200 and j["text"] == "four" and j["usage"]["total_tokens"] == 25
    assert dict(s.fakes["w"].bodies[-1]["fields"])["prompt"] == "names: Ada"
    assert s.fakes["c"].bodies[-1]["messages"] == [{"role": "system", "content": "tidy this up"},
                                                    {"role": "user", "content": "what is two plus two"}]
    r = await s.api.post("/v1/audio/transcriptions", data=clip("notes", response_format="text"))
    assert r.content_type == "text/plain" and await r.text() == "four\n"
    # a chain that only transcribes hands the engine's reply on as it is
    r = await s.api.post("/v1/audio/transcriptions", data=clip("plain"))
    assert (await r.json())["usage"] == {"type": "tokens", "input_tokens": 12, "output_tokens": 5}
    # the voice chain has no door for this one
    r = await s.api.post("/v1/audio/speech", json={"model": "notes", "input": "hello"})
    assert r.status == 400 and "no speak step" in (await r.json())["error"]["message"]


async def test_a_chain_can_be_asked_to_speak(stack):
    eps, flows = voice_stack()
    eps["reader"] = {"kind": "raw", "chain": [{"chat": "brain", "system": "say it plainly"}, {"speak": "mouth"}]}
    flows["reader"] = {"pool": ["reader"]}
    s = await stack(eps, flows)
    r = await s.api.post("/v1/audio/speech", json={"model": "reader", "input": "2 + 2", "voice": "female"})
    assert r.status == 200 and await r.read() == SPEECH and r.headers["Content-Type"].startswith("audio/pcm")
    assert s.fakes["c"].bodies[-1]["messages"][1] == {"role": "user", "content": "2 + 2"}
    assert s.fakes["s"].bodies[-1] == {"model": "mouth", "input": "four", "voice": "female"}
    r = await s.api.post("/v1/audio/transcriptions", data=clip("reader"))
    assert r.status == 400 and "no transcribe step" in (await r.json())["error"]["message"]


async def test_each_chat_step_is_given_the_one_before(stack):
    s = await stack({"a": {"kind": "openai", "fake": {"text": "a draft"}}, "b": {"kind": "openai", "fake": {"text": "polished"}},
                     "two": {"kind": "raw", "chain": [{"chat": "draft"}, {"chat": "edit", "system": "improve it"}]}},
                    {"draft": {"pool": ["a"]}, "edit": {"pool": ["b"]}, "writer": {"pool": ["two"]}})
    r = await s.api.post("/v1/chat/completions", json={"model": "writer", "temperature": 0.2,
                                                       "messages": [{"role": "user", "content": "write"}]})
    assert (await r.json())["choices"][0]["message"]["content"] == "polished"
    assert s.fakes["a"].bodies[-1]["messages"] == [{"role": "user", "content": "write"}]
    assert s.fakes["a"].bodies[-1]["temperature"] == 0.2
    assert s.fakes["b"].bodies[-1]["messages"] == [{"role": "system", "content": "improve it"},
                                                    {"role": "user", "content": "a draft"}]


async def test_a_failed_step_fails_the_chain_before_anything_is_sent(stack):
    eps, flows = voice_stack(mode="500")
    eps["spare"] = {"kind": "openai", "fake": {"text": "from the spare"}}
    flows["safe"] = {"pool": ["talker"], "fallback": ["spare"]}
    s = await stack(eps, flows)
    r = await s.api.post("/v1/chat/completions", json=parts())
    assert r.status == 502 and "chat step (brain)" in (await r.json())["error"]["message"]
    # so the flow's own fallback still applies
    r = await s.api.post("/v1/chat/completions", json=parts("safe"))
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "spare"
    assert (await r.json())["choices"][0]["message"]["content"] == "from the spare"


async def test_a_chain_cannot_hold_a_live_session(stack):
    s = await stack(*voice_stack())
    r = await s.api.get("/v1/realtime?model=voice", headers={"Upgrade": "websocket", "Connection": "Upgrade",
                                                             "Sec-WebSocket-Version": "13",
                                                             "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="})
    assert r.status == 400 and "live session" in (await r.json())["error"]["message"]


# ---------------------------------------------------------------- chains: a model picks the route

def sorter(answer, mode="ok"):
    eps = {"judge": {"kind": "openai", "fake": {"text": answer, "mode": mode}},
           "big": {"kind": "openai", "fake": {"text": "a careful answer"}},
           "small": {"kind": "openai", "fake": {"text": "a quick answer"}},
           "smart": {"kind": "raw", "chain": [{"decide": "judge", "default": "quick", "prompt": "Prefer quick.",
                                               "routes": {"code": {"to": "careful", "when": "programming work"},
                                                          "quick": "fast"}}]}}
    flows = {"judge": {"pool": ["judge"]}, "careful": {"pool": ["big"]}, "fast": {"pool": ["small"]},
             "auto": {"pool": ["smart"]}}
    return eps, flows


@pytest.mark.parametrize("answer, mode, went_to", [
    ("code", "ok", "big"), ("quick", "ok", "small"),
    ("<think>quick? no, there is a stack trace</think> Code.", "ok", "big"),
    ("I am not sure", "ok", "small"),          # no label in the answer: the default
    ("code", "500", "small"),                  # the deciding model is down: the default, not an error
])
async def test_a_model_decides_which_flow_answers(stack, answer, mode, went_to):
    s = await stack(*sorter(answer, mode))
    r = await s.api.post("/v1/chat/completions", json={"model": "auto", "messages": [
        {"role": "system", "content": "house rules"}, {"role": "user", "content": "fix this traceback"}]})
    assert r.status == 200
    assert (await r.json())["choices"][0]["message"]["content"] == s.fakes[went_to].text
    # the chosen flow gets the conversation exactly as the client sent it
    assert s.fakes[went_to].bodies[-1]["messages"] == [{"role": "system", "content": "house rules"},
                                                       {"role": "user", "content": "fix this traceback"}]
    await settle()
    row = next(r for r in s.core.recent if r["model"] == "auto")
    assert any("decided" in a for a in row["attempts"])


async def test_the_deciding_model_is_shown_the_labels_and_the_request(stack):
    s = await stack(*sorter("code"))
    await s.api.post("/v1/chat/completions", json={"model": "auto", "max_tokens": 5, "messages": [
        {"role": "user", "content": "first"}, {"role": "assistant", "content": "ok"},
        {"role": "user", "content": [{"type": "text", "text": "fix this traceback"}]}]})
    asked = s.fakes["judge"].bodies[-1]
    system, user = asked["messages"][0]["content"], asked["messages"][1]["content"]
    assert "- code: programming work" in system and "- quick" in system and "Prefer quick." in system
    assert user == "Request:\nfix this traceback" and asked["temperature"] == 0
    assert asked["max_tokens"] == C.DECIDE_TOKENS          # its own budget, not the client's


def test_reading_a_decision():
    step = Step("decide", "judge", routes={"code": {"to": "a", "when": ""}, "small-talk": {"to": "b", "when": ""}})
    assert C.pick(step, "code") == "code" and C.pick(step, " Small-Talk.\n") == "small-talk"
    assert C.pick(step, "small-talk, not code") == "small-talk"
    assert C.pick(step, "decode this") is None and C.pick(step, "") is None and C.pick(step, None) is None
    assert C.pick(step, "<think>code?</think>small-talk") == "small-talk"


# ---------------------------------------------------------------- config

GOOD = {"endpoints": {"w": {"url": "http://x", "dialect": "whisper-cpp"}, "c": {"url": "http://y"},
                      "s": {"url": "http://z", "voices": {"alloy": "female"}},
                      "talker": {"chain": [{"transcribe": "ear"}, {"chat": "brain"}, {"speak": "mouth"}]},
                      "smart": {"chain": [{"decide": "brain", "routes": {"code": "brain", "talk": "voice"}}]}},
        "models": {"ear": {"pool": ["w"]}, "brain": {"pool": ["c"]}, "mouth": {"pool": ["s"]},
                   "voice": {"pool": ["talker"]}, "auto": {"pool": ["smart"]}}}


def test_a_chain_is_an_endpoint_with_steps():
    cfg = parse(copy.deepcopy(GOOD))
    ep = cfg.endpoints["talker"]
    assert [s.text() for s in ep.steps] == ["transcribe (ear)", "chat (brain)", "speak (mouth)"]
    assert ep.dialect == "chain" and ep.probe == "none" and ep.max_concurrency > 1
    assert cfg.endpoints["smart"].steps[0].default == "code"       # the first route, unless one is named
    # what the dashboard draws: each step's flow and, for a decision, where each label leads
    assert [s.view() for s in ep.steps][0] == {"verb": "transcribe", "flow": "ear"}
    routes = cfg.endpoints["smart"].steps[0].view()["routes"]
    assert [r["default"] for r in routes] == [r["label"] == "code" for r in routes] and all(r["to"] for r in routes)


@pytest.mark.parametrize("change, word", [
    (lambda c: c["models"]["brain"].update(pool=["c", "smart"]), "leads back to itself"),
    (lambda c: c["endpoints"]["talker"]["chain"].__setitem__(1, {"chat": "nobody"}), "not a flow"),
    (lambda c: c["endpoints"]["smart"]["chain"][0]["routes"].update(talk="nobody"), "not a flow"),
    (lambda c: c["endpoints"]["talker"].update(chain=[{"speak": "mouth"}, {"chat": "brain"}]), "last step"),
    (lambda c: c["endpoints"]["talker"].update(chain=[{"chat": "brain"}, {"transcribe": "ear"}]), "first step"),
    (lambda c: c["endpoints"]["talker"].update(chain=[{"chat": "brain", "speak": "mouth"}]), "exactly one"),
    (lambda c: c["endpoints"]["talker"].update(chain=[{"chat": "brain", "voice": "x"}]), "unknown keys"),
    (lambda c: c["endpoints"]["talker"].update(chain=[]), "list of steps"),
    (lambda c: c["endpoints"]["talker"].update(url="http://q"), "drop ['url']"),
    (lambda c: c["endpoints"]["smart"].update(chain=[{"decide": "brain"}]), "needs routes"),
    (lambda c: c["endpoints"]["smart"]["chain"][0].update(default="zzz"), "not one of its routes"),
    (lambda c: c["endpoints"]["s"].update(voices={"alloy": 3}), "voices must map"),
])
def test_chains_that_cannot_work_are_refused(change, word):
    raw = copy.deepcopy(GOOD)
    change(raw)
    with pytest.raises(ConfigError) as e:
        parse(raw)
    assert word in str(e.value)


# ---------------------------------------------------------------- a chain that only picks answers as the flow would

async def test_a_deciding_chain_streams_the_chosen_flows_own_reply(stack):
    s = await stack(*sorter("code"))
    r = await s.api.post("/v1/chat/completions", json={"model": "auto", "stream": True,
                                                       "stream_options": {"include_usage": True},
                                                       "messages": [{"role": "user", "content": "fix it"}]})
    assert r.status == 200 and r.content_type == "text/event-stream"
    assert r.headers["X-LLManifold-Endpoint"] == "big"
    events = [json.loads(b[6:]) for b in (await r.text()).split("\n\n") if b.startswith("data: {")]
    assert "".join(e["choices"][0]["delta"].get("content") or "" for e in events if e["choices"]) == "a careful answer"
    assert len([e for e in events if e["choices"]]) > 2          # as it came, not gathered and sent in one piece
    assert {e["model"] for e in events} == {"auto"}              # under the name the client asked for
    assert s.fakes["big"].bodies[-1]["stream"] is True
    await settle()
    rows = {r["model"]: r for r in s.core.recent}
    assert rows["careful"]["stream"] == 1 and rows["careful"]["tokens_out"] and rows["auto"]["ok"] == 1
    assert all(st.inflight == 0 for st in s.core.router.states.values())


async def test_a_deciding_chain_answers_an_anthropic_client(stack):
    s = await stack(*sorter("quick"))
    r = await s.api.post("/v1/messages", json={"model": "auto", "max_tokens": 64, "system": "house rules",
                                               "messages": [{"role": "user", "content": "hello"}]})
    j = await r.json()
    assert r.status == 200 and j["type"] == "message" and j["content"][0]["text"] == "a quick answer"
    assert j["model"] == "auto"
    assert s.fakes["judge"].bodies[-1]["messages"][1]["content"] == "Request:\nhello"


async def test_a_deciding_chain_falls_back_when_the_chosen_flow_fails(stack):
    eps, flows = sorter("code")
    eps["big"]["fake"]["mode"] = "500"
    eps["spare"] = {"kind": "openai", "fake": {"text": "from the spare"}}
    flows["auto"] = {"pool": ["smart"], "fallback": ["spare"]}
    s = await stack(eps, flows)
    r = await s.api.post("/v1/chat/completions", json={"model": "auto", "stream": True,
                                                       "messages": [{"role": "user", "content": "fix it"}]})
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "spare"


async def test_a_spoken_answer_can_be_streamed(stack):
    s = await stack(*voice_stack())
    r = await s.api.post("/v1/chat/completions", json=parts(stream=True, modalities=["text", "audio"],
                                                            audio={"voice": "female", "format": "pcm16"}))
    events = [json.loads(b[6:]) for b in (await r.text()).split("\n\n") if b.startswith("data: {")]
    sound = [e["choices"][0]["delta"]["audio"] for e in events if e["choices"] and e["choices"][0]["delta"].get("audio")]
    assert len(sound) == 1 and base64.b64decode(sound[0]["data"]) == SPEECH and sound[0]["transcript"] == "four"


# ---------------------------------------------------------------- the admin site

async def test_a_chain_is_added_and_changed_from_the_admin_site(stack):
    eps, flows = voice_stack()
    del eps["talker"], flows["voice"]
    s = await stack(eps, flows)
    steps = [{"transcribe": "ear"}, {"chat": "brain", "system": "be brief"}, {"speak": "mouth", "voice": "male"}]
    r = await s.admin.post("/api/endpoints", json={"name": "talker", "chain": steps, "max_concurrency": 4})
    assert r.status == 200, await r.text()
    r = await s.admin.post("/api/flows", json={"name": "voice", "pool": ["talker"]})
    assert r.status == 200, await r.text()
    cfg = await (await s.admin.get("/api/config")).json()
    spec = cfg["endpoints"]["talker"]
    assert spec["chain"] == steps and spec["steps"] == ["transcribe (ear)", "chat (brain)", "speak (mouth)"]
    assert spec["max_concurrency"] == 4 and cfg["choices"]["chain"]["speak"] == ["voice", "format"]
    live = await (await s.admin.get("/api/status")).json()
    assert next(e for e in live["endpoints"] if e["name"] == "talker")["steps"] == spec["steps"]
    # and it works at once
    r = await s.api.post("/v1/chat/completions", json=parts())
    assert (await r.json())["choices"][0]["message"]["content"] == "four"
    assert s.fakes["c"].bodies[-1]["messages"][0]["content"] == "be brief"
    r = await s.admin.put("/api/endpoints/talker", json={"chain": steps[:2], "max_concurrency": 4})
    assert r.status == 200, await r.text()
    assert (await (await s.admin.get("/api/config")).json())["endpoints"]["talker"]["steps"] == steps_text(steps[:2])
    # what a chain cannot be
    for body, word in [({"name": "x", "chain": [{"chat": "nobody"}]}, "not a flow"),
                       ({"name": "x", "chain": []}, "at least one step"),
                       ({"name": "x", "chain": steps, "url": "http://q"}, "only its steps"),
                       ({"name": "x", "chain": [{"chat": "voice"}]}, None)]:
        r = await s.admin.post("/api/endpoints", json=body)
        assert (r.status, word is None or word in (await r.json())["error"]) == (200 if word is None else 400, True)
    r = await s.admin.put("/api/endpoints/w", json={"chain": steps})
    assert r.status == 400 and "not a chain" in (await r.json())["error"]
    # the flow a chain goes to cannot be made to come back to it
    r = await s.admin.post("/api/flows/brain/members", json={"endpoint": "talker", "role": "pool"})
    assert r.status == 400 and "leads back to itself" in (await r.json())["error"]


def steps_text(steps):
    return [f"{next(iter(s))} ({s[next(iter(s))]})" for s in steps]


async def test_voice_names_and_a_speech_engine_are_set_from_the_admin_site(stack):
    s = await stack({"s": {"kind": "openai"}}, {"say": {"pool": ["s"]}})
    r = await s.admin.put("/api/endpoints/s", json={"voices": {"alloy": "female", "*": "male"}})
    assert r.status == 200, await r.text()
    assert (await (await s.admin.get("/api/config")).json())["endpoints"]["s"]["voices"] == {"alloy": "female", "*": "male"}
    await s.api.post("/v1/audio/speech", json={"model": "say", "input": "hi", "voice": "alloy"})
    assert s.fakes["s"].bodies[-1]["voice"] == "female"
    r = await s.admin.put("/api/endpoints/s", json={"voices": {}})
    assert (await (await s.admin.get("/api/config")).json())["endpoints"]["s"]["voices"] == {}
    # a whisper.cpp server lists no models: answering is the test, and the health check
    url = s.core.cfg.endpoints["s"].url
    r = await s.admin.post("/api/test-endpoint", json={"url": url, "dialect": "whisper-cpp"})
    assert (await r.json())["ok"] is True
    r = await s.admin.post("/api/endpoints", json={"name": "ears", "url": url, "dialect": "whisper-cpp", "probe": "models"})
    assert r.status == 200, await r.text()
    st = s.core.router.states["ears"]
    await s.core.probe(st)
    assert st.healthy and not st.last_error
    r = await s.admin.post("/api/test-endpoint", json={"url": "http://127.0.0.1:9", "dialect": "whisper-cpp"})
    assert (await r.json())["ok"] is False


# ---------------------------------------------------------------- one flow, engines that do different things

async def test_a_flow_sends_each_speech_request_to_an_endpoint_that_can_do_it(stack):
    eps, flows = voice_stack()
    eps["w"]["dialect"] = "whisper-cpp"
    # one name for everything: an engine that only hears, one that does both, and a chain that hears and speaks
    flows["all"] = {"pool": ["w", "s"], "aliases": ["whisper-1", "tts-1"]}
    flows["spare"] = {"pool": ["w"], "fallback": ["s"]}
    flows["mixed"] = {"pool": ["w", "talker"]}
    s = await stack(eps, flows)
    for _ in range(4):      # never the engine that cannot speak, however idle it is
        r = await s.api.post("/v1/audio/speech", json={"model": "tts-1", "input": "hello"})
        assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "s"
    r = await s.api.post("/v1/audio/speech", json={"model": "spare", "input": "hello"})
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "s"
    r = await s.api.post("/v1/audio/speech", json={"model": "mixed", "input": "hello"})
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "talker"
    served = set()
    for _ in range(6):
        r = await s.api.post("/v1/audio/transcriptions", data=clip("whisper-1"))
        assert r.status == 200
        served.add(r.headers["X-LLManifold-Endpoint"])
    assert served <= {"w", "s"} and served
    # a live session only where the engine holds one
    ws = await s.api.ws_connect("/v1/realtime?model=all")
    assert (await ws.receive_json())["type"] == "session.created"
    await ws.close()
    # and when nothing in the flow can, the reason is still said
    r = await s.api.post("/v1/audio/speech", json={"model": "ear", "input": "hello"})
    assert r.status == 400 and "cannot do speech" in (await r.json())["error"]["message"]


async def test_the_speak_steps_format_is_used_when_the_client_names_none(stack):
    eps, flows = voice_stack()
    eps["talker"]["chain"][2]["format"] = "mp3"
    s = await stack(eps, flows)
    await s.api.post("/v1/chat/completions", json=parts(modalities=["text", "audio"]))
    assert s.fakes["s"].bodies[-1]["response_format"] == "mp3"
    await s.api.post("/v1/chat/completions", json=parts(modalities=["text", "audio"], audio={"format": "opus"}))
    assert s.fakes["s"].bodies[-1]["response_format"] == "opus"


# ---------------------------------------------------------------- flows that hold different kinds of engine

async def test_speech_does_not_wait_for_chats_queued_on_another_engine(stack):
    s = await stack({"c": {"kind": "openai", "max_concurrency": 1},
                     "w": {"kind": "openai", "dialect": "whisper-cpp", "max_concurrency": 1}},
                    {"all": {"pool": ["c", "w"], "queue_timeout": 5}})
    router, flow = s.core.router, s.core.cfg.models["all"]
    chat, ear = s.core._able(flow, "chat"), s.core._able(flow, "transcription")
    running = await router.acquire(chat, key=None, background=False, timeout=1, rid="1")
    waiting = asyncio.create_task(router.acquire(chat, key=None, background=False, timeout=5, rid="2"))
    await asyncio.sleep(0.05)
    assert router.queue_depth("all") == 1
    st = await asyncio.wait_for(router.acquire(ear, key=None, background=False, timeout=1, rid="3"), 0.5)
    assert st.name == "w"
    await router.release(running, False, "1")
    assert (await waiting).name == "c"


async def test_a_fallback_that_can_speak_is_used_whatever_the_triggers(stack):
    s = await stack({"a": {"kind": "anthropic"}, "s": {"kind": "openai"}},
                    {"all": {"pool": ["a"], "fallback": ["s"], "fallback_on": ["connect", "5xx"]}})
    r = await s.api.post("/v1/audio/speech", json={"model": "all", "input": "hello"})
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "s"


async def test_other_openai_routes_skip_engines_that_have_none(stack):
    s = await stack({"w": {"kind": "openai", "dialect": "whisper-cpp"}, "c": {"kind": "openai"}},
                    {"all": {"pool": ["w", "c"]}})
    for _ in range(4):
        r = await s.api.post("/v1/embeddings", json={"model": "all", "input": "x"})
        assert r.headers.get("X-LLManifold-Endpoint") == "c"


async def test_speech_that_is_no_object_is_a_bad_request(stack):
    eps, flows = voice_stack()
    s = await stack(eps, flows)
    body = {"model": "voice", "messages": [{"role": "user", "content": [{"type": "input_audio", "input_audio": "zz"}]}]}
    assert (await s.api.post("/v1/chat/completions", json=body)).status == 400


async def test_words_yaml_would_misread_are_kept_as_words(stack):
    s = await stack({"c": {"kind": "openai"}}, {"brain": {"pool": ["c"]}})
    chain = [{"decide": "brain", "routes": {"yes": {"to": "brain", "when": "no"}, "no": "brain"}, "default": "no"}]
    r = await s.admin.post("/api/endpoints", json={"name": "sorter", "chain": chain})
    assert r.status == 200, await r.text()
    step = s.core.cfg.endpoints["sorter"].steps[0]
    assert step.routes == {"yes": {"to": "brain", "when": "no"}, "no": {"to": "brain", "when": ""}}
    assert step.default == "no" and "yes" in yaml.safe_load(Path(s.core.cfg.path).read_text())[
        "endpoints"]["sorter"]["chain"][0]["routes"]
