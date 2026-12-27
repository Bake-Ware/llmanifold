"""The request path: auth, endpoint selection, attempts with fallback, and the reply.

A request goes to its model's pool first (waiting in the queue up to
`queue_timeout`), then down the model's fallback list when the failure matches
one of its `fallback_on` triggers. Nothing reaches the client until the chosen
endpoint has produced real content, so a failure before that point can still
switch endpoints. Long waits send keepalives (SSE comments, or JSON leading
whitespace) so proxies such as Cloudflare don't time the request out.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
import uuid
from collections import deque
from pathlib import Path
from dataclasses import dataclass, field, replace

import aiohttp
from aiohttp import web

from . import audio as A
from . import chain as C
from . import decision as Q
from . import dialects as D
from . import harness as H
from . import schema as S
from .config import Config, Model
from .chatgpt import ChatGPTLogins, LoginError
from .editor import ConfigEditor
from .router import LIVE_WINDOW, EndpointState, Router
from .store import Store

log = logging.getLogger("llmanifold")

CLIENT_GONE = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)
ADMIN_TEST = "admin_test"       # request key the admin site sets on its test requests: {"endpoint": name or None}
UPSTREAM_DOWN = (aiohttp.ClientConnectorError, aiohttp.ServerDisconnectedError, aiohttp.ClientOSError)

BALANCE_INTERVAL = 60.0   # seconds between checks of an API's remaining credit


def conversation_key(body: dict, dialect: str) -> str | None:
    msgs = body.get("messages") or []
    if dialect == "anthropic":
        head = [body.get("system"), msgs[:1]]
    else:
        head = [msgs[:2]]
    if not any(head):
        return None
    return hashlib.sha1(json.dumps(head, sort_keys=True, default=str).encode()).hexdigest()


MEDIA_TYPES = ("image", "image_url", "input_image", "input_audio")
IMAGE_TOKENS = 1600     # what one picture (or about a minute of speech) costs a model, whatever its base64 runs to


def _without_media(x):
    """(x with its picture and speech blocks taken out, how many there were): base64 is not text to a model."""
    if isinstance(x, list):
        out, n = [], 0
        for item in x:
            kept, k = _without_media(item)
            n += k
            if kept is not None:
                out.append(kept)
        return out, n
    if isinstance(x, dict):
        if x.get("type") in MEDIA_TYPES:
            return None, 1
        out, n = {}, 0
        for key, value in x.items():
            out[key], k = _without_media(value)
            n += k
        return out, n
    return x, 0


def prompt_estimate(ctx) -> int:
    """The prompt's estimated size for an Anthropic client, which reads the size of its conversation
    from usage.input_tokens (Claude Code condenses by it); other clients get none."""
    return estimate_tokens(ctx.body) if ctx.dialect == "anthropic" else 0


def estimate_tokens(body: dict) -> int:
    parts, media = _without_media([body.get("system"), body.get("messages"), body.get("tools")])
    size = len(json.dumps(parts, default=str))
    return int(size / 3.5) + media * IMAGE_TOKENS


def classify(status: int, text: str) -> str:
    if status == 429:
        return "429"
    if status >= 500:
        return "5xx"
    if D.is_context_error(status, text):
        return "context"
    return "4xx"


@dataclass
class Outcome:
    ok: bool
    trigger: str | None = None       # why it failed (a fallback trigger name), or "client"
    status: int | None = None
    error: str | None = None
    committed: bool = False          # content already reached the client: no fallback possible
    tokens_in: int = 0
    tokens_out: int = 0
    ttft: float | None = None


@dataclass
class Ctx:
    rid: str
    model: Model
    requested: str
    dialect: str                   # the client's dialect
    stream: bool
    background: bool
    authed: bool
    client: str
    body: dict
    key: str | None
    include_usage: bool
    kind: str = "chat"             # chat | transcription | translation | speech | realtime | decision
    job: A.Job | Q.Job | None = None       # the request, when it is not a chat
    depth: int = 0                 # how many chains deep: a step of a chain is one deeper than the chain
    started: float = field(default_factory=time.monotonic)
    queued: float = 0.0
    attempts: list = field(default_factory=list)
    paid: list = field(default_factory=list)       # paid endpoints that answered, even if another had the last word


class Responder:
    """Owns the client response: commit headers once, keepalives, content, errors."""

    def __init__(self, request: web.Request, dialect: str, stream: bool, keepalive_after: float) -> None:
        self.request = request
        self.dialect = dialect
        self.stream = stream
        self.keepalive_after = keepalive_after
        self.resp: web.StreamResponse | None = None
        self.endpoint: str | None = None
        self._ka: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    @property
    def committed(self) -> bool:
        return self.resp is not None

    def start_keepalive(self) -> None:
        if self.keepalive_after > 0 and self._ka is None:
            self._ka = asyncio.create_task(self._keepalive())

    async def _keepalive(self) -> None:
        try:
            await asyncio.sleep(self.keepalive_after)
            async with self._lock:
                await self._commit(200)
            while True:
                async with self._lock:
                    await self.resp.write(b": keepalive\n\n" if self.stream else b" ")
                await asyncio.sleep(15)
        except asyncio.CancelledError:
            pass
        except CLIENT_GONE:
            pass

    async def _stop_keepalive(self) -> None:
        if self._ka:
            self._ka.cancel()
            try:
                await self._ka
            except BaseException:
                pass
            self._ka = None

    async def _commit(self, status: int, endpoint: str | None = None) -> None:
        if self.resp is not None:
            return
        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        if endpoint:
            headers["X-LLManifold-Endpoint"] = endpoint
        resp = web.StreamResponse(status=status, headers=headers)
        resp.content_type = "text/event-stream" if self.stream else "application/json"
        await resp.prepare(self.request)
        self.resp = resp

    async def start_stream(self, endpoint: str) -> None:
        await self._stop_keepalive()
        self.endpoint = endpoint
        async with self._lock:
            await self._commit(200, endpoint)

    async def write(self, data: bytes) -> None:
        if data:
            async with self._lock:
                await self.resp.write(data)

    async def send_json(self, status: int, obj: dict, endpoint: str | None = None) -> None:
        await self._stop_keepalive()
        self.endpoint = endpoint or self.endpoint
        async with self._lock:
            if self.resp is None:
                body = json.dumps(obj).encode()
                headers = {"X-LLManifold-Endpoint": endpoint} if endpoint else {}
                resp = web.Response(status=status, body=body, content_type="application/json", headers=headers)
                await resp.prepare(self.request)
                await resp.write_eof()
                self.resp = resp
                return
            await self.resp.write(json.dumps(obj).encode())
            await self.resp.write_eof()

    async def send_bytes(self, status: int, body: bytes, content_type: str, endpoint: str) -> None:
        """A whole reply in the endpoint's own format (a transcript)."""
        await self._stop_keepalive()
        self.endpoint = endpoint
        async with self._lock:
            resp = web.Response(status=status, body=body,
                                headers={"Content-Type": content_type, "X-LLManifold-Endpoint": endpoint})
            await resp.prepare(self.request)
            await resp.write_eof()
            self.resp = resp

    async def start_raw(self, content_type: str, endpoint: str) -> None:
        """Begin a reply relayed as it arrives, in the endpoint's own format (audio)."""
        await self._stop_keepalive()
        self.endpoint = endpoint
        async with self._lock:
            resp = web.StreamResponse(status=200, headers={
                "Content-Type": content_type, "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                "X-LLManifold-Endpoint": endpoint})
            await resp.prepare(self.request)
            self.resp = resp

    def abort(self) -> None:
        """Drop the connection: a reply that cannot carry an error (audio) broke part-way."""
        transport = self.request.transport
        if transport is not None:
            transport.close()

    async def send_error(self, status: int, message: str, kind: str = "api_error") -> None:
        await self._stop_keepalive()
        body = D.error_body(self.dialect, message, kind)
        if self.resp is None or not self.stream:
            if self.resp is None or not isinstance(self.resp, web.Response):
                try:
                    await self.send_json(status, body)
                except CLIENT_GONE:
                    pass
            return
        try:
            async with self._lock:
                if self.dialect == "anthropic":
                    await self.resp.write(D.sse(body, "error"))
                else:
                    await self.resp.write(D.sse(body) + b"data: [DONE]\n\n")
                await self.resp.write_eof()
        except CLIENT_GONE:
            pass

    async def end(self) -> None:
        await self._stop_keepalive()
        if self.resp is not None and not isinstance(self.resp, web.Response):
            try:
                await self.resp.write_eof()
            except CLIENT_GONE:
                pass

    def result(self) -> web.StreamResponse:
        # nothing committed means the client went away first; aiohttp still wants a response
        return self.resp if self.resp is not None else web.Response(status=499)


class Capture:
    """Stands in for the client while a chain runs one of its steps: the reply is kept, not sent."""

    def __init__(self, request: web.Request) -> None:
        self.request = request          # the chain's own client, for the headers a step passes on
        self.dialect, self.stream = "openai", False
        self.resp = self.endpoint = self.status = self.json = self.content_type = None
        self.body = bytearray()

    @property
    def committed(self) -> bool:
        return self.status is not None

    def start_keepalive(self) -> None:
        pass

    async def _stop_keepalive(self) -> None:
        pass

    async def send_json(self, status: int, obj: dict, endpoint: str | None = None) -> None:
        self.status, self.json, self.endpoint = status, obj, endpoint or self.endpoint

    async def send_bytes(self, status: int, body: bytes, content_type: str, endpoint: str) -> None:
        self.status, self.content_type, self.endpoint = status, content_type, endpoint
        self.body += body

    async def start_raw(self, content_type: str, endpoint: str) -> None:
        self.status, self.content_type, self.endpoint = 200, content_type, endpoint

    async def start_stream(self, endpoint: str) -> None:
        self.status, self.endpoint = 200, endpoint

    async def write(self, data: bytes) -> None:
        self.body += data

    async def send_error(self, status: int, message: str, kind: str = "api_error") -> None:
        self.status = status

    async def end(self) -> None:
        pass

    def abort(self) -> None:
        pass

    def result(self) -> None:
        return None


class Core:
    def __init__(self, cfg: Config, store: Store) -> None:
        self.cfg = cfg
        self.store = store
        self.router = Router(cfg, set(store.paused()))
        self._usage: dict[str, tuple[list, float]] = store.usage()   # account -> (quota, when reported)
        self._seed_usage()
        self.editor = ConfigEditor(cfg.path, cfg.data_dir) if cfg.path else None
        self.chatgpt = ChatGPTLogins(cfg.data_dir)
        self.chatgpt.on_signed_in = self._signed_in
        self.harness = H.Status()
        self.tray = False             # run by the tray app, which can restart it and start it with the session
        self.live: set[web.WebSocketResponse] = set()      # clients' live sessions, to end them when stopping
        self.api_bound: str | None = None     # set by serve(): the address the API listens on now
        self.rebind_api = None        # set by serve(): moves the API listener to a new address without a restart
        self.session: aiohttp.ClientSession | None = None
        self.recent: deque[dict] = deque(maxlen=500)
        self.started = time.time()
        self.reload_error: str | None = None
        self.counters: dict[str, int] = {"requests": 0, "ok": 0, "errors": 0, "fallbacks": 0,
                                         "metered": 0, "unauthorized": 0}
        self._live: deque[tuple[float, int]] = deque()   # (when, tokens) streamed in the last LIVE_WINDOW
        self._gen_tokens = 0          # tokens and generation seconds of finished requests, for the average
        self._gen_seconds = 0.0
        self._tasks: list[asyncio.Task] = []

    # ---------------------------------------------------------------- throughput
    def _streamed(self, tokens: int) -> None:
        now = time.monotonic()
        self._live.append((now, tokens))
        while self._live and self._live[0][0] < now - LIVE_WINDOW:
            self._live.popleft()

    def throughput(self) -> dict:
        """Tokens per second: `current` across everything streaming right now,
        `average` while generating over the requests finished since start."""
        cutoff = time.monotonic() - LIVE_WINDOW
        while self._live and self._live[0][0] < cutoff:
            self._live.popleft()
        return {"current": round(sum(n for _, n in self._live) / LIVE_WINDOW, 1),
                "average": round(self._gen_tokens / self._gen_seconds, 1) if self._gen_seconds else None}

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        self.session = aiohttp.ClientSession(auto_decompress=True)
        self.chatgpt.session = self.session
        self._tasks.append(asyncio.create_task(self._probe_loop()))
        self._tasks.append(asyncio.create_task(self._prune_loop()))
        self._tasks.append(asyncio.create_task(self._balance_loop()))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except BaseException:
                pass
        if self.session:
            await self.session.close()

    def apply_config(self, cfg: Config) -> None:
        self.cfg = cfg
        self.router.update(cfg)
        self._seed_usage()
        self.reload_error = None

    def _seed_usage(self) -> None:
        """Give endpoints with no figure yet their account's last reported allowance."""
        for st in self.router.states.values():
            known = self._usage.get(st.cfg.account)
            if known and st.quota is None and H.is_harness(st.cfg.dialect):
                st.quota, st.quota_at = known

    def note_usage(self, account: str, quota: list) -> None:
        """A plan's allowance as an engine just reported it: shown on every model of that account."""
        now = time.time()
        self._usage[account] = (quota, now)
        for st in self.router.states.values():
            if st.cfg.account == account:
                st.quota, st.quota_at = quota, now
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop().run_in_executor(None, self.store.set_usage, account, quota, now)

    def _signed_in(self, account: str) -> None:
        """A sign-in finished: every endpoint using that account can serve again."""
        for st in self.router.states.values():
            if st.cfg.account == account:
                st.mark_ok()
                st.last_error = None
        self.router.wake()

    async def set_paused(self, name: str, paused: bool, by: str | None) -> bool:
        """Pause (stop routing new requests to) or resume an endpoint. Survives restarts."""
        if not await self.router.set_draining(name, paused):
            return False
        await asyncio.to_thread(self.store.set_paused, name, paused, by)
        return True

    async def test_endpoint(self, url: str, dialect: str, key: str | None, login_of: str | None = None) -> dict:
        """Ask an endpoint which models it serves: proves the URL and key work before saving.
        `login_of` names an endpoint whose ChatGPT sign-in to use (the Codex backend)."""
        if H.is_harness(dialect):
            return await self.test_harness(dialect, key)
        url = url.rstrip("/")
        if url.endswith("/v1"):
            url = url[:-3]
        if dialect in ("whisper-cpp", "decide"):      # they have no model list: answering at all is the test
            t0 = time.monotonic()
            path, bad = ("/", 500) if dialect == "whisper-cpp" else ("/healthz", 400)
            try:
                async with self.session.get(url + path, headers={"Authorization": f"Bearer {key}"} if key else {},
                                            timeout=aiohttp.ClientTimeout(total=10, sock_connect=5)) as r:
                    await r.read()
                    ms = int((time.monotonic() - t0) * 1000)
                    return ({"ok": True, "ms": ms, "models": []} if r.status < bad
                            else {"ok": False, "status": r.status, "ms": ms, "error": f"HTTP {r.status}"})
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                return {"ok": False, "error": f"{type(e).__name__}: {e}".rstrip(": ")}
        headers = {}
        if login_of:
            try:
                headers.update(await self.chatgpt.headers(login_of))
            except LoginError as e:
                return {"ok": False, "error": str(e)}
            models_url = url + "/models?client_version=1.0.0"   # older versions are shown fewer models
        else:
            models_url = url + "/v1/models"
        if key:
            if dialect == "anthropic":
                headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
            else:
                headers["Authorization"] = f"Bearer {key}"
        elif dialect == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
        t0 = time.monotonic()
        try:
            async with self.session.get(models_url, headers=headers,
                                        timeout=aiohttp.ClientTimeout(total=10, sock_connect=5)) as r:
                text = await r.text()
                ms = int((time.monotonic() - t0) * 1000)
                if r.status >= 400:
                    return {"ok": False, "status": r.status, "ms": ms,
                            "error": _upstream_message(text) or f"HTTP {r.status}"}
                try:
                    data = json.loads(text)
                except ValueError:
                    return {"ok": False, "ms": ms, "error": "answered, but not with JSON: is this the API's base URL?"}
                items = (data.get("data") or data.get("models")) if isinstance(data, dict) else data
                ids = [i for m in items or [] if isinstance(m, dict)
                       for i in [m.get("id") or m.get("slug") or m.get("name")] if i]
                return {"ok": True, "ms": ms, "models": ids[:200]}
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}".rstrip(": ")}

    async def test_harness(self, dialect: str, token: str | None = None) -> dict:
        """An agent CLI: is it installed and signed in here, and which models can it use."""
        t0 = time.monotonic()
        self.harness.forget(dialect)
        s = await self.harness.get(dialect)
        ms = int((time.monotonic() - t0) * 1000)
        if s.get("problem"):
            return {"ok": False, "ms": ms, "error": s["problem"]}
        if not s["installed"]:
            return {"ok": False, "ms": ms, "error": f"{dialect} is not installed on this host (or not on llmanifold's PATH)"}
        if s["logged_in"] is False and not (token and dialect == "claude-code"):
            how = {"claude-code": "claude auth login (or a claude setup-token token as the key)",
                   "codex-cli": "codex login"}.get(dialect, "its own login")
            return {"ok": False, "ms": ms, "version": s["version"],
                    "error": f"{dialect} {s['version'] or ''} is installed but not signed in: run {how} "
                             "as the user llmanifold runs as"}
        return {"ok": True, "ms": ms, "version": s["version"], "models": await H.models(dialect)}

    # ---------------------------------------------------------------- health + busy probes
    async def probe(self, st: EndpointState) -> None:
        ep = st.cfg
        if H.is_harness(ep.dialect):
            await self._probe_harness(st)
            return
        if ep.login:
            # signed-in endpoints have no cheap health check; their sign-in is the health
            s = self.chatgpt.status(ep.account)
            if s["signed_in"] and not s.get("last_error"):
                if not st.healthy or st.last_error:
                    st.mark_ok()
                    st.last_error = None
            else:
                st.healthy = False
                st.last_error = s.get("last_error") or "not signed in to ChatGPT: sign in from the admin site"
            return
        if ep.probe == "none":
            return
        path = {"models": "/v1/models", "strata": "/status", "llamacpp": "/slots"}[ep.probe]
        if ep.dialect == "whisper-cpp":
            path = "/"          # it lists no models; its front page says it is up
        elif ep.dialect == "decide":
            path = "/healthz"
        headers = dict(ep.headers)
        key = ep.api_key()
        if key:
            headers["x-api-key" if ep.dialect == "anthropic" else "Authorization"] = \
                key if ep.dialect == "anthropic" else f"Bearer {key}"
        if ep.dialect == "anthropic":
            headers.setdefault("anthropic-version", "2023-06-01")
        st.last_check = time.time()
        try:
            async with self.session.get(ep.url + path, headers=headers,
                                        timeout=aiohttp.ClientTimeout(total=5)) as r:
                if r.status >= 500:
                    st.mark_failure(f"probe HTTP {r.status}")
                    return
                busy = 0
                if ep.probe in ("strata", "llamacpp"):
                    try:
                        j = await r.json(content_type=None)
                    except ValueError:
                        j = None
                    if ep.probe == "strata" and isinstance(j, dict):
                        busy = (1 if j.get("busy") else 0) + int(j.get("queued") or 0)
                    elif ep.probe == "llamacpp" and isinstance(j, list):
                        busy = sum(1 for s in j if s.get("is_processing"))
                st.probe_busy, st.probe_at = busy, time.monotonic()
                st.mark_ok()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            st.mark_failure(f"probe: {type(e).__name__}: {e}".strip(": "))
        self.router.wake()

    async def _probe_harness(self, st: EndpointState) -> None:
        """An agent CLI is healthy when it is installed and not known to be signed out."""
        ep = st.cfg
        s = await self.harness.get(ep.dialect)
        token = ep.dialect == "claude-code" and bool(ep.api_key())
        problem = (s["problem"] if s.get("problem")
                   else f"{ep.dialect}: the CLI is not installed on this host" if not s["installed"]
                   else f"{ep.dialect}: not signed in on this host" if s["logged_in"] is False and not token
                   else None)
        if problem:
            st.healthy = False
            st.last_error = problem
        elif not st.healthy or st.last_error:
            st.mark_ok()
            st.last_error = None
        self.router.wake()

    async def _probe_loop(self) -> None:
        last_health: dict[str, float] = {}
        while True:
            try:
                now = time.monotonic()
                jobs = []
                for st in list(self.router.states.values()):
                    if st.cfg.probe == "none" and not st.cfg.login and not H.is_harness(st.cfg.dialect):
                        continue
                    busy_probe = st.cfg.probe in ("strata", "llamacpp")
                    due = (now - last_health.get(st.name, 0)) >= self.cfg.health_interval
                    if busy_probe or due or not st.healthy:
                        last_health[st.name] = now
                        jobs.append(self.probe(st))
                if jobs:
                    await asyncio.gather(*jobs, return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("probe loop")
            await asyncio.sleep(2.0)

    async def balance(self, st: EndpointState) -> None:
        """What is left to spend, for APIs that report it: prepaid credit (DeepSeek: GET /user/balance)
        or the share of a ChatGPT plan's allowance already used."""
        ep = st.cfg
        if ep.login == "chatgpt" and "/backend-api/" in ep.url:
            st.balance = None
            await self._chatgpt_quota(st)
            return
        if H.is_harness(ep.dialect):     # a CLI reports its plan's allowance with each reply: keep it
            st.balance = None
            return
        st.quota = None
        key = ep.api_key()
        if not (ep.is_deepseek and key):
            st.balance = None
            return
        scheme, _, rest = ep.url.partition("://")
        url = f"{scheme}://{rest.split('/', 1)[0]}/user/balance"
        try:
            async with self.session.get(url, headers={"Authorization": f"Bearer {key}", **ep.headers},
                                        timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    return
                infos = (await r.json(content_type=None)).get("balance_infos") or []
            st.balance = [{"amount": str(i.get("total_balance")), "currency": str(i.get("currency") or "")}
                          for i in infos if i.get("total_balance") is not None]
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, AttributeError):
            pass     # keep the last figure

    async def _chatgpt_quota(self, st: EndpointState) -> None:
        """How much of the ChatGPT plan's Codex allowance is used, per rate-limit window."""
        ep = st.cfg
        url = ep.url.split("/backend-api/", 1)[0] + "/backend-api/wham/usage"
        try:
            headers = await self.chatgpt.headers(ep.account)
            async with self.session.get(url, headers={**headers, "originator": "llmanifold", **ep.headers},
                                        timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    return
                limit = (await r.json(content_type=None)).get("rate_limit") or {}
            st.quota = [{"used_percent": w.get("used_percent"), "window_seconds": w.get("limit_window_seconds"),
                         "reset_at": w.get("reset_at")}
                        for w in (limit.get("primary_window"), limit.get("secondary_window"))
                        if isinstance(w, dict) and w.get("used_percent") is not None]
            st.quota_at = time.time()
        except LoginError:
            st.quota = None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, AttributeError):
            pass     # keep the last figure

    async def _balance_once(self) -> None:
        """Check each account once: endpoints sharing a provider share its balance and quota."""
        by_account: dict[str, list[EndpointState]] = {}
        for st in list(self.router.states.values()):
            by_account.setdefault(st.cfg.account, []).append(st)
        firsts = [group[0] for group in by_account.values()]
        await asyncio.gather(*(self.balance(st) for st in firsts), return_exceptions=True)
        for group in by_account.values():
            for st in group[1:]:
                st.balance, st.quota, st.quota_at = group[0].balance, group[0].quota, group[0].quota_at

    async def _balance_loop(self) -> None:
        while True:
            try:
                await self._balance_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("balance loop")
            await asyncio.sleep(BALANCE_INTERVAL)

    async def _prune_loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.store.prune, self.cfg.history_days)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("prune")
            await asyncio.sleep(3600)

    # ---------------------------------------------------------------- auth
    def effective_auth(self, model: Model) -> str:
        return self.store.auth_override(model.name) or model.auth

    @staticmethod
    def client_token(request: web.Request) -> str | None:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return request.headers.get("x-api-key")

    # ---------------------------------------------------------------- listing
    def models_listing(self) -> dict:
        data = []
        for m in self.cfg.models.values():
            for name in [m.name, *m.aliases]:
                entry = {"id": name, "object": "model", "type": "model", "created": int(self.started),
                         "owned_by": "llmanifold", "display_name": name,
                         "auth": self.effective_auth(m)}
                if name != m.name:
                    entry["alias_of"] = m.name
                if m.context:
                    entry.update({"context_length": m.context, "max_model_len": m.context,
                                  "meta": {"n_ctx": m.context}})
                if m.input_modalities:
                    entry["architecture"] = {"input_modalities": list(m.input_modalities),
                                             "output_modalities": ["text"]}
                data.append(entry)
        return {"object": "list", "data": data, "has_more": False}

    # ---------------------------------------------------------------- main entry
    async def handle(self, request: web.Request, dialect: str) -> web.StreamResponse:
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
        except ValueError as e:
            return web.json_response(D.error_body(dialect, f"invalid JSON body: {e}", "invalid_request_error"),
                                     status=400)
        requested = body.get("model") or ""
        got = self._admit(request, requested, dialect)
        if isinstance(got, web.Response):
            return got
        model, tok, authed = got
        stream = bool(body.get("stream"))
        so = body.get("stream_options") or {}
        ctx = Ctx(rid=uuid.uuid4().hex[:12], model=model, requested=requested, dialect=dialect, stream=stream,
                  background=self._background(request, tok), authed=authed, client=self._client(request, tok),
                  body=body, key=conversation_key(body, dialect) if model.affinity else None,
                  include_usage=bool(so.get("include_usage")))
        responder = Responder(request, dialect, stream, self.cfg.keepalive_after)
        responder.start_keepalive()
        return await self._serve(ctx, responder)

    async def handle_audio(self, request: web.Request, kind: str) -> web.StreamResponse:
        """A transcription, translation, speech or live-session request: routed like a chat, relayed as is."""
        try:
            job = await A.read_job(request, kind, drop=("endpoint",) if request.get(ADMIN_TEST) is not None else ())
        except A.BadRequest as e:
            return web.json_response(D.error_body("openai", str(e), "invalid_request_error"), status=400)
        if kind == "realtime" and not web.WebSocketResponse().can_prepare(request).ok:
            return web.json_response(D.error_body("openai", "/v1/realtime is a WebSocket: connect with ws:// "
                                                  "or wss://", "invalid_request_error"), status=426)
        # an unknown name is an error here: a chat default would only answer that it cannot do audio
        got = self._admit(request, job.model, "openai", use_default=not job.model,
                          token=A.client_key(request) if kind == "realtime" else None)
        if isinstance(got, web.Response):
            return got
        model, tok, authed = got
        ctx = Ctx(rid=uuid.uuid4().hex[:12], model=model, requested=job.model or model.name, dialect="openai",
                  stream=False, background=self._background(request, tok), authed=authed,
                  client=self._client(request, tok), body=job.summary(), key=None, include_usage=False,
                  kind=kind, job=job)
        # no keepalive: these replies are not JSON or SSE, so padding would corrupt them
        return await self._serve(ctx, Responder(request, "openai", False, 0))

    async def handle_decision(self, request: web.Request) -> web.StreamResponse:
        """Typed questions about some input: answered by the flow's decision engine or any model it has,
        and asked again of the flow's fallbacks where the answer is less sure than `min_confidence`."""
        try:
            job = Q.read(await request.json())
        except Q.BadRequest as e:
            return web.json_response(D.error_body("openai", str(e), "invalid_request_error"), status=400)
        except ValueError as e:
            return web.json_response(D.error_body("openai", f"invalid JSON body: {e}", "invalid_request_error"),
                                     status=400)
        got = self._admit(request, job.model, "openai", use_default=not job.model)
        if isinstance(got, web.Response):
            return got
        model, tok, authed = got
        ctx = Ctx(rid=uuid.uuid4().hex[:12], model=model, requested=job.model or model.name, dialect="openai",
                  stream=False, background=self._background(request, tok), authed=authed,
                  client=self._client(request, tok), body=job.summary(), key=None, include_usage=False,
                  kind=job.kind, job=job)
        responder = Responder(request, "openai", False, self.cfg.keepalive_after)
        responder.start_keepalive()
        return await self._serve(ctx, responder)

    def _admit(self, request: web.Request, requested: str, dialect: str, *, use_default: bool = True,
               token: str | None = None):
        """The flow a request asks for, if it may use it: (flow, token, authed). Otherwise the error reply."""
        test = request.get(ADMIN_TEST)
        if test is not None:
            # sent from the admin site, by someone allowed to change everything: no token needed, and
            # it may name one endpoint to try on its own, as a flow of just that endpoint
            name = test.get("endpoint")
            if name and name not in self.cfg.endpoints:
                return web.json_response(D.error_body(dialect, f"unknown endpoint {name!r}", "not_found_error"),
                                         status=404)
            model = Model(name=name, pool=[name], affinity=False) if name else \
                self.cfg.resolve(requested, use_default=use_default)
            if model is None:
                return web.json_response(D.error_body(dialect, f"unknown model {requested!r}", "not_found_error"),
                                         status=404)
            return model, None, True
        model = self.cfg.resolve(requested, use_default=use_default)
        if model is None:
            return web.json_response(D.error_body(dialect, f"unknown model {requested!r}; GET /v1/models lists them",
                                                  "not_found_error"), status=404)
        tok = self.store.lookup_token(token or self.client_token(request))
        authed = bool(tok) and ("*" in tok["models"] or model.name in tok["models"]
                                or requested in tok["models"])
        if self.effective_auth(model) == "token" and not authed:
            self.counters["unauthorized"] += 1
            return web.json_response(D.error_body(dialect, f"model {requested!r} needs a valid token",
                                                  "authentication_error"), status=401)
        if tok:
            asyncio.get_running_loop().run_in_executor(None, self.store.touch_token, tok["id"])
        return model, tok, authed

    def _background(self, request: web.Request, tok: dict | None) -> bool:
        prio = request.headers.get(self.cfg.priority_header, "").lower()
        return (bool(tok) and tok["background"]) or prio == "background"

    @staticmethod
    def _client(request: web.Request, tok: dict | None) -> str:
        if request.get(ADMIN_TEST) is not None:
            return "admin test"
        return tok["label"] if tok else (request.headers.get("X-Forwarded-For") or request.remote or "?")

    async def _serve(self, ctx: Ctx, responder: Responder) -> web.StreamResponse:
        self.counters["requests"] += 1
        outcome = None
        served: EndpointState | None = None
        try:
            outcome, served = await self._route(ctx, responder)
            if not outcome.ok and not outcome.committed and outcome.trigger != "client":
                status = outcome.status if outcome.status and outcome.trigger == "4xx" else \
                    {"queue": 503, "timeout": 504, "slow": 504}.get(outcome.trigger or "", 502)
                msg = outcome.error or "no endpoint could serve the request"
                if outcome.trigger == "4xx":
                    msg = _upstream_message(msg)
                await responder.send_error(status, f"llmanifold: {msg}" if outcome.trigger != "4xx" else msg,
                                           "invalid_request_error" if outcome.trigger == "4xx" else "api_error")
        except CLIENT_GONE:
            outcome = outcome or Outcome(False, "client", committed=True)
        finally:
            await responder._stop_keepalive()
            self._finish(ctx, outcome, served)
        return responder.result()

    def _able(self, model: Model, kind: str) -> Model:
        """The flow, narrowed to its endpoints that can do this kind of request: one flow can pool an
        engine that hears with one that speaks, and each request goes where it can be done.
        Unchanged when none of them can: the attempt then says why."""
        def can(name: str) -> bool:
            return name in self.cfg.endpoints and A.supports(self.cfg.endpoints[name], kind)

        pool, fallback = [n for n in model.pool if can(n)], [n for n in model.fallback if can(n)]
        if not (pool or fallback) or (len(pool), len(fallback)) == (len(model.pool), len(model.fallback)):
            return model
        return replace(model, pool=pool, fallback=fallback)

    async def _route(self, ctx: Ctx, responder: Responder) -> tuple[Outcome, EndpointState | None]:
        out, served = await self._walk(ctx, responder)
        job = ctx.job
        if out.ok or out.committed or out.trigger == "client" or not (isinstance(job, Q.Job) and job.complete):
            return out, served
        # every question has an answer, only not one as sure as the flow asks for, and there is nobody
        # left to ask: the client is better served by the answers, marked as unsure, than by an error
        await responder.send_json(200, job.reply(ctx.requested, ctx.model.min_confidence), job.endpoint)
        return (Outcome(True, status=200, tokens_in=job.tokens_in, tokens_out=job.tokens_out, ttft=out.ttft,
                        committed=True), self.router.states.get(job.endpoint))

    async def _walk(self, ctx: Ctx, responder: Responder) -> tuple[Outcome, EndpointState | None]:
        """Try the flow's endpoints in turn until one answers."""
        model = self._able(ctx.model, ctx.kind)

        def falls(trigger: str | None) -> bool:      # setting min_confidence is what asks for "unsure"
            return trigger == "unsure" or trigger in model.fallback_on

        min_ctx = None
        est = estimate_tokens(ctx.body)
        if model.context:
            min_ctx = est + int(ctx.body.get("max_tokens") or 0) if est > 2048 else None
        last = Outcome(False, "queue", error="no endpoint available")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + model.queue_timeout
        desc = f"{A.DOING[ctx.kind] if ctx.job else 'streaming to' if ctx.stream else 'answering'} {ctx.client}"
        # paid endpoints are only for callers allowed to spend money
        def may_use(ep) -> bool:
            return not (ep.metered and not ctx.authed and not model.allow_metered_unauthenticated)

        def overflow_at(n: str) -> int | None:     # the flow's own setting, else the endpoint's
            v = model.limit(n, "overflow_at")
            return v if v is not None else self.cfg.endpoints[n].overflow_at

        overflow = [(n, overflow_at(n)) for n in model.fallback
                    if n in self.cfg.endpoints and overflow_at(n) and may_use(self.cfg.endpoints[n])]
        tried: set[str] = set()
        # 1. the pool (or, when the queue backs up, an overflow fallback)
        tried_pool = 0
        pool_failed = False
        overflowed = False
        while model.pool and tried_pool < max(1, len(model.pool)):
            tried_pool += 1
            t_q = time.monotonic()
            st = await self.router.acquire(model, key=ctx.key, background=ctx.background,
                                           timeout=max(0.0, deadline - loop.time()),
                                           rid=ctx.rid, desc=desc, min_context=min_ctx, overflow=overflow)
            ctx.queued += time.monotonic() - t_q
            if st is None:
                if self.router.pool_available(model, min_ctx):
                    trig = "queue"
                elif min_ctx and self.router.pool_available(model, None):
                    trig = "context"        # healthy, but none of the pool holds a prompt this size
                else:
                    trig = "connect"
                last = Outcome(False, trig, error={"queue": "all pool endpoints stayed busy",
                                                   "connect": "no healthy pool endpoint",
                                                   "context": "prompt is larger than the pool's context"}[trig])
                ctx.attempts.append({"endpoint": "pool", "trigger": trig})
                break
            if st.name not in model.pool:
                # overflow: the queue backed up, so a fallback endpoint takes this request
                tried.add(st.name)
                overflowed = True
                self.counters["fallbacks"] += 1
                ctx.attempts.append({"endpoint": "pool", "trigger": "overflow"})
                last = await self._attempt(ctx, st, responder)
                ctx.attempts.append({"endpoint": st.name, "ok": last.ok, "trigger": last.trigger,
                                     "status": last.status, "fallback": True})
                if last.ok or last.committed or last.trigger == "client":
                    return last, st
                break
            last = await self._attempt(ctx, st, responder)
            ctx.attempts.append({"endpoint": st.name, "ok": last.ok, "trigger": last.trigger,
                                 "status": last.status})
            if last.ok or last.committed or last.trigger == "client":
                return last, st
            pool_failed = True
            if last.trigger != "connect":
                break       # other pool members would most likely fail the same way
        # 2. fallbacks (also when nothing in the pool can do this kind of request at all)
        if model.fallback and (falls(last.trigger) or (ctx.model.pool and not model.pool)):
            for name in model.fallback:
                ep = self.cfg.endpoints.get(name)
                if ep is None or name in tried:
                    continue
                if not may_use(ep):
                    ctx.attempts.append({"endpoint": name, "skipped": "metered endpoint needs a token"})
                    continue
                st = await self.router.try_endpoint(name, background=ctx.background, rid=ctx.rid, desc=desc,
                                                    flow=model)
                if st is None:
                    ctx.attempts.append({"endpoint": name, "skipped": "busy or unhealthy"})
                    continue
                self.counters["fallbacks"] += 1
                out = await self._attempt(ctx, st, responder)
                ctx.attempts.append({"endpoint": name, "ok": out.ok, "trigger": out.trigger,
                                     "status": out.status, "fallback": True})
                if out.ok or out.committed or out.trigger == "client":
                    return out, st
                last = out
                if not falls(out.trigger):
                    break
        # 3. the request overflowed to a fallback before getting its turn at the pool, and nothing
        #    outside the pool could answer: go back and wait for a lane rather than give up
        if (overflowed and not pool_failed and last.trigger not in ("4xx", "context", "unsure")
                and self.router.pool_available(model, min_ctx)):
            t_q = time.monotonic()
            st = await self.router.acquire(model, key=ctx.key, background=ctx.background,
                                           timeout=model.queue_timeout, rid=ctx.rid, desc=desc,
                                           min_context=min_ctx)
            ctx.queued += time.monotonic() - t_q
            if st is None:
                ctx.attempts.append({"endpoint": "pool", "trigger": "queue", "retry": True})
                return last, None
            out = await self._attempt(ctx, st, responder)
            ctx.attempts.append({"endpoint": st.name, "ok": out.ok, "trigger": out.trigger,
                                 "status": out.status, "retry": True})
            if out.ok or out.committed or out.trigger == "client":
                return out, st
            last = out
        return last, None

    async def _attempt(self, ctx: Ctx, st: EndpointState, responder: Responder) -> Outcome:
        try:
            return await self._dispatch(ctx, st, responder)
        finally:
            await self.router.release(st, ctx.background, ctx.rid)

    async def _dispatch(self, ctx: Ctx, st: EndpointState, responder: Responder) -> Outcome:
        ep = st.cfg
        if ep.chain is not None and ctx.kind != Q.KIND:
            return await self._attempt_chain(ctx, st, responder)
        if not A.supports(ep, ctx.kind):
            return Outcome(False, "4xx", 400, f"model {ctx.requested!r} cannot do {ctx.kind}: its endpoint "
                                              f"{st.name} speaks {ep.dialect}, which has no API for it")
        if ctx.kind == Q.KIND:
            return await self._attempt_decision(ctx, st, responder)
        if ctx.job is not None:
            if ctx.kind == "realtime":
                return await self._attempt_realtime(ctx, st, responder)
            return await self._attempt_audio(ctx, st, responder)
        if H.is_harness(ep.dialect):
            return await self._attempt_harness(ctx, st, responder)
        up = D.translate_request(ctx.body, ctx.dialect, ep.dialect)
        up["model"] = ep.model or ctx.model.name
        if ep.reasoning_effort and ep.dialect != "anthropic":
            # the endpoint's default thinking level, unless the client asked for one
            if ep.dialect == "responses":
                up.setdefault("reasoning", {}).setdefault("effort", ep.reasoning_effort)
            else:
                up.setdefault("reasoning_effort", ep.reasoning_effort)
        if ep.service_tier and ep.dialect != "anthropic":
            up["service_tier"] = ep.service_tier
        if ep.dialect == "responses":
            return await self._attempt_responses(ctx, st, responder, up)
        # always stream from upstream, even for clients that didn't ask: only a stream shows when the
        # first token arrives, so a stalled provider can be abandoned (and fallen back from) quickly
        up["stream"] = True
        if ep.dialect == "openai" and ep.stream_usage:
            # always ask the engine for token counts; stripped again for clients that didn't ask
            up["stream_options"] = {**(up.get("stream_options") or {}), "include_usage": True}
        path = "/v1/chat/completions" if ep.dialect == "openai" else "/v1/messages"
        headers = {"Content-Type": "application/json"}
        key = ep.api_key()
        if ep.dialect == "openai":
            if key:
                headers["Authorization"] = f"Bearer {key}"
        else:
            if key:
                headers["x-api-key"] = key
            headers["anthropic-version"] = responder.request.headers.get("anthropic-version", "2023-06-01")
            beta = responder.request.headers.get("anthropic-beta")
            if beta and ctx.dialect == "anthropic":
                headers["anthropic-beta"] = beta
        headers.update(ep.headers)
        want = S.wanted(up) if ep.dialect == "openai" and ep.emulates_json_schema else None
        if want is not None:
            return await self._attempt_schema(ctx, st, responder, ep.url + path, up, headers, want)
        return await self._call(ctx, st, responder, ep.url + path, up, headers)

    # ---------------------------------------------------------------- decisions
    async def _attempt_decision(self, ctx: Ctx, st: EndpointState, responder: Responder) -> Outcome:
        """Put the questions still open to one endpoint, in the best way it has of answering them."""
        ep, job, t0 = st.cfg, ctx.job, time.monotonic()
        need = ctx.model.min_confidence
        asked = job.open(need)
        got: tuple[dict, tuple[int, int]] | Outcome | None = None
        if ep.dialect in Q.ENGINES:
            reply = await self._post(ctx, st, Q.PATHS[ep.dialect],
                                     Q.engine_request(ep, job, asked, ep.model or ctx.model.name))
            if isinstance(reply, Outcome):
                return reply
            self._spent(ctx, st)
            try:
                got = Q.engine_answers(asked, reply), A.usage(reply)
            except Q.BadReply as e:
                return Outcome(False, "empty", 200, f"{st.name}: {e}")
            self._decided(st, got[1], t0)
        elif ep.dialect == "openai" and st.no_odds is not ep and Q.lettered(asked):
            got = await self._decide_by_odds(ctx, st, asked, t0)
        if got is None:
            got = await self._decide_in_words(ctx, st, responder, asked)
        if isinstance(got, Outcome):
            return got
        job.take(got[0], st.name, got[1])
        ttft = time.monotonic() - t0
        unsure = job.open(need)
        if unsure:
            return Outcome(False, "unsure", 200, ttft=ttft,
                           error=f"{st.name} was not sure enough of {', '.join(q.name for q in unsure)}")
        await responder.send_json(200, job.reply(ctx.requested, need), st.name)
        return Outcome(True, status=200, tokens_in=job.tokens_in, tokens_out=job.tokens_out, ttft=ttft, committed=True)

    async def _decide_by_odds(self, ctx: Ctx, st: EndpointState, asked: list[Q.Question],
                              t0: float) -> tuple[dict, tuple[int, int]] | Outcome | None:
        """Read the odds of each option from an ordinary engine's next token. None: ask it in words instead.
        One question after another, since the request holds one lane."""
        ep = st.cfg
        answers, tin, tout = {}, 0, 0
        for q in asked:
            reply = await self._post(ctx, st, "/v1/chat/completions",
                                     Q.letter_request(ctx.job, q, ep.model or ctx.model.name))
            if isinstance(reply, Outcome):
                if reply.trigger != "4xx" or reply.status in (401, 403, 404):
                    return reply
                st.no_odds = ep         # some APIs refuse the logprobs setting for some models: don't ask again
                return None
            self._spent(ctx, st)
            a = Q.read_letters(q, reply)
            if a is None:
                if not Q.has_odds(reply):       # it ignores the setting: asking again would only cost twice
                    st.no_odds = ep
                return None
            answers[q.name] = a
            used = A.usage(reply)
            tin, tout = tin + used[0], tout + used[1]
        self._decided(st, (tin, tout), t0)
        return answers, (tin, tout)

    async def _decide_in_words(self, ctx: Ctx, st: EndpointState, responder: Responder,
                               asked: list[Q.Question]) -> tuple[dict, tuple[int, int]] | Outcome:
        """Ask a model that gives no odds: an ordinary chat on the lane this request already holds."""
        body = Q.text_request(ctx.job, asked, ctx.model.name)
        cap = Capture(responder.request)
        out = await self._dispatch(replace(ctx, kind="chat", job=None, body=body), st, cap)
        if not out.ok:
            return replace(out, committed=False)
        self._spent(ctx, st)
        try:
            return Q.read_text(asked, C.reply_text(cap.json or {})), (out.tokens_in, out.tokens_out)
        except Q.BadReply as e:
            return Outcome(False, "schema", 200, f"{st.name}: {e}")

    @staticmethod
    def _spent(ctx: Ctx, st: EndpointState) -> None:
        if st.cfg.metered and st.name not in ctx.paid:
            ctx.paid.append(st.name)

    def _decided(self, st: EndpointState, tokens: tuple[int, int], t0: float) -> None:
        st.mark_ok()
        st.served()
        st.observe(*tokens, None, time.monotonic() - t0)

    async def _post(self, ctx: Ctx, st: EndpointState, path: str, body: dict) -> dict | Outcome:
        """Send JSON to an endpoint and read a whole JSON reply, within the flow's first-token time."""
        ep = st.cfg
        wait = (ctx.model.limit(ep.name, "first_token_timeout") or ep.first_token_timeout
                or ctx.model.first_token_timeout)
        try:
            async with self.session.post(ep.url + path, json=body, headers=A._headers(ep),
                                         timeout=aiohttp.ClientTimeout(total=wait, sock_connect=ep.connect_timeout)) as r:
                text = await r.text(errors="replace")
                if r.status >= 400:
                    trig = classify(r.status, text)
                    if trig == "5xx":
                        st.mark_failure(f"HTTP {r.status}")
                    return Outcome(False, trig, r.status, text[:2000])
                try:
                    obj = json.loads(text)
                except (ValueError, RecursionError):
                    obj = None
                return obj if isinstance(obj, dict) else Outcome(False, "empty", 200, f"{st.name} did not answer in JSON")
        except UPSTREAM_DOWN as e:
            st.mark_failure(f"{type(e).__name__}: {e}", immediate=True)
            return Outcome(False, "connect", error=f"{st.name}: {type(e).__name__}")
        except aiohttp.ServerTimeoutError:
            return Outcome(False, "timeout", error="upstream timed out")
        except asyncio.TimeoutError:
            st.mark_slow("no answer before first_token_timeout")
            return Outcome(False, "slow", error="no answer before first_token_timeout")
        except aiohttp.ClientPayloadError as e:
            return Outcome(False, "5xx", error=str(e))

    async def _attempt_audio(self, ctx: Ctx, st: EndpointState, responder: Responder) -> Outcome:
        """Send a transcription or speech request to one endpoint and relay its reply untouched."""
        ep = st.cfg
        t0 = time.monotonic()
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=ep.connect_timeout, sock_read=ep.timeout)
        started = False
        try:
            async with self.session.post(timeout=timeout,
                                         **A.request_for(ctx.job, ep, ep.model or ctx.model.name)) as up:
                if up.status >= 400:
                    text = await up.text(errors="replace")
                    trig = classify(up.status, text)
                    if trig == "5xx":
                        st.mark_failure(f"HTTP {up.status}")
                    return Outcome(False, trig, up.status, text[:2000])
                ctype = up.headers.get("Content-Type", "application/octet-stream")
                tin = tout = 0
                if A.is_document(ctype):
                    body, ctype = A.tidy(ep, await up.read(), ctype)
                    ttft = time.monotonic() - t0
                    tin, tout = A.document_usage(body, ctype)
                    started = True
                    await responder.send_bytes(200, body, ctype, st.name)
                else:
                    ttft = None
                    async for chunk in up.content.iter_any():
                        if not started:
                            ttft = time.monotonic() - t0
                            await responder.start_raw(ctype, st.name)
                            started = True
                        await responder.write(chunk)
                    if not started:
                        return Outcome(False, "empty", 200, "the endpoint sent no audio")
                    await responder.end()
                st.mark_ok()
                st.served()
                st.observe(tin, tout, time.monotonic() - t0 - (ttft or 0), ttft)
                return Outcome(True, status=200, tokens_in=tin, tokens_out=tout, ttft=ttft, committed=True)
        except CLIENT_GONE:
            return Outcome(False, "client", committed=True, error="client disconnected")
        except asyncio.TimeoutError:
            if started:
                responder.abort()
            return Outcome(False, "timeout", committed=started, error="upstream timed out")
        except UPSTREAM_DOWN as e:
            st.mark_failure(f"{type(e).__name__}: {e}", immediate=not started)
            if started:
                responder.abort()
            return Outcome(False, "connect", committed=started, error=f"{st.name}: {type(e).__name__}")
        except aiohttp.ClientPayloadError as e:
            if started:
                responder.abort()
            return Outcome(False, "5xx", committed=started, error=str(e))

    async def _attempt_realtime(self, ctx: Ctx, st: EndpointState, responder: Responder) -> Outcome:
        """Open a live session on one endpoint, then carry messages both ways until either side ends it.
        The endpoint's lane stays taken for as long as the session lasts."""
        ep = st.cfg
        request = responder.request
        t0 = time.monotonic()
        offered = A.protocols(request)
        try:
            up = await self.session.ws_connect(
                protocols=offered, max_msg_size=A.WS_MAX_MESSAGE, autoping=True,
                **A.socket_for(ctx.job, ep, ep.model or ctx.model.name))
        except aiohttp.WSServerHandshakeError as e:
            trig = classify(e.status, e.message or "")
            if trig == "5xx":
                st.mark_failure(f"HTTP {e.status}")
            return Outcome(False, trig, e.status, f"{st.name} refused the live session: {e.message or e.status}")
        except UPSTREAM_DOWN as e:
            st.mark_failure(f"{type(e).__name__}: {e}", immediate=True)
            return Outcome(False, "connect", error=f"{st.name}: {type(e).__name__}")
        except asyncio.TimeoutError:
            return Outcome(False, "timeout", error="upstream timed out")
        seen = {"in": 0, "out": 0, "first": None}
        try:
            # answer with the subprotocol the endpoint chose. If it chose none, still name one the client
            # offered: a browser drops a connection that asked for subprotocols and was given none
            chosen = up.protocol or (offered[0] if offered else None)
            down = web.WebSocketResponse(protocols=[chosen] if chosen else (),
                                         max_msg_size=A.WS_MAX_MESSAGE, heartbeat=30.0)
            down.headers["X-LLManifold-Endpoint"] = st.name
            await down.prepare(request)
            responder.resp, responder.endpoint = down, st.name
            self.live.add(down)
            st.mark_ok()

            async def pump(src, dst, from_endpoint: bool) -> None:
                async for msg in src:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        if from_endpoint:
                            if seen["first"] is None:
                                seen["first"] = time.monotonic() - t0
                            tin, tout = A.event_usage(msg.data)
                            seen["in"] += tin
                            seen["out"] += tout
                        await dst.send_str(msg.data)
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        await dst.send_bytes(msg.data)
                    else:
                        break

            tasks = [asyncio.create_task(pump(down, up, False)), asyncio.create_task(pump(up, down, True))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            except asyncio.CancelledError:
                pass        # the client's connection went away: the session is over, as with any other ending
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                with contextlib.suppress(Exception):
                    await down.close()
        finally:
            self.live.discard(responder.resp)
            with contextlib.suppress(Exception):
                await up.close()
        st.served()
        st.observe(seen["in"], seen["out"], None, seen["first"])   # a session idles: no tokens-per-second
        return Outcome(True, status=101, tokens_in=seen["in"], tokens_out=seen["out"], ttft=seen["first"],
                       committed=True)

    # ---------------------------------------------------------------- chains
    async def _step(self, ctx: Ctx, st: EndpointState, request: web.Request, flow: str, *, kind: str = "chat",
                    body: dict | None = None, job: A.Job | Q.Job | None = None,
                    direct: Responder | None = None) -> tuple[Outcome, Capture]:
        """Run one step of the chain `st` as a request of its own to `flow`: that flow's pool, fallbacks
        and limits apply, and it gets its own line in the history. With `direct` the step answers the
        chain's client itself, in the client's own dialect and streamed if it asked for that."""
        cap = Capture(request)
        model = self.cfg.resolve(flow)
        if model is None:       # the config changed under a running request
            return Outcome(False, "connect", error=f"flow {flow!r} is gone"), cap
        sub = Ctx(rid=uuid.uuid4().hex[:12], model=model, requested=flow, dialect="openai", stream=False,
                  background=ctx.background, authed=ctx.authed, client=f"{ctx.client} via {st.name}",
                  body=body if body is not None else job.summary(), key=None, include_usage=False,
                  kind=kind, job=job, depth=ctx.depth + 1)
        if direct is not None:
            sub.requested, sub.dialect, sub.stream = ctx.requested, ctx.dialect, ctx.stream
            sub.key, sub.include_usage = ctx.key, ctx.include_usage
        self.counters["requests"] += 1
        outcome = None
        served: EndpointState | None = None
        try:
            outcome, served = await self._route(sub, direct or cap)
        finally:
            self._finish(sub, outcome, served)
        if direct is None and outcome.ok and cap.status != 200:
            outcome = Outcome(False, "empty", error="the step sent no reply")
        return outcome, cap

    def _weighs(self, step) -> bool:
        """Whether a decide step's flow answers with probabilities: it has an engine made for that, or
        says how sure an answer must be. Other flows are asked for a label in a chat."""
        m = self.cfg.resolve(step.flow)
        return m is not None and len(step.routes) > 1 and (m.min_confidence is not None or any(
            self.cfg.endpoints[n].dialect in Q.ENGINES for n in [*m.pool, *m.fallback] if n in self.cfg.endpoints))

    async def _attempt_chain(self, ctx: Ctx, st: EndpointState, responder: Responder) -> Outcome:
        """Answer a request with the chain's steps: speech to text, a decision, chats, text to speech.
        Nothing reaches the client until the last step is done, so a step that fails leaves the
        request free to go to the flow's other endpoints."""
        ep, request, t0 = st.cfg, responder.request, time.monotonic()
        if ctx.depth >= C.MAX_DEPTH:
            return Outcome(False, "4xx", 400, "chains are nested too deep")
        if not ctx.authed:      # an open chain is no way round the token its steps' flows ask for
            for name in dict.fromkeys(f for s in ep.steps for f in s.flows()):
                m = self.cfg.resolve(name)
                if m is not None and self.effective_auth(m) == "token":
                    self.counters["unauthorized"] += 1
                    return Outcome(False, "4xx", 401, f"model {ctx.requested!r} needs a valid token: its chain "
                                                      f"{st.name} uses {name}, which does")
        if ctx.kind == "realtime":
            return Outcome(False, "4xx", 400, f"model {ctx.requested!r} cannot hold a live session: its endpoint "
                                              f"{st.name} is a chain, which answers one request at a time")
        steps = list(ep.steps)
        hear = steps.pop(0) if steps[0].verb == "transcribe" else None
        say = steps.pop() if steps and steps[-1].verb == "speak" else None
        used = [0, 0]
        last: dict | None = None        # the newest chat reply, as the chat flow gave it

        def failed(step, out: Outcome) -> Outcome:
            msg = _upstream_message(out.error) if out.error else (out.trigger or "failed")
            return Outcome(False, out.trigger or "5xx", out.status, f"{step.verb} step ({step.flow}): {msg}",
                           committed=out.committed)

        async def transcribe(upload: A.Upload, fields: list) -> str | Outcome:
            named = dict(fields)
            extra = [(k, str(v)) for k, v in hear.options.items() if k not in named]
            job = A.Job("transcription", model=hear.flow, fields=[*fields, *extra], upload=upload)
            out, cap = await self._step(ctx, st, request, hear.flow, kind="transcription", job=job)
            if not out.ok:
                return failed(hear, out)
            used[0] += out.tokens_in
            used[1] += out.tokens_out
            return C.transcript(bytes(cap.body), cap.content_type or "")

        async def chat(step, flow: str, body: dict) -> str | Outcome:
            nonlocal last
            out, cap = await self._step(ctx, st, request, flow, body={**body, "model": flow, "stream": False})
            if not out.ok or not isinstance(cap.json, dict):
                return failed(step, out if not out.ok else Outcome(False, "empty", error="no reply"))
            used[0] += out.tokens_in
            used[1] += out.tokens_out
            last = cap.json
            return C.reply_text(cap.json)

        async def think(body: dict, direct: bool = False) -> str | Outcome:
            """The decisions and chats between hearing and speaking. Each chat's reply is the next one's
            request; the first is given the conversation as the client sent it. With `direct`, a chain
            whose only chat needs nothing added lets that chat answer the client itself, so a chain
            that only picks a flow costs the client neither streaming nor anything else in the reply."""
            text = C.last_user_text(body["messages"])
            for n, step in enumerate(steps):
                flow, system = step.flow, step.options.get("system")
                if step.verb == "decide":
                    if self._weighs(step):
                        job = C.decide_job(step, text)
                        out, _ = await self._step(ctx, st, request, step.flow, kind=job.kind, job=job)
                        needed = self.cfg.resolve(step.flow)
                        a = job.answers["route"] if out.ok else None
                        label = a.pick if a and a.sure(needed.min_confidence if needed else None) else None
                    else:
                        out, cap = await self._step(ctx, st, request, step.flow, body=C.decide_request(step, text))
                        label = C.pick(step, C.reply_text(cap.json)) if out.ok and isinstance(cap.json, dict) else None
                    used[0] += out.tokens_in
                    used[1] += out.tokens_out
                    ctx.attempts.append({"endpoint": st.name, "decided": label or f"{step.default} (default)"})
                    flow, system = step.routes[label or step.default]["to"], None
                if direct and len(steps) == 1 and not system:
                    out, _ = await self._step(ctx, st, request, flow, body={**ctx.body, "model": flow},
                                              direct=responder)
                    return out if out.ok else failed(step, out)
                msgs = body["messages"] if n == 0 else [{"role": "user", "content": text}]
                if system:
                    msgs = [{"role": "system", "content": str(system)}, *msgs]
                got = await chat(step, flow, {**(body if n == 0 else {}), "messages": msgs})
                if isinstance(got, Outcome):
                    return got
                text = got
            return text

        async def speak(text: str, body: dict) -> Capture | Outcome:
            if not text.strip():
                return Outcome(False, "empty", error=f"speak step ({say.flow}): there was nothing to say")
            req = {**body, "input": text}
            for k, name in (("voice", "voice"), ("format", "response_format")):
                if say.options.get(k) and not req.get(name):
                    req[name] = str(say.options[k])
            job = A.Job("speech", model=say.flow, body=req)
            out, cap = await self._step(ctx, st, request, say.flow, kind="speech", job=job)
            return cap if out.ok else failed(say, out)

        def done() -> Outcome:
            st.mark_ok()
            st.served()
            st.observe(0, 0, None, None)        # the steps' own rows carry the tokens
            return Outcome(True, status=200, ttft=time.monotonic() - t0, committed=True)

        try:
            if ctx.kind in ("transcription", "translation"):
                if hear is None:
                    raise C.ChainError(f"model {ctx.requested!r} cannot transcribe: its chain {st.name} "
                                       "has no transcribe step")
                if not steps:       # nothing to add: the transcript goes back in the form the client asked for
                    job = A.Job(ctx.kind, model=hear.flow, upload=ctx.job.upload, fields=[
                        *ctx.job.fields, *[(k, str(v)) for k, v in hear.options.items() if k not in dict(ctx.job.fields)]])
                    out, cap = await self._step(ctx, st, request, hear.flow, kind=ctx.kind, job=job)
                    if not out.ok:
                        return failed(hear, out)
                    await responder.send_bytes(200, bytes(cap.body), cap.content_type or "application/json", st.name)
                    return done()
                heard = await transcribe(ctx.job.upload, [f for f in ctx.job.fields if f[0] != "response_format"])
                if isinstance(heard, Outcome):
                    return heard
                text = await think({"messages": [{"role": "user", "content": heard}]})
                if isinstance(text, Outcome):
                    return text
                if dict(ctx.job.fields).get("response_format") == "text":
                    await responder.send_bytes(200, (text + "\n").encode(), "text/plain; charset=utf-8", st.name)
                else:
                    await responder.send_json(200, {"text": text, "usage": {
                        "type": "tokens", "input_tokens": used[0], "output_tokens": used[1],
                        "total_tokens": used[0] + used[1]}}, st.name)
                return done()

            if ctx.kind == "speech":
                if say is None:
                    raise C.ChainError(f"model {ctx.requested!r} cannot speak: its chain {st.name} has no speak step")
                text = ctx.job.body["input"]
                if steps:
                    text = await think({"messages": [{"role": "user", "content": text}]})
                    if isinstance(text, Outcome):
                        return text
                cap = await speak(text, {k: v for k, v in ctx.job.body.items() if k != "model"})
                if isinstance(cap, Outcome):
                    return cap
                await responder.send_bytes(200, bytes(cap.body), cap.content_type or "application/octet-stream",
                                           st.name)
                return done()

            # a chat: speech in it is transcribed, the chats answer, and the answer is spoken if asked for
            body = D.translate_request(ctx.body, ctx.dialect, "openai")
            body["messages"] = [dict(m) if isinstance(m, dict) else m for m in body.get("messages") or []]
            wants_speech = say is not None and "audio" in (body.get("modalities") or [])
            as_sent = say is None       # nothing of the request is the chain's own to answer or to change
            if hear is not None:
                for msg, i, upload in C.audio_parts(body["messages"]):
                    heard = await transcribe(upload, [])
                    if isinstance(heard, Outcome):
                        return heard
                    msg["content"] = [*msg["content"][:i], {"type": "text", "text": heard}, *msg["content"][i + 1:]]
                    as_sent = False
            sound = body.pop("audio", None) or {}
            if say is not None:
                body.pop("modalities", None)        # the chain does the speaking, not the chat flow
            text = await think(body, direct=as_sent) if steps else C.last_user_text(body["messages"])
            if isinstance(text, Outcome):
                return done() if text.ok else text      # ok: that step has answered the client itself
            data = C.completion(text, ctx.requested, ctx.rid, (used[0], used[1]), last)
            if wants_speech:
                # the client's choice, else the step's, else a format every player knows
                fmt = sound.get("format") or say.options.get("format") or "wav"
                cap = await speak(text, {k: v for k, v in (("voice", sound.get("voice")),
                                                           ("response_format", fmt)) if v})
                if isinstance(cap, Outcome):
                    return cap
                C.attach_audio(data, bytes(cap.body), text, ctx.rid)
            await self._deliver(ctx, st, responder, data)
            return done()
        except C.ChainError as e:
            return Outcome(False, "4xx", 400, str(e))

    async def _attempt_harness(self, ctx: Ctx, st: EndpointState, responder: Responder) -> Outcome:
        """An agent CLI on this host (Claude Code, Codex, OpenCode): one headless run per request."""
        ep = st.cfg
        body = D.translate_request(ctx.body, ctx.dialect, "openai")
        why = H.unsupported(body)
        if why:
            return Outcome(False, "4xx", 400, why)
        if ep.dialect == "claude-code":
            token = ep.api_key()
        else:
            token = None

        def on_quota(q: list[dict]) -> None:
            self.note_usage(ep.account, q)                # the plan is shared by the account's models

        chunks = H.run(ep.dialect, body, model=ep.model, effort=ep.reasoning_effort,
                       workdir=Path(self.cfg.data_dir) / "harness", timeout=ep.timeout, token=token,
                       on_quota=on_quota)
        out = await self._relay(ctx, st, responder, chunks, time.monotonic())
        if not out.ok and out.trigger in ("connect", "429", "5xx"):
            self.harness.forget(ep.dialect)     # the sign-in may have lapsed: check again on the next probe
        return out

    async def _attempt_responses(self, ctx: Ctx, st: EndpointState, responder: Responder, up: dict) -> Outcome:
        """OpenAI Responses API, with an API key or a ChatGPT (Codex) sign-in."""
        ep = st.cfg
        path = "/responses" if "/backend-api/" in ep.url else "/v1/responses"
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream",
                   "OpenAI-Beta": "responses=experimental", "originator": "llmanifold"}
        for attempt in (1, 2):
            if ep.login == "chatgpt":
                try:
                    headers.update(await self.chatgpt.headers(ep.account, force_refresh=attempt == 2))
                except LoginError as e:
                    st.mark_failure(str(e), immediate=True)
                    return Outcome(False, "connect", error=f"{ep.name}: {e}")
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    return Outcome(False, "connect", error=f"{ep.name}: sign-in refresh: {type(e).__name__}")
            elif ep.api_key():
                headers["Authorization"] = f"Bearer {ep.api_key()}"
            headers.update(ep.headers)
            out = await self._call(ctx, st, responder, ep.url + path, up, headers)
            # an expired sign-in shows up as 401: refresh once and retry
            if not (ep.login == "chatgpt" and out.status == 401 and not out.committed and attempt == 1):
                return out
        return out

    async def _attempt_schema(self, ctx: Ctx, st: EndpointState, responder: Responder, url: str, up: dict,
                              headers: dict, want: dict) -> Outcome:
        """`response_format: json_schema` on an endpoint that only has JSON mode: ask for a JSON
        object with the schema in the prompt, check the reply, and send a reply that doesn't fit
        back to the model with what was wrong. Nothing reaches the client until a reply fits."""
        up = S.emulated_request(up, want)
        tokens_in = tokens_out = 0
        ttft = None
        errors: list[str] = []
        for _ in range(S.MAX_ROUNDS):
            got: dict = {}
            out = await self._call(ctx, st, responder, url, up, headers, capture=got)
            if not out.ok:
                return out
            tokens_in += out.tokens_in
            tokens_out += out.tokens_out
            ttft = out.ttft if ttft is None else ttft
            data = got["data"]
            msg = data["choices"][0]["message"]
            errors = [] if msg.get("tool_calls") else S.check(msg.get("content"), want)
            if not errors:
                data["usage"] = {"prompt_tokens": tokens_in, "completion_tokens": tokens_out,
                                 "total_tokens": tokens_in + tokens_out}
                await self._deliver(ctx, st, responder, data)
                st.served()
                return Outcome(True, status=200, tokens_in=tokens_in, tokens_out=tokens_out, ttft=ttft,
                               committed=True)
            if data["choices"][0].get("finish_reason") == "length":
                # cut off by max_tokens (often spent on reasoning): asking again would end the same way
                return Outcome(False, "schema", 200, "reply was cut off by max_tokens before it fit the JSON schema")
            log.info("%s: reply did not fit the schema (%s); asking again", st.name, errors[0])
            up = dict(up)
            up["messages"] = up["messages"] + (
                [{"role": "assistant", "content": msg["content"]}] if msg.get("content") else []
            ) + [{"role": "user", "content": S.followup(want, errors)}]
        return Outcome(False, "schema", 200, f"reply did not fit the JSON schema after {S.MAX_ROUNDS} tries: "
                                             + "; ".join(errors[:3]))

    async def _deliver(self, ctx: Ctx, st: EndpointState, responder: Responder, data: dict) -> None:
        """Send a gathered chat.completion to the client, as JSON or as a (short) stream."""
        if not ctx.stream:
            await responder.send_json(200, D.translate_response(data, "openai", ctx.dialect, ctx.requested), st.name)
            return
        msg, base = data["choices"][0]["message"], {"id": data["id"], "object": "chat.completion.chunk",
                                                    "created": data["created"], "model": ctx.requested}
        delta = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("tool_calls"):
            delta["tool_calls"] = [{"index": i, **tc} for i, tc in enumerate(msg["tool_calls"])]
        if msg.get("audio") and ctx.dialect == "openai":     # a chain's spoken answer: only OpenAI streams one
            delta["audio"] = msg["audio"]
        chunks = [D.sse({**base, "choices": [{"index": 0, "delta": delta}]}),
                  D.sse({**base, "choices": [{"index": 0, "delta": {},
                                              "finish_reason": data["choices"][0]["finish_reason"]}]}),
                  D.sse({**base, "choices": [], "usage": data["usage"]}), b"data: [DONE]\n\n"]
        tr = D.stream_translator("openai", ctx.dialect, ctx.requested, include_usage=ctx.include_usage,
                                 rename=True, strip_usage=not ctx.include_usage,
                                 input_tokens=prompt_estimate(ctx))
        outs: list[bytes] = []
        for ev in D.SSEParser().feed(b"".join(chunks)):
            outs += tr.feed(*ev)
        outs += tr.finish()
        await responder.start_stream(st.name)
        await responder.write(b"".join(outs))
        await responder.end()

    async def _call(self, ctx: Ctx, st: EndpointState, responder: Responder, url: str, up: dict,
                    headers: dict, capture: dict | None = None) -> Outcome:
        """`capture`: gather the reply into capture["data"] instead of sending it to the client."""
        ep = st.cfg
        t0 = time.monotonic()
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=ep.connect_timeout, sock_read=ep.timeout)
        try:
            async with self.session.post(url, json=up, headers=headers, timeout=timeout) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    trig = classify(resp.status, text)
                    if trig == "5xx":
                        st.mark_failure(f"HTTP {resp.status}")
                    return Outcome(False, trig, resp.status, text[:2000])
                return await self._relay(ctx, st, responder, resp.content.iter_any(), t0, capture)
        except UPSTREAM_DOWN as e:
            st.mark_failure(f"{type(e).__name__}: {e}", immediate=True)
            return Outcome(False, "connect", error=f"{st.name}: {type(e).__name__}")
        except asyncio.TimeoutError:
            return Outcome(False, "timeout", error="upstream timed out")

    async def _relay(self, ctx: Ctx, st: EndpointState, responder: Responder, chunks, t0: float,
                     capture: dict | None = None) -> Outcome:
        """Relay an upstream event stream (`chunks`: SSE bytes in the endpoint's dialect) to the
        client, holding it until real content arrives so a failure before that can still fall back."""
        ep = st.cfg
        src = "openai" if H.is_harness(ep.dialect) else ep.dialect   # the CLIs' replies come as OpenAI chunks
        content_started = False
        it = chunks.__aiter__()
        try:
            collect = capture is not None or not ctx.stream   # upstream always streams; non-streaming clients get it gathered up
            # streaming: hold until real content, so a fast failure can still fall back
            if collect:
                tr = D.stream_translator(src, "openai", ctx.requested, include_usage=True)
            else:
                tr = D.stream_translator(src, ctx.dialect, ctx.requested,
                                         include_usage=ctx.include_usage, rename=True,
                                         strip_usage=ep.stream_usage and not ctx.include_usage,
                                         input_tokens=prompt_estimate(ctx))
            parser = D.SSEParser()
            held: list[bytes] = []
            first_deadline = t0 + (ctx.model.limit(ep.name, "first_token_timeout") or ep.first_token_timeout
                                   or ctx.model.first_token_timeout)
            ttft = None
            seen = 0
            while True:
                wait = None if content_started else first_deadline - time.monotonic()
                if wait is not None and wait <= 0:
                    st.mark_slow("no first token before first_token_timeout")
                    return Outcome(False, "slow", 200, "no first token before first_token_timeout")
                try:
                    chunk = await (asyncio.wait_for(it.__anext__(), wait) if wait is not None else it.__anext__())
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    st.mark_slow("no first token before first_token_timeout")
                    return Outcome(False, "slow", 200, "no first token before first_token_timeout")
                outs: list[bytes] = []
                for ev in parser.feed(chunk):
                    outs += tr.feed(*ev)
                if tr.deltas > seen:
                    self._streamed(tr.deltas - seen)
                    st.streamed(tr.deltas - seen)
                    seen = tr.deltas
                if not content_started:
                    if tr.error:
                        return Outcome(False, "5xx", 200, f"upstream stream error: {tr.error}")
                    held += outs
                    if tr.has_content and not collect:
                        ttft = time.monotonic() - t0
                        await responder.start_stream(st.name)
                        content_started = True
                        await responder.write(b"".join(held))
                        held = []
                    elif tr.has_content and ttft is None:
                        ttft = time.monotonic() - t0
                elif outs:
                    await responder.write(b"".join(outs))
            outs = []
            for ev in parser.flush():
                outs += tr.feed(*ev)
            if collect:
                held += outs + tr.finish()
                if tr.error:
                    return Outcome(False, "5xx", 200, f"upstream stream error: {tr.error}")
                if not tr.has_content:
                    return Outcome(False, "empty", 200, "upstream stream ended without content")
                data = D.collect_openai_chunks(held, ctx.requested)
                if capture is not None:
                    capture["data"] = data
                    st.mark_ok()
                    st.observe(tr.tokens_in, tr.tokens_out, time.monotonic() - t0 - (ttft or 0), ttft)
                    return Outcome(True, status=200, tokens_in=tr.tokens_in, tokens_out=tr.tokens_out, ttft=ttft)
                out = D.translate_response(data, "openai", ctx.dialect, ctx.requested)
                await responder.send_json(200, out, st.name)
                st.mark_ok()
                st.served()
                st.observe(tr.tokens_in, tr.tokens_out, time.monotonic() - t0 - (ttft or 0), ttft)
                return Outcome(True, status=200, tokens_in=tr.tokens_in, tokens_out=tr.tokens_out,
                               ttft=ttft, committed=True)
            if not content_started:
                if tr.error:
                    return Outcome(False, "5xx", 200, f"upstream stream error: {tr.error}")
                return Outcome(False, "empty", 200, "upstream stream ended without content")
            outs += tr.finish()
            await responder.write(b"".join(outs))
            await responder.end()
            gen = time.monotonic() - t0 - (ttft or 0)
            tout = tr.tokens_out or tr.deltas
            st.mark_ok()
            st.served()
            st.observe(tr.tokens_in, tout, gen, ttft)
            return Outcome(True, status=200, tokens_in=tr.tokens_in, tokens_out=tout,
                           ttft=ttft, committed=True)
        except CLIENT_GONE:
            return Outcome(False, "client", committed=True, error="client disconnected")
        except asyncio.TimeoutError:
            if content_started:
                await responder.send_error(504, "llmanifold: upstream stopped sending")
                return Outcome(False, "timeout", committed=True, error="upstream read timeout mid-stream")
            return Outcome(False, "timeout", error="upstream timed out")
        except UPSTREAM_DOWN as e:
            st.mark_failure(f"{type(e).__name__}: {e}", immediate=not content_started)
            if content_started:
                await responder.send_error(502, "llmanifold: upstream connection lost")
                return Outcome(False, "connect", committed=True, error=str(e))
            return Outcome(False, "connect", error=f"{st.name}: {type(e).__name__}")
        except H.HarnessError as e:
            if e.trigger in ("connect", "5xx"):
                st.mark_failure(str(e), immediate=e.trigger == "connect")
            return Outcome(False, e.trigger, e.status, str(e))
        except aiohttp.ClientPayloadError as e:
            if content_started:
                await responder.send_error(502, "llmanifold: upstream stream broke")
                return Outcome(False, "5xx", committed=True, error=str(e))
            return Outcome(False, "5xx", error=str(e))
        finally:
            close = getattr(it, "aclose", None)    # a CLI run: stop the process if we gave up on it
            if close is not None:
                await close()

    # ---------------------------------------------------------------- bookkeeping
    def _finish(self, ctx: Ctx, outcome: Outcome | None, served: EndpointState | None) -> None:
        outcome = outcome or Outcome(False, "client", error="aborted")
        duration = time.monotonic() - ctx.started
        ok = outcome.ok
        self.counters["ok" if ok else "errors"] += 1
        paid = list(ctx.paid)
        if served and served.cfg.metered and ok and served.name not in paid:
            paid.append(served.name)
        metered = bool(paid)
        fallback = any(a.get("fallback") for a in ctx.attempts)
        tps = None
        if ok and ctx.kind == "chat" and outcome.tokens_out and duration - (outcome.ttft or 0) > 0.2:
            gen = max(0.001, duration - ctx.queued - (outcome.ttft or 0))
            tps = round(outcome.tokens_out / gen, 1)
            self._gen_tokens += outcome.tokens_out
            self._gen_seconds += gen
        row = {"id": ctx.rid, "ts": time.time(), "model": ctx.model.name, "endpoint": served.name if served else None,
               "client": ctx.client, "priority": "background" if ctx.background else "interactive",
               "kind": ctx.kind, "dialect_in": ctx.dialect, "dialect_out": served.cfg.dialect if served else None,
               "stream": int(ctx.stream), "status": outcome.status or (200 if ok else None), "ok": int(ok),
               "attempts": ctx.attempts, "fallback": int(fallback), "metered": int(metered),
               "tokens_in": outcome.tokens_in, "tokens_out": outcome.tokens_out,
               "queued_ms": int(ctx.queued * 1000),
               "ttft_ms": int(outcome.ttft * 1000) if outcome.ttft is not None else None,
               "duration_ms": int(duration * 1000), "tps": tps,
               "error": None if ok else _trail(ctx.attempts, outcome)}
        self.recent.appendleft(row)
        if metered:
            self.counters["metered"] += 1
        loop = asyncio.get_running_loop()
        loop.create_task(self._record(row, paid))

    async def _record(self, row: dict, paid: list[str]) -> None:
        try:
            await self.store.arecord(row)
        except Exception:
            log.exception("history write failed")
        for name in paid:
            await self.fire_webhooks("metered", {**{k: row[k] for k in (
                "id", "ts", "model", "endpoint", "client", "tokens_in", "tokens_out", "attempts")}, "endpoint": name})

    async def fire_webhooks(self, event: str, data: dict) -> None:
        for hook in self.cfg.webhooks:
            if event not in hook.events:
                continue
            payload = {"event": event, "source": "llmanifold", **data,
                       "text": f"llmanifold: {data.get('model')} was served by metered endpoint "
                               f"{data.get('endpoint')} for {data.get('client')} "
                               f"({data.get('tokens_in', 0)} in / {data.get('tokens_out', 0)} out tokens)"}
            try:
                async with self.session.post(hook.url, json=payload, headers=hook.headers,
                                             timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status >= 400:
                        log.warning("webhook %s -> HTTP %s", hook.url, r.status)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                log.warning("webhook %s failed: %s", hook.url, e)


def _trail(attempts: list[dict], outcome: Outcome) -> str:
    """One readable line: what each endpoint did, e.g. 'lane-a: boom; deepseek skipped: ...'."""
    parts = []
    for a in attempts:
        if a.get("skipped"):
            parts.append(f"{a['endpoint']} skipped: {a['skipped']}")
        elif a.get("trigger"):
            parts.append(f"{a['endpoint']}: {a['trigger']}")
    msg = _upstream_message(outcome.error) if outcome.error else (outcome.trigger or "failed")
    if parts:
        return f"{msg} ({'; '.join(parts)})"[:500]
    return msg[:500]


def _upstream_message(text: str) -> str:
    try:
        j = json.loads(text)
    except ValueError:
        return text[:500]
    err = j.get("error") if isinstance(j, dict) else None
    if isinstance(err, dict):
        return str(err.get("message") or err)[:500]
    if isinstance(err, str):
        return err[:500]
    detail = j.get("detail") if isinstance(j, dict) else None      # how FastAPI servers word an error
    if isinstance(detail, str):
        return detail[:500]
    if isinstance(detail, list) and detail and isinstance(detail[0], dict) and detail[0].get("msg"):
        where = ".".join(str(x) for x in detail[0].get("loc") or [])
        return (f"{where}: " if where else "")[:200] + str(detail[0]["msg"])[:300]
    return text[:500]
