"""Typed questions answered with probabilities: both wire formats, every kind of engine, and escalation."""
import asyncio
import json
import math

import pytest
from aiohttp import web

from llmanifold import decision as Q
from llmanifold.config import ConfigError, parse

from test_audio import settle

ASK = {"model": "judge", "state": "My card was charged twice.", "questions": {
    "team": {"type": "choice", "instructions": "Who handles this?",
             "criteria": {"billing": "payments and refunds", "tech": None}},
    "angry": {"type": "noul", "instructions": "Is the writer angry?"},
    "urgency": {"type": "score", "instructions": "How urgent is it?", "criteria": ["can wait", "today", "now"]}}}
SURE = {"team": {"billing": .9, "tech": .1}, "angry": {"true": .05, "false": .95},
        "urgency": {"0": .1, "1": .8, "2": .1}}
TORN = {**SURE, "team": {"billing": .55, "tech": .45}}


class Engine:
    """A stand-in decision engine speaking both formats."""

    def __init__(self, probs, status=200, delay=0.0):
        self.probs, self.status, self.delay = probs, status, delay
        self.bodies, self.headers = [], []

    async def seen(self, req):
        self.bodies.append(await req.json())
        self.headers.append(dict(req.headers))
        await asyncio.sleep(self.delay)
        if self.status != 200:
            return web.json_response({"detail": [{"loc": ["body", "state"], "msg": "too long"}]}, status=self.status)

    async def systemone(self, req):
        if (bad := await self.seen(req)) is not None:
            return bad
        out = {}
        for name, q in self.bodies[-1]["questions"].items():
            p = self.probs[name]
            top = max(p, key=p.get)
            out[name] = {"choice": {"type": "choice", "choice": top, "confidence": p[top], "probabilities": p},
                         "noul": {"type": "noul", "noul": p.get("true")},
                         "score": {"type": "score", "score": 1.0, "confidence": .8, "probabilities": p}}[q["type"]]
        return web.json_response({"model": "m", "answers": out, "usage": {"input_tokens": 40, "output_tokens": 3}})

    async def decide(self, req):
        if (bad := await self.seen(req)) is not None:
            return bad
        out = []
        for q in self.bodies[-1]["questions"]:
            p = self.probs[q["id"]]
            out.append({"id": q["id"], "type": q["type"], "probabilities": p})
        return web.json_response({"answers": out, "latency_ms": 5})

    def app(self):
        app = web.Application()
        app.router.add_post("/v1/systemone", self.systemone)
        app.router.add_post("/decide", self.decide)
        app.router.add_get("/healthz", lambda r: web.json_response({"ok": True}))
        app.router.add_get("/v1/models", lambda r: web.json_response({"models": [{"name": "judge-1"}]}))
        return app


@pytest.fixture
def engine(aiohttp_server):
    async def make(dialect, probs=SURE, **kw):
        extra = {k: kw.pop(k) for k in list(kw) if k not in ("status", "delay")}
        e = Engine(probs, **kw)
        srv = await aiohttp_server(e.app())
        e.spec = {"kind": "raw", "url": str(srv.make_url("")), "dialect": dialect, "probe": "none", **extra}
        return e
    return make


def odds(**letters):
    """A chat reply whose first token has these odds."""
    return {"choices": [{"message": {"role": "assistant", "content": "A"}, "logprobs": {"content": [{
        "token": "A", "top_logprobs": [{"token": k.replace("_", " "), "logprob": math.log(p)}
                                       for k, p in letters.items()]}]}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 1}}


@pytest.fixture
def lettered(aiohttp_server):
    """An OpenAI-style engine that gives log-probabilities for one-token replies, and words otherwise."""
    async def make(replies, text="{}", refuse=False):
        bodies = []

        async def chat(req):
            b = await req.json()
            bodies.append(b)
            if b.get("logprobs"):
                if refuse:
                    return web.json_response({"error": {"message": "logprobs is not supported"}}, status=400)
                return web.json_response(replies.pop(0))
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(req)
            await resp.write(b"data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": text},
                                                                  "finish_reason": "stop"}]}).encode() + b"\n\n")
            await resp.write(b"data: [DONE]\n\n")
            return resp
        app = web.Application()
        app.router.add_post("/v1/chat/completions", chat)
        srv = await aiohttp_server(app)
        return bodies, {"kind": "raw", "url": str(srv.make_url("")), "probe": "none", "model": "small"}
    return make


# ---------------------------------------------------------------- engines made for it

@pytest.mark.parametrize("dialect", ["systemone", "decide"])
async def test_an_engine_in_either_format_answers_a_map_of_questions(stack, engine, dialect):
    e = await engine(dialect, model="judge-1", key="k")
    s = await stack({"e": e.spec}, {"judge": {"pool": ["e"]}})
    r = await s.api.post("/v1/systemone", json=ASK)
    j = await r.json()
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "e" and j["model"] == "judge"
    a = j["answers"]
    assert a["team"]["choice"] == "billing" and a["team"]["probabilities"] == {"billing": .9, "tech": .1}
    assert a["angry"]["noul"] == .05
    assert a["urgency"]["score"] == 1.0 and a["urgency"]["legend"] == {"0": "can wait", "1": "today", "2": "now"}
    # the engine's own confidence is kept; without one it is the lead of the first option over the second
    assert a["team"]["confidence"] == pytest.approx(.9 if dialect == "systemone" else .8)
    assert a["angry"]["confidence"] == pytest.approx(.9)
    assert not any("unsure" in x for x in a.values())
    assert e.headers[0]["Authorization"] == "Bearer k"
    sent = e.bodies[0]
    if dialect == "systemone":
        assert sent == {**ASK, "model": "judge-1"}
        assert j["usage"] == {"input_tokens": 40, "output_tokens": 3}
    else:
        assert sent == {"state": ASK["state"], "questions": [
            {"id": "team", "type": "choice", "instructions": "Who handles this?",
             "options": {"billing": "payments and refunds", "tech": ""}},
            {"id": "angry", "type": "noul", "instructions": "Is the writer angry?"},
            {"id": "urgency", "type": "score", "instructions": "How urgent is it?",
             "levels": ["can wait", "today", "now"]}]}
    await settle()
    assert s.core.recent[0]["kind"] == "decision" and s.core.recent[0]["ok"] == 1


async def test_a_list_of_questions_is_answered_with_a_list(stack, engine):
    e = await engine("systemone")
    s = await stack({"e": e.spec}, {"judge": {"pool": ["e"]}}, default_model="judge")
    r = await s.api.post("/decide", json={"state": {"text": "hi"}, "questions": [
        {"id": "team", "type": "choice", "question": "Who?", "options": ["billing", "tech"]},
        {"id": "urgency", "type": "score", "text": "How urgent?", "levels": ["low", "mid", "high"]}]})
    j = await r.json()
    assert r.status == 200, j
    assert [a["id"] for a in j["answers"]] == ["team", "urgency"] and j["answers"][1]["level"] == 1
    assert j["latency_ms"] >= 0          # the clock ticks coarsely on Windows
    assert e.bodies[0]["state"] == {"text": "hi"}
    assert e.bodies[0]["questions"]["team"]["criteria"] == {"billing": None, "tech": None}


async def test_what_true_and_false_mean_reaches_an_engine_with_no_place_for_it(stack, engine):
    e = await engine("decide")
    s = await stack({"e": e.spec}, {"judge": {"pool": ["e"]}})
    ask = {"model": "judge", "state": "x", "questions": {"angry": {
        "type": "noul", "instructions": "Angry?", "criteria": {"true": "shouting"}}}}
    assert (await s.api.post("/v1/systemone", json=ask)).status == 200
    assert e.bodies[0]["questions"][0]["instructions"] == "Angry?\nTrue means: shouting"


@pytest.mark.parametrize("change, says", [
    ({"state": None}, "state"), ({"questions": {}}, "at least one"), ({"questions": "x"}, "at least one"),
    ({"questions": {"q": {"type": "box", "instructions": "x"}}}, "type must be"),
    ({"questions": {"q": {"type": "choice", "instructions": "x", "criteria": {"one": None}}}}, "2 to 255"),
    ({"questions": {"q": {"type": "choice", "instructions": "x", "criteria": ["a", "a"]}}}, "differ"),
    ({"questions": {"q": {"type": "score", "instructions": "x"}}}, "levels"),
    ({"questions": {"q": {"type": "noul"}}}, "instructions"),
    ({"questions": {"q": {"type": "noul", "instructions": "x", "criteria": {"maybe": "y"}}}}, "true and false"),
    ({"questions": [{"id": "a", "type": "noul", "text": "x"}] * 2}, "different"),
    ({"questions": {str(i): {"type": "noul", "instructions": "x"} for i in range(65)}}, "64 at most"),
])
async def test_a_question_that_makes_no_sense_is_refused(stack, engine, change, says):
    e = await engine("systemone")
    s = await stack({"e": e.spec}, {"judge": {"pool": ["e"]}})
    r = await s.api.post("/v1/systemone", json={**ASK, **change})
    assert r.status == 400 and says in (await r.json())["error"]["message"]
    assert e.bodies == []


async def test_tokens_and_unknown_names(stack, engine):
    e = await engine("systemone")
    s = await stack({"e": e.spec}, {"judge": {"pool": ["e"], "auth": "token"}}, default_model="judge")
    assert (await s.api.post("/v1/systemone", json=ASK)).status == 401
    assert (await s.api.post("/v1/systemone", json={**ASK, "model": "nobody"})).status == 404
    assert (await s.api.post("/v1/systemone", data="nope")).status == 400
    assert e.bodies == []
    assert (await s.admin.post("/api/test/decision?endpoint=e", json={**ASK, "model": ""})).status == 200


async def test_an_engines_refusal_reaches_the_client_in_words(stack, engine):
    e = await engine("decide", status=422)
    s = await stack({"e": e.spec}, {"judge": {"pool": ["e"]}})
    r = await s.api.post("/v1/systemone", json=ASK)
    assert r.status == 422 and (await r.json())["error"]["message"] == "body.state: too long"


# ---------------------------------------------------------------- not sure enough

@pytest.mark.parametrize("need, asked_again", [(.7, True), (.05, False), (None, False)])
async def test_only_unsure_questions_go_to_the_fallback(stack, engine, need, asked_again):
    small, big = await engine("decide", TORN), await engine("systemone", {"team": {"billing": .02, "tech": .98}})
    s = await stack({"small": small.spec, "big": big.spec},
                    {"judge": {"pool": ["small"], "fallback": ["big"], "fallback_on": ["connect"],
                               **({"min_confidence": need} if need else {})}})
    r = await s.api.post("/v1/systemone", json=ASK)
    a = (await r.json())["answers"]
    assert a["angry"]["noul"] == .05 and list(a) == ["team", "angry", "urgency"]
    if not asked_again:
        assert big.bodies == [] and a["team"]["choice"] == "billing"
        return
    assert list(big.bodies[0]["questions"]) == ["team"] and len(big.bodies) == 1
    assert a["team"]["choice"] == "tech" and "unsure" not in a["team"]
    assert r.headers["X-LLManifold-Endpoint"] == "big"
    await settle()
    row = s.core.recent[0]
    assert row["ok"] and row["fallback"] and [x["trigger"] for x in row["attempts"]] == ["unsure", None]


@pytest.mark.parametrize("fallback", ["none", "unsure", "failing", "paid"])
async def test_an_unsure_answer_is_better_than_an_error(stack, engine, fallback):
    small = await engine("decide", TORN)
    eps, flow = {"small": small.spec}, {"pool": ["small"], "min_confidence": .7}
    if fallback != "none":
        big = await engine("decide", {"team": {"billing": .4, "tech": .6}}, status=500 if fallback == "failing" else 200,
                           **({"metered": True} if fallback == "paid" else {}))
        eps["big"] = big.spec
        flow["fallback"] = ["big"]
    s = await stack(eps, {"judge": flow})
    r = await s.api.post("/v1/systemone", json=ASK)
    a = (await r.json())["answers"]
    assert r.status == 200 and a["team"]["unsure"] is True and "unsure" not in a["angry"]
    # the last one asked has the last word
    assert a["team"]["choice"] == ("tech" if fallback == "unsure" else "billing")
    assert r.headers["X-LLManifold-Endpoint"] == ("big" if fallback == "unsure" else "small")
    if fallback == "paid":
        assert big.bodies == []         # an anonymous caller's doubts are not worth someone's money


async def test_a_dead_or_stalled_engine_falls_back(stack, engine):
    slow, good = await engine("decide", delay=3), await engine("decide")
    s = await stack({"slow": slow.spec, "dead": {"kind": "dead", "dialect": "decide"}, "good": good.spec},
                    {"judge": {"pool": ["slow"], "fallback": ["dead", "good"],
                               "limits": {"slow": {"first_token_timeout": .2}}}})
    r = await s.api.post("/v1/systemone", json=ASK)
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "good"
    await settle()
    assert [x["trigger"] for x in s.core.recent[0]["attempts"]] == ["slow", "connect", None]


# ---------------------------------------------------------------- language models

async def test_an_ordinary_engine_answers_through_its_next_token(stack, lettered):
    bodies, spec = await lettered([odds(A=.6, _A=.2, B=.1, The=.1), odds(B=.99, A=.01), odds(A=.25, B=.5, C=.25)])
    s = await stack({"e": spec}, {"judge": {"pool": ["e"]}})
    j = await (await s.api.post("/v1/systemone", json=ASK)).json()
    a = j["answers"]
    assert a["team"]["probabilities"]["billing"] == pytest.approx(8 / 9, abs=1e-4)
    assert a["angry"]["noul"] == pytest.approx(.01) and a["urgency"]["score"] == pytest.approx(1.0)
    assert a["urgency"]["confidence"] == pytest.approx(.25)
    assert j["usage"] == {"input_tokens": 60, "output_tokens": 3}
    assert len(bodies) == 3 and all(b["max_tokens"] == 1 and b["model"] == "small" for b in bodies)
    prompt = bodies[0]["messages"][1]["content"]
    assert "My card was charged twice." in prompt and "A. billing: payments and refunds\nB. tech" in prompt
    assert "A. Yes\nB. No" in bodies[1]["messages"][1]["content"]


async def test_a_model_that_talks_first_is_asked_in_words(stack, lettered):
    bodies, spec = await lettered([odds(The=.9, A=.1)] * 2, text='<think>2?</think>```json\n{"1": "B", "2": "yes", "3": 2}```')
    s = await stack({"e": spec}, {"judge": {"pool": ["e"], "min_confidence": .9}})
    r = await s.api.post("/v1/systemone", json={**ASK, "questions": {**ASK["questions"], "urgency": {
        "type": "score", "instructions": "?", "criteria": ["1", "2"]}}})
    a = (await r.json())["answers"]
    assert a["team"]["choice"] == "tech" and a["angry"]["noul"] == 1.0 and a["urgency"]["score"] == 1.0
    # it gave no odds, so there is no confidence to report, nor to doubt
    assert a["team"]["confidence"] is None and "unsure" not in a["team"]
    assert len(bodies) == 2


async def test_an_engine_that_refuses_logprobs_is_not_asked_for_them_twice(stack, lettered):
    bodies, spec = await lettered([], text='{"1": "A", "2": "B", "3": "C"}', refuse=True)
    s = await stack({"e": spec}, {"judge": {"pool": ["e"]}})
    for _ in range(2):
        r = await s.api.post("/v1/systemone", json=ASK)
        assert r.status == 200 and (await r.json())["answers"]["urgency"]["score"] == 2.0
    assert [bool(b.get("logprobs")) for b in bodies] == [True, False, False]


async def test_a_model_of_another_dialect_answers_in_words(stack):
    s = await stack({"a": {"kind": "anthropic", "fake": {"text": '{"1": "A", "2": "B", "3": "A"}'}}},
                    {"judge": {"pool": ["a"]}})
    j = await (await s.api.post("/v1/systemone", json=ASK)).json()
    assert j["answers"]["team"]["choice"] == "billing" and j["answers"]["angry"]["noul"] == 0.0
    assert j["usage"]["input_tokens"] == 9
    assert len(s.fakes["a"].bodies) == 1 and s.core.router.states["a"].inflight == 0


async def test_words_that_name_no_option_go_to_the_fallback(stack, engine):
    good = await engine("systemone")
    s = await stack({"a": {"kind": "anthropic", "fake": {"text": "I would rather not say"}}, "good": good.spec},
                    {"judge": {"pool": ["a"], "fallback": ["good"]}, "alone": {"pool": ["a"]}})
    r = await s.api.post("/v1/systemone", json=ASK)
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "good"
    r = await s.api.post("/v1/systemone", json={**ASK, "model": "alone"})
    assert r.status == 502 and "named no option for 'team'" in (await r.json())["error"]["message"]


def test_reading_an_option_from_words():
    q = Q.Question("q", "choice", "?", {"billing": "", "tech support": "broken things"})
    for said in ("A", " a ", '"billing"', "A. billing", "**A**", "A: because"):
        assert Q.read_text([q], said)["q"].pick == "billing", said
    assert Q.read_text([q], "tech support: broken things")["q"].pick == "tech support"
    for said in ("", "A good question", "C", "{oops"):
        with pytest.raises(Q.BadReply):
            Q.read_text([q], said)
    many = Q.Question("q", "choice", "?", {f"o{i}": "" for i in range(1, 41)})
    assert not Q.lettered([many]) and Q.read_text([many], '{"1": 40}')["q"].pick == "o40"


# ---------------------------------------------------------------- mixed flows, chains, health, config

async def test_a_flow_can_hold_an_engine_that_only_decides(stack, engine):
    e = await engine("decide")
    s = await stack({"e": e.spec, "llm": {"kind": "openai"}},
                    {"both": {"pool": ["e"], "fallback": ["llm"]}, "only": {"pool": ["e"]}})
    chat = {"model": "both", "messages": [{"role": "user", "content": "hi"}]}
    r = await s.api.post("/v1/chat/completions", json=chat)
    assert r.status == 200 and r.headers["X-LLManifold-Endpoint"] == "llm" and e.bodies == []
    r = await s.api.post("/v1/chat/completions", json={**chat, "model": "only"})
    assert r.status == 400 and "cannot do chat" in (await r.json())["error"]["message"]


@pytest.mark.parametrize("probs, need, goes", [
    ({"route": {"easy": .1, "hard": .9}}, None, "big"),
    ({"route": {"easy": .4, "hard": .6}}, .5, "small"),       # too close to call: the default route
])
async def test_a_chain_decides_with_an_engine_made_for_it(stack, engine, probs, need, goes):
    e = await engine("decide", probs)
    s = await stack({"e": e.spec, "small": {"kind": "openai", "fake": {"text": "from small"}},
                     "big": {"kind": "openai", "fake": {"text": "from big"}},
                     "pick": {"kind": "raw", "chain": [{"decide": "judge", "prompt": "Mind the length.", "routes": {
                         "easy": "small", "hard": {"to": "big", "when": "long reasoning"}}}]}},
                    {"judge": {"pool": ["e"], **({"min_confidence": need} if need else {})},
                     "small": {"pool": ["small"]}, "big": {"pool": ["big"]}, "auto": {"pool": ["pick"]}})
    r = await s.api.post("/v1/chat/completions", json={"model": "auto", "messages": [
        {"role": "user", "content": "prove it"}]})
    assert (await r.json())["choices"][0]["message"]["content"] == f"from {goes}"
    q = e.bodies[0]["questions"][0]
    assert e.bodies[0]["state"] == "prove it" and q["options"] == {"easy": "", "hard": "long reasoning"}
    assert q["instructions"].endswith("Mind the length.")


async def test_a_chain_goes_on_when_its_decision_engine_is_down(stack):
    s = await stack({"e": {"kind": "dead", "dialect": "systemone"}, "small": {"kind": "openai"},
                     "pick": {"kind": "raw", "chain": [{"decide": "judge", "routes": {"easy": "small", "hard": "small"}}]}},
                    {"judge": {"pool": ["e"]}, "small": {"pool": ["small"]}, "auto": {"pool": ["pick"]}})
    r = await s.api.post("/v1/chat/completions", json={"model": "auto", "messages": [{"role": "user", "content": "x"}]})
    assert r.status == 200


async def test_probe_and_connection_test(stack, engine):
    a, b = await engine("decide"), await engine("systemone")
    s = await stack({"a": {**a.spec, "probe": "models"}, "b": {**b.spec, "probe": "models"}}, {"judge": {"pool": ["a", "b"]}})
    for n in "ab":
        await s.core.probe(s.core.router.states[n])
        assert s.core.router.states[n].healthy and s.core.router.states[n].last_ok
    assert (await s.core.test_endpoint(a.spec["url"], "decide", None))["ok"]
    assert (await s.core.test_endpoint(b.spec["url"], "systemone", None))["models"] == ["judge-1"]


def test_min_confidence_is_checked_and_editable():
    def cfg(v):
        return parse({"endpoints": {"a": {"url": "http://x"}}, "models": {"m": {"pool": ["a"], "min_confidence": v}}})
    assert cfg(.6).models["m"].min_confidence == .6
    for bad in (0, 1.5, "high", True):
        with pytest.raises(ConfigError):
            cfg(bad)


async def test_min_confidence_can_be_set_from_the_admin_site(stack, engine):
    e = await engine("decide")
    s = await stack({"e": e.spec}, {"judge": {"pool": ["e"]}})
    assert (await s.admin.put("/api/flows/judge", json={"min_confidence": .6})).status == 200
    assert s.core.cfg.models["judge"].min_confidence == .6
    assert (await (await s.admin.get("/api/config")).json())["flows"]["judge"]["min_confidence"] == .6
    assert (await s.admin.put("/api/flows/judge", json={"min_confidence": 7})).status == 400
    assert (await s.admin.put("/api/flows/judge", json={"min_confidence": None})).status == 200
    assert s.core.cfg.models["judge"].min_confidence is None
