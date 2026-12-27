"""Decisions: typed questions about some input, answered with a probability for every option.

A client sends a `state` (text or JSON) and questions of three types: `choice` (one of several
options), `noul` (true or false) and `score` (a level on a scale). What answers can be

- an engine made for it, which reads all the probabilities in one pass. Two wire formats are
  spoken: `systemone` (questions as a map, POST /v1/systemone) and `decide` (as a list, POST /decide);
- any OpenAI-style engine that returns log-probabilities: the options are lettered and the odds
  of each letter being the next token are read;
- any other model, asked in words. It names an option but gives no odds, so there is no confidence.

This module is the part that does not touch the network: reading the client's request, wording it
for each kind of engine, and reading their replies. `proxy.Core` does the sending.
"""
from __future__ import annotations

import itertools
import json
import math
import re
import time
from dataclasses import dataclass, field

from .config import Endpoint

KIND = "decision"
ENGINES = ("systemone", "decide")
PATHS = {"systemone": "/v1/systemone", "decide": "/decide"}
TYPES = ("choice", "noul", "score")
MAX_QUESTIONS = 64
MAX_OPTIONS = 255
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
TOP_LOGPROBS = 20           # the most OpenAI's API gives
TEXT_TOKENS = 2048          # room for a model that thinks before it answers
_THINK = re.compile(r"<think>.*?(</think>|$)", re.S | re.I)


class BadRequest(ValueError):
    pass


class BadReply(ValueError):
    """An engine's reply that does not answer the questions."""


@dataclass
class Question:
    name: str
    type: str
    text: str
    options: dict[str, str]         # label -> what it means ("" when not said)

    @property
    def labels(self) -> list[str]:
        return list(self.options)

    def shown(self, label: str) -> str:
        """The option as a language model reads it."""
        about = self.options[label]
        if self.type == "score":
            return about or f"level {label}"
        name = {"true": "Yes", "false": "No"}[label] if self.type == "noul" else label
        return f"{name}: {about}" if about else name


@dataclass
class Answer:
    probabilities: dict[str, float]
    confidence: float | None        # None: the model named an option without saying how sure it is
    pick: str
    score: float | None = None

    def sure(self, at_least: float | None) -> bool:
        return at_least is None or self.confidence is None or self.confidence >= at_least


@dataclass
class Job:
    """One client request, and the best answers so far as it moves from engine to engine."""
    questions: list[Question]
    state: object = None
    model: str = ""
    listed: bool = False            # the questions came as a list, so the answers go back as one
    temperature: float | None = None
    kind: str = KIND
    answers: dict[str, Answer] = field(default_factory=dict)
    endpoint: str | None = None     # who gave the newest of them
    tokens_in: int = 0
    tokens_out: int = 0
    started: float = field(default_factory=time.monotonic)

    def summary(self) -> dict:
        """What the router may look at, shaped so that the size of the prompt can be estimated."""
        asked = [[q.text, q.options] for q in self.questions]
        return {"model": self.model, "messages": [{"role": "user", "content": [self.state, asked]}]}

    def open(self, at_least: float | None) -> list[Question]:
        """The questions with no answer yet, or none that is sure enough."""
        return [q for q in self.questions
                if q.name not in self.answers or not self.answers[q.name].sure(at_least)]

    @property
    def complete(self) -> bool:
        return all(q.name in self.answers for q in self.questions)

    def take(self, answers: dict[str, Answer], endpoint: str, tokens: tuple[int, int]) -> None:
        """Keep new answers in place of earlier ones: a flow's fallbacks are who it trusts next."""
        self.answers.update(answers)
        self.endpoint = endpoint
        self.tokens_in += tokens[0]
        self.tokens_out += tokens[1]

    def reply(self, model: str, at_least: float | None) -> dict:
        out = {}
        for q in self.questions:
            a = self.answers[q.name]
            d: dict = {"type": q.type}
            if q.type == "choice":
                d["choice"] = a.pick
            elif q.type == "noul":
                d["noul"] = a.probabilities.get("true", 0.0)
            else:
                d["score"] = a.score
                if self.listed:
                    d["level"] = int(a.pick)
                d["legend"] = dict(q.options)
            d["confidence"] = a.confidence
            d["probabilities"] = a.probabilities
            if not a.sure(at_least):
                d["unsure"] = True
            out[q.name] = d
        reply = {"model": model, "answers": out,
                 "usage": {"input_tokens": self.tokens_in, "output_tokens": self.tokens_out}}
        if self.listed:
            reply["answers"] = [{"id": k, **v} for k, v in out.items()]
            reply["latency_ms"] = round((time.monotonic() - self.started) * 1000, 1)
        return reply


# ---------------------------------------------------------------- the client's request

def _words(v) -> str:
    return "" if v is None else v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)


def _question(name: str, d) -> Question:
    what = f"question {name!r}"
    if not isinstance(d, dict):
        raise BadRequest(f"{what} must be an object with a type")
    kind = d.get("type")
    if kind not in TYPES:
        raise BadRequest(f"{what}: type must be one of {', '.join(TYPES)}")
    text = next((d[k] for k in ("instructions", "question", "text") if d.get(k)), None)
    if not isinstance(text, str) or not text.strip():
        raise BadRequest(f"{what}: instructions (the question itself) are required")
    given = next((d[k] for k in ("criteria", "options", "levels") if d.get(k) is not None), None)
    if kind == "noul":
        if given is not None and not isinstance(given, dict):
            raise BadRequest(f"{what}: criteria must say what true and false mean, as an object")
        said = {str(k).lower(): _words(v) for k, v in (given or {}).items()}
        if set(said) - {"true", "false"}:
            raise BadRequest(f"{what}: criteria can only describe true and false")
        return Question(name, kind, text, {"true": said.get("true", ""), "false": said.get("false", "")})
    if kind == "score":
        levels = list(given.values()) if isinstance(given, dict) else given
        if not isinstance(levels, list) or not 2 <= len(levels) <= MAX_OPTIONS:
            raise BadRequest(f"{what}: a score needs its levels as criteria: a list of 2 or more, lowest first")
        return Question(name, kind, text, {str(i): _words(v) for i, v in enumerate(levels)})
    if isinstance(given, list):
        if len({str(o) for o in given}) != len(given):
            raise BadRequest(f"{what}: the options must differ from each other")
        given = {str(o): None for o in given}
    if not isinstance(given, dict) or not 2 <= len(given) <= MAX_OPTIONS:
        raise BadRequest(f"{what}: a choice needs its options as criteria: 2 to {MAX_OPTIONS} of them")
    return Question(name, kind, text, {str(k): _words(v) for k, v in given.items()})


def read(body) -> Job:
    """A request in either wire format. Its questions tell which: a map, or a list."""
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    if body.get("state") is None:
        raise BadRequest("state: what the questions are about is required (text or JSON)")
    raw = body.get("questions")
    listed = isinstance(raw, list)
    if not isinstance(raw, (list, dict)) or not raw:
        raise BadRequest("questions: at least one is required")
    if len(raw) > MAX_QUESTIONS:
        raise BadRequest(f"questions: {MAX_QUESTIONS} at most")
    if listed:
        named = [(str((d.get("id") if isinstance(d, dict) else None) or f"q{i}"), d) for i, d in enumerate(raw, 1)]
        if len({n for n, _ in named}) != len(named):
            raise BadRequest("questions: each id must be different")
    else:
        named = [(str(k), d) for k, d in raw.items()]
    temperature = body.get("temperature")
    if temperature is not None and _number(temperature) is None:
        raise BadRequest("temperature must be a number")
    return Job([_question(n, d) for n, d in named], state=body["state"], model=str(body.get("model") or ""),
               listed=listed, temperature=temperature)


# ---------------------------------------------------------------- engines made for decisions

def engine_request(ep: Endpoint, job: Job, asked: list[Question], model: str) -> dict:
    """The JSON body that puts `asked` to a decision engine, in the format it speaks."""
    if ep.dialect == "systemone":
        questions = {}
        for q in asked:
            d: dict = {"type": q.type, "instructions": q.text}
            if q.type == "score":
                d["criteria"] = [q.options[k] for k in q.labels]
            elif q.type == "choice":
                d["criteria"] = {k: v or None for k, v in q.options.items()}
            elif any(q.options.values()):
                d["criteria"] = {k: v for k, v in q.options.items() if v}
            questions[q.name] = d
        return {"model": model, "state": job.state, "questions": questions}
    items = []
    for q in asked:
        text = q.text
        if q.type == "noul":        # this format has no place for what true and false mean, so it is said in words
            text += "".join(f"\n{k.capitalize()} means: {v}" for k, v in q.options.items() if v)
        d = {"id": q.name, "type": q.type, "instructions": text}
        if q.type == "choice":
            d["options"] = dict(q.options) if any(q.options.values()) else q.labels
        elif q.type == "score":
            d["levels"] = [q.options[k] for k in q.labels]
        items.append(d)
    body = {"state": job.state, "questions": items}
    if job.temperature is not None:
        body["temperature"] = job.temperature
    return body


def _number(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def answer(q: Question, weights: dict[str, float], confidence: float | None = None,
           score: float | None = None, pick: str | None = None) -> Answer:
    """An answer from a weight for each option. Without the engine's own figure, the confidence is
    how far the likeliest option is ahead of the next."""
    total = sum(weights.values())
    if not 0 < total < math.inf:
        raise BadReply(f"no option of {q.name!r} was given any probability")
    probs = {k: round(weights.get(k, 0.0) / total, 6) for k in q.labels}
    top = sorted(probs.values(), reverse=True)
    if q.type == "score" and score is None:
        score = round(sum(int(k) * p for k, p in probs.items()), 4)
    return Answer(probs, round(top[0] - top[1], 6) if confidence is None else confidence,
                  pick if pick in probs else max(probs, key=probs.get), score)


def named(q: Question, label: str) -> Answer:
    """An answer from a model that only says which option it takes."""
    return Answer({k: float(k == label) for k in q.labels}, None, label,
                  float(label) if q.type == "score" else None)


def _engine_answer(q: Question, d) -> Answer:
    if not isinstance(d, dict):
        raise BadReply(f"the engine did not answer {q.name!r}")
    raw = d.get("probabilities")
    weights = {}
    for k, v in (raw.items() if isinstance(raw, dict) else ()):
        k = str(k).lower() if q.type == "noul" else str(k)
        n = _number(v)
        if k in q.options and n is not None and n >= 0:
            weights[k] = n
    confidence, score = _number(d.get("confidence")), _number(d.get("score"))
    if d.get("confidence") is not None and (confidence is None or not 0 <= confidence <= 1):
        if not weights and d.get("noul") is None:
            raise BadReply(f"the engine's confidence for {q.name!r} is not between 0 and 1")
        confidence = None       # not a figure to go by: it is worked out from the probabilities instead
    yes = _number(d.get("noul"))
    if q.type == "noul" and not weights and yes is not None and 0 <= yes <= 1:
        weights = {"true": yes, "false": 1 - yes}
    pick = str(d["choice"]) if q.type == "choice" and d.get("choice") is not None else None
    if weights:
        return answer(q, weights, confidence, score if q.type == "score" else None, pick)
    if q.type == "score" and score is not None:
        pick = str(min(max(round(score), 0), len(q.options) - 1))
    if pick not in q.options:
        raise BadReply(f"the engine did not answer {q.name!r}")
    a = named(q, pick)
    a.confidence = confidence
    if q.type == "score":
        a.score = score
    return a


def engine_answers(asked: list[Question], reply) -> dict[str, Answer]:
    got = reply.get("answers") if isinstance(reply, dict) else None
    if isinstance(got, list):
        got = {str(a.get("id")): a for a in got if isinstance(a, dict)}
    if not isinstance(got, dict):
        raise BadReply("the engine's reply has no answers")
    return {q.name: _engine_answer(q, got.get(q.name)) for q in asked}


# ---------------------------------------------------------------- language models

def _codes(q: Question) -> list[str]:
    """What stands for each option in a prompt: letters, or numbers when there are too many. None is
    what an option is itself called: with options named C, B and A, a reply of "A" could mean either."""
    n = len(q.options)
    called = {q.shown(k).strip().upper() for k in q.labels}
    if q.type == "choice":
        called |= {k.strip().upper() for k in q.labels}
    free = [c for c in LETTERS if c not in called]
    if n <= len(free):
        return free[:n]
    return list(itertools.islice((str(i) for i in itertools.count(1) if str(i) not in called), n))


def _listing(q: Question) -> str:
    return q.text.strip() + "\n" + "\n".join(f"{c}. {q.shown(k)}" for c, k in zip(_codes(q), q.labels))


def lettered(asked: list[Question]) -> bool:
    return all(set(_codes(q)) <= set(LETTERS) for q in asked)


def letter_request(job: Job, q: Question, model: str) -> dict:
    """One question whose answer is the next token. The input comes first and is the same for every
    question, so an engine that caches prompts reads it once."""
    return {"model": model, "temperature": 0, "max_tokens": 1, "logprobs": True, "top_logprobs": TOP_LOGPROBS,
            "stream": False,
            "messages": [{"role": "system", "content": "You answer multiple-choice questions about an input. "
                                                       "Reply with the letter of the best option, nothing else."},
                         {"role": "user", "content": f"Input:\n{_words(job.state)}\n\nQuestion: {_listing(q)}\n\n"
                                                     "Answer with one letter."}]}


def has_odds(reply) -> bool:
    """Whether a reply carries log-probabilities at all."""
    try:
        return bool(reply["choices"][0]["logprobs"]["content"][0]["top_logprobs"])
    except (KeyError, IndexError, TypeError):
        return False


def read_letters(q: Question, reply) -> Answer | None:
    """The odds of each option from a reply's log-probabilities. None when there are none to read, or
    the likeliest token is no option at all (a model that thinks or talks first)."""
    try:
        tokens = reply["choices"][0]["logprobs"]["content"][0]["top_logprobs"]
        # a probability is never above 1, though rounding can put its logarithm a hair above 0
        odds = [(str(t["token"]).strip().upper(), math.exp(min(t["logprob"], 0.0))) for t in tokens]
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        return None
    codes = dict(zip(_codes(q), q.labels))
    if not odds or any(math.isnan(p) for _, p in odds) or max(odds, key=lambda t: t[1])[0] not in codes:
        return None
    weights: dict[str, float] = {}
    for token, p in odds:           # "A" and " A" are different tokens for the same option
        if token in codes:
            weights[codes[token]] = weights.get(codes[token], 0.0) + p
    return answer(q, weights)


def text_request(job: Job, asked: list[Question], model: str) -> dict:
    """All the questions at once, for a model that can only answer in words."""
    listing = "\n\n".join(f"Question {i}: {_listing(q)}" for i, q in enumerate(asked, 1))
    example = json.dumps({str(i): _codes(q)[0] for i, q in enumerate(asked, 1)})
    return {"model": model, "temperature": 0, "max_tokens": TEXT_TOKENS, "stream": False,
            "messages": [{"role": "system", "content": "You answer multiple-choice questions about an input. Reply "
                          "with a JSON object and nothing else: for each question number, the code of the best option."},
                         {"role": "user", "content": f"Input:\n{_words(job.state)}\n\n{listing}\n\n"
                                                     f"Reply in this form: {example}"}]}


def _option(q: Question, said) -> str | None:
    """The option a model means by a code, or by naming it."""
    said = str(said).strip().strip("\"'`*.").strip()
    codes = dict(zip(_codes(q), q.labels))
    if said.upper() in codes:
        return codes[said.upper()]
    # by its words first: a level's label is only its position, which its words may contradict
    for names in (lambda k: q.shown(k), lambda k: k):
        for k in q.labels:
            if said.lower() == names(k).lower():
                return k
    if q.type == "noul" and said.lower() in ("yes", "no"):
        return "true" if said.lower() == "yes" else "false"
    m = re.match(r"([A-Za-z]|\d+)\s*[.:)]", said)      # "B. billing"
    return codes.get(m[1].upper()) if m else None


def read_text(asked: list[Question], text: str) -> dict[str, Answer]:
    text = _THINK.sub(" ", text or "").strip()
    said: dict = {}
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            obj = json.loads(text[start:end + 1])
            said = obj if isinstance(obj, dict) else {}
        except ValueError:
            pass
    elif len(asked) == 1:
        said = {"1": text}
    out = {}
    for i, q in enumerate(asked, 1):
        label = _option(q, said[str(i)]) if str(i) in said else None
        if label is None:
            raise BadReply(f"the model named no option for {q.name!r}: {text[:120]!r}")
        out[q.name] = named(q, label)
    return out
