"""The tray app: llmanifold with an icon by the clock instead of a console window.

    llmanifold tray [-c config.yaml]        (or the windowless `llmanifoldw`)
    llmanifold tray --attach [URL]          (only the icon, for a llmanifold that is already running)

It runs the same server as `llmanifold serve`, in this process, and adds an icon whose
menu opens the dashboard, shows what is left of each plan's allowance (as last
reported: a CLI says so with each reply), pauses and resumes models, switches starting
with the session on and off, and restarts or quits. The first start, with nothing
configured yet, opens the Setup page. Needs the `tray` extra (pystray and Pillow).

Where something else runs the server (a systemd service, most often on Linux), the icon
is attached to it: the same menu without what belongs to whoever runs it, and closing the
icon leaves the server alone. On Linux the menu needs PyGObject with GTK or AppIndicator;
without them the icon still shows the state, and a click opens the dashboard.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import logging.handlers
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from . import __version__, host
from .config import Config, ConfigError, load

log = logging.getLogger("llmanifold.tray")
POLL = 3.0        # seconds between looks at the server's status
TIP_MAX = 120     # Windows cuts a tray tooltip at 127 characters


# ---------------------------------------------------------------- what the menu says (no GUI needed)

def _span(seconds) -> str:
    s = float(seconds or 0)
    if s >= 6 * 86400:
        return "weekly"
    if s >= 86400:
        return f"{round(s / 86400)}-day"
    if s >= 3600:
        return f"{round(s / 3600)}-hour"
    return f"{round(s / 60)}-minute" if s else ""


def _in(seconds: float) -> str:
    if seconds >= 172800:
        return f"{round(seconds / 86400)}d"
    if seconds >= 3600:
        return f"{round(seconds / 3600)}h"
    return f"{max(1, round(seconds / 60))}m"


def _ago(ts, now: float) -> str:
    s = max(0.0, now - float(ts))
    if s < 90:
        return "just now"
    return f"{_in(s)} ago"


def quota_text(quota: list | None, now: float | None = None) -> str:
    """A plan's allowance in words: "96% of 5-hour quota left, resets in 3h"."""
    now = time.time() if now is None else now
    rows = [q for q in quota or [] if q.get("used_percent") is not None]
    spans = [_span(q.get("window_seconds")) for q in rows]
    parts = []
    for q, span in zip(rows, spans):
        left = max(0, 100 - round(float(q["used_percent"])))
        # two windows of one length (a week of everything, a week of one model): say which
        if q.get("scope") and (not span or spans.count(span) > 1):
            span = f"{span} {q['scope']}".strip()
        text = f"{left}% of {span} quota left" if span else f"{left}% of quota left"
        wait = float(q["reset_at"]) - now if q.get("reset_at") else 0
        parts.append(text + (f", resets in {_in(wait)}" if wait > 0 else ""))
    return " · ".join(parts)


def balance_text(balance: list | None) -> str:
    sym = {"USD": "$", "CNY": "¥"}
    parts = []
    for b in balance or []:
        try:
            amount = f"{float(b.get('amount')):.2f}"
        except (TypeError, ValueError):
            amount = str(b.get("amount"))
        cur = str(b.get("currency") or "")
        parts.append(sym[cur] + amount if cur in sym else f"{amount} {cur}".strip())
    return " + ".join(parts) + " left" if parts else ""


def usage_lines(status: dict | None, now: float | None = None) -> list[str]:
    """One line per account that has said what is left: a provider, or a model with its own key."""
    now = time.time() if now is None else now
    lines: dict[str, str] = {}
    for e in (status or {}).get("endpoints") or []:
        account = e.get("provider") or e["name"]
        if account in lines:
            continue
        what = " · ".join(t for t in (balance_text(e.get("balance")), quota_text(e.get("quota"), now)) if t)
        if what:
            when = f"  ({_ago(e['quota_at'], now)})" if e.get("quota") and e.get("quota_at") else ""
            lines[account] = f"{account}: {what}{when}"
    return list(lines.values())


def model_label(e: dict) -> str:
    if e.get("draining"):
        state = "paused"
    elif not e.get("healthy"):
        state = "not answering"
    elif e.get("inflight"):
        state = f"busy {e['inflight']}/{e.get('max_concurrency') or '?'}"
    else:
        state = "idle"
    return f"{e['name']}  ·  {state}"


def icon_state(status: dict | None) -> str:
    if not status:
        return "stopped"
    eps = status.get("endpoints") or []
    if any(not e.get("healthy") and not e.get("draining") for e in eps):
        return "trouble"
    return "busy" if any(e.get("inflight") for e in eps) else "idle"


def tooltip(status: dict | None) -> str:
    if not status:
        return "llmanifold: not running"
    eps = status.get("endpoints") or []
    if not eps:
        return "llmanifold: setup needed"
    busy = sum(e.get("inflight") or 0 for e in eps)
    head = f"llmanifold: {len(eps)} model{'s' if len(eps) != 1 else ''}" + (f", {busy} running" if busy else "")
    text = "\n".join([head, *usage_lines(status)])
    return text if len(text) <= TIP_MAX else text[:TIP_MAX - 3] + "..."


# ---------------------------------------------------------------- the server, in a thread of this process

class Server:
    """`llmanifold serve` on its own thread and event loop, so the icon can have the main one."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.error: BaseException | None = None
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._thread = threading.Thread(target=self._run, name="llmanifold-server", daemon=True)

    def start(self, timeout: float = 30.0) -> bool:
        """Start it and wait until it listens. False (with `error` set) when it couldn't."""
        self._thread.start()
        self._ready.wait(timeout)
        return self.error is None and self._thread.is_alive()

    def _run(self) -> None:
        from .apps import serve
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._task = loop.create_task(serve(self.cfg, on_ready=lambda core: self._ready.set(), tray=True))
        try:
            loop.run_until_complete(self._task)
        except asyncio.CancelledError:
            pass
        except BaseException as e:          # noqa: BLE001 - reported to the person, then we stop
            self.error = e
            log.exception("the server stopped")
        finally:
            self._ready.set()
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()

    def stop(self, timeout: float = 20.0) -> None:
        if self._loop and self._task and not self._task.done():
            self._loop.call_soon_threadsafe(self._task.cancel)
        if self._thread.is_alive():
            self._thread.join(timeout)


def _call(base: str, path: str, method: str = "GET", body: dict | None = None, timeout: float = 5.0):
    """The admin API as JSON, or None when it doesn't answer."""
    req = urllib.request.Request(base.rstrip("/") + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    # a proxy set for this session is no way to reach a server on this computer
    local = host.is_local(urllib.parse.urlsplit(base).netloc)
    opener = urllib.request.build_opener(*([urllib.request.ProxyHandler({})] if local else []))
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read() or b"null")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _tell(text: str) -> None:
    """Say something that can't go unseen: there is no console to print it on."""
    log.error(text)
    if host.WINDOWS:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "llmanifold", 0x10)


def _logging(cfg: Config) -> Path:
    path = Path(cfg.data_dir).expanduser() / "llmanifold.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [logging.handlers.RotatingFileHandler(
        path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")]
    if sys.stderr is not None and sys.stderr.isatty():
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=handlers, force=True)
    return path


# ---------------------------------------------------------------- the icon

class Tray:
    """The icon and its menu. With `attach` (an admin address) the server there is somebody else's
    to run, and `cfg` is None."""

    def __init__(self, config_path: str | None, cfg: Config | None, log_path: Path, attach: str | None = None) -> None:
        self.config_path, self.cfg, self.log_path, self.attached = config_path, cfg, log_path, attach
        self.admin = attach.rstrip("/") if attach else host.local_url(cfg.admin_listen, "")
        self.server: Server | None = None
        self.status: dict | None = None
        self.icon = None
        self._shown = ("", "")           # the icon state and menu text last drawn
        self._quit = threading.Event()

    # ---- actions
    def open(self, fragment: str = "") -> None:
        webbrowser.open(self.admin + "/" + fragment)

    def start_server(self) -> bool:
        self.server = Server(self.cfg)
        if self.server.start():
            return True
        why = self.server.error
        _tell(f"llmanifold couldn't start: {why or 'it did not come up in time'}\n\n"
              f"API {self.cfg.api_listen}, dashboard {self.cfg.admin_listen}. Another program may be using "
              f"one of those ports.\nLog: {self.log_path}")
        return False

    def restart(self) -> None:
        if self.server:
            self.server.stop()
        try:
            self.cfg = load(self.config_path)
        except (ConfigError, OSError) as e:
            _tell(f"The config file has an error, so llmanifold wasn't started again:\n{e}")
            self.status = None
            return
        self.admin = host.local_url(self.cfg.admin_listen, "")
        self.start_server()
        self.refresh()

    def toggle_pause(self, name: str, paused: bool) -> None:
        _call(self.admin, f"/api/endpoints/{urllib.parse.quote(name, safe='')}/{'resume' if paused else 'pause'}",
              "POST", {})
        self.refresh()

    def toggle_autostart(self) -> None:
        try:
            host.set_autostart(not host.autostart_enabled(), self.config_path, self.attached)
        except OSError as e:
            _tell(f"Couldn't change starting with the session: {e}")
        if self.icon:
            self.icon.update_menu()

    def quit(self) -> None:
        self._quit.set()
        if self.icon:
            self.icon.stop()

    # ---- drawing
    def title(self) -> str:
        """The tooltip, in letters the icon's backend can take (plain X11 titles are Latin-1)."""
        text = tooltip(self.status)
        import pystray
        if pystray.Icon.__module__.endswith("_xorg"):
            text = text.encode("latin-1", "replace").decode("latin-1")
        return text

    def menu(self):
        import pystray
        Item, Menu = pystray.MenuItem, pystray.Menu
        st = self.status
        eps = (st or {}).get("endpoints") or []
        head = f"llmanifold {__version__}" + ("" if st else "  ·  not running")
        usage = usage_lines(st)
        items = [Item(head, lambda: self.open(), default=True),
                 Item("Open dashboard", lambda: self.open()),
                 Item("Setup", lambda: self.open("#setup")),
                 Menu.SEPARATOR]
        if usage:
            items += [Item(line, lambda: self.open()) for line in usage]
        else:
            items.append(Item("No plan usage reported yet" if eps else "Nothing set up yet", None, enabled=False))
        if eps:
            items.append(Item("Models", Menu(*[
                Item(model_label(e), (lambda n, p: lambda: self.toggle_pause(n, p))(e["name"], bool(e.get("draining"))),
                     checked=(lambda p: lambda item: not p)(bool(e.get("draining"))))
                for e in eps])))
        items.append(Menu.SEPARATOR)
        if host.autostart_supported():
            items.append(Item("Show this icon when I sign in" if self.attached else "Start when I sign in",
                              lambda: self.toggle_autostart(),
                              checked=lambda item: host.autostart_enabled()))
        if self.attached:
            return [*items, Item("Close this icon", lambda: self.quit())]
        items += [Item("Open config folder", lambda: host.open_path(Path(self.config_path).resolve().parent)),
                  Item("Open log", lambda: host.open_path(self.log_path)),
                  Item("Restart llmanifold", lambda: threading.Thread(target=self.restart, daemon=True).start()),
                  Item("Quit", lambda: self.quit())]
        return items

    def refresh(self) -> None:
        """Look at the server and redraw the icon and menu if anything shown has changed."""
        from . import icon as art
        self.status = _call(self.admin, "/api/status", timeout=4)
        if self.icon is None:
            return
        state = icon_state(self.status)
        text = tooltip(self.status) + "|" + "|".join(model_label(e) for e in (self.status or {}).get("endpoints") or [])
        if state != self._shown[0]:
            self.icon.icon = art.render(64, state)
        if (state, text) != self._shown:
            self.icon.title = self.title()
            self.icon.update_menu()
        self._shown = (state, text)

    def _watch(self) -> None:
        while not self._quit.wait(POLL):
            try:
                self.refresh()
            except Exception:      # noqa: BLE001 - a bad poll must not end the watcher
                log.exception("status poll")

    def run(self, open_browser: bool, startup: bool) -> int:
        import pystray
        from . import icon as art
        if not self.attached and not self.start_server():
            return 1
        self.status = _call(self.admin, "/api/status", timeout=4)
        needs_setup = bool(self.status and self.status.get("setup_needed"))
        # started by hand: show the dashboard. Started with the session: stay out of the way,
        # unless there is nothing set up yet
        if open_browser and (needs_setup or not startup):
            self.open("#setup" if needs_setup else "")
        self.icon = pystray.Icon("llmanifold", art.render(64, icon_state(self.status)), self.title(),
                                 menu=pystray.Menu(self.menu))

        def ready(icon) -> None:
            icon.visible = True
            threading.Thread(target=self._watch, name="llmanifold-tray-watch", daemon=True).start()

        try:
            self.icon.run(setup=ready)
        finally:
            self._quit.set()
            if self.server:
                self.server.stop()
        return 0


def _no_desktop() -> str | None:
    """Why an icon can't be shown here (pystray looks for a desktop as it is imported), or None."""
    try:
        import pystray  # noqa: F401
    except Exception as e:      # noqa: BLE001 - each backend fails in its own way
        return str(e) or type(e).__name__
    return None


def _only_icon(admin: str):
    """A lock held while an attached icon is up, so that asking twice does not show two. None when
    there is one already."""
    name = "".join(c if c.isalnum() else "-" for c in admin.split("://", 1)[-1])
    path = host.data_dir() / f"tray-{name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        if host.WINDOWS:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _attach(admin: str, open_browser: bool, startup: bool) -> int:
    """Show an icon for the llmanifold at `admin`, running or not yet: it catches up when that starts."""
    lock = _only_icon(admin)
    if lock is None:
        log.info("there is an icon for %s already", admin)
        if open_browser and not startup:
            webbrowser.open(admin + "/")
        return 0
    with lock:
        return Tray(None, None, Path(lock.name), attach=admin).run(open_browser, startup)


def run(config: str | None, startup: bool = False, open_browser: bool = True, attach: str | None = None) -> int:
    for name in ("stdout", "stderr"):           # a windowless Python has neither: give logging and
        if getattr(sys, name) is None:          # argparse somewhere harmless to write
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    why = _no_desktop()
    if why:
        _tell(f"There is no desktop here to show a tray icon on ({why}).\n"
              "On a server, run: llmanifold serve")
        return 1
    if attach:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        return _attach(attach.rstrip("/"), open_browser, startup)
    path = host.resolve_config(config, create=True)
    try:
        cfg = load(path)
    except (ConfigError, OSError) as e:
        _tell(f"llmanifold's config file has an error:\n{path}\n\n{e}")
        return 1
    log_path = _logging(cfg)
    admin = host.local_url(cfg.admin_listen, "")
    already = _call(admin, "/api/status", timeout=2)
    if already and "endpoints" in already:
        log.info("llmanifold is already running at %s", admin)
        how = _call(admin, "/api/system", timeout=5) or {}
        if (how.get("tray") or {}).get("running") is False:      # run by a service or in a terminal: no icon yet
            return _attach(admin, open_browser, startup)
        # its icon is by the clock: just bring up its dashboard
        if open_browser and not startup:
            webbrowser.open(admin + ("/#setup" if already.get("setup_needed") else "/"))
        return 0
    return Tray(path, cfg, log_path).run(open_browser, startup)


def main(argv: list[str] | None = None) -> int:
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    p = argparse.ArgumentParser(prog="llmanifoldw", description="llmanifold with a tray icon and no console window.")
    p.add_argument("-c", "--config")
    p.add_argument("--startup", action="store_true",
                   help="started with the session: only open a browser when setup is still to do")
    p.add_argument("--no-open", action="store_true", help="never open a browser")
    p.add_argument("--attach", nargs="?", const=host.DEFAULT_ADMIN, metavar="URL",
                   help="only show an icon, for the llmanifold already running at this admin address "
                        f"(default {host.DEFAULT_ADMIN})")
    args = p.parse_args(argv)
    if not host.tray_available():
        _tell("The tray app needs two more packages:\n\npip install \"llmanifold[tray]\"")
        return 1
    return run(args.config, startup=args.startup, open_browser=not args.no_open, attach=args.attach)


if __name__ == "__main__":
    sys.exit(main())
