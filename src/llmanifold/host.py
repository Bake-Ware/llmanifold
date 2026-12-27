"""llmanifold on a person's own computer: where its config and data live when no path
is given, the config a first start writes, and starting with the session.

A server install keeps using an explicit `-c` (see install.sh); this is for running it
at a desk, where `llmanifold` alone should come up ready to set up.
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

APP = "llmanifold"
WINDOWS = sys.platform == "win32"
MAC = sys.platform == "darwin"
DEFAULT_ADMIN = os.environ.get("LLMANIFOLD_ADMIN", "http://127.0.0.1:1240")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

STARTER = """\
# llmanifold config. The file is watched: model and flow changes apply without a
# restart, and the admin site writes the changes made there back to this file.
# Every option: https://github.com/Bake-Ware/llmanifold/blob/main/config.example.yaml

listen:
  api: 127.0.0.1:1234      # what clients point at. 127.0.0.1 is this computer only; 0.0.0.0 lets other devices in
  admin: 127.0.0.1:1240    # dashboard and setup. Keep it on this computer

data_dir: {data_dir}
"""


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def config_dir() -> Path:
    if WINDOWS:
        return Path(os.environ.get("APPDATA") or _home() / "AppData" / "Roaming") / APP
    if MAC:
        return _home() / "Library" / "Application Support" / APP
    return Path(os.environ.get("XDG_CONFIG_HOME") or _home() / ".config") / APP


def data_dir() -> Path:
    if WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA") or _home() / "AppData" / "Local") / APP / "data"
    if MAC:
        return _home() / "Library" / "Application Support" / APP / "data"
    return Path(os.environ.get("XDG_DATA_HOME") or _home() / ".local" / "share") / APP / "data"


def default_config() -> Path:
    return config_dir() / "config.yaml"


def resolve_config(given: str | None, create: bool = False) -> str:
    """The config file to use: the one named, else $LLMANIFOLD_CONFIG, else ./config.yaml when
    there is one, else this user's own (written on a first start when `create`)."""
    given = given or os.environ.get("LLMANIFOLD_CONFIG")
    if given:
        return given
    if Path("config.yaml").is_file():
        return "config.yaml"
    path = default_config()
    if create and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        data = data_dir()
        data.mkdir(parents=True, exist_ok=True)
        path.write_text(STARTER.format(data_dir=data.as_posix()), encoding="utf-8")
    return str(path)


def local_url(listen: str, path: str = "/") -> str:
    """A browser address on this computer for a `host:port` llmanifold listens on."""
    host, _, port = listen.rpartition(":")
    host = host.strip("[]")
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{'[' + host + ']' if ':' in host else host}:{port}{path}"


def is_local(listen: str) -> bool:
    """Whether a `host:port` can only be reached from this computer."""
    host = listen.rpartition(":")[0].strip("[]").lower()
    return host == "localhost" or host == "::1" or host.startswith("127.")


# ---------------------------------------------------------------- tray and starting with the session

def tray_available() -> bool:
    return all(importlib.util.find_spec(m) is not None for m in ("pystray", "PIL"))


def run_by_systemd() -> bool:
    """Whether this process is a systemd service itself (not merely started from a session of one)."""
    return os.environ.get("SYSTEMD_EXEC_PID") == str(os.getpid())


def tray_command(config: str | None = None, startup: bool = False, attach: str | None = None) -> list[str]:
    """The command that starts the tray app with no console window. `attach`: the admin address of
    a llmanifold that something else runs, to be shown an icon for."""
    here = Path(sys.executable).parent
    gui = here / ("llmanifoldw.exe" if WINDOWS else "llmanifoldw")
    if gui.is_file():
        cmd = [str(gui)]
    else:
        pyw = here / "pythonw.exe"
        cmd = [str(pyw) if WINDOWS and pyw.is_file() else sys.executable, "-m", "llmanifold.tray"]
    if startup:
        cmd.append("--startup")
    if attach:
        cmd += ["--attach", attach]
    elif config:
        cmd += ["-c", str(Path(config).resolve())]
    return cmd


def _desktop_exec(cmd: list[str]) -> str:
    """A command as the Exec line of a desktop entry, which has quoting rules of its own."""
    def arg(a: str) -> str:
        a = a.replace("%", "%%")
        if a and not re.search(r"""[\s"'\\><~|&;$*?#()`]""", a):
            return a
        # quoted for the command line first, then once more for the file, where a backslash is special too
        return '"' + re.sub(r'(["`$\\])', r"\\\1", a).replace("\\", "\\\\") + '"'
    return " ".join(arg(a) for a in cmd)


def _desktop_file() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or _home() / ".config") / "autostart" / f"{APP}.desktop"


def autostart_supported() -> bool:
    """Starting with the session is the tray app's job, where there is a session to start with."""
    return tray_available() and not MAC


def autostart_enabled() -> bool:
    if WINDOWS:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                winreg.QueryValueEx(k, APP)
            return True
        except OSError:
            return False
    return not MAC and _desktop_file().is_file()


def set_autostart(on: bool, config: str | None = None, attach: str | None = None) -> None:
    """Start the tray app when this user signs in (Windows: the user's Run key, the list Task
    Manager shows under Startup apps; Linux desktops: an XDG autostart entry). No admin rights. `attach`: only the icon, for a llmanifold that a service runs."""
    cmd = tray_command(config, startup=True, attach=attach)
    if WINDOWS:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            if on:
                winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, subprocess.list2cmdline(cmd))
            else:
                try:
                    winreg.DeleteValue(k, APP)
                except FileNotFoundError:
                    pass
        return
    if MAC:
        raise OSError("starting with the session isn't supported on macOS yet")
    f = _desktop_file()
    if not on:
        f.unlink(missing_ok=True)
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("[Desktop Entry]\nType=Application\nName=llmanifold\n"
                 "Comment=One front door for many LLM endpoints\n"
                 f"Exec={_desktop_exec(cmd)}\nTerminal=false\nX-GNOME-Autostart-enabled=true\n", encoding="utf-8")


def open_path(path: str | os.PathLike) -> None:
    """Show a file or folder with whatever this desktop opens it with."""
    if WINDOWS:
        os.startfile(str(path))      # noqa: S606 - a path of our own
    else:
        subprocess.Popen(["open" if MAC else "xdg-open", str(path)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
