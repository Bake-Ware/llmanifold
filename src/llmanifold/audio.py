"""Speech requests: transcription, translation, speech synthesis and live (realtime) sessions.

They are routed like chat: `model` names a flow, the flow's pool and fallbacks pick an
endpoint, and tokens, limits and history apply as usual. This module holds what is specific
to audio: reading the client's request and shaping the one sent to an endpoint. Nothing here
decodes or generates audio; the bytes pass through untouched.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

import aiohttp
from aiohttp import web

from .config import Endpoint

# kind -> path, on the client side and on an OpenAI-style endpoint
PATHS = {"transcription": "/v1/audio/transcriptions", "translation": "/v1/audio/translations",
         "speech": "/v1/audio/speech", "realtime": "/v1/realtime"}
DOING = {"transcription": "transcribing for", "translation": "translating for", "speech": "speaking for",
         "realtime": "live session with", "decision": "deciding for"}
# a browser cannot set headers on a WebSocket, so OpenAI clients pass the key as a subprotocol
KEY_PROTOCOL = "openai-insecure-api-key."
WS_MAX_MESSAGE = 32 * 1024 ** 2


class BadRequest(ValueError):
    pass


@dataclass
class Upload:
    name: str
    content_type: str
    data: bytes


@dataclass
class Job:
    kind: str
    model: str = ""                                   # as the client named it
    fields: list[tuple[str, str]] = field(default_factory=list)   # form fields other than model and file
    upload: Upload | None = None                      # the audio to transcribe
    body: dict | None = None                          # speech: the JSON request
    query: list[tuple[str, str]] = field(default_factory=list)    # realtime: query other than model

    def summary(self) -> dict:
        """What the router may look at (never the audio itself)."""
        if self.body is not None:
            return {"model": self.model, "input": self.body.get("input")}
        return {"model": self.model, **{k: v for k, v in self.fields if k == "prompt"}}


async def read_job(request: web.Request, kind: str, drop: tuple[str, ...] = ()) -> Job:
    """`drop`: query names that are llmanifold's own, not to be passed on to the endpoint."""
    if kind == "realtime":
        q = list(request.query.items())
        return Job(kind, model=request.query.get("model", ""),
                   query=[(k, v) for k, v in q if k != "model" and k not in drop])
    if kind == "speech":
        try:
            body = await request.json()
        except ValueError as e:
            raise BadRequest(f"invalid JSON body: {e}") from None
        if not isinstance(body, dict):
            raise BadRequest("body must be a JSON object")
        if not isinstance(body.get("input"), str) or not body["input"]:
            raise BadRequest("input: the text to speak is required")
        return Job(kind, model=str(body.get("model") or ""), body=body)
    if not request.content_type.startswith("multipart/"):
        raise BadRequest("send the audio as multipart/form-data, in a field named file")
    try:
        form = await request.post()
    except ValueError as e:
        raise BadRequest(f"invalid form: {e}") from None
    job = Job(kind)
    for name, value in form.items():
        if isinstance(value, web.FileField):
            if name == "file" and job.upload is None:
                job.upload = Upload(value.filename or "audio", value.content_type or "application/octet-stream",
                                    value.file.read())
        elif name == "model":
            job.model = str(value)
        else:
            job.fields.append((name, str(value)))
    if job.upload is None or not job.upload.data:
        raise BadRequest("file: the audio to transcribe is required")
    return job


def client_key(request: web.Request) -> str | None:
    """The API key of a WebSocket client that sent it as a subprotocol."""
    for p in request.headers.get("Sec-WebSocket-Protocol", "").split(","):
        p = p.strip()
        if p.startswith(KEY_PROTOCOL):
            return p[len(KEY_PROTOCOL):]
    return None


def protocols(request: web.Request) -> list[str]:
    """Subprotocols to offer upstream and accept from the client: all but the one carrying a key."""
    return [p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",")
            if p.strip() and not p.strip().startswith(KEY_PROTOCOL)]


def _headers(ep: Endpoint) -> dict:
    h = {}
    key = ep.api_key()
    if key:
        h["Authorization"] = f"Bearer {key}"
    h.update(ep.headers)
    return h


# whisper.cpp's own server: one upload form at /inference, no model name, speech to text only.
# These fields mean the same there as in the OpenAI form; the rest of a client's fields are dropped.
WHISPER_CPP_FIELDS = ("response_format", "temperature", "prompt", "language")


def supports(ep: Endpoint, kind: str) -> bool:
    """Whether an endpoint can do this kind of request at all."""
    if kind in ("chat", "decision"):        # any model that answers in words can be asked to decide
        if ep.chain is not None:
            return kind == "chat" or any(s.verb in ("chat", "decide") for s in ep.steps)
        return ep.dialect != "whisper-cpp" and (kind == "decision" or ep.dialect not in ("systemone", "decide"))
    if ep.chain is not None:        # by its ends: it hears if it starts by transcribing, speaks if it ends so
        steps = ep.steps
        return {"transcription": steps[0].verb == "transcribe", "translation": steps[0].verb == "transcribe",
                "speech": steps[-1].verb == "speak"}.get(kind, False)
    if ep.dialect == "whisper-cpp":
        return kind in ("transcription", "translation")
    return ep.dialect == "openai"


def voice_for(ep: Endpoint, voice):
    """The engine's name for the voice a client asked for. Engines have their own voice names, so an
    endpoint can map the ones clients send (`alloy`) to its own; "*" covers any name not listed."""
    if not ep.voices:
        return voice
    name = voice.get("id") if isinstance(voice, dict) else voice
    if isinstance(name, str) and name in ep.voices:
        return ep.voices[name]
    if isinstance(name, str) and name in ep.voices.values():
        return voice                    # already one of the engine's own
    return ep.voices.get("*", voice)


def request_for(job: Job, ep: Endpoint, model: str) -> dict:
    """Arguments for session.post() that send `job` to an endpoint as `model`, in the form it takes."""
    if job.body is not None:
        body = {**job.body, "model": model}
        voice = voice_for(ep, body.get("voice"))
        if voice is not None:
            body["voice"] = voice
        return {"url": ep.url + PATHS[job.kind], "json": body, "headers": _headers(ep)}
    form = aiohttp.FormData()
    form.add_field("file", job.upload.data, filename=job.upload.name, content_type=job.upload.content_type)
    if ep.dialect == "whisper-cpp":
        fields = dict(job.fields)
        form.add_field("response_format", fields.get("response_format") or "json")
        for name in WHISPER_CPP_FIELDS[1:]:
            if fields.get(name):
                form.add_field(name, fields[name])
        if job.kind == "translation":
            form.add_field("translate", "true")
        return {"url": ep.url + "/inference", "data": form, "headers": _headers(ep)}
    form.add_field("model", model)
    for name, value in job.fields:
        form.add_field(name, value)
    return {"url": ep.url + PATHS[job.kind], "data": form, "headers": _headers(ep)}


def tidy(ep: Endpoint, body: bytes, content_type: str) -> tuple[bytes, str]:
    """A transcript as an OpenAI client expects it, from an engine that words it a little differently."""
    if ep.dialect != "whisper-cpp":
        return body, content_type
    ct = content_type.split(";")[0].strip().lower()
    if ct == "text/html":               # what it calls its plain-text reply
        return body.strip() + b"\n", "text/plain; charset=utf-8"
    if ct != "application/json":
        return body, content_type
    try:
        obj = json.loads(body)
    except ValueError:
        return body, content_type
    if not isinstance(obj, dict) or not isinstance(obj.get("text"), str):
        return body, content_type
    obj["text"] = " ".join(obj["text"].split())        # it breaks lines and leads with a space
    segments = obj.get("segments")
    if isinstance(segments, list):
        words = [{"word": w.get("word", "").strip(), "start": w.get("start"), "end": w.get("end")}
                 for s in segments if isinstance(s, dict) for w in (s.get("words") or []) if isinstance(w, dict)]
        if words and "words" not in obj:
            obj["words"] = words
    if isinstance(obj.get("duration"), (int, float)) and "usage" not in obj:
        obj["usage"] = {"type": "duration", "seconds": round(obj["duration"])}
    return json.dumps(obj).encode(), "application/json"


def socket_for(job: Job, ep: Endpoint, model: str) -> dict:
    """Arguments for session.ws_connect() that open `job`'s live session on an endpoint."""
    return {"url": ep.url + PATHS["realtime"], "params": [("model", model), *job.query], "headers": _headers(ep)}


def is_document(content_type: str) -> bool:
    """A small text reply to read whole (a transcript), as opposed to audio or an event stream to relay."""
    ct = content_type.split(";")[0].strip().lower()
    return ct == "application/json" or (ct.startswith("text/") and ct != "text/event-stream")


def usage(obj) -> tuple[int, int]:
    """Token counts from a reply that reports them, in either naming."""
    u = obj.get("usage") if isinstance(obj, dict) else None
    if not isinstance(u, dict):
        return 0, 0

    def n(*names) -> int:
        for k in names:
            if isinstance(u.get(k), int):
                return u[k]
        return 0
    return n("input_tokens", "prompt_tokens"), n("output_tokens", "completion_tokens")


def document_usage(body: bytes, content_type: str) -> tuple[int, int]:
    if not content_type.lower().startswith("application/json"):
        return 0, 0
    try:
        return usage(json.loads(body))
    except ValueError:
        return 0, 0


def event_usage(text: str) -> tuple[int, int]:
    """Token counts carried by a realtime server event, if it is the end of a response."""
    if '"response.done"' not in text and "transcription.completed" not in text:
        return 0, 0
    try:
        ev = json.loads(text)
    except ValueError:
        return 0, 0
    if not isinstance(ev, dict):
        return 0, 0
    return usage(ev.get("response") if isinstance(ev.get("response"), dict) else ev)
