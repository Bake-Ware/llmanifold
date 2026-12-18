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
import hashlib
import json
import logging
import time
import uuid
from collections import deque
from pathlib import Path
from dataclasses import dataclass, field

import aiohttp
from aiohttp import web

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


IMAGE_TYPES = ("image", "image_url", "input_image")
IMAGE_TOKENS = 1600     # what one picture costs a model, whatever its base64 runs to


def _without_images(x):
    """(x with its picture blocks taken out, how many there were): base64 is not text to a model."""
    if isinstance(x, list):
        out, n = [], 0
        for item in x:
            kept, k = _without_images(item)
            n += k
            if kept is not None:
                out.append(kept)
        return out, n
    if isinstance(x, dict):
        if x.get("type") in IMAGE_TYPES:
            return None, 1
        out, n = {}, 0
        for key, value in x.items():
            out[key], k = _without_images(value)
            n += k
        return out, n
    return x, 0


def prompt_estimate(ctx) -> int:
    """The prompt's estimated size for an Anthropic client, which reads the size of its conversation
    from usage.input_tokens (Claude Code condenses by it); other clients get none."""
    return estimate_tokens(ctx.body) if ctx.dialect == "anthropic" else 0


def estimate_tokens(body: dict) -> int:
    parts, images = _without_images([body.get("system"), body.get("messages"), body.get("tools")])
    size = len(json.dumps(parts, default=str))
    return int(size / 3.5) + images * IMAGE_TOKENS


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
    started: float = field(default_factory=time.monotonic)
    queued: float = 0.0
    attempts: list = field(default_factory=list)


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


class Core:
    def __init__(self, cfg: Config, store: Store) -> None:
        self.cfg = cfg
        self.store = store
        self.router = Router(cfg, set(store.paused()))
        self.editor = ConfigEditor(cfg.path, cfg.data_dir) if cfg.path else None
        self.chatgpt = ChatGPTLogins(cfg.data_dir)
        self.chatgpt.on_signed_in = self._signed_in
        self.harness = H.Status()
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
        self.reload_error = None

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
                ids = [m.get("id") or m.get("slug") for m in items or [] if isinstance(m, dict) and (m.get("id") or m.get("slug"))]
                return {"ok": True, "ms": ms, "models": ids[:200]}
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}".rstrip(": ")}

    async def test_harness(self, dialect: str, token: str | None = None) -> dict:
        """An agent CLI: is it installed and signed in here, and which models can it use."""
        t0 = time.monotonic()
        self.harness.forget(dialect)
        s = await self.harness.get(dialect)
        ms = int((time.monotonic() - t0) * 1000)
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
        headers = dict(ep.headers)
        key = ep.api_key()
        if key:
            headers["Authorization" if ep.dialect == "openai" else "x-api-key"] = \
                f"Bearer {key}" if ep.dialect == "openai" else key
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
        problem = (f"{ep.dialect}: the CLI is not installed on this host" if not s["installed"]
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
                st.balance, st.quota = group[0].balance, group[0].quota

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
        model = self.cfg.resolve(requested, use_default=True)
        if model is None:
            return web.json_response(D.error_body(dialect, f"unknown model {requested!r}; GET /v1/models lists them",
                                                  "not_found_error"), status=404)
        tok = self.store.lookup_token(self.client_token(request))
        authed = bool(tok) and ("*" in tok["models"] or model.name in tok["models"]
                                or requested in tok["models"])
        if self.effective_auth(model) == "token" and not authed:
            self.counters["unauthorized"] += 1
            return web.json_response(D.error_body(dialect, f"model {requested!r} needs a valid token",
                                                  "authentication_error"), status=401)
        if tok:
            asyncio.get_running_loop().run_in_executor(None, self.store.touch_token, tok["id"])
        prio = request.headers.get(self.cfg.priority_header, "").lower()
        background = (bool(tok) and tok["background"]) or prio == "background"
        stream = bool(body.get("stream"))
        so = body.get("stream_options") or {}
        ctx = Ctx(rid=uuid.uuid4().hex[:12], model=model, requested=requested, dialect=dialect, stream=stream,
                  background=background, authed=authed,
                  client=(tok["label"] if tok else (request.headers.get("X-Forwarded-For") or request.remote or "?")),
                  body=body, key=conversation_key(body, dialect) if model.affinity else None,
                  include_usage=bool(so.get("include_usage")))
        self.counters["requests"] += 1
        responder = Responder(request, dialect, stream, self.cfg.keepalive_after)
        responder.start_keepalive()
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

    async def _route(self, ctx: Ctx, responder: Responder) -> tuple[Outcome, EndpointState | None]:
        model = ctx.model
        min_ctx = None
        est = estimate_tokens(ctx.body)
        if model.context:
            min_ctx = est + int(ctx.body.get("max_tokens") or 0) if est > 2048 else None
        last = Outcome(False, "queue", error="no endpoint available")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + model.queue_timeout
        desc = f"{'streaming to' if ctx.stream else 'answering'} {ctx.client}"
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
        # 2. fallbacks
        if model.fallback and (last.trigger in model.fallback_on):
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
                if out.trigger not in model.fallback_on:
                    break
        # 3. the request overflowed to a fallback before getting its turn at the pool, and nothing
        #    outside the pool could answer: go back and wait for a lane rather than give up
        if (overflowed and not pool_failed and last.trigger not in ("4xx", "context")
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
        ep = st.cfg
        try:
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
        finally:
            await self.router.release(st, ctx.background, ctx.rid)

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
            for other in self.router.states.values():     # the plan is shared by the account's models
                if other.cfg.account == ep.account:
                    other.quota = q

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
        metered = bool(served and served.cfg.metered and ok)
        fallback = any(a.get("fallback") for a in ctx.attempts)
        tps = None
        if ok and outcome.tokens_out and duration - (outcome.ttft or 0) > 0.2:
            gen = max(0.001, duration - ctx.queued - (outcome.ttft or 0))
            tps = round(outcome.tokens_out / gen, 1)
            self._gen_tokens += outcome.tokens_out
            self._gen_seconds += gen
        row = {"id": ctx.rid, "ts": time.time(), "model": ctx.model.name, "endpoint": served.name if served else None,
               "client": ctx.client, "priority": "background" if ctx.background else "interactive",
               "dialect_in": ctx.dialect, "dialect_out": served.cfg.dialect if served else None,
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
        loop.create_task(self._record(row, metered))

    async def _record(self, row: dict, metered: bool) -> None:
        try:
            await self.store.arecord(row)
        except Exception:
            log.exception("history write failed")
        if metered:
            await self.fire_webhooks("metered", {k: row[k] for k in (
                "id", "ts", "model", "endpoint", "client", "tokens_in", "tokens_out", "attempts")})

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
    return text[:500]
