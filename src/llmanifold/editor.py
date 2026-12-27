"""Edits to the config file made from the admin site.

The YAML file stays the single source of truth: people can still edit it by
hand, and every change made in the admin site is written back to it. Edits go
through ruamel.yaml's round-trip mode, so comments, key order and list style
survive. Each write is validated with the normal config parser before it
replaces the file, and the previous version is kept as `<file>.bak-<time>`.

API keys typed into the admin site never go into the YAML: they are written to
`<data_dir>/keys/<endpoint>.key` or `provider-<provider>.key` (mode 600) and the
entry gets `key_file`.
"""
from __future__ import annotations

import asyncio
import io
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString
from ruamel.yaml.tokens import CommentToken

from .config import CONNECTION_FIELDS, DIALECTS, HARNESS_DIALECTS, MEMBER_LIMITS, PROBES, Config, ConfigError, parse

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,99}$")
KEEP_BACKUPS = 20

# fields the admin site may set, in the order they're written for a new entry
ENDPOINT_FIELDS = ("url", "dialect", "login", "model", "max_concurrency", "context", "probe", "metered", "fallback",
                   "overflow_at", "first_token_timeout", "timeout", "connect_timeout", "reasoning_effort",
                   "service_tier", "provider", "rate_limit", "voices", "chain")
CHAIN_FIELDS = ("chain", "max_concurrency", "fallback", "overflow_at", "rate_limit")     # all a chain can have
PROVIDER_FIELDS = ("url", "dialect", "login", "max_concurrency", "probe", "metered", "timeout", "connect_timeout",
                   "json_schema")
FLOW_FIELDS = ("aliases", "pool", "fallback", "fallback_on", "auth", "allow_metered_unauthenticated",
               "queue_timeout", "first_token_timeout", "background_max_lanes", "affinity", "context",
               "input_modalities", "description", "min_confidence")
LIST_FIELDS = {"aliases", "pool", "fallback", "fallback_on", "input_modalities"}


class EditError(ValueError):
    """A change that can't be made; the message is shown to the person who asked."""


def _plain(value: Any) -> Any:
    """A new value for the file, with its text quoted where the config loader would read it as
    something else: written bare, `no` comes back as false and `1:30` as 90."""
    if isinstance(value, str):
        try:
            same = yaml.safe_load(value) == value
        except yaml.YAMLError:
            same = True         # not a bare scalar either: the writer quotes it by itself
        return value if same or not value else DoubleQuotedScalarString(value)
    if isinstance(value, dict) and not isinstance(value, CommentedMap):
        return CommentedMap((_plain(k), _plain(v)) for k, v in value.items())
    if isinstance(value, (list, tuple)) and not isinstance(value, CommentedSeq):
        return CommentedSeq(_plain(v) for v in value)
    return value


def _flow_seq(items) -> CommentedSeq:
    s = CommentedSeq(_plain(i) for i in items)
    s.fa.set_flow_style()
    return s


def _section(doc: CommentedMap, key: str) -> CommentedMap:
    sec = doc.get(key)
    if not isinstance(sec, dict):
        sec = CommentedMap()
        doc[key] = sec
    return sec


def _check_name(name: str, what: str) -> str:
    name = str(name or "").strip()
    if not NAME_RE.match(name):
        raise EditError(f"{what} name {name!r} isn't allowed: use letters, digits and . _ - : (no spaces or slashes)")
    return name


def _clean(value: Any, field: str, lists: set[str]) -> Any:
    if isinstance(value, str):
        value = value.strip()
    if field in lists:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            value = [v.strip() for v in value.split(",")]
        return [str(v).strip() for v in value if str(v).strip()]
    return value


def _deepest_last(m: CommentedMap) -> tuple[CommentedMap, Any]:
    """The map and key that end `m` in the file (descending into a trailing nested map)."""
    node = m
    while True:
        last = list(node.keys())[-1]
        v = node[last]
        if isinstance(v, CommentedSeq) and len(v) and not v.fa.flow_style():
            v = v[-1]           # a list of maps (a chain's steps) ends where its last map does
        if isinstance(v, CommentedMap) and len(v):
            node = v
            continue
        return node, last


def _put(m: CommentedMap, key: str, value: Any) -> None:
    """Set a key. A key appended to a map takes over the blank lines that followed the old
    end of that map, so the gaps between sections stay where they were; end-of-line comments
    stay on their own keys."""
    key, value = _plain(key), _plain(value)
    if key in m or not len(m):
        m[key] = value
        return
    owner, last = _deepest_last(m)
    tok = owner.ca.items.get(last)
    m[key] = value
    if not (tok and len(tok) > 2 and tok[2] is not None):
        return
    first, nl, rest = tok[2].value.partition("\n")
    if not rest:
        return
    tok[2].value = first + nl
    new_owner, new_last = _deepest_last(m)
    new_owner.ca.items[new_last] = [None, None, CommentToken("\n" + rest, tok[2].start_mark, None), None]


def _apply_fields(target: CommentedMap, fields: dict, allowed: tuple[str, ...], lists: set[str] = frozenset()) -> None:
    unknown = set(fields) - set(allowed)
    if unknown:
        raise EditError(f"can't set {sorted(unknown)} here")
    for f in allowed:
        if f not in fields:
            continue
        v = _clean(fields[f], f, lists)
        if v is None or v == "" or v == {} or (f in lists and not v and f not in ("pool", "fallback")):
            target.pop(f, None)
        elif f in lists:
            _put(target, f, _flow_seq(v))
        else:
            _put(target, f, v)


def _providers_section(doc: CommentedMap) -> CommentedMap:
    """The providers map, created just before `endpoints` so the file reads top-down."""
    sec = doc.get("providers")
    if isinstance(sec, dict):
        return sec
    sec = CommentedMap()
    keys = list(doc.keys())
    doc.insert(keys.index("endpoints") if "endpoints" in keys else len(keys), "providers", sec)
    return sec


def _drop_limits(flow: CommentedMap, endpoint: str) -> None:
    lim = flow.get("limits")
    if isinstance(lim, dict) and endpoint in lim:
        del lim[endpoint]
        if not lim:
            del flow["limits"]


def _flows_using(doc: CommentedMap, endpoint: str) -> list[str]:
    return [name for name, m in (doc.get("models") or {}).items()
            if endpoint in list((m or {}).get("pool") or []) + list((m or {}).get("fallback") or [])]


class ConfigEditor:
    def __init__(self, path: str | os.PathLike, data_dir: str | os.PathLike) -> None:
        self.path = Path(path)
        self.keys_dir = Path(data_dir).expanduser().resolve() / "keys"
        self._lock = asyncio.Lock()

    @property
    def writable(self) -> bool:
        return os.access(self.path, os.W_OK) and os.access(self.path.parent, os.W_OK)

    @staticmethod
    def _yaml() -> YAML:
        y = YAML()
        y.preserve_quotes = True
        y.width = 4096
        y.indent(mapping=2, sequence=4, offset=2)
        return y

    # ---------------------------------------------------------------- core write path
    async def edit(self, fn: Callable[[CommentedMap], None]) -> Config:
        async with self._lock:
            return await asyncio.to_thread(self._edit, fn)

    def _edit(self, fn: Callable[[CommentedMap], None]) -> Config:
        if not self.writable:
            raise EditError(f"the config file {self.path} isn't writable by llmanifold")
        y = self._yaml()
        old = self.path.read_text(encoding="utf-8")
        doc = y.load(old) or CommentedMap()
        fn(doc)
        buf = io.StringIO()
        y.dump(doc, buf)
        new = buf.getvalue()
        try:
            cfg = parse(yaml.safe_load(new) or {}, str(self.path))
        except ConfigError as e:
            raise EditError(str(e)) from None
        backup = self.path.with_name(f"{self.path.name}.bak-{time.time() * 1000:.0f}")
        backup.write_text(old, encoding="utf-8")
        shutil.copymode(self.path, backup)
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        tmp.write_text(new, encoding="utf-8")
        shutil.copymode(self.path, tmp)
        os.replace(tmp, self.path)
        for stale in sorted(self.path.parent.glob(f"{self.path.name}.bak-*"))[:-KEEP_BACKUPS]:
            stale.unlink(missing_ok=True)
        return cfg

    # ---------------------------------------------------------------- keys
    def _key_path(self, endpoint: str) -> Path:
        return self.keys_dir / (re.sub(r"[^A-Za-z0-9._-]", "_", endpoint) + ".key")

    def _write_key(self, endpoint: str, key: str) -> Path:
        self.keys_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.keys_dir, 0o700)
        p = self._key_path(endpoint)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key.strip() + "\n")
        os.chmod(p, 0o600)
        return p

    # ---------------------------------------------------------------- endpoints ("models" in the UI)
    async def save_endpoint(self, name: str, fields: dict, *, create: bool, key: str | None = None,
                            clear_key: bool = False) -> Config:
        name = _check_name(name, "model")
        fields = dict(fields)
        via = str(fields.get("provider") or "").strip() or None
        chain = fields.pop("chain", None) if "chain" in fields else None
        as_chain = chain is not None          # the caller says which of the two this is; None: leave it as it is
        if chain:
            # steps that go to flows: no address, key or model name of its own
            extra = sorted(k for k, v in fields.items() if k not in CHAIN_FIELDS and v not in (None, "", {}, False))
            if extra or key:
                raise EditError(f"a chain is only its steps: it can't also have {extra or ['key']}")
            fields = {"chain": chain, **{k: v for k, v in fields.items() if k in CHAIN_FIELDS}}
            via, clear_key = None, False
        elif as_chain:
            raise EditError("a chain needs at least one step")
        elif via:
            # the connection comes from the provider: drop whatever the form sent for it
            for f in CONNECTION_FIELDS:
                fields.pop(f, None)
            key, clear_key = None, True
        elif create and not str(fields.get("url") or "").strip() and fields.get("dialect") not in HARNESS_DIALECTS:
            raise EditError("a URL, or a provider to take it from, is required")
        if "dialect" in fields and fields["dialect"] not in DIALECTS:
            raise EditError(f"API type must be one of {DIALECTS}")
        if fields.get("probe") not in (None, "", *PROBES):
            raise EditError(f"health check must be one of {PROBES}")
        key_file = self._write_key(name, key) if key else None

        def fn(doc: CommentedMap) -> None:
            eps = _section(doc, "endpoints")
            if create and name in eps:
                raise EditError(f"there's already a model called {name!r}")
            if not create and name not in eps:
                raise EditError(f"no model called {name!r}")
            ep = eps.get(name) if not create else CommentedMap()
            if ep is None:
                ep = CommentedMap()
            if not create and as_chain and not ep.get("chain"):
                raise EditError(f"{name} is a model, not a chain: add the chain under another name")
            _apply_fields(ep, fields, ENDPOINT_FIELDS)
            if via:
                for f in CONNECTION_FIELDS:
                    ep.pop(f, None)
            if key_file or clear_key:
                for k in ("key", "key_env", "key_file"):
                    ep.pop(k, None)
                if key_file:
                    _put(ep, "key_file", str(key_file))
            if create:
                _put(eps, name, ep)

        cfg = await self.edit(fn)
        if clear_key:
            self._key_path(name).unlink(missing_ok=True)
        return cfg

    async def delete_endpoint(self, name: str, *, force: bool = False) -> Config:
        def fn(doc: CommentedMap) -> None:
            eps = _section(doc, "endpoints")
            if name not in eps:
                raise EditError(f"no model called {name!r}")
            using = _flows_using(doc, name)
            if using and not force:
                raise EditError(f"{name} is used by {', '.join(using)}; remove it from those flows first")
            for flow in using:
                m = doc["models"][flow]
                for role in ("pool", "fallback"):
                    if name in list(m.get(role) or []):
                        m[role] = _flow_seq([x for x in m[role] if x != name])
                _drop_limits(m, name)
                if not list(m.get("pool") or []) and not list(m.get("fallback") or []):
                    raise EditError(f"removing {name} would leave {flow} with nothing to route to; "
                                    "delete that flow first")
            del eps[name]

        cfg = await self.edit(fn)
        self._key_path(name).unlink(missing_ok=True)
        return cfg

    # ---------------------------------------------------------------- providers (API accounts)
    async def save_provider(self, name: str, fields: dict, *, create: bool, key: str | None = None,
                            clear_key: bool = False) -> Config:
        name = _check_name(name, "provider")
        fields = dict(fields)
        if create and not str(fields.get("url") or "").strip() and fields.get("dialect") not in HARNESS_DIALECTS:
            raise EditError("a URL is required")
        if "dialect" in fields and fields["dialect"] not in DIALECTS:
            raise EditError(f"API type must be one of {DIALECTS}")
        key_file = self._write_key("provider-" + name, key) if key else None

        def fn(doc: CommentedMap) -> None:
            pvs = _providers_section(doc)
            if create and name in pvs:
                raise EditError(f"there's already a provider called {name!r}")
            if not create and name not in pvs:
                raise EditError(f"no provider called {name!r}")
            pv = pvs.get(name) if not create else CommentedMap()
            if pv is None:
                pv = CommentedMap()
                pvs[name] = pv
            _apply_fields(pv, fields, PROVIDER_FIELDS)
            if key_file or clear_key:
                for k in ("key", "key_env", "key_file"):
                    pv.pop(k, None)
                if key_file:
                    _put(pv, "key_file", str(key_file))
            if create:
                _put(pvs, name, pv)

        cfg = await self.edit(fn)
        if clear_key:
            self._key_path("provider-" + name).unlink(missing_ok=True)
        return cfg

    async def delete_provider(self, name: str) -> Config:
        def fn(doc: CommentedMap) -> None:
            pvs = doc.get("providers") or {}
            if name not in pvs:
                raise EditError(f"no provider called {name!r}")
            using = [n for n, e in (doc.get("endpoints") or {}).items() if (e or {}).get("provider") == name]
            if using:
                raise EditError(f"{', '.join(using)} {'comes' if len(using) == 1 else 'come'} from {name}; "
                                "remove or move those models first")
            del pvs[name]
            if not pvs:
                del doc["providers"]

        cfg = await self.edit(fn)
        self._key_path("provider-" + name).unlink(missing_ok=True)
        return cfg

    # ---------------------------------------------------------------- flows ("models" in the config)
    async def save_flow(self, name: str, fields: dict, *, create: bool, rename: str | None = None,
                        default: bool | None = None) -> Config:
        """Create or edit a flow. `rename` gives it a new name (default_model follows it);
        `default` True makes it the default flow, False stops it being the default."""
        name = _check_name(name, "alias flow")
        if rename is not None:
            rename = _check_name(rename, "alias flow")

        def fn(doc: CommentedMap) -> None:
            flows = _section(doc, "models")
            if create and name in flows:
                raise EditError(f"there's already a flow called {name!r}")
            if not create and name not in flows:
                raise EditError(f"no flow called {name!r}")
            m = flows.get(name) if not create else CommentedMap()
            if m is None:
                m = CommentedMap()
                flows[name] = m
            _apply_fields(m, fields, FLOW_FIELDS, LIST_FIELDS)
            if create and "pool" not in m:
                m["pool"] = _flow_seq([])
            if create:
                _put(flows, name, m)
            final = name
            if rename and rename != name:
                if rename in flows:
                    raise EditError(f"there's already a flow called {rename!r}")
                pos = list(flows).index(name)
                del flows[name]
                flows.insert(pos, rename, m)
                if doc.get("default_model") == name:
                    doc["default_model"] = rename
                final = rename
            if default:
                _put(doc, "default_model", final)
            elif default is False and "default_model" in doc:
                current = doc["default_model"]
                if current == final or current in list(m.get("aliases") or []):
                    del doc["default_model"]

        return await self.edit(fn)

    # ---------------------------------------------------------------- where the API listens
    async def set_listen(self, api: str, require_tokens: bool = False) -> Config:
        """`require_tokens`: flows that don't say otherwise need a token, the ones added later included."""
        def fn(doc: CommentedMap) -> None:
            listen = doc.get("listen")
            if not isinstance(listen, dict):
                listen = CommentedMap()
                doc.insert(0, "listen", listen)
            listen["api"] = api
            if require_tokens:
                doc["default_auth"] = "token"

        return await self.edit(fn)

    # ---------------------------------------------------------------- setup (agent CLIs found on this host)
    async def apply_setup(self, items: list[dict]) -> tuple[Config, dict]:
        """Add agent CLIs and engines in one write. For a CLI: its provider (unless it is there
        already), an endpoint per model and a flow per endpoint. For an engine (an item with a
        url): an endpoint at that address per model, and a flow per endpoint. A model that is
        already an endpoint is left as it is. Returns the new config and what was added."""
        added: dict[str, list[str]] = {"providers": [], "endpoints": [], "flows": []}

        def add_flow(flows: CommentedMap, name: str, aliases: list) -> None:
            if name in flows:
                return
            used = set(flows) | {a for f in flows.values() for a in list((f or {}).get("aliases") or [])}
            flow = CommentedMap()
            _apply_fields(flow, {"aliases": [a for a in aliases if a not in used], "pool": [name]},
                          FLOW_FIELDS, LIST_FIELDS)
            _put(flows, name, flow)
            added["flows"].append(name)

        def fn(doc: CommentedMap) -> None:
            for key in added:
                added[key].clear()
            for item in items:
                if item.get("url"):
                    eps, flows = _section(doc, "endpoints"), _section(doc, "models")
                    for m in item["models"]:
                        name = _check_name(m["name"], "model")
                        if name not in eps:
                            ep = CommentedMap()
                            _apply_fields(ep, {"url": item["url"], "dialect": item["dialect"], "model": m.get("model"),
                                               "max_concurrency": item["max_concurrency"], "probe": "models"},
                                          ENDPOINT_FIELDS)
                            _put(eps, name, ep)
                            added["endpoints"].append(name)
                        add_flow(flows, name, [])
                    continue
                if item["dialect"] not in HARNESS_DIALECTS:
                    raise EditError(f"{item['dialect']!r} isn't an agent CLI")
                pname = _check_name(item["provider"], "provider")
                pvs = _providers_section(doc)
                if pname not in pvs:
                    pv = CommentedMap()
                    _apply_fields(pv, {"dialect": item["dialect"], "max_concurrency": item["max_concurrency"],
                                       "probe": "none", "metered": False}, PROVIDER_FIELDS)
                    _put(pvs, pname, pv)
                    added["providers"].append(pname)
                elif (pvs[pname] or {}).get("dialect") != item["dialect"]:
                    raise EditError(f"provider {pname!r} is not a {item['dialect']} provider")
                eps, flows = _section(doc, "endpoints"), _section(doc, "models")
                for m in item["models"]:
                    name = _check_name(m["name"], "model")
                    if name not in eps:
                        ep = CommentedMap()
                        _apply_fields(ep, {"model": m.get("model"), "max_concurrency": item["max_concurrency"],
                                           "reasoning_effort": m.get("reasoning_effort"), "provider": pname},
                                      ENDPOINT_FIELDS)
                        _put(eps, name, ep)
                        added["endpoints"].append(name)
                    add_flow(flows, name, m.get("aliases") or [])

        cfg = await self.edit(fn)
        return cfg, added

    async def delete_flow(self, name: str) -> Config:
        def fn(doc: CommentedMap) -> None:
            flows = _section(doc, "models")
            if name not in flows:
                raise EditError(f"no flow called {name!r}")
            default = doc.get("default_model")
            if default and (default == name or default in list((flows[name] or {}).get("aliases") or [])):
                raise EditError(f"{name} is the default flow (default_model); point default_model elsewhere first")
            del flows[name]

        return await self.edit(fn)

    async def add_member(self, flow: str, endpoint: str, role: str) -> Config:
        if role not in ("pool", "fallback"):
            raise EditError("role must be pool or fallback")

        def fn(doc: CommentedMap) -> None:
            flows = _section(doc, "models")
            if flow not in flows:
                raise EditError(f"no flow called {flow!r}")
            if endpoint not in (doc.get("endpoints") or {}):
                raise EditError(f"no model called {endpoint!r}")
            m = flows[flow]
            for r in ("pool", "fallback"):
                if endpoint in list(m.get(r) or []):
                    raise EditError(f"{endpoint} is already in {flow}")
            _put(m, role, _flow_seq(list(m.get(role) or []) + [endpoint]))

        return await self.edit(fn)

    async def set_member_limits(self, flow: str, endpoint: str, values: dict) -> Config:
        """A flow's own limits for one of its models; a None or blank value goes back to the model's."""
        unknown = set(values) - set(MEMBER_LIMITS)
        if unknown:
            raise EditError(f"can't set {sorted(unknown)} here")

        def fn(doc: CommentedMap) -> None:
            flows = _section(doc, "models")
            if flow not in flows:
                raise EditError(f"no flow called {flow!r}")
            m = flows[flow]
            if endpoint not in list(m.get("pool") or []) + list(m.get("fallback") or []):
                raise EditError(f"{endpoint} isn't in {flow}")
            lim = m.get("limits")
            if not isinstance(lim, dict):
                lim = CommentedMap()
            entry = lim.get(endpoint)
            if not isinstance(entry, dict):
                entry = CommentedMap()
            for k in MEMBER_LIMITS:
                if k not in values:
                    continue
                v = values[k]
                if v is None or v == "":
                    entry.pop(k, None)
                else:
                    try:
                        entry[k] = float(v) if k == "first_token_timeout" else int(v)
                    except (TypeError, ValueError):
                        raise EditError(f"{k} must be a number") from None
            if entry:
                entry.fa.set_flow_style()
                lim[endpoint] = entry
            elif endpoint in lim:
                del lim[endpoint]
            if lim:
                _put(m, "limits", lim)
            else:
                m.pop("limits", None)

        return await self.edit(fn)

    async def remove_member(self, flow: str, endpoint: str) -> Config:
        def fn(doc: CommentedMap) -> None:
            flows = _section(doc, "models")
            if flow not in flows:
                raise EditError(f"no flow called {flow!r}")
            m = flows[flow]
            found = False
            for r in ("pool", "fallback"):
                items = list(m.get(r) or [])
                if endpoint in items:
                    m[r] = _flow_seq([x for x in items if x != endpoint])
                    found = True
            if not found:
                raise EditError(f"{endpoint} isn't in {flow}")
            _drop_limits(m, endpoint)
            if not list(m.get("pool") or []) and not list(m.get("fallback") or []):
                raise EditError(f"{endpoint} is the last model in {flow}; delete the flow instead")

        return await self.edit(fn)
