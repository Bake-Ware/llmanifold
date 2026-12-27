"""Command line: run the server, check a config, poke a running instance.

    llmanifold serve  [-c config.yaml] [--open]
    llmanifold tray   [-c config.yaml]      # the same, with a tray icon and no console (pip install 'llmanifold[tray]')
    llmanifold check  [-c config.yaml]

With no -c: $LLMANIFOLD_CONFIG, else ./config.yaml when there is one, else this user's own
config, which a first `serve` or `tray` writes (see llmanifold.host).
    llmanifold ctl status | endpoints | models | queue | requests [N] | drain NAME | undrain NAME | reload
    llmanifold rook-caps          # custom-cap definitions for a build-167 Rook worker
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import sys
import urllib.error
import urllib.request

from . import __version__, host
from .config import ConfigError, load

DEFAULT_ADMIN = host.DEFAULT_ADMIN


def _admin(url: str, path: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url.rstrip("/") + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return {"ok": False, "status": e.code, **json.loads(e.read() or b"{}")}
        except ValueError:
            return {"ok": False, "status": e.code}
    except urllib.error.URLError as e:
        return {"ok": False, "error": f"llmanifold admin API not reachable at {url}: {e.reason}"}


def _summary(st: dict) -> dict:
    if st.get("ok") is False:
        return st
    return {"version": st["version"], "uptime_s": st["uptime"], "reload_error": st["reload_error"],
            "counters": st["counters"],
            "endpoints": [{k: e[k] for k in ("name", "healthy", "draining", "inflight", "max_concurrency",
                                              "tps", "requests", "errors", "metered")} for e in st["endpoints"]],
            "models": [{k: m[k] for k in ("name", "aliases", "pool", "fallback", "auth", "queued")}
                       for m in st["models"]],
            "queue": st["queue"]}


def cmd_ctl(args) -> int:
    a, url = args.action, args.admin
    if a == "status":
        out = _summary(_admin(url, "/api/status"))
    elif a == "endpoints":
        st = _admin(url, "/api/status")
        out = st if st.get("ok") is False else st["endpoints"]
    elif a == "models":
        st = _admin(url, "/api/status")
        out = st if st.get("ok") is False else st["models"]
    elif a == "queue":
        st = _admin(url, "/api/status")
        out = st if st.get("ok") is False else st["queue"]
    elif a == "requests":
        n = int(args.arg or 20)
        out = _admin(url, f"/api/requests?limit={n}")
    elif a in ("drain", "undrain"):
        if not args.arg:
            print(f"usage: llmanifold ctl {a} ENDPOINT", file=sys.stderr)
            return 2
        out = _admin(url, f"/api/endpoints/{args.arg}/{a}", "POST", {})
    elif a == "reload":
        out = _admin(url, "/api/reload", "POST", {})
    else:
        print(f"unknown action {a}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=None if args.compact else 2, default=str))
    return 0 if not (isinstance(out, dict) and out.get("ok") is False) else 1


def rook_caps(binary: str, admin: str) -> dict:
    """Definitions for Rook's `customcap.add` on build-167 workers (caps appear as cmd.<name>)."""
    base = f"{binary} ctl --compact --admin {admin}"
    return {
        "llmanifold-status": {"command": f"{base} status", "args": [],
                              "description": "llmanifold: endpoints (health, load, tok/s), models, queue, counters.",
                              "timeout": 15.0},
        "llmanifold-requests": {"command": f"{base} requests {{n}}", "args": ["n"],
                                "description": "llmanifold: last n requests (endpoint, tokens, TTFT, fallbacks).",
                                "timeout": 15.0},
        "llmanifold-drain": {"command": f"{base} drain {{endpoint}}", "args": ["endpoint"],
                             "description": "llmanifold: stop sending new requests to an endpoint (in-flight ones finish).",
                             "timeout": 15.0},
        "llmanifold-undrain": {"command": f"{base} undrain {{endpoint}}", "args": ["endpoint"],
                               "description": "llmanifold: put a drained endpoint back in service.",
                               "timeout": 15.0},
        "llmanifold-reload": {"command": f"{base} reload", "args": [],
                              "description": "llmanifold: re-read the config file now.", "timeout": 15.0},
    }


def cmd_rook_caps(args) -> int:
    binary = args.bin or shutil.which("llmanifold") or "llmanifold"
    caps = rook_caps(binary, args.admin)
    if args.format == "json":
        print(json.dumps(caps, indent=2))
    else:
        for name, c in caps.items():
            print(json.dumps({"cap": "customcap.add", "args": {"name": name, **c}}))
    return 0


def cmd_check(args) -> int:
    try:
        cfg = load(host.resolve_config(args.config))
    except (ConfigError, OSError) as e:
        print(f"config error: {e}", file=sys.stderr)
        return 1
    print(f"ok: {len(cfg.models)} models, {len(cfg.endpoints)} endpoints; api {cfg.api_listen}, admin {cfg.admin_listen}")
    for m in cfg.models.values():
        chain = " -> ".join([f"[{', '.join(m.pool)}]"] * bool(m.pool) + m.fallback)
        print(f"  {m.name}{' (' + ', '.join(m.aliases) + ')' if m.aliases else ''}: {chain}  auth={m.auth}")
    return 0


def cmd_serve(args) -> int:
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = load(host.resolve_config(args.config, create=True))
    except (ConfigError, OSError) as e:
        print(f"config error: {e}", file=sys.stderr)
        return 1
    from .apps import serve

    def ready(core) -> None:
        url = host.local_url(cfg.admin_listen, "/#setup" if not cfg.endpoints else "/")
        logging.getLogger("llmanifold").info("admin site: %s", url)
        if args.open:
            import webbrowser
            webbrowser.open(url)

    try:
        asyncio.run(serve(cfg, on_ready=ready))
    except KeyboardInterrupt:
        pass
    except OSError as e:      # most often: the port is taken, by another llmanifold or something else
        print(f"couldn't start: {e}\n(api {cfg.api_listen}, admin {cfg.admin_listen}; "
              "is llmanifold already running?)", file=sys.stderr)
        return 1
    return 0


def cmd_tray(args) -> int:
    if not host.tray_available():
        print("the tray app needs two more packages: pip install 'llmanifold[tray]'", file=sys.stderr)
        return 1
    from .tray import run
    return run(args.config, startup=args.startup, open_browser=not args.no_open, attach=args.attach)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="llmanifold", description="One front door for many LLM endpoints.",
                                epilog="With no -c: $LLMANIFOLD_CONFIG, else ./config.yaml if there is one, else "
                                       f"{host.default_config()} (written on a first start).")
    p.add_argument("--version", action="version", version=f"llmanifold {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the server")
    s.add_argument("-c", "--config", help="config file (default: see llmanifold --help)")
    s.add_argument("--log-level", default="info")
    s.add_argument("--open", action="store_true", help="open the admin site in a browser once it is up")
    s.set_defaults(func=cmd_serve)
    y = sub.add_parser("tray", help="run the server with a tray icon and no console window")
    y.add_argument("-c", "--config")
    y.add_argument("--startup", action="store_true",
                   help="started with the session: only open a browser when setup is still to do")
    y.add_argument("--no-open", action="store_true", help="never open a browser")
    y.add_argument("--attach", nargs="?", const=DEFAULT_ADMIN, metavar="URL",
                   help=f"only show an icon, for the llmanifold already running at this admin address ({DEFAULT_ADMIN})")
    y.set_defaults(func=cmd_tray)
    c = sub.add_parser("check", help="validate a config file")
    c.add_argument("-c", "--config")
    c.set_defaults(func=cmd_check)
    t = sub.add_parser("ctl", help="talk to a running instance's admin API")
    t.add_argument("action", choices=["status", "endpoints", "models", "queue", "requests", "drain", "undrain",
                                      "reload"])
    t.add_argument("arg", nargs="?")
    t.add_argument("--admin", default=DEFAULT_ADMIN)
    t.add_argument("--compact", action="store_true")
    t.set_defaults(func=cmd_ctl)
    r = sub.add_parser("rook-caps", help="print Rook customcap definitions (build-167 workers)")
    r.add_argument("--admin", default=DEFAULT_ADMIN)
    r.add_argument("--bin", help="path to the llmanifold executable on the worker")
    r.add_argument("--format", choices=["json", "calls"], default="json")
    r.set_defaults(func=cmd_rook_caps)
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
