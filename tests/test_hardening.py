"""Ways in that were once open: each test is an attack, or a reply that used to break something."""
import json
import math
import os

import aiohttp
import pytest

from llmanifold import decision as Q
from llmanifold import harness as H
from llmanifold.config import ConfigError, parse
from test_audio import settle
from test_decisions import SURE, TORN, engine, lettered, odds  # noqa: F401 - fixtures
from test_harness import clis  # noqa: F401 - the fake CLIs fixture

ONE = {"a": {"kind": "openai", "key": "stand-in-key"}}
FLOW = {"qwen": {"pool": ["a"]}}
CHAT = {"model": "qwen", "messages": [{"role": "user", "content": "hi"}]}
windows = pytest.mark.skipif(os.name != "nt", reason="batch files are a Windows thing")


# ---------------------------------------------------------------- batch files

NATIVE = ('@ECHO off\nGOTO start\n:find_dp0\nSET dp0=%~dp0\nEXIT /b\n:start\nSETLOCAL\nCALL :find_dp0\n'
          '"%dp0%\\pkg\\bin\\claude.exe"   %*\n')        # what npm writes for a CLI that is a program


@windows
def test_npm_shim_of_a_program_is_run_as_the_program(tmp_path):
    exe = tmp_path / "pkg" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    shim = tmp_path / "claude.cmd"
    shim.write_text(NATIVE)
    assert H.launcher(str(shim)) == [str(exe)]


@windows
@pytest.mark.parametrize("text", [
    "@echo nothing to see\n", NATIVE, '@"%SOMEWHERE%\\claude.exe" %*\n', '@"C:\\x\\other.cmd" %*\n',
    '@"node.exe" "%~dp0real.cmd" %*\n'])
def test_a_batch_file_that_cannot_be_seen_through_is_never_run(tmp_path, text):
    (tmp_path / "real.cmd").write_text("")
    (tmp_path / "claude.cmd").write_text(text)
    with pytest.raises(H.HarnessError):
        H.launcher(str(tmp_path / "claude.cmd"))


@windows
async def test_a_system_prompt_cannot_run_a_command(stack, tmp_path, monkeypatch):
    shim, mark = tmp_path / "claude.cmd", tmp_path / "ran"
    shim.write_text('@echo off\necho %*\n')
    monkeypatch.setattr(H, "find", lambda dialect: str(shim))
    s = await stack({"c": {"kind": "raw", "dialect": "claude-code"}}, {"cli": {"pool": ["c"]}})
    r = await s.api.post("/v1/chat/completions", json={"model": "cli", "messages": [
        {"role": "system", "content": f'x" & echo ran>{mark} & rem '}, {"role": "user", "content": "hi"}]})
    assert r.status == 502 and not mark.exists()
    found = {c["dialect"]: c for c in (await (await s.admin.get("/api/setup?refresh=1")).json())["clis"]}
    assert "batch file" in found["claude-code"]["problem"] and found["claude-code"]["models"] == []


async def test_long_and_broken_system_prompts_to_a_cli(stack, clis):
    calls, _ = clis
    s = await stack({"c": {"kind": "raw", "dialect": "claude-code"}, "x": {"kind": "raw", "dialect": "codex-cli"}},
                    {"claude": {"pool": ["c"]}, "codex": {"pool": ["x"]}})

    def ask(model, system):
        return s.api.post("/v1/chat/completions", json={"model": model, "messages": [
            {"role": "system", "content": system}, {"role": "user", "content": "hi \ud800"}]})
    assert (await ask("claude", "a" * 200_000)).status == 200
    assert calls()[-1]["system"] == "a" * 200_000 and calls()[-1]["prompt"] == "hi ?"
    r = await ask("codex", "a" * 200_000)       # it takes no file, and no system's command line is that long
    assert r.status == 502 and "too long" in (await r.json())["error"]["message"]


# ---------------------------------------------------------------- web pages

@pytest.mark.parametrize("host, allowed", [
    ("127.0.0.1:1240", True), ("[::1]:1240", True), ("localhost:1240", True), ("llm.localhost", True),
    ("mybox:1240", True), ("llm.example.com", True), ("LLM.example.com.", True),
    ("evil.example:1240", False), ("127.0.0.1.evil.example", False), ("evil.example.", False), ("[bad", False)])
async def test_a_domain_pointed_at_this_computer_is_not_the_admin_site(stack, host, allowed):
    s = await stack(ONE, FLOW, admin={"hosts": ["llm.example.com"]})
    # to the browser it is one site: the only sign is the name
    headers = {"Host": host, "Origin": f"http://{host}", "Sec-Fetch-Site": "same-origin"}
    for r in (await s.admin.get("/api/status", headers=headers),
              await s.admin.post("/api/tokens", json={"label": "t"}, headers=headers)):
        assert r.status == (200 if allowed else 403)


async def test_a_saved_key_is_not_sent_to_another_server(stack):
    s = await stack({**ONE, "b": {"kind": "openai"}}, FLOW)
    a, b = (s.core.cfg.endpoints[n].url for n in "ab")
    j = await (await s.admin.post("/api/test-endpoint", json={"name": "a", "url": b})).json()
    assert j["ok"] is False and "enter the key" in j["error"]
    assert (await (await s.admin.post("/api/test-endpoint", json={"name": "a", "url": a + "/v1"})).json())["ok"]
    assert (await (await s.admin.post("/api/test-endpoint", json={"name": "a", "url": b, "key": "typed"})).json())["ok"]


@pytest.mark.parametrize("headers, allowed", [
    ({}, True),                                                             # a program
    ({"Origin": "app://notes"}, True), ({"Origin": "chrome-extension://abc", "Sec-Fetch-Site": "cross-site"}, True),
    ({"Origin": "https://evil.example"}, False), ({"Origin": "null"}, False), ({"Sec-Fetch-Site": "cross-site"}, False),
    ({"Origin": "http://evil.example", "Host": "evil.example", "Sec-Fetch-Site": "same-origin"}, False)])
async def test_a_web_page_needs_a_token_even_for_an_open_flow(stack, headers, allowed):
    s = await stack(ONE, FLOW)
    token = (await (await s.admin.post("/api/tokens", json={"label": "page"})).json())["token"]

    def post(extra):
        return s.api.post("/v1/chat/completions", data=json.dumps(CHAT),
                          headers={"Content-Type": "text/plain", **headers, **extra})
    r = await post({})
    assert r.status == (200 if allowed else 403), await r.text()
    assert bool(s.fakes["a"].bodies) is allowed
    assert (await post({"Authorization": "Bearer made-up"})).status == (200 if allowed else 403)
    assert (await post({"Authorization": f"Bearer {token}"})).status == 200
    if not allowed:
        with pytest.raises(aiohttp.WSServerHandshakeError) as e:
            await s.api.ws_connect("/v1/realtime?model=qwen", headers=headers)
        assert e.value.status == 403
    async with s.api.ws_connect("/v1/realtime?model=qwen", headers=headers, protocols=[
            "realtime", f"openai-insecure-api-key.{token}"]) as ws:
        assert (await ws.receive_json())["type"] == "session.created"


# ---------------------------------------------------------------- tokens

async def test_an_open_chain_does_not_open_the_flows_it_uses(stack):
    s = await stack({"a": {"kind": "openai", "fake": {"text": "secret"}},
                     "c": {"kind": "raw", "chain": [{"chat": "private"}]},
                     "d": {"kind": "raw", "chain": [{"decide": "qwen", "routes": {"x": "private", "y": "qwen"}}]}},
                    {"qwen": {"pool": ["a"]}, "private": {"pool": ["a"], "auth": "token"},
                     "front": {"pool": ["c"]}, "sorter": {"pool": ["d"]}})
    token = (await (await s.admin.post("/api/tokens", json={"label": "t", "models": ["front"]})).json())["token"]
    for model in ("front", "sorter"):
        r = await s.api.post("/v1/chat/completions", json={**CHAT, "model": model})
        assert r.status == 401 and "token" in (await r.json())["error"]["message"]
    assert s.fakes["a"].bodies == []
    r = await s.api.post("/v1/chat/completions", json={**CHAT, "model": "front"},
                         headers={"Authorization": f"Bearer {token}"})
    assert r.status == 200


def test_settings_that_keep_people_out_are_checked():
    raw = {"endpoints": {"a": {"url": "http://x"}}, "models": {"m": {"pool": ["a"]}, "o": {"pool": ["a"], "auth": "open"}}}
    cfg = parse({**raw, "default_auth": "token"})
    assert (cfg.models["m"].auth, cfg.models["o"].auth) == ("token", "open") and parse(raw).models["m"].auth == "open"
    for bad in ({"default_auth": "yes"}, {"admin": {"hosts": "llm.example.com"}}):
        with pytest.raises(ConfigError):
            parse({**raw, **bad})


# ---------------------------------------------------------------- decisions

def question(options, kind="choice"):
    return Q._question("q", {"type": kind, "instructions": "Which?", "criteria": options})


@pytest.mark.parametrize("options, kind", [
    (["C", "B", "A"], "choice"), (["c", "b", "a"], "choice"), (["low", "A"], "choice"),
    ([str(i) for i in range(30, 0, -1)], "choice"), (list("ABCDEFGHIJKLMNOPQRST"), "choice"),
    (["C", "B", "A"], "score"), (["3", "2", "1"], "score")])
def test_an_option_named_like_another_ones_code(options, kind):
    q = question(options, kind)
    for i, name in enumerate(options):
        want = name if kind == "choice" else str(i)
        assert Q._option(q, name) == want                       # answered by its name
        assert Q._option(q, Q._codes(q)[i]) == want             # and by its code
    assert Q.lettered([q]) is (len(options) < 20)


@pytest.mark.parametrize("confidence", [55, -1, "high"])
def test_a_confidence_that_is_no_share_of_one_is_not_believed(confidence):
    q = question(None, "noul")
    a = Q._engine_answer(q, {"probabilities": {"true": .5, "false": .5}, "confidence": confidence})
    assert a.confidence == 0 and not a.sure(.6)
    with pytest.raises(Q.BadReply):
        Q._engine_answer(question(["x", "y"]), {"choice": "x", "confidence": confidence})


@pytest.mark.parametrize("logprob", [math.nan, math.inf, 1e6])
async def test_impossible_odds_still_make_a_json_reply(stack, lettered, logprob):
    bad = odds(A=.5, B=.5)
    bad["choices"][0]["logprobs"]["content"][0]["top_logprobs"][0]["logprob"] = logprob
    _, spec = await lettered([bad], text='{"1": "B"}')
    s = await stack({"e": spec}, {"judge": {"pool": ["e"]}})
    r = await s.api.post("/v1/decide", json={"model": "judge", "state": "x", "questions": {
        "q": {"type": "noul", "instructions": "?"}}})
    assert r.status == 200
    json.loads(await r.text(), parse_constant=lambda c: pytest.fail(f"{c} in the reply"))


async def test_a_paid_engine_that_was_unsure_is_still_reported(stack, engine):
    paid, free = await engine("decide", TORN, metered=True), await engine("decide", SURE)
    s = await stack({"paid": paid.spec, "free": free.spec}, {"judge": {
        "pool": ["paid"], "fallback": ["free"], "min_confidence": .7, "allow_metered_unauthenticated": True}}, webhook=True)
    r = await s.api.post("/decide", json={"model": "judge", "state": "x", "questions": [
        {"id": "team", "type": "choice", "text": "Who?", "options": ["billing", "tech"]}]})
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "free"
    await settle()
    assert s.core.counters["metered"] == 1 and s.core.recent[0]["metered"] == 1
    assert [h["endpoint"] for h in s.hooks] == ["paid"]


# ---------------------------------------------------------------- broken requests

@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages", "/v1/decide", "/v1/embeddings"])
async def test_json_nested_too_deep_is_a_bad_request(stack, path):
    s = await stack(ONE, FLOW)
    deep = '{"model": "qwen", "state": ' + "[" * 200_000 + "]" * 200_000 + "}"
    assert (await s.api.post(path, data=deep)).status == 400
    assert (await s.admin.post("/api/flows", data=deep)).status == 400
