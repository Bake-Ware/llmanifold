"""Setup: the agent CLIs found on this host, the config proposed for them, and running on a
person's own computer (default config, starting with the session, the tray's wording)."""
import asyncio
import os
import socket
import sys
from pathlib import Path

import aiohttp
import pytest
import yaml

from llmanifold import harness as H
from llmanifold import host, icon, tray
from llmanifold import setup as S
from llmanifold.apps import drop_outsiders, follow_listen, serve
from llmanifold.config import load
from llmanifold.proxy import Core
from llmanifold.store import Store
from test_harness import chat, clis  # noqa: F401 - the fake CLIs fixture


def on_disk(s) -> dict:
    return yaml.safe_load(Path(s.core.cfg.path).read_text(encoding="utf-8"))


def by_dialect(found: dict) -> dict:
    return {c["dialect"]: c for c in found["clis"]}


# ---------------------------------------------------------------- what the CLIs offer

async def test_claude_models_come_from_the_cli_not_a_list(clis):
    _, set_mode = clis
    cat = await H.catalog("claude-code")
    assert [m["id"] for m in cat] == ["opus", "claude-opus-9", "claude-fable-9-2", "haiku", "claude-opus-8"]
    opus = cat[0]
    assert opus["resolved"] == "claude-opus-9-1" and opus["name"] == "Opus 9.1" and "medium" in opus["efforts"]
    assert cat[-1]["legacy"] and not opus["legacy"]
    assert await H.models("claude-code") == [m["id"] for m in cat]
    set_mode("oldcli")                       # a CLI without that reply: the aliases its --help names
    assert [m["id"] for m in await H.catalog("claude-code")] == ["fable", "opus", "sonnet"]


async def test_status_remembers_the_model_list_until_forgotten(clis):
    _, set_mode = clis
    status = H.Status()
    first = await status.catalog("claude-code")
    set_mode("oldcli")
    assert await status.catalog("claude-code") == first
    status.forget("claude-code")
    assert len(await status.catalog("claude-code")) == 3


def test_plan_windows_are_read_from_their_names():
    assert H._window("five_hour") == {"window_seconds": 18000, "scope": None}
    assert H._window("seven_day_opus") == {"window_seconds": 604800, "scope": "opus"}
    assert H._window("something_new")["window_seconds"] is None


@pytest.mark.skipif(os.name != "nt", reason="npm's .cmd shims are a Windows thing")
def test_npm_shim_is_run_as_node_and_its_script(tmp_path):
    (tmp_path / "node.exe").write_bytes(b"")
    script = tmp_path / "node_modules" / "tool" / "bin" / "tool.js"
    script.parent.mkdir(parents=True)
    script.write_text("//")
    shim = tmp_path / "tool.cmd"
    shim.write_text('@ECHO off\nIF EXIST "%dp0%\\node.exe" (\n  SET "_prog=%dp0%\\node.exe"\n)\n'
                    '"%_prog%"  "%dp0%\\node_modules\\tool\\bin\\tool.js" %*\n')
    assert H.launcher(str(shim)) == [str(tmp_path / "node.exe"), str(script)]
    assert H.launcher(str(tmp_path / "node.exe")) == [str(tmp_path / "node.exe")]


# ---------------------------------------------------------------- the Setup page's API

async def test_setup_finds_clis_and_proposes_names(stack, clis):
    s = await stack({}, {})
    assert (await (await s.admin.get("/api/status")).json())["setup_needed"] is True
    found = await (await s.admin.get("/api/setup")).json()
    assert found["needed"] is True
    cli = by_dialect(found)
    claude = {m["id"]: m for m in cli["claude-code"]["models"]}
    assert cli["claude-code"]["installed"] and cli["claude-code"]["logged_in"] and cli["claude-code"]["version"] == "9.8.7"
    assert cli["claude-code"]["provider"] == {"name": "claude", "exists": False, "max_concurrency": 3}
    # the newest of each family takes the short name and starts ticked; it asks for the full id
    assert claude["opus"]["name"] == "opus" and claude["opus"]["model"] == "claude-opus-9-1"
    assert claude["opus"]["aliases"] == ["claude-opus-9-1"] and claude["opus"]["suggested"]
    assert claude["opus"]["reasoning_effort"] == "medium"
    assert claude["claude-fable-9-2"]["name"] == "fable" and claude["claude-fable-9-2"]["suggested"]
    assert claude["haiku"]["suggested"] and claude["haiku"]["reasoning_effort"] is None
    assert claude["claude-opus-9"]["name"] == "opus-9" and not claude["claude-opus-9"]["suggested"]
    assert claude["claude-opus-8"]["legacy"] and not claude["claude-opus-8"]["suggested"]
    assert [m["id"] for m in cli["codex-cli"]["models"]] == ["gpt-9"]
    oc = {m["id"]: m for m in cli["opencode"]["models"]}
    assert oc["box/qwen"]["name"] == "box-qwen" and oc["box/qwen"]["aliases"] == ["box/qwen"]
    assert all(m["suggested"] for m in oc.values())          # a short list is taken whole


async def test_signed_out_cli_is_reported_not_offered(stack, clis):
    _, set_mode = clis
    set_mode("signedout")
    s = await stack({}, {})
    cli = by_dialect(await (await s.admin.get("/api/setup")).json())
    assert cli["codex-cli"]["installed"] and cli["codex-cli"]["logged_in"] is False
    assert cli["codex-cli"]["models"] == [] and cli["codex-cli"]["sign_in"] == "codex login"


async def test_apply_writes_provider_models_and_flows_then_serves(stack, clis):
    calls, _ = clis
    s = await stack({}, {})
    cli = by_dialect(await (await s.admin.get("/api/setup")).json())
    picked = [m for m in cli["claude-code"]["models"] if m["suggested"]]
    r = await s.admin.post("/api/setup", json={"clis": [
        {"dialect": "claude-code", "max_concurrency": 2, "models": picked},
        {"dialect": "codex-cli", "models": []}]})
    assert r.status == 200, await r.text()
    assert (await r.json())["added"] == {"providers": ["claude"], "endpoints": ["opus", "fable", "haiku"],
                                         "flows": ["opus", "fable", "haiku"]}
    raw = on_disk(s)
    assert raw["providers"]["claude"] == {"dialect": "claude-code", "max_concurrency": 2, "probe": "none",
                                          "metered": False}
    assert raw["endpoints"]["opus"] == {"model": "claude-opus-9-1", "max_concurrency": 2,
                                        "reasoning_effort": "medium", "provider": "claude"}
    assert "reasoning_effort" not in raw["endpoints"]["haiku"]
    assert raw["models"]["fable"] == {"aliases": ["claude-fable-9-2"], "pool": ["fable"]}
    assert Path(s.core.cfg.path).read_text(encoding="utf-8").startswith("# test config")     # comments survive

    r = await s.api.post("/v1/chat/completions", json=chat(model="claude-fable-9-2"))   # by its full id
    assert r.status == 200, await r.text()
    assert (await r.json())["choices"][0]["message"]["content"] == "Hello from claude"
    args = calls()[-1]["args"]
    assert args[args.index("--model") + 1] == "claude-fable-9-2"

    again = by_dialect(await (await s.admin.get("/api/setup")).json())["claude-code"]
    assert again["provider"]["exists"]
    assert [m["name"] for m in again["models"] if m["exists"]] == ["opus", "fable", "haiku"]
    assert not any(m["suggested"] for m in again["models"] if m["exists"])
    r = await s.admin.post("/api/setup", json={"clis": [{"dialect": "claude-code", "models": picked}]})
    assert (await r.json())["added"] == {"providers": [], "endpoints": [], "flows": []}     # nothing twice
    assert (await (await s.admin.get("/api/status")).json())["setup_needed"] is False


async def test_apply_refuses_nothing_and_nonsense(stack, clis):
    s = await stack({}, {})
    assert (await s.admin.post("/api/setup", json={"clis": []})).status == 400
    assert (await s.admin.post("/api/setup", json={"clis": [{"dialect": "nope", "models": [{"name": "x"}]}]})).status == 400
    r = await s.admin.post("/api/setup", json={"clis": [{"dialect": "claude-code", "models": [{"name": "bad name"}]}]})
    assert r.status == 400 and "isn't allowed" in (await r.json())["error"]
    assert "endpoints" not in on_disk(s) or not on_disk(s)["endpoints"]


# ---------------------------------------------------------------- what is left of a plan

async def test_plan_usage_outlives_the_balance_check_and_a_restart(stack, clis, tmp_path):
    s = await stack({"e": {"kind": "raw", "dialect": "claude-code"}, "f": {"kind": "raw", "dialect": "claude-code"}},
                    {"cli": {"pool": ["e"]}})
    await s.api.post("/v1/chat/completions", json=chat())
    await s.core._balance_once()                  # used to wipe what the CLI had just reported
    st = s.core.router.states["e"]
    assert st.quota[0]["used_percent"] == 25.0 and st.quota[0]["window_seconds"] == 18000 and st.quota_at
    snap = (await (await s.admin.get("/api/status")).json())["endpoints"][0]
    assert snap["quota"] and snap["quota_at"]
    await asyncio.sleep(0.2)                      # the figure is saved off the event loop
    assert s.core.store.usage()["e"][0][0]["used_percent"] == 25.0
    # each endpoint with its own sign-in is its own account: "f" has said nothing yet
    assert s.core.router.states["f"].quota is None
    other = Core(load(s.core.cfg.path), s.core.store)      # a restart: the last figure is shown again
    assert other.router.states["e"].quota[0]["used_percent"] == 25.0


def test_tray_wording():
    now = 1_000_000.0
    quota = [{"used_percent": 8.0, "window_seconds": 18000, "reset_at": now + 7200},
             {"used_percent": 2.4, "window_seconds": 604800, "scope": "overage included", "reset_at": now + 6 * 86400}]
    assert tray.quota_text(quota, now) == ("92% of 5-hour quota left, resets in 2h · "
                                            "98% of weekly quota left, resets in 6d")
    both = [{"used_percent": 10, "window_seconds": 604800}, {"used_percent": 40, "window_seconds": 604800, "scope": "opus"}]
    assert tray.quota_text(both, now) == "90% of weekly quota left · 60% of weekly opus quota left"
    assert tray.balance_text([{"amount": "4.5", "currency": "USD"}]) == "$4.50 left"
    status = {"endpoints": [
        {"name": "opus", "provider": "claude", "healthy": True, "inflight": 1, "max_concurrency": 3, "quota": quota,
         "quota_at": now - 300},
        {"name": "fable", "provider": "claude", "healthy": True, "inflight": 0, "quota": quota, "quota_at": now - 300},
        {"name": "local", "provider": None, "healthy": False, "draining": False, "inflight": 0}]}
    assert tray.usage_lines(status, now) == [
        "claude: 92% of 5-hour quota left, resets in 2h · 98% of weekly quota left, resets in 6d  (5m ago)"]
    assert tray.usage_lines({"endpoints": []}) == [] and tray.usage_lines(None) == []
    assert tray.model_label(status["endpoints"][0]) == "opus  ·  busy 1/3"
    assert tray.model_label({"name": "x", "draining": True}) == "x  ·  paused"
    assert tray.icon_state(status) == "trouble" and tray.icon_state(None) == "stopped"
    assert tray.icon_state({"endpoints": status["endpoints"][:2]}) == "busy"
    assert tray.tooltip(None) == "llmanifold: not running"
    assert tray.tooltip({"endpoints": []}) == "llmanifold: setup needed"
    assert len(tray.tooltip(status)) <= tray.TIP_MAX and tray.tooltip(status).startswith("llmanifold: 3 models, 1 running")


def test_icon_is_the_tribar():
    svg = icon.svg()
    assert svg.startswith("<svg") and svg.count("<path") == len(icon.CUBES) * 3
    pil = pytest.importorskip("PIL")
    assert pil and icon.render(32, "busy").size == (32, 32)
    assert icon.render(16, "no-such-state").mode == "RGBA"


async def test_favicon_is_served(stack):
    s = await stack({}, {})
    r = await s.admin.get("/favicon.svg")
    assert r.status == 200 and r.content_type == "image/svg+xml"


# ---------------------------------------------------------------- this computer

def test_first_start_writes_a_local_only_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LLMANIFOLD_CONFIG", raising=False)
    for var in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(tmp_path / var.lower()))
    path = Path(host.resolve_config(None))
    assert not path.exists()                         # asking where it is writes nothing
    assert host.resolve_config(None, create=True) == str(path) and path.is_file()
    cfg = load(path)
    assert host.is_local(cfg.api_listen) and host.is_local(cfg.admin_listen) and not cfg.endpoints
    assert Path(cfg.data_dir).is_dir()
    path.write_text(path.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
    host.resolve_config(None, create=True)
    assert path.read_text(encoding="utf-8").endswith("# mine\n")      # never overwritten
    (tmp_path / "config.yaml").write_text("listen: {}\n")
    assert host.resolve_config(None) == "config.yaml"                   # one here wins
    assert host.resolve_config("named.yaml") == "named.yaml"
    monkeypatch.setenv("LLMANIFOLD_CONFIG", "env.yaml")
    assert host.resolve_config(None) == "env.yaml"


def test_addresses():
    assert host.local_url("0.0.0.0:1240", "/#setup") == "http://127.0.0.1:1240/#setup"
    assert host.local_url("127.0.0.1:1234", "/v1") == "http://127.0.0.1:1234/v1"
    assert host.local_url("[::1]:1240") == "http://[::1]:1240/"
    assert host.is_local("127.0.0.1:1234") and host.is_local("localhost:1") and host.is_local("[::1]:9")
    assert not host.is_local("0.0.0.0:1234") and not host.is_local("192.168.1.5:1234")


def test_starting_with_the_session(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "tray_available", lambda: True)
    if sys.platform == "win32":
        import winreg
        key = r"Software\llmanifold-test-" + tmp_path.name
        monkeypatch.setattr(host, "RUN_KEY", key)
        try:
            assert host.autostart_supported() and not host.autostart_enabled()
            host.set_autostart(True, str(tmp_path / "config.yaml"))
            assert host.autostart_enabled()
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                value = winreg.QueryValueEx(k, host.APP)[0]
            assert "--startup" in value and "config.yaml" in value
            host.set_autostart(False)
            assert not host.autostart_enabled()
            host.set_autostart(False)                    # off twice is fine
        finally:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        return
    monkeypatch.setattr(host, "MAC", False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert not host.autostart_enabled()
    host.set_autostart(True, "config.yaml")
    entry = (tmp_path / "autostart" / "llmanifold.desktop").read_text()
    assert "--startup" in entry and "Exec=" in entry and host.autostart_enabled()
    host.set_autostart(False)
    assert not host.autostart_enabled()


def test_desktop_entry_quoting():
    q = host._desktop_exec
    assert q(["/opt/x/llmanifoldw", "--startup", "-c", "/home/me/config.yaml"]) \
        == "/opt/x/llmanifoldw --startup -c /home/me/config.yaml"
    assert q(["/home/my user/w", "100%"]) == '"/home/my user/w" 100%%'
    assert q(['a"b', "it's"]) == '"a\\\\"b" "it\'s"'        # escaped once for Exec, once for the file


def test_the_icon_of_a_service_starts_with_the_session_not_the_service(tmp_path, monkeypatch):
    if sys.platform == "win32":
        assert host.tray_command("c.yaml", True, "http://127.0.0.1:1240")[-3:] \
            == ["--startup", "--attach", "http://127.0.0.1:1240"]
        return
    monkeypatch.setattr(host, "MAC", False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    host.set_autostart(True, "config.yaml", attach="http://127.0.0.1:1240")
    entry = (tmp_path / "autostart" / "llmanifold.desktop").read_text()
    assert "--startup --attach http://127.0.0.1:1240\n" in entry and " -c " not in entry


def test_only_systemds_own_process_counts_as_a_service(monkeypatch):
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    assert host.run_by_systemd()
    monkeypatch.setenv("SYSTEMD_EXEC_PID", "1")          # inherited by a program a service started
    assert not host.run_by_systemd()


def test_no_desktop_is_said_and_starts_nothing(tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(tray, "_tell", said.append)
    monkeypatch.setitem(sys.modules, "pystray", None)    # importing it fails, as it does on a server
    assert tray.run(str(tmp_path / "config.yaml")) == 1
    assert "no desktop" in said[0] and not list(tmp_path.iterdir())


class FakeTray:
    """pystray, as far as the menu goes."""
    SEPARATOR = "-"

    class Menu(list):
        SEPARATOR = "-"

        def __init__(self, *items):
            super().__init__(items)

    class MenuItem:
        def __init__(self, text, action, **kw):
            self.text, self.action = text, action


def test_an_attached_icon_leaves_the_server_alone(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "pystray", FakeTray)
    monkeypatch.setattr(host, "autostart_supported", lambda: True)
    said = []
    monkeypatch.setattr(host, "set_autostart", lambda *a: said.append(a))
    monkeypatch.setattr(host, "autostart_enabled", lambda: False)
    t = tray.Tray(None, None, tmp_path / "x.log", attach="http://127.0.0.1:1240/")
    texts = [getattr(i, "text", i) for i in t.menu()]
    assert "Close this icon" in texts and "Show this icon when I sign in" in texts
    assert not {"Quit", "Restart llmanifold", "Open config folder", "Open log"} & set(texts)
    t.toggle_autostart()
    assert said == [(True, None, "http://127.0.0.1:1240/")] and t.server is None


def test_the_tooltip_fits_the_backend(tmp_path, monkeypatch):
    quota = [{"used_percent": 10, "window_seconds": 604800}] * 2
    status = {"endpoints": [{"name": f"计划{i}", "healthy": True, "quota": quota} for i in range(6)]}
    assert tray.tooltip(status).endswith("...") and len(tray.tooltip(status)) == tray.TIP_MAX
    icon_class = type("Icon", (), {"__module__": "pystray._xorg"})
    monkeypatch.setitem(sys.modules, "pystray", type("m", (), {"Icon": icon_class}))
    t = tray.Tray(None, None, tmp_path / "x.log", attach="http://127.0.0.1:1240")
    t.status = status
    t.title().encode("latin-1")


def test_one_attached_icon_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "data_dir", lambda: tmp_path)
    first = tray._only_icon("http://127.0.0.1:1240")
    assert first and tray._only_icon("http://127.0.0.1:1240") is None
    other = tray._only_icon("http://box:1240")
    assert other
    other.close()
    first.close()
    again = tray._only_icon("http://127.0.0.1:1240")
    assert again
    again.close()


async def test_system_page_and_opening_the_api(stack, clis):
    s = await stack({"e": {"kind": "raw", "dialect": "claude-code"}}, {"cli": {"pool": ["e"]}},
                    listen={"api": "127.0.0.1:1234", "admin": "127.0.0.1:1240"})
    info = await (await s.admin.get("/api/system")).json()
    assert info["api_local"] and info["api_url"] == "http://127.0.0.1:1234/v1" and info["open_flows"] == ["cli"]
    assert info["tray"]["running"] is False
    assert (await s.admin.post("/api/system/listen", json={"api": "everywhere"})).status == 400
    r = await s.admin.post("/api/system/listen", json={"api": "network", "require_tokens": True})
    assert r.status == 200 and (await r.json()) == {"ok": True, "listen": "0.0.0.0:1234", "restart": True}
    assert on_disk(s)["listen"]["api"] == "0.0.0.0:1234" and on_disk(s)["listen"]["admin"] == "127.0.0.1:1240"
    info = await (await s.admin.get("/api/system")).json()
    assert not info["api_local"] and info["open_flows"] == []          # every flow now needs a token
    assert (await s.api.post("/v1/chat/completions", json=chat())).status == 401
    # and so does one made afterwards
    assert (await s.admin.post("/api/flows", json={"name": "later", "pool": ["e"]})).status == 200
    assert (await (await s.admin.get("/api/system")).json())["open_flows"] == []
    assert (await s.api.post("/v1/chat/completions", json=chat(model="later"))).status == 401
    await s.admin.post("/api/system/listen", json={"api": "local"})
    assert on_disk(s)["listen"]["api"] == "127.0.0.1:1234"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def test_api_moves_to_a_new_address_without_a_restart(tmp_path):
    a, b, c, admin = (_free_port() for _ in range(4))
    path = tmp_path / "config.yaml"
    path.write_text(f"listen: {{api: '127.0.0.1:{a}', admin: '127.0.0.1:{admin}'}}\ndata_dir: {tmp_path.as_posix()}\n")
    up: asyncio.Future = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(serve(load(path), on_ready=up.set_result))
    try:
        core = await asyncio.wait_for(up, 20)
        async with aiohttp.ClientSession() as http:
            async with http.get(f"http://127.0.0.1:{a}/healthz") as r:
                assert r.status == 200
            await core.rebind_api(f"127.0.0.1:{b}")
            async with http.get(f"http://127.0.0.1:{b}/healthz") as r:
                assert r.status == 200
            async with aiohttp.ClientSession() as fresh:      # nobody new gets in at the old address
                with pytest.raises(aiohttp.ClientError):
                    async with fresh.get(f"http://127.0.0.1:{a}/healthz"):
                        pass
            with pytest.raises(OSError):                      # a taken port: it stays where it was
                await core.rebind_api(f"127.0.0.1:{admin}")
            async with http.get(f"http://127.0.0.1:{b}/healthz") as r:
                assert r.status == 200
            # the config names another address and someone presses reload: the API follows it there
            path.write_text(path.read_text().replace(f":{a}'", f":{c}'"))
            async with http.post(f"http://127.0.0.1:{admin}/api/reload") as r:
                assert r.status == 200
            assert core.api_bound == f"127.0.0.1:{c}"
            async with http.get(f"http://127.0.0.1:{c}/healthz") as r:
                assert r.status == 200
            core.cfg.api_listen = "127.0.0.1:99999"           # nothing a config check let through may stop it
            await follow_listen(core)
            async with http.get(f"http://127.0.0.1:{c}/healthz") as r:
                assert r.status == 200
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_going_local_closes_connections_from_other_devices():
    class Conn:
        def __init__(self, peer):
            self.transport = self if peer is not None else None
            self.peer, self.closed = peer, False

        def get_extra_info(self, name):
            return self.peer

        def force_close(self):
            self.closed = True

    conns = [Conn(("127.0.0.1", 5)), Conn(("192.168.1.20", 6)), Conn(("::1", 7, 0, 0)), Conn(("fe80::1%eth0", 8, 0, 0)),
             Conn(None)]
    assert drop_outsiders(conns) == 3
    assert [c.closed for c in conns] == [False, True, False, True, True]


def test_store_keeps_usage(tmp_path):
    store = Store(tmp_path / "u.db")
    store.set_usage("claude", [{"used_percent": 5}], 10.0)
    store.set_usage("claude", [{"used_percent": 9}], 20.0)
    assert store.usage() == {"claude": ([{"used_percent": 9}], 20.0)}
    store.close()


# ---------------------------------------------------------------- engines: servers found by asking

WHISPER_PAGE = "<html><title>Whisper.cpp Server</title><h2>/inference</h2></html>"


async def test_an_engine_is_asked_what_it_serves_and_set_up(stack, clis):
    s = await stack({"spare": {"kind": "openai"}}, {"x": {"pool": ["spare"]}})
    url = s.core.cfg.endpoints["spare"].url
    s.fakes["spare"].serves = [{"id": "C:\\models\\Tiny-Chat-Q4.gguf"}, {"id": "org/talker:latest", "architecture": {
        "input_modalities": ["text", "audio"], "output_modalities": ["text", "audio"]}}, {"id": "x"}]
    r = await s.admin.get("/api/setup/engines", params={"url": url + "/v1/"})
    eng = (await r.json())["engines"]
    assert len(eng) == 1 and eng[0]["url"] == url and eng[0]["dialect"] == "openai"
    rows = eng[0]["models"]
    # names come from the model ids; one that is taken gets a number
    assert [m["name"] for m in rows] == ["tiny-chat-q4", "talker-latest", "x-2"]
    assert rows[1]["takes"] == "audio in, audio out" and rows[0]["takes"] is None
    assert all(m["suggested"] and not m["exists"] for m in rows)
    r = await s.admin.post("/api/setup", json={"engines": [
        {"url": url, "dialect": "openai", "max_concurrency": 2, "models": rows[:2]}]})
    assert r.status == 200, await r.text()
    assert (await r.json())["added"] == {"providers": [], "endpoints": ["tiny-chat-q4", "talker-latest"],
                                         "flows": ["tiny-chat-q4", "talker-latest"]}
    raw = on_disk(s)
    assert raw["endpoints"]["tiny-chat-q4"] == {"url": url, "dialect": "openai", "model": "C:\\models\\Tiny-Chat-Q4.gguf",
                                                "max_concurrency": 2, "probe": "models"}
    assert raw["models"]["talker-latest"] == {"pool": ["talker-latest"]}
    r = await s.api.post("/v1/chat/completions", json=chat(model="talker-latest"))
    assert r.status == 200 and s.fakes["spare"].bodies[-1]["model"] == "org/talker:latest"
    # asked again: what is set up says so, and is not offered a second time
    again = (await (await s.admin.get("/api/setup/engines", params={"url": url})).json())["engines"][0]["models"]
    assert [(m["name"], m["exists"], m["suggested"]) for m in again[:2]] == [
        ("tiny-chat-q4", True, False), ("talker-latest", True, False)]
    r = await s.admin.post("/api/setup", json={"engines": [{"url": url, "dialect": "openai", "models": rows[:2]}]})
    assert (await r.json())["added"] == {"providers": [], "endpoints": [], "flows": []}


async def test_a_whisper_cpp_server_is_known_by_its_front_page(stack, clis):
    s = await stack({"spare": {"kind": "openai", "fake": {"text": "heard you"}}}, {"x": {"pool": ["spare"]}})
    url = s.core.cfg.endpoints["spare"].url
    s.fakes["spare"].serves, s.fakes["spare"].front = [], WHISPER_PAGE
    eng = (await (await s.admin.get("/api/setup/engines", params={"url": url})).json())["engines"][0]
    assert eng["dialect"] == "whisper-cpp" and eng["label"] == "whisper.cpp"
    assert eng["models"] == [{"id": "", "model": None, "label": "speech to text", "name": "whisper", "takes": None,
                              "suggested": True, "exists": False}]
    r = await s.admin.post("/api/setup", json={"engines": [{"url": url, "dialect": "whisper-cpp", "models": eng["models"]}]})
    assert (await r.json())["added"]["flows"] == ["whisper"]
    assert on_disk(s)["endpoints"]["whisper"] == {"url": url, "dialect": "whisper-cpp", "max_concurrency": 1,
                                                  "probe": "models"}
    form = aiohttp.FormData()
    form.add_field("file", b"RIFFxxxx", filename="a.wav", content_type="audio/wav")
    form.add_field("model", "whisper")
    r = await s.api.post("/v1/audio/transcriptions", data=form)
    assert r.status == 200 and (await r.json())["text"] == "heard you"
    assert s.fakes["spare"].bodies[-1]["path"] == "/inference"
    eng = (await (await s.admin.get("/api/setup/engines", params={"url": url})).json())["engines"][0]
    assert eng["models"][0]["exists"] and eng["models"][0]["name"] == "whisper"


async def test_engines_that_are_not_there_or_not_engines(stack, clis, monkeypatch):
    s = await stack({"spare": {"kind": "openai"}}, {"x": {"pool": ["spare"]}})
    url = s.core.cfg.endpoints["spare"].url
    s.fakes["spare"].serves = []                # answers, but as nothing known
    eng = (await (await s.admin.get("/api/setup/engines", params={"url": url})).json())["engines"]
    assert eng == [{"url": url, "label": "", "error": S.NOTHING_THERE}]
    eng = (await (await s.admin.get("/api/setup/engines", params={"url": "127.0.0.1:9"})).json())["engines"]
    assert eng[0]["url"] == "http://127.0.0.1:9" and eng[0]["error"] == S.NOTHING_THERE
    r = await s.admin.get("/api/setup/engines", params={"url": "ftp://x"})
    assert r.status == 400 and "looks like" in (await r.json())["error"]
    # llmanifold does not offer itself as an engine
    monkeypatch.setattr(s.core.cfg, "api_listen", url.split("//")[1])
    eng = (await (await s.admin.get("/api/setup/engines", params={"url": url})).json())["engines"]
    assert "llmanifold itself" in eng[0]["error"]
    # with no address, the usual local ones are asked; the ones that answer are listed
    monkeypatch.setattr(s.core.cfg, "api_listen", "127.0.0.1:1")
    s.fakes["spare"].serves = None
    monkeypatch.setattr(S, "ENGINE_PORTS", (("Somewhere", int(url.rsplit(":", 1)[1])), ("Nowhere", 9)))
    eng = (await (await s.admin.get("/api/setup/engines")).json())["engines"]
    assert [(e["label"], e["url"], [m["name"] for m in e["models"]]) for e in eng] == [("Somewhere", url, ["fake"])]
    for bad in ({"engines": [{"url": url, "dialect": "anthropic", "models": [{"name": "a"}]}]},
                {"engines": [{"url": "nope://", "dialect": "openai", "models": [{"name": "a"}]}]},
                {"engines": [{"url": url, "dialect": "openai", "models": [{"name": "bad name"}]}]},
                {"engines": [{"url": url, "dialect": "openai", "models": []}]}):
        assert (await s.admin.post("/api/setup", json=bad)).status == 400, bad


def test_engine_names():
    assert S.engine_name("/srv/models/Qwen3-8B-Q4_K_M.gguf") == "qwen3-8b-q4_k_m"
    assert S.engine_name("llama3.2:latest") == "llama3.2-latest" and S.engine_name("org/model") == "model"
    assert S.engine_url(" localhost:8080/v1/ ") == "http://localhost:8080"
    with pytest.raises(ValueError):
        S.engine_url("")
