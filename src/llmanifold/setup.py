"""First-run setup: which agent CLIs and model servers this host has, and a config proposed for them.

The admin site's Setup page asks `detect()` what is installed, signed in and on
offer, shows the proposal, and sends back the parts the person kept. Nothing
here is a fixed list of models: every name comes from the CLI's own answer, so
a model the CLI gains tomorrow shows up without a new llmanifold.

One provider per CLI holds the sign-in and the shared limit; each model becomes
an endpoint on it and gets a flow of its own, so clients can ask for it by a
short name or by the model's full id.

Engines (servers with an OpenAI-style API, and whisper.cpp servers) are found
by asking the addresses they usually listen on, or one the person names; each
model one offers becomes an endpoint at that address with a flow of its own.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from urllib.parse import urlsplit

import aiohttp

from . import harness as H
from . import host
from .config import REASONING_EFFORTS, Config, _base_url

LABELS = {"claude-code": "Claude Code", "codex-cli": "Codex", "opencode": "OpenCode"}
PROVIDER = {"claude-code": "claude", "codex-cli": "codex", "opencode": "opencode"}
SIGN_IN = {"claude-code": "claude auth login", "codex-cli": "codex login", "opencode": "opencode auth login"}
INSTALL = {"claude-code": "https://claude.com/claude-code", "codex-cli": "https://developers.openai.com/codex/cli",
           "opencode": "https://opencode.ai"}
#: Requests each CLI's provider runs at once, and the reasoning level new models start with.
AT_ONCE = 3
EFFORT = "medium"
#: A CLI offering more models than this (OpenCode can list hundreds) has only its own defaults ticked.
SUGGEST_ALL_UP_TO = 6
#: Where engines on a computer usually listen. Each is asked what it is; none is assumed to be there.
ENGINE_PORTS = (("llama.cpp", 8080), ("Ollama", 11434), ("LM Studio", 1234), ("vLLM", 8000), ("Jan", 1337),
                ("KoboldCpp", 5001))
ENGINE_DIALECTS = ("openai", "whisper-cpp")
NOTHING_THERE = "nothing there answered like an OpenAI-style API or a whisper.cpp server"


def slug(text: str) -> str:
    """A name the config accepts, from any model id or display name."""
    s = re.sub(r"[^A-Za-z0-9._+-]+", "-", str(text).strip().lower()).strip("-.")
    return s[:100] or "model"


def _family(dialect: str, m: dict) -> str:
    """What a model is a version of: Claude's "Opus 5.5" and "Opus 5" are both opus."""
    if dialect == "claude-code":
        return slug(m["name"].split()[0])
    return slug(m["id"])


def _unique(name: str, taken: set[str]) -> str:
    base, n = name, 2
    while name in taken:
        name = f"{base}-{n}"
        n += 1
    return name


def propose(dialect: str, catalog: list[dict], cfg: Config, picks: tuple[str, ...] = ()) -> list[dict]:
    """A row per model the CLI offers: the names it would get here and whether it starts ticked.
    `picks` are the models the CLI's own config names as its defaults."""
    provider = _provider_for(dialect, cfg)
    have = {e.model: n for n, e in cfg.endpoints.items()
            if e.dialect == dialect and (e.provider == provider["name"] or not e.provider)}
    taken = set(cfg.endpoints) | set(cfg.models) | {a for m in cfg.models.values() for a in m.aliases}
    current = [m for m in catalog if not m["legacy"]]
    newest: dict[str, str] = {}
    for m in current:
        newest.setdefault(_family(dialect, m), m["id"])
    rows = []
    for i, m in enumerate(catalog):
        fam = _family(dialect, m)
        leads = newest.get(fam) == m["id"]
        if dialect == "claude-code":
            # the newest of a family takes the short name (opus); older ones say which (opus-5)
            name, send = (fam if leads else slug(m["name"])), m["resolved"]
            suggested = leads
        elif dialect == "codex-cli":
            name, send = slug(m["id"]), m["id"]
            suggested = not m["legacy"] and i < 4
        else:
            name, send = slug(m["id"]), m["id"]
            # a short list is taken whole; from a long one, only what the CLI's own config names
            suggested = len(current) <= SUGGEST_ALL_UP_TO or m["id"] in picks
        existing = have.get(send) or have.get(m["id"])
        name = existing or _unique(name, taken)
        taken.add(name)
        aliases = [a for a in dict.fromkeys((send, m["id"])) if a != name and a not in taken]
        taken.update(aliases)
        rows.append({"id": m["id"], "model": send, "label": m["name"], "name": name, "aliases": aliases,
                     "legacy": m["legacy"], "efforts": [e for e in m["efforts"] if e in REASONING_EFFORTS],
                     "reasoning_effort": EFFORT if EFFORT in m["efforts"] else None,
                     "suggested": suggested and not existing, "exists": bool(existing)})
    return rows


def _provider_for(dialect: str, cfg: Config) -> dict:
    """The provider this CLI's models hang off: the one already there, or a new one."""
    for name, pv in cfg.providers.items():
        if pv.dialect == dialect:
            return {"name": name, "exists": True, "max_concurrency": pv.max_concurrency}
    name = PROVIDER[dialect]
    if name in cfg.providers:
        name = _unique(name + "-cli", set(cfg.providers))
    return {"name": name, "exists": False, "max_concurrency": AT_ONCE}


async def _detect_one(status: H.Status, dialect: str, cfg: Config) -> dict:
    s = await status.get(dialect)
    out = {"dialect": dialect, "label": LABELS[dialect], "installed": s["installed"], "version": s["version"],
           "logged_in": s["logged_in"], "sign_in": SIGN_IN[dialect], "install": INSTALL[dialect],
           "path": H.find(dialect), "problem": s.get("problem"), "provider": _provider_for(dialect, cfg), "models": []}
    if s["installed"] and s["logged_in"] is not False:
        picks: tuple[str, ...] = ()
        if dialect == "opencode":
            user = H._opencode_user_config()
            picks = tuple(str(user[k]) for k in ("model", "small_model") if user.get(k))
        out["models"] = propose(dialect, await status.catalog(dialect), cfg, picks)
    return out


async def detect(status: H.Status, cfg: Config, refresh: bool = False) -> dict:
    """Every agent CLI on this host with the config proposed for it."""
    if refresh:
        for d in H.HARNESSES:
            status.forget(d)
    clis = await asyncio.gather(*(_detect_one(status, d, cfg) for d in H.HARNESSES))
    return {"platform": sys.platform, "needed": not cfg.endpoints, "clis": list(clis)}


# ---------------------------------------------------------------- engines: servers that answer over HTTP

def engine_url(text: str) -> str:
    """An engine's base address as the config keeps it. Raises ValueError when it is not one."""
    url = str(text or "").strip()
    if url and "://" not in url:
        url = "http://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("an engine's address looks like http://127.0.0.1:8080")
    return _base_url(url)


def engine_name(model: str) -> str:
    """A short name for a model an engine lists: a file path or repo id gives its last part."""
    last = re.split(r"[\\/]", str(model).strip())[-1]
    return slug(re.sub(r"\.(gguf|bin|safetensors)$", "", last, flags=re.I))


def _is_self(url: str, cfg: Config) -> bool:
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    mine = {int(a.rsplit(":", 1)[1]) for a in (cfg.api_listen, cfg.admin_listen)}
    return port in mine and host.is_local(f"{parts.hostname}:{port}")


def _takes(model: dict) -> str | None:
    """What a model takes and gives besides text, when its engine says (llama.cpp does)."""
    arch = model.get("architecture") if isinstance(model.get("architecture"), dict) else {}
    kinds = [f"{k} {way}" for way, key in (("in", "input_modalities"), ("out", "output_modalities"))
             for k in arch.get(key) or [] if isinstance(k, str) and k != "text"]
    return ", ".join(kinds) or None


def propose_engine(url: str, dialect: str, models: list[dict], cfg: Config, taken: set[str]) -> list[dict]:
    """A row per model an engine offers: the name it would get here, and whether it is here already."""
    have = {e.model: n for n, e in cfg.endpoints.items()
            if e.url == url and e.dialect == dialect and not e.provider}
    rows = []
    for m in models:
        mid = m["id"]
        existing = have.get(mid or None)
        name = existing or _unique(engine_name(mid) if mid else "whisper", taken)
        taken.add(name)
        rows.append({"id": mid, "model": mid or None, "label": mid or "speech to text", "name": name,
                     "takes": _takes(m), "suggested": not existing and len(models) <= SUGGEST_ALL_UP_TO,
                     "exists": bool(existing)})
    return rows


async def ask_engine(session: aiohttp.ClientSession, url: str, timeout: float = 1.5) -> tuple[str, list[dict]] | None:
    """What is serving at `url`: ("openai", its models), ("whisper-cpp", [one unnamed model]), or None."""
    limit = aiohttp.ClientTimeout(total=timeout)
    try:
        async with session.get(url + "/v1/models", timeout=limit) as r:
            text = await r.text() if r.status == 200 else ""
        try:
            data = json.loads(text) if text else None
        except ValueError:
            data = None
        items = data.get("data") if isinstance(data, dict) else data
        if isinstance(items, list):
            return "openai", [m for m in items if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]]
        async with session.get(url + "/", timeout=limit) as r:
            page = (await r.text()).lower() if r.status == 200 else ""
        if "whisper" in page and "/inference" in page:
            return "whisper-cpp", [{"id": ""}]
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
        pass
    return None


async def find_engines(session: aiohttp.ClientSession, cfg: Config, asked: str | None = None) -> list[dict]:
    """Engines answering at the usual addresses on this computer, or only the one at `asked`."""
    if asked:
        url = engine_url(asked)
        if _is_self(url, cfg):
            return [{"url": url, "label": "", "error": "that address is llmanifold itself"}]
        where = [("", url, 5.0)]
    else:
        where = [(label, f"http://127.0.0.1:{port}", 1.5) for label, port in ENGINE_PORTS]
        where = [w for w in where if not _is_self(w[1], cfg)]
    found = await asyncio.gather(*(ask_engine(session, url, t) for _, url, t in where))
    taken = set(cfg.endpoints) | set(cfg.models) | {a for m in cfg.models.values() for a in m.aliases}
    out = []
    for (label, url, _), got in zip(where, found):
        if got is None:
            if asked:
                out.append({"url": url, "label": label, "error": NOTHING_THERE})
            continue
        dialect, models = got
        out.append({"url": url, "label": "whisper.cpp" if dialect == "whisper-cpp" else label, "dialect": dialect,
                    "models": propose_engine(url, dialect, models, cfg, taken)})
    return out


def _plan_engines(body: dict) -> list[dict]:
    items = []
    for e in body.get("engines") or []:
        dialect = e.get("dialect")
        if dialect not in ENGINE_DIALECTS:
            raise ValueError(f"an engine speaks one of {ENGINE_DIALECTS}")
        models = [{"name": str(m.get("name") or "").strip(), "model": str(m.get("model") or "").strip() or None,
                   "aliases": []} for m in e.get("models") or []]
        if not models:
            continue
        try:
            at_once = max(1, int(e.get("max_concurrency") or 1))
        except (TypeError, ValueError):
            raise ValueError("requests at once must be a number") from None
        items.append({"url": engine_url(e.get("url")), "dialect": dialect, "max_concurrency": at_once, "models": models})
    return items


def plan(body: dict, cfg: Config) -> list[dict]:
    """The Setup page's answer as what to write. For a CLI `{dialect, provider, max_concurrency, models}`,
    each model `{name, model, aliases, reasoning_effort}`; for an engine `{url, dialect, max_concurrency,
    models}`. Raises ValueError on a bad answer."""
    items = _plan_engines(body)
    for c in body.get("clis") or []:
        dialect = c.get("dialect")
        if dialect not in H.HARNESSES:
            raise ValueError(f"unknown CLI {dialect!r}")
        models = []
        for m in c.get("models") or []:
            effort = m.get("reasoning_effort") or None
            if effort is not None and effort not in REASONING_EFFORTS:
                raise ValueError(f"reasoning level must be one of {REASONING_EFFORTS}")
            models.append({"name": str(m.get("name") or "").strip(), "model": str(m.get("model") or "").strip() or None,
                           "aliases": [str(a).strip() for a in m.get("aliases") or [] if str(a).strip()],
                           "reasoning_effort": effort})
        if not models:
            continue
        provider = _provider_for(dialect, cfg)
        try:
            at_once = max(1, int(c.get("max_concurrency") or provider["max_concurrency"] or AT_ONCE))
        except (TypeError, ValueError):
            raise ValueError("requests at once must be a number") from None
        items.append({"dialect": dialect, "provider": provider["name"], "max_concurrency": at_once, "models": models})
    return items
