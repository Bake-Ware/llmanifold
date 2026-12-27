"""Chain endpoints: what each step is given and what is made of its reply.

A chain is an endpoint whose work is done by flows: speech to text, a decision, a chat, text to
speech, in that order. This module is the part that does not touch the network: taking speech out
of a chat, wording a decision and reading the answer, and shaping the final reply. `proxy.Core`
runs the steps, each as an ordinary request to its flow, with that flow's pool, fallbacks and limits.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import time

from . import decision as Q
from .audio import Upload
from .config import Step

MAX_DEPTH = 6            # chains inside chains; config loading already refuses loops
DECIDE_TEXT = 6000       # characters of the request shown to the deciding model
DECIDE_TOKENS = 512      # room for a model that thinks before it answers
_THINK = re.compile(r"<think>.*?(</think>|$)", re.S | re.I)
_AUDIO_TYPES = {"wav": "audio/wav", "mp3": "audio/mpeg", "flac": "audio/flac", "ogg": "audio/ogg",
                "opus": "audio/ogg", "m4a": "audio/mp4", "webm": "audio/webm"}


class ChainError(ValueError):
    """The request cannot go through this chain as it is (a client error, not an outage)."""


def audio_parts(messages: list) -> list[tuple[dict, int, Upload]]:
    """Speech in a chat (OpenAI `input_audio` parts), as (message, index of the part, the audio)."""
    found = []
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        if not isinstance(content, list):
            continue
        for i, part in enumerate(content):
            if not (isinstance(part, dict) and part.get("type") == "input_audio"):
                continue
            a = part.get("input_audio") or {}
            if not isinstance(a, dict):
                raise ChainError("input_audio must be an object with data and format")
            fmt = str(a.get("format") or "wav").lower()
            try:
                data = base64.b64decode(a.get("data") or "", validate=True)
            except (binascii.Error, ValueError):
                raise ChainError("input_audio.data must be base64") from None
            if not data:
                raise ChainError("input_audio.data is empty")
            found.append((m, i, Upload(f"speech.{fmt}", _AUDIO_TYPES.get(fmt, "application/octet-stream"), data)))
    return found


def text_of(content) -> str:
    """The words of a message's content, whichever way it is written."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content
                         if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"))
    return ""


def last_user_text(messages: list) -> str:
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            return text_of(m.get("content"))
    return ""


def reply_text(completion: dict) -> str:
    try:
        return text_of(completion["choices"][0]["message"].get("content")).strip()
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""


def transcript(body: bytes, content_type: str) -> str:
    """The words in a transcription reply (JSON with `text`, or plain text)."""
    text = body.decode("utf-8", "replace")
    if content_type.lower().startswith("application/json"):
        try:
            obj = json.loads(text)
        except ValueError:
            return text.strip()
        if isinstance(obj, dict) and isinstance(obj.get("text"), str):
            return obj["text"].strip()
    return text.strip()


def decide_request(step: Step, text: str) -> dict:
    lines = [f"- {label}: {r['when']}" if r["when"] else f"- {label}" for label, r in step.routes.items()]
    system = ("You sort requests. Read the request and choose the one label that fits it best.\n\n"
              "Labels:\n" + "\n".join(lines) + "\n\n"
              + (str(step.options["prompt"]).strip() + "\n\n" if step.options.get("prompt") else "")
              + "Answer with the label alone, nothing else.")
    return {"model": step.flow, "temperature": 0, "max_tokens": DECIDE_TOKENS, "stream": False,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": "Request:\n" + (text[:DECIDE_TEXT] or "(empty)")}]}


def decide_job(step: Step, text: str) -> Q.Job:
    """The same choice as a typed question, for a flow with an engine made for those."""
    ask = "Which of these fits the request best?"
    if step.options.get("prompt"):
        ask += "\n" + str(step.options["prompt"]).strip()
    return Q.Job([Q.Question("route", "choice", ask, {k: r["when"] for k, r in step.routes.items()})],
                 state=text[:DECIDE_TEXT] or "(empty)", model=step.flow)


def pick(step: Step, answer: str) -> str | None:
    """The route a deciding model named: the first label to appear in its answer, thinking aside."""
    answer = _THINK.sub(" ", answer or "").lower()
    first = None
    for label in step.routes:
        m = re.search(r"(?<![\w-])" + re.escape(label.lower()) + r"(?![\w-])", answer)
        if m and (first is None or m.start() < first[0]):
            first = (m.start(), label)
    return first[1] if first else None


def completion(text: str, model: str, rid: str, usage: tuple[int, int], base: dict | None = None) -> dict:
    """A chat.completion carrying `text`: the last chat step's own reply when there is one."""
    out = dict(base) if isinstance(base, dict) and base.get("choices") else {
        "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop",
                                                  "message": {"role": "assistant", "content": text}}]}
    out.update({"id": out.get("id") or f"chatcmpl-{rid}", "created": out.get("created") or int(time.time()),
                "model": model, "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1],
                                          "total_tokens": usage[0] + usage[1]}})
    return out


def attach_audio(data: dict, audio: bytes, text: str, rid: str) -> None:
    """Put speech on a chat.completion the way OpenAI's audio-capable chat models return it."""
    msg = data["choices"][0]["message"]
    msg["audio"] = {"id": f"audio_{rid}", "data": base64.b64encode(audio).decode(), "transcript": text,
                    "expires_at": int(time.time()) + 3600}
