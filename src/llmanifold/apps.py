"""The two HTTP listeners.

* API listener: the model API (OpenAI + Anthropic shapes) plus a few
  compatibility endpoints. Safe to publish (e.g. through a public tunnel):
  nothing here can change state, and it never shows backend URLs.
* Admin listener: dashboard, admin API and metrics. Every request is checked
  against `admin.allow_from`; anyone allowed there has full control.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import sys
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import __version__
from . import audio as A
from . import dialects as D
from . import host
from . import setup as S
from .config import (CHAIN_OPTIONS, CHAIN_VERBS, DIALECTS, HARNESS_DIALECTS, PROBES, TRIGGERS, Config, ConfigError,
                     load)
from .editor import ENDPOINT_FIELDS, FLOW_FIELDS, PROVIDER_FIELDS, EditError
from .proxy import ADMIN_TEST, Core, estimate_tokens

log = logging.getLogger("llmanifold")
STATIC = Path(__file__).parent / "static"
CORE = web.AppKey("core", Core)


# ======================================================================= API listener

async def chat(request: web.Request) -> web.StreamResponse:
    return await request.app[CORE].handle(request, "openai")


async def messages(request: web.Request) -> web.StreamResponse:
    return await request.app[CORE].handle(request, "anthropic")


async def transcriptions(request: web.Request) -> web.StreamResponse:
    return await request.app[CORE].handle_audio(request, "transcription")


async def translations(request: web.Request) -> web.StreamResponse:
    return await request.app[CORE].handle_audio(request, "translation")


async def speech(request: web.Request) -> web.StreamResponse:
    return await request.app[CORE].handle_audio(request, "speech")


async def realtime(request: web.Request) -> web.StreamResponse:
    return await request.app[CORE].handle_audio(request, "realtime")


async def decision(request: web.Request) -> web.StreamResponse:
    return await request.app[CORE].handle_decision(request)


async def count_tokens(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except ValueError:
        body = {}
    return web.json_response({"input_tokens": estimate_tokens(body or {})})


async def models(request: web.Request) -> web.Response:
    return web.json_response(request.app[CORE].models_listing())


async def healthz(request: web.Request) -> web.Response:
    core = request.app[CORE]
    states = core.router.states.values()
    return web.json_response({"ok": any(s.healthy for s in states), "version": __version__,
                              "models": sorted(core.cfg.models)})


def _public_slots(core: Core) -> list[dict]:
    out, i = [], 0
    for m in core.cfg.models.values():
        for n in m.pool:
            st = core.router.states.get(n)
            if st is None:
                continue
            for _ in range(st.cfg.max_concurrency):
                out.append({"id": i, "model": m.name, "endpoint": n, "healthy": st.healthy,
                            "draining": st.draining, "is_processing": st.load() > 0, "n_ctx": st.cfg.context})
                i += 1
    return out


async def slots(request: web.Request) -> web.Response:
    return web.json_response(_public_slots(request.app[CORE]))


async def status(request: web.Request) -> web.Response:
    core = request.app[CORE]
    s = _public_slots(core)
    return web.json_response({"slots": len(s), "busy": sum(1 for x in s if x["is_processing"]),
                              "queued": core.router.queue_depth(), "detail": s})


async def props(request: web.Request) -> web.Response:
    """llama.cpp-style /props, which some clients read for the context size."""
    core = request.app[CORE]
    m = core.cfg.resolve(request.query.get("model"), use_default=True) or next(iter(core.cfg.models.values()), None)
    ctx = (m.context if m else None) or 0
    return web.json_response({"model_alias": m.name if m else None,
                              "default_generation_settings": {"n_ctx": ctx}, "n_ctx": ctx})


async def passthrough(request: web.Request) -> web.StreamResponse:
    """Any other POST /v1/* (completions, embeddings, ...): forwarded unchanged to an
    OpenAI-dialect pool endpoint of the named model. No translation, no fallback."""
    core = request.app[CORE]
    raw = await request.read()
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return web.json_response(D.error_body("openai", "invalid JSON body"), status=400)
    model = core.cfg.resolve(body.get("model"), use_default=True)
    if model is None:
        return web.json_response(D.error_body("openai", f"unknown model {body.get('model')!r}"), status=404)
    tok = core.store.lookup_token(core.client_token(request))
    if core.effective_auth(model) == "token" and not (tok and ("*" in tok["models"] or model.name in tok["models"])):
        return web.json_response(D.error_body("openai", "this model needs a valid token"), status=401)
    # only endpoints that have such an API: a flow can also hold ones that hear, speak or decide
    model = replace(model, pool=[n for n in model.pool if n in core.cfg.endpoints
                                 and core.cfg.endpoints[n].dialect == "openai"])
    rid = os.urandom(6).hex()
    st = await core.router.acquire(model, key=None, background=False, timeout=model.queue_timeout,
                                   rid=rid, desc=f"passthrough {request.path}")
    if st is None or st.cfg.dialect != "openai":
        if st is not None:
            await core.router.release(st, False, rid)
        return web.json_response(D.error_body("openai", "no OpenAI-compatible endpoint free"), status=503)
    try:
        if st.cfg.model:
            body["model"] = st.cfg.model
        headers = {"Content-Type": "application/json", **st.cfg.headers}
        key = st.cfg.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        async with core.session.post(st.cfg.url + request.path, json=body, headers=headers,
                                     timeout=aiohttp.ClientTimeout(total=None, sock_connect=st.cfg.connect_timeout,
                                                                   sock_read=st.cfg.timeout)) as up:
            resp = web.StreamResponse(status=up.status,
                                      headers={"Content-Type": up.headers.get("Content-Type", "application/json"),
                                               "X-LLManifold-Endpoint": st.name})
            await resp.prepare(request)
            async for chunk in up.content.iter_any():
                await resp.write(chunk)
            await resp.write_eof()
            return resp
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        return web.json_response(D.error_body("openai", f"upstream: {e}"), status=502)
    finally:
        await core.router.release(st, False, rid)


def _from_web_page(request: web.Request) -> bool:
    """True for a request a browser says a web page is making, whichever site the page is from: the
    API serves no pages of its own. Reading (GET) is left alone, since it runs nothing. Desktop apps
    and browser extensions have origins of their own kind (app://, chrome-extension://) that no
    web page can claim."""
    if request.method in ("GET", "HEAD", "OPTIONS") and request.headers.get("Upgrade", "").lower() != "websocket":
        return False
    origin = request.headers.get("Origin", "").strip().lower()
    if origin:
        return origin == "null" or origin.startswith(("http://", "https://"))
    return request.headers.get("Sec-Fetch-Site", "none").lower() != "none"


TOO_DEEP = "invalid JSON body: nested too deep"


@web.middleware
async def guard(request: web.Request, handler):
    """Any site open in a browser on this network can make it send requests here, and an open flow
    would run them. So a web page has to show a token, which only a page that was given one has."""
    dialect = "anthropic" if request.path.startswith("/v1/messages") else "openai"
    if _from_web_page(request):
        core = request.app[CORE]
        if not core.store.lookup_token(A.client_key(request) or core.client_token(request)):
            return web.json_response(D.error_body(dialect, "requests from a web page need a valid token",
                                                  "authentication_error"), status=403)
    try:
        return await handler(request)
    except RecursionError:
        return web.json_response(D.error_body(dialect, TOO_DEEP, "invalid_request_error"), status=400)


async def end_live_sessions(app: web.Application) -> None:
    """A live session never ends by itself, so stopping would wait on it with the API already closed."""
    await asyncio.gather(*(ws.close(code=1001, message=b"llmanifold is restarting") for ws in list(app[CORE].live)),
                         return_exceptions=True)


def build_api_app(core: Core) -> web.Application:
    app = web.Application(middlewares=[guard], client_max_size=64 * 1024 ** 2)
    app.on_shutdown.append(end_live_sessions)
    app[CORE] = core
    r = app.router
    r.add_post("/v1/chat/completions", chat)
    r.add_post("/chat/completions", chat)
    r.add_post("/v1/messages", messages)
    r.add_post("/v1/messages/count_tokens", count_tokens)
    for prefix in ("/v1", ""):
        r.add_post(prefix + "/audio/transcriptions", transcriptions)
        r.add_post(prefix + "/audio/translations", translations)
        r.add_post(prefix + "/audio/speech", speech)
        r.add_post(prefix + "/systemone", decision)
        r.add_post(prefix + "/decide", decision)
        r.add_get(prefix + "/realtime", realtime)
    for p in ("/v1/models", "/models"):
        r.add_get(p, models)
    r.add_get("/healthz", healthz)
    r.add_get("/health", healthz)
    r.add_get("/slots", slots)
    r.add_get("/status", status)
    r.add_get("/props", props)
    r.add_post("/v1/{tail:.+}", passthrough)
    return app


# ======================================================================= admin listener

def _who(request: web.Request, core: Core) -> dict | None:
    """None = not allowed at all. Otherwise {ip}."""
    ip = request.remote or ""
    return {"ip": ip} if core.cfg.admin.ip_in(ip, core.cfg.admin.allow_from) else None


def _our_name(request: web.Request, core: Core) -> bool:
    """Whether the address a browser was given for this site is one of its own. Another site can point
    its own domain name at this computer (DNS rebinding); to the browser its page and the admin site
    are then one site, and only the name in `Host` tells them apart. A name it can do that with has
    a dot in it and is not an IP address."""
    try:
        name = (urlsplit("//" + request.headers.get("Host", "")).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if "." not in name or name.endswith(".localhost"):      # none given, localhost, a bare machine name, IPv6
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    here = socket.gethostname().lower()
    ours = {h.lower().rstrip(".") for h in core.cfg.admin.hosts}
    return name in ours | {here, here + ".local", core.cfg.admin_listen.rpartition(":")[0].lower()}


def _cross_site(request: web.Request) -> bool:
    """True for a request a browser makes on behalf of another site's page. The admin site has no
    login (the address check is all there is), so without this any page open in the same browser
    could change settings or spend quota here: forms and WebSockets are not held back by CORS."""
    if (request.method in ("GET", "HEAD", "OPTIONS") and not request.path.startswith("/api/")
            and request.headers.get("Upgrade", "").lower() != "websocket"):
        return False        # a link to the dashboard. Under /api/ even reading can start something: a scan, a CLI
    # the browser's own verdict, where it gives one (https, or http on this computer): it compares
    # with the address it was asked for, so a proxy that rewrites Host does not confuse it
    site = request.headers.get("Sec-Fetch-Site", "").lower()
    if site:
        return site not in ("same-origin", "none")
    origin = request.headers.get("Origin")
    if not origin:
        return False        # not a browser (curl, a script): the address check decides
    host = origin.split("://", 1)[-1].lower()
    ours = {h.strip().lower() for h in (request.headers.get("Host", ""), request.headers.get("X-Forwarded-Host", ""))
            if h.strip()}
    return host not in ours


@web.middleware
async def access(request: web.Request, handler):
    who = _who(request, request.app[CORE])
    if who is None:
        return web.json_response({"error": "forbidden"}, status=403)
    if not _our_name(request, request.app[CORE]):
        return web.json_response({"error": "the admin site isn't known by this name: open it by IP address, or add "
                                           "the name to admin.hosts in the config"}, status=403)
    if _cross_site(request):
        return web.json_response({"error": "cross-site request refused"}, status=403)
    request["who"] = who
    try:
        resp = await handler(request)
    except RecursionError:
        resp = web.json_response({"error": TOO_DEEP}, status=400)
    # Proxies (Cloudflare caches .js/.css by default) and browsers must never pair a new page
    # with an old script: the page and API are never cached, static files are fingerprinted.
    if request.path.startswith("/static/") and request.query.get("v"):
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _fingerprint() -> str:
    import hashlib
    h = hashlib.sha256()
    for f in sorted(STATIC.iterdir()):
        if f.is_file():
            h.update(f.name.encode() + f.read_bytes())
    return h.hexdigest()[:12]


_INDEX: tuple[str, str] | None = None


def _index_html() -> str:
    """index.html with every /static/ URL carrying the assets' content hash."""
    global _INDEX
    fp = _fingerprint()
    if _INDEX is None or _INDEX[0] != fp:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        for name in ("style.css", "app.js", "art.js"):
            html = html.replace(f"/static/{name}", f"/static/{name}?v={fp}")
        _INDEX = (fp, html)
    return _INDEX[1]


async def a_index(request: web.Request) -> web.Response:
    return web.Response(text=_index_html(), content_type="text/html")


async def a_favicon(request: web.Request) -> web.Response:
    from . import icon
    return web.Response(text=icon.svg(), content_type="image/svg+xml")


async def a_whoami(request: web.Request) -> web.Response:
    return web.json_response(request["who"])


def model_rows(core: Core) -> list[dict]:
    rows = []
    for m in core.cfg.models.values():
        mode = core.effective_auth(m)
        metered_fb = [n for n in m.fallback if core.cfg.endpoints[n].metered]
        warn = None
        if mode == "open" and metered_fb and m.allow_metered_unauthenticated:
            warn = "open model can fall back to metered endpoints for anyone"
        rows.append({"name": m.name, "aliases": m.aliases, "pool": m.pool, "fallback": m.fallback,
                     "fallback_on": list(m.fallback_on), "auth": mode, "auth_default": m.auth,
                     "auth_overridden": core.store.auth_override(m.name) is not None,
                     "metered_fallback": metered_fb,
                     "allow_metered_unauthenticated": m.allow_metered_unauthenticated,
                     "queue_timeout": m.queue_timeout, "first_token_timeout": m.first_token_timeout,
                     "background_max_lanes": m.background_max_lanes, "context": m.context,
                     "queued": core.router.queue_depth(m.name), "warning": warn,
                     "default": bool(core.cfg.default_model and core.cfg.resolve(core.cfg.default_model) is m),
                     "limits": m.limits,
                     "description": m.description})
    return rows


async def a_status(request: web.Request) -> web.Response:
    core = request.app[CORE]
    return web.json_response({
        "version": __version__, "uptime": int(time.time() - core.started), "config": core.cfg.path,
        "reload_error": core.reload_error, "counters": core.counters,
        "tps": core.throughput(),
        "endpoints": [s.snapshot() for s in core.router.states.values()],
        "models": model_rows(core), "queue": core.router.queue(), "who": request["who"],
        "listen": {"api": core.cfg.api_listen, "admin": core.cfg.admin_listen},
        "editable": bool(core.editor and core.editor.writable),
        "setup_needed": not core.cfg.endpoints,
        "webhooks": [{"url": w.url.split("?")[0], "events": list(w.events)} for w in core.cfg.webhooks]})


async def a_requests(request: web.Request) -> web.Response:
    core = request.app[CORE]
    limit = min(1000, int(request.query.get("limit", 100)))
    if request.query.get("source") == "db":
        rows = await asyncio.to_thread(core.store.recent, limit)
    else:
        rows = list(core.recent)[:limit]
    return web.json_response(rows)


async def a_timeseries(request: web.Request) -> web.Response:
    core = request.app[CORE]
    minutes = min(7 * 24 * 60, int(request.query.get("minutes", 60)))
    bucket = max(10, int(request.query.get("bucket", 60)))
    return web.json_response(await asyncio.to_thread(core.store.timeseries, minutes, bucket))


async def a_drain(request: web.Request) -> web.Response:
    """Pause/resume an endpoint (drain/undrain are the older names). Allowed for any admin
    caller, agents included: it's reversible and stops no running request."""
    core = request.app[CORE]
    name = request.match_info["name"]
    on = request.match_info["action"] in ("drain", "pause")
    who = request["who"]
    if not await core.set_paused(name, on, who["ip"]):
        return web.json_response({"error": f"unknown endpoint {name!r}"}, status=404)
    log.info("%s %s by %s", "pause" if on else "resume", name, who)
    return web.json_response({"ok": True, "endpoint": name, "draining": on, "paused": on})


# ---- config editing (people only)

def _endpoint_spec(core: Core, name: str) -> dict:
    e = core.cfg.endpoints[name]
    out = {f: getattr(e, f) for f in ENDPOINT_FIELDS}
    out["key"] = ("file" if e.key_file else "env" if e.key_env else "literal" if e.key else None)
    out["key_set"] = bool(e.api_key())
    out["login"] = e.login
    out["steps"] = [s.text() for s in e.steps] or None
    if e.login == "chatgpt":
        s = core.chatgpt.status(e.account)
        out["chatgpt"] = {k: s.get(k) for k in ("signed_in", "email", "plan", "last_error")}
    out["flows"] = [m.name for m in core.cfg.models.values() if name in m.pool or name in m.fallback]
    return out


def _provider_spec(core: Core, name: str) -> dict:
    pv = core.cfg.providers[name]
    out = {f: getattr(pv, f) for f in PROVIDER_FIELDS}
    out["key"] = ("file" if pv.key_file else "env" if pv.key_env else "literal" if pv.key else None)
    out["key_set"] = bool(_provider_key(pv))
    if pv.login == "chatgpt":
        s = core.chatgpt.status(name)
        out["chatgpt"] = {k: s.get(k) for k in ("signed_in", "email", "plan", "last_error")}
    out["endpoints"] = [n for n, e in core.cfg.endpoints.items() if e.provider == name]
    out["inflight"] = sum(st.inflight for st in core.router.states.values() if st.cfg.provider == name)
    return out


async def a_config(request: web.Request) -> web.Response:
    core = request.app[CORE]
    return web.json_response({
        "path": core.cfg.path, "writable": bool(core.editor and core.editor.writable),
        "default_model": core.cfg.default_model,
        "providers": {n: _provider_spec(core, n) for n in core.cfg.providers},
        "endpoints": {n: _endpoint_spec(core, n) for n in core.cfg.endpoints},
        "flows": {m.name: {f: (list(getattr(m, f)) if isinstance(getattr(m, f), (list, tuple)) else getattr(m, f))
                           for f in FLOW_FIELDS} for m in core.cfg.models.values()},
        "choices": {"dialect": list(DIALECTS), "probe": list(PROBES), "fallback_on": list(TRIGGERS),
                    "chain": {v: list(CHAIN_OPTIONS[v]) for v in CHAIN_VERBS}}})


async def _config_edit(request: web.Request, what: str, coro_fn) -> web.Response:
    core = request.app[CORE]
    if core.editor is None:
        return web.json_response({"error": "llmanifold wasn't started from a config file, so it can't save changes"},
                                 status=409)
    try:
        cfg = await coro_fn(core.editor)
    except EditError as e:
        return web.json_response({"error": str(e)}, status=400)
    except OSError as e:
        return web.json_response({"error": f"couldn't write the config: {e}"}, status=500)
    core.apply_config(cfg)
    log.info("config edit (%s) by %s", what, request["who"]["ip"])
    return web.json_response({"ok": True})


async def _body(request: web.Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        return {}
    return b if isinstance(b, dict) else {}


def _split_endpoint_body(b: dict) -> tuple[dict, str | None, bool]:
    fields = {k: b[k] for k in ENDPOINT_FIELDS if k in b}
    key = str(b.get("key") or "").strip() or None
    return fields, key, bool(b.get("clear_key"))


async def a_endpoint_create(request: web.Request) -> web.Response:
    b = await _body(request)
    fields, key, clear = _split_endpoint_body(b)
    return await _config_edit(request, f"add model {b.get('name')}", lambda ed: ed.save_endpoint(
        str(b.get("name") or ""), fields, create=True, key=key, clear_key=clear))


async def a_endpoint_update(request: web.Request) -> web.Response:
    b = await _body(request)
    fields, key, clear = _split_endpoint_body(b)
    name = request.match_info["name"]
    return await _config_edit(request, f"edit model {name}", lambda ed: ed.save_endpoint(
        name, fields, create=False, key=key, clear_key=clear))


async def a_endpoint_delete(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    force = request.query.get("force") in ("1", "true", "yes")
    resp = await _config_edit(request, f"remove model {name}", lambda ed: ed.delete_endpoint(name, force=force))
    if resp.status == 200:
        await asyncio.to_thread(request.app[CORE].store.set_paused, name, False, None)
        request.app[CORE].router.paused.discard(name)
    return resp


def _server(url: str) -> tuple | None:
    """What a URL connects to, for telling whether two lead to the same place."""
    try:
        p = urlsplit(url)
        return (p.scheme.lower(), p.hostname, p.port or {"https": 443, "http": 80}.get(p.scheme.lower()))
    except ValueError:
        return None


async def a_endpoint_test(request: web.Request) -> web.Response:
    core = request.app[CORE]
    b = await _body(request)
    url = str(b.get("url") or "").strip()
    if not url and b.get("dialect") not in HARNESS_DIALECTS and b.get("provider") not in core.cfg.providers:
        return web.json_response({"error": "a URL is required"}, status=400)
    key = str(b.get("key") or "").strip() or None
    login_of = saved = None      # saved: the address a stored key or sign-in belongs to, when one is used
    if b.get("provider") in core.cfg.providers:      # a model taking its connection from a provider
        pv = core.cfg.providers[b["provider"]]
        url, login_of = pv.url, (pv.name if pv.login == "chatgpt" else None)
        b["dialect"] = pv.dialect
        if login_of is None:
            key = _provider_key(pv)
    elif b.get("login") == "chatgpt":
        ep = core.cfg.endpoints.get(b.get("name"))
        login_of, saved = (ep.account, ep.url) if ep else (None, None)
        if b.get("provider_form"):
            pv = core.cfg.providers.get(b.get("name"))
            login_of, saved = (pv.name, pv.url) if pv else (None, None)
        if login_of is None:
            return web.json_response({"ok": False, "error": "save the model first, then sign in to ChatGPT; "
                                                            "the test runs with that sign-in"})
    elif key is None and b.get("provider_form") and b.get("name") in core.cfg.providers:
        pv = core.cfg.providers[b["name"]]
        key, saved = _provider_key(pv), pv.url
    elif key is None and b.get("name") in core.cfg.endpoints:
        ep = core.cfg.endpoints[b["name"]]
        key, saved = ep.api_key(), ep.url
    if (key or login_of) and url and saved is not None and _server(url) != _server(saved):
        return web.json_response({"ok": False, "error": "that is a different server from the saved one, so the saved "
                                                        "key wasn't sent to it: enter the key to test it there"})
    return web.json_response(await core.test_endpoint(url, b.get("dialect") or "openai", key, login_of))


def _provider_key(pv) -> str | None:
    if pv.key:
        return pv.key
    if pv.key_env and os.environ.get(pv.key_env):
        return os.environ[pv.key_env]
    if pv.key_file:
        try:
            return Path(pv.key_file).expanduser().read_text().strip() or None
        except OSError:
            return None
    return None


async def a_provider_models(request: web.Request) -> web.Response:
    core = request.app[CORE]
    pv = core.cfg.providers.get(request.match_info["name"])
    if pv is None:
        return web.json_response({"error": "no such provider"}, status=404)
    login_of = pv.name if pv.login == "chatgpt" else None
    return web.json_response(await core.test_endpoint(pv.url, pv.dialect, None if login_of else _provider_key(pv),
                                                      login_of))


def _split_provider_body(b: dict) -> tuple[dict, str | None, bool]:
    fields = {k: b[k] for k in PROVIDER_FIELDS if k in b}
    key = str(b.get("key") or "").strip() or None
    return fields, key, bool(b.get("clear_key"))


async def a_provider_create(request: web.Request) -> web.Response:
    b = await _body(request)
    fields, key, clear = _split_provider_body(b)
    return await _config_edit(request, f"add provider {b.get('name')}", lambda ed: ed.save_provider(
        str(b.get("name") or ""), fields, create=True, key=key, clear_key=clear))


async def a_provider_update(request: web.Request) -> web.Response:
    b = await _body(request)
    fields, key, clear = _split_provider_body(b)
    name = request.match_info["name"]
    return await _config_edit(request, f"edit provider {name}", lambda ed: ed.save_provider(
        name, fields, create=False, key=key, clear_key=clear))


async def a_provider_delete(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    return await _config_edit(request, f"remove provider {name}", lambda ed: ed.delete_provider(name))


# ---- ChatGPT (Codex) sign-in, people only. A sign-in belongs to an account: a provider, or a
# model with its own connection. Asking through a model that uses a provider reaches the provider's.

def _chatgpt_endpoint(request: web.Request):
    core = request.app[CORE]
    name = request.match_info["name"]
    if request.path.startswith("/api/providers/"):
        pv = core.cfg.providers.get(name)
        if pv is None or pv.login != "chatgpt":
            return None, web.json_response({"error": f"{name!r} isn't a provider that signs in with ChatGPT"},
                                           status=404)
        return name, None
    ep = core.cfg.endpoints.get(name)
    if ep is None or ep.login != "chatgpt":
        return None, web.json_response({"error": f"{name!r} isn't a model that signs in with ChatGPT"}, status=404)
    return ep.account, None


async def a_chatgpt_status(request: web.Request) -> web.Response:
    name, err = _chatgpt_endpoint(request)
    return err or web.json_response(request.app[CORE].chatgpt.status(name))


async def a_chatgpt_start(request: web.Request) -> web.Response:
    name, err = _chatgpt_endpoint(request)
    if err:
        return err
    from .chatgpt import LoginError
    try:
        p = await request.app[CORE].chatgpt.start(name)
    except LoginError as e:
        return web.json_response({"error": str(e)}, status=400)
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        return web.json_response({"error": f"couldn't reach OpenAI: {type(e).__name__}"}, status=502)
    log.info("chatgpt sign-in started for %s by %s", name, request["who"]["ip"])
    return web.json_response(p)


async def a_chatgpt_import(request: web.Request) -> web.Response:
    name, err = _chatgpt_endpoint(request)
    if err:
        return err
    from .chatgpt import LoginError
    b = await _body(request)
    core = request.app[CORE]
    try:
        core.chatgpt.import_auth_json(name, str(b.get("auth_json") or ""))
        await core.chatgpt.headers(name)          # proves the refresh token works
    except LoginError as e:
        return web.json_response({"error": str(e)}, status=400)
    core._signed_in(name)
    return web.json_response(core.chatgpt.status(name))


async def a_chatgpt_logout(request: web.Request) -> web.Response:
    name, err = _chatgpt_endpoint(request)
    if err:
        return err
    request.app[CORE].chatgpt.logout(name)
    return web.json_response({"ok": True})


async def a_flow_create(request: web.Request) -> web.Response:
    b = await _body(request)
    fields = {k: b[k] for k in FLOW_FIELDS if k in b}
    return await _config_edit(request, f"add flow {b.get('name')}", lambda ed: ed.save_flow(
        str(b.get("name") or ""), fields, create=True))


async def a_flow_update(request: web.Request) -> web.Response:
    b = await _body(request)
    fields = {k: b[k] for k in FLOW_FIELDS if k in b}
    name = request.match_info["name"]
    rename = str(b["name"]).strip() if b.get("name") else None
    default = bool(b["default"]) if "default" in b else None
    resp = await _config_edit(request, f"edit flow {name}", lambda ed: ed.save_flow(
        name, fields, create=False, rename=rename, default=default))
    if resp.status == 200 and rename and rename != name:
        await asyncio.to_thread(request.app[CORE].store.rename_model, name, rename)
    return resp


async def a_flow_delete(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    return await _config_edit(request, f"remove flow {name}", lambda ed: ed.delete_flow(name))


async def a_member_add(request: web.Request) -> web.Response:
    b = await _body(request)
    flow = request.match_info["name"]
    return await _config_edit(request, f"add {b.get('endpoint')} to {flow}", lambda ed: ed.add_member(
        flow, str(b.get("endpoint") or ""), str(b.get("role") or "pool")))


async def a_member_limits(request: web.Request) -> web.Response:
    b = await _body(request)
    flow, ep = request.match_info["name"], request.match_info["endpoint"]
    return await _config_edit(request, f"limits for {ep} in {flow}", lambda ed: ed.set_member_limits(flow, ep, b))


async def a_member_remove(request: web.Request) -> web.Response:
    flow, ep = request.match_info["name"], request.match_info["endpoint"]
    return await _config_edit(request, f"remove {ep} from {flow}", lambda ed: ed.remove_member(flow, ep))


# ---- setup: the agent CLIs on this host, and how llmanifold runs on this computer

async def a_setup(request: web.Request) -> web.Response:
    core = request.app[CORE]
    refresh = request.query.get("refresh") in ("1", "true", "yes")
    return web.json_response(await S.detect(core.harness, core.cfg, refresh))


async def a_setup_engines(request: web.Request) -> web.Response:
    """Model servers answering on this computer's usual ports, or at ?url= alone."""
    core = request.app[CORE]
    try:
        found = await S.find_engines(core.session, core.cfg, request.query.get("url") or None)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response({"engines": found})


async def a_setup_apply(request: web.Request) -> web.Response:
    core = request.app[CORE]
    try:
        items = S.plan(await _body(request), core.cfg)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    if not items:
        return web.json_response({"error": "pick at least one model to add"}, status=400)
    added: dict = {}

    async def write(ed):
        cfg, what = await ed.apply_setup(items)
        added.update(what)
        return cfg

    resp = await _config_edit(request, "setup", write)
    return web.json_response({"ok": True, "added": added}) if resp.status == 200 else resp


def _system(core: Core) -> dict:
    cfg = core.cfg
    can_start = host.autostart_supported()
    return {"platform": sys.platform, "config": cfg.path, "data_dir": str(Path(cfg.data_dir).expanduser()),
            "listen": {"api": cfg.api_listen, "admin": cfg.admin_listen},
            "api_local": host.is_local(cfg.api_listen), "admin_local": host.is_local(cfg.admin_listen),
            "api_url": host.local_url(cfg.api_listen, "/v1"),
            "open_flows": [m.name for m in cfg.models.values() if core.effective_auth(m) == "open"],
            "tray": {"available": host.tray_available(), "running": core.tray}, "service": host.run_by_systemd(),
            "autostart": {"supported": can_start, "enabled": can_start and host.autostart_enabled()}}


async def a_system(request: web.Request) -> web.Response:
    return web.json_response(await asyncio.to_thread(_system, request.app[CORE]))


async def a_autostart(request: web.Request) -> web.Response:
    core = request.app[CORE]
    on = bool((await _body(request)).get("enabled"))
    if not host.autostart_supported():
        return web.json_response({"error": "starting with the session needs the tray app: "
                                           "pip install 'llmanifold[tray]'"}, status=400)
    try:
        # a service starts by itself: what starts with the session is then only its icon
        attach = host.local_url(core.cfg.admin_listen, "") if host.run_by_systemd() else None
        await asyncio.to_thread(host.set_autostart, on, core.cfg.path, attach)
    except OSError as e:
        return web.json_response({"error": f"couldn't change it: {e}"}, status=500)
    log.info("start with the session %s by %s", "on" if on else "off", request["who"]["ip"])
    return web.json_response({"ok": True, "enabled": on})


async def a_listen(request: web.Request) -> web.Response:
    """Open the model API to other devices, or keep it to this computer. The admin site's own
    address is only changed in the config file."""
    core = request.app[CORE]
    b = await _body(request)
    if b.get("api") not in ("local", "network"):
        return web.json_response({"error": "api must be local or network"}, status=400)
    port = core.cfg.api_listen.rpartition(":")[2]
    addr = ("127.0.0.1:" if b["api"] == "local" else "0.0.0.0:") + port
    resp = await _config_edit(request, f"api listens on {addr}", lambda ed: ed.set_listen(
        addr, require_tokens=b["api"] == "network" and bool(b.get("require_tokens"))))
    if resp.status != 200:
        return resp
    who = request["who"]["ip"]
    if b["api"] == "network" and b.get("require_tokens"):
        for m in core.cfg.models.values():      # nobody new gets in before a token is made for them
            await asyncio.to_thread(core.store.set_auth, m.name, "token", who)
    if core.rebind_api is None:
        return web.json_response({"ok": True, "listen": addr, "restart": True})
    try:
        await core.rebind_api(addr)
    except OSError as e:
        return web.json_response({"error": f"saved, but couldn't listen on {addr}: {e}"}, status=500)
    return web.json_response({"ok": True, "listen": addr, "restart": False})


RANGES = {"1h": (60, 60), "6h": (360, 300), "24h": (1440, 900), "7d": (10080, 7200)}


async def a_history(request: web.Request) -> web.Response:
    core = request.app[CORE]
    minutes, bucket = RANGES.get(request.query.get("range", "1h"), RANGES["1h"])
    return web.json_response(await asyncio.to_thread(core.store.history, minutes, bucket, list(core.cfg.endpoints)))


async def a_reload(request: web.Request) -> web.Response:
    core = request.app[CORE]
    try:
        cfg = load(core.cfg.path)
    except (ConfigError, OSError) as e:
        core.reload_error = str(e)
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    core.apply_config(cfg)
    await follow_listen(core)
    return web.json_response({"ok": True, "models": sorted(cfg.models), "endpoints": sorted(cfg.endpoints)})


async def a_tokens(request: web.Request) -> web.Response:
    return web.json_response(await asyncio.to_thread(request.app[CORE].store.list_tokens))


async def a_token_create(request: web.Request) -> web.Response:
    core = request.app[CORE]
    body = await request.json()
    label = str(body.get("label") or "").strip()
    if not label:
        return web.json_response({"error": "label is required"}, status=400)
    models_ = body.get("models") or ["*"]
    if isinstance(models_, str):
        models_ = [m.strip() for m in models_.split(",") if m.strip()]
    bad = [m for m in models_ if m != "*" and core.cfg.resolve(m) is None]
    if bad:
        return web.json_response({"error": f"unknown models {bad}"}, status=400)
    tok = await asyncio.to_thread(core.store.create_token, label, models_, bool(body.get("background")),
                                  request["who"]["ip"])
    return web.json_response(tok)


async def a_token_delete(request: web.Request) -> web.Response:
    ok = await asyncio.to_thread(request.app[CORE].store.delete_token, int(request.match_info["id"]))
    return web.json_response({"ok": ok}, status=200 if ok else 404)


async def a_model_auth(request: web.Request) -> web.Response:
    core = request.app[CORE]
    name = request.match_info["name"]
    m = core.cfg.resolve(name)
    if m is None:
        return web.json_response({"error": f"unknown model {name!r}"}, status=404)
    body = await request.json()
    mode = body.get("mode")
    if mode not in ("open", "token", None):
        return web.json_response({"error": "mode must be open, token or null (use the config default)"}, status=400)
    await asyncio.to_thread(core.store.set_auth, m.name, mode, request["who"]["ip"])
    return web.json_response({"ok": True, "model": m.name, "auth": core.effective_auth(m)})


async def a_metrics(request: web.Request) -> web.Response:
    core = request.app[CORE]
    lines = ["# HELP llmanifold_up 1 while llmanifold runs", "# TYPE llmanifold_up gauge", "llmanifold_up 1"]
    for k, v in core.counters.items():
        lines += [f"# TYPE llmanifold_{k}_total counter", f"llmanifold_{k}_total {v}"]
    gauges = {"inflight": "inflight", "healthy": "healthy", "draining": "draining",
              "requests_total": "requests", "errors_total": "errors",
              "tokens_in_total": "tokens_in", "tokens_out_total": "tokens_out",
              "tokens_per_second": "tps_ema", "ttft_seconds": "ttft_ema"}
    for metric, attr in gauges.items():
        lines.append(f"# TYPE llmanifold_endpoint_{metric} {'counter' if metric.endswith('total') else 'gauge'}")
        for st in core.router.states.values():
            v = getattr(st, attr)
            if v is None:
                continue
            lines.append(f'llmanifold_endpoint_{metric}{{endpoint="{st.name}"}} {float(v):g}')
    lines.append("# TYPE llmanifold_queue_depth gauge")
    for m in core.cfg.models:
        lines.append(f'llmanifold_queue_depth{{model="{m}"}} {core.router.queue_depth(m)}')
    return web.Response(text="\n".join(lines) + "\n", content_type="text/plain")


async def a_test(request: web.Request) -> web.StreamResponse:
    """Send a real request from the Test page: through a flow, or to one endpoint with ?endpoint=name."""
    core = request.app[CORE]
    request[ADMIN_TEST] = {"endpoint": request.query.get("endpoint") or None}
    kind = request.match_info["kind"]
    if kind == "chat":
        return await core.handle(request, "openai")
    if kind == "decision":
        return await core.handle_decision(request)
    return await core.handle_audio(request, kind)


def build_admin_app(core: Core) -> web.Application:
    app = web.Application(middlewares=[access], client_max_size=64 * 1024 ** 2)   # the Test page uploads audio
    app.on_shutdown.append(end_live_sessions)
    app[CORE] = core
    r = app.router
    r.add_get("/", a_index)
    r.add_get("/favicon.svg", a_favicon)
    r.add_static("/static", STATIC)
    r.add_get("/api/whoami", a_whoami)
    r.add_get("/api/status", a_status)
    r.add_get("/api/requests", a_requests)
    r.add_get("/api/timeseries", a_timeseries)
    r.add_post("/api/endpoints/{name}/{action:drain|undrain|pause|resume}", a_drain)
    r.add_get("/api/config", a_config)
    r.add_get("/api/history", a_history)
    r.add_post("/api/endpoints", a_endpoint_create)
    r.add_post("/api/test-endpoint", a_endpoint_test)
    r.add_post("/api/test/{kind:chat|transcription|translation|speech|decision}", a_test)
    r.add_get("/api/test/{kind:realtime}", a_test)
    r.add_get("/api/endpoints/{name}/chatgpt", a_chatgpt_status)
    r.add_post("/api/endpoints/{name}/chatgpt/start", a_chatgpt_start)
    r.add_post("/api/endpoints/{name}/chatgpt/import", a_chatgpt_import)
    r.add_delete("/api/endpoints/{name}/chatgpt", a_chatgpt_logout)
    r.add_post("/api/providers", a_provider_create)
    r.add_put("/api/providers/{name}", a_provider_update)
    r.add_delete("/api/providers/{name}", a_provider_delete)
    r.add_get("/api/providers/{name}/models", a_provider_models)
    r.add_get("/api/providers/{name}/chatgpt", a_chatgpt_status)
    r.add_post("/api/providers/{name}/chatgpt/start", a_chatgpt_start)
    r.add_post("/api/providers/{name}/chatgpt/import", a_chatgpt_import)
    r.add_delete("/api/providers/{name}/chatgpt", a_chatgpt_logout)
    r.add_put("/api/endpoints/{name}", a_endpoint_update)
    r.add_delete("/api/endpoints/{name}", a_endpoint_delete)
    r.add_post("/api/flows", a_flow_create)
    r.add_put("/api/flows/{name}", a_flow_update)
    r.add_delete("/api/flows/{name}", a_flow_delete)
    r.add_post("/api/flows/{name}/members", a_member_add)
    r.add_delete("/api/flows/{name}/members/{endpoint}", a_member_remove)
    r.add_put("/api/flows/{name}/members/{endpoint}/limits", a_member_limits)
    r.add_post("/api/reload", a_reload)
    r.add_get("/api/setup", a_setup)
    r.add_post("/api/setup", a_setup_apply)
    r.add_get("/api/setup/engines", a_setup_engines)
    r.add_get("/api/system", a_system)
    r.add_post("/api/system/autostart", a_autostart)
    r.add_post("/api/system/listen", a_listen)
    r.add_get("/api/tokens", a_tokens)
    r.add_post("/api/tokens", a_token_create)
    r.add_delete("/api/tokens/{id:\\d+}", a_token_delete)
    r.add_post("/api/models/{name}/auth", a_model_auth)
    r.add_get("/metrics", a_metrics)
    return app


# ======================================================================= config watcher + server

async def follow_listen(core: Core) -> None:
    """Move the API to the address the config now names, if it listens on another. An address that
    can't be used must not take the server down: it stays where it is."""
    addr = core.cfg.api_listen
    if core.rebind_api is None or addr == core.api_bound:
        return
    try:
        await core.rebind_api(addr)
    except Exception as e:      # noqa: BLE001 - whatever is wrong with the address
        log.error("couldn't move the API to %s, still on %s: %s", addr, core.api_bound, e)


async def watch_config(core: Core, interval: float = 2.0) -> None:
    path = core.cfg.path
    if not path:
        return
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        mtime = 0.0
    while True:
        await asyncio.sleep(interval)
        try:
            m = os.stat(path).st_mtime
        except OSError:
            continue
        if m == mtime:
            continue
        mtime = m
        try:
            cfg = load(path)
        except (ConfigError, OSError) as e:
            core.reload_error = str(e)
            log.error("config reload failed, keeping the old config: %s", e)
            continue
        if (cfg.admin_listen, cfg.data_dir) != (core.cfg.admin_listen, core.cfg.data_dir):
            log.warning("the admin address / data_dir changed: restart llmanifold to apply those")
        core.apply_config(cfg)
        await follow_listen(core)
        log.info("config reloaded: %d models, %d endpoints", len(cfg.models), len(cfg.endpoints))


def drop_outsiders(connections) -> int:
    """Close the connections other devices still hold open. Once the API is for this computer
    only, a connection made while it was open to the network must not go on being served.
    Returns how many were closed."""
    dropped = 0
    for conn in list(connections):
        peer = conn.transport.get_extra_info("peername") if conn.transport else None
        try:
            local = ipaddress.ip_address(str(peer[0]).split("%")[0]).is_loopback
        except (TypeError, ValueError, IndexError):
            local = False
        if not local:
            conn.force_close()
            dropped += 1
    return dropped


def _split(hostport: str) -> tuple[str, int]:
    host, _, port = hostport.rpartition(":")
    return host.strip("[]") or "0.0.0.0", int(port)


async def serve(cfg: Config, on_ready=None, tray: bool = False) -> None:
    """Run both listeners until cancelled. `on_ready(core)` is called once they are up."""
    from .store import Store
    store = Store(Path(cfg.data_dir).expanduser() / "llmanifold.db")
    core = Core(cfg, store)
    core.tray = tray
    await core.start()
    runners = []
    api: dict = {}
    try:
        for kind, app, addr in (("api", build_api_app(core), cfg.api_listen),
                                ("admin", build_admin_app(core), cfg.admin_listen)):
            # handler_cancellation: when a client hangs up, stop waiting on its upstream and free the lane
            runner = web.AppRunner(app, access_log=None, handler_cancellation=True)
            await runner.setup()
            runners.append(runner)
            site = web.TCPSite(runner, *_split(addr))
            await site.start()
            if kind == "api":
                api.update(runner=runner, site=site, addr=addr)
            log.info("listening on %s", addr)

        async def rebind_api(addr: str) -> None:
            """Move the API to another address. Requests from this computer that are already
            running finish where they are."""
            if addr == api["addr"]:
                return
            await api["site"].stop()
            try:
                site = web.TCPSite(api["runner"], *_split(addr))
                await site.start()
            except Exception:
                api["site"] = web.TCPSite(api["runner"], *_split(api["addr"]))
                await api["site"].start()
                raise
            api.update(site=site, addr=addr)
            core.api_bound = addr
            if host.is_local(addr):
                drop_outsiders(api["runner"].server.connections)
            log.info("the API now listens on %s", addr)

        core.rebind_api, core.api_bound = rebind_api, cfg.api_listen
        log.info("llmanifold %s: api %s, admin %s, %d models, %d endpoints", __version__, cfg.api_listen,
                 cfg.admin_listen, len(cfg.models), len(cfg.endpoints))
        if on_ready:
            on_ready(core)
        await watch_config(core)
        await asyncio.Event().wait()
    finally:
        for r in runners:
            await r.cleanup()
        await core.stop()
        store.close()
