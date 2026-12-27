<img src="docs/img/tribar.gif" align="right" width="300" alt="The llmanifold mark: an impossible triangle of voxels that bursts apart and reassembles">

# llmanifold

**One front door for every LLM you run or rent: local engines and paid APIs behind one address, with queueing, fallbacks and a live dashboard.**

You run a few model servers (llama.cpp, vLLM, LM Studio, anything OpenAI-compatible) and maybe pay for an API or two. Each has its own address, its own limits, and no idea what the others are doing. llmanifold sits in front of all of them. Clients ask for a model name; llmanifold picks a free engine for it, makes the rest wait their turn, hands the request to a fallback when the first choice can't answer, and translates between the OpenAI and Anthropic API shapes on the way.

<p align="center">
  <img src="docs/img/dashboard.png" alt="llmanifold dashboard: alias flows, their lanes and the queue" width="100%">
</p>

- **One address for everything.** Point every client at one URL and one model name, whatever is serving it today.
- **Engines never trip over each other.** Identical engines pool into lanes; two requests never land on the same single-sequence engine.
- **A backlog clears itself.** When requests pile up or an engine fails, a paid API or a ChatGPT plan takes the overflow, by rules you set.
- **You can see it.** Every lane, the queue, speed and time to first token, live and over the last week.

llmanifold only routes. It doesn't start, stop or download models.

> **Status: early, single-maintainer software.** It fronts a real home GPU box every
> day, but options and the admin API still change between versions.

- [Quickstart](#quickstart): install, one config file, a first request
- [On your own computer](#on-your-own-computer): Windows installer, Setup page, tray icon
- [What it does](#what-it-does): pools, fallbacks, dialects, priorities, tokens
- [The dashboard](#the-dashboard): flows and lanes, charts, models and tokens
- [Configuration](#configuration) · [Command line](#command-line) · [API surface](#api-surface) · [Rook](#rook)

## Quickstart

**You need:** Python 3.11+ and at least one OpenAI- or Anthropic-compatible endpoint to point at.

### 1. Install

```sh
curl -fsSL https://raw.githubusercontent.com/Bake-Ware/llmanifold/main/install.sh | sh
```

The installer puts llmanifold in its own venv, writes a starter config and a
systemd unit, and starts it. Run as root it installs system-wide (`/opt/llmanifold`,
`/etc/llmanifold/config.yaml`); as anyone else it installs for that user
(`~/.local/share/llmanifold`, `~/.config/llmanifold/config.yaml`). Run it again to
upgrade: it keeps your config and data, and leaves restarting a running service to
you. `--ref <commit>` pins a version, `--no-service` skips systemd, `--uninstall`
removes it.

Or install only the package and run it yourself (steps 2 and 3):

```sh
pip install git+https://github.com/Bake-Ware/llmanifold
```

On Windows, or to run it at a desk rather than on a server, see
[On your own computer](#on-your-own-computer): that route needs no config file to start.

### 2. Describe your endpoints

Copy [`config.example.yaml`](config.example.yaml) from this repo to `config.yaml`
and edit the endpoints and models. The smallest useful file is two engines pooled
behind one name:

```yaml
endpoints:
  gpu0: {url: http://127.0.0.1:8080, max_concurrency: 1, probe: llamacpp}
  gpu1: {url: http://127.0.0.1:8081, max_concurrency: 1, probe: llamacpp}

models:
  local-large:
    aliases: [default]
    pool: [gpu0, gpu1]
```

### 3. Start it

```sh
llmanifold check -c config.yaml
llmanifold serve -c config.yaml
```

The API listens on `:1234` and the dashboard on `http://127.0.0.1:1240`.
A systemd unit is in [`deploy/llmanifold.service`](deploy/llmanifold.service).

### 4. Make a first request

```sh
curl http://127.0.0.1:1234/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "local-large", "messages": [{"role": "user", "content": "Say hi."}]}'
```

Point OpenAI clients at `http://<host>:1234/v1`. Anthropic SDKs use
`http://<host>:1234` (they call `/v1/messages`). Either kind of client can reach
either kind of upstream.

## On your own computer

To use a Claude or ChatGPT plan, or any provider OpenCode knows, from clients that
only speak the OpenAI or Anthropic API, llmanifold can run on the same computer as
the coding CLIs and answer through them (see [Agent CLIs](#agent-clis)).

**Windows:**

```powershell
irm https://raw.githubusercontent.com/Bake-Ware/llmanifold/main/install.ps1 | iex
```

It installs for the current user without administrator rights
(`%LOCALAPPDATA%\llmanifold`), adds the `llmanifold` command and a Start Menu
shortcut, and starts llmanifold with a tray icon. Run it again to upgrade; config
and data are kept. `-Ref <commit>` pins a version, `-Autostart` also starts it
each time you sign in, `-NoStart` and `-NoShortcuts` do less, `-Uninstall` removes
it. (Parameters when run from a file; `$env:LLMANIFOLD_REF` and friends when piped.)

**Linux desktop:** the [installer](#1-install) with `--tray`:

```sh
curl -fsSL https://raw.githubusercontent.com/Bake-Ware/llmanifold/main/install.sh | sh -s -- --tray
```

llmanifold itself runs as a systemd user service, as it does without `--tray`; what
is added is the icon, shown each time you sign in and attached to that service.
Its menu needs PyGObject and GTK 3 from your distribution (the installer says which
packages if they are missing); without them the icon still shows the state and a
click opens the dashboard. GNOME shows tray icons only with its AppIndicator
extension. A server needs none of this: leave `--tray` out and nothing graphical
is installed or loaded.

**Anywhere:** `pip install 'llmanifold[tray] @ git+https://github.com/Bake-Ware/llmanifold'`,
then `llmanifold tray`. Without the tray extra, `llmanifold serve --open` does the
same in a terminal.

Started with no `-c`, llmanifold uses this user's own config
(`%APPDATA%\llmanifold\config.yaml`, or `~/.config/llmanifold/config.yaml`) and
writes a starter one on the first start. That config listens on `127.0.0.1` only:
nothing outside this computer can reach the API or the dashboard.

- **Setup page.** A first start, with nothing to route to yet, opens the dashboard
  on **Setup**. It finds Claude Code, Codex and OpenCode, says which are signed in,
  and lists the models each one offers, as the CLI itself reports them. Tick
  the ones to add: each becomes a model on that CLI's provider with a flow of its
  own, reachable by a short name (`opus`) and by its full id. Come back to it any
  time to add more; **Check again** re-reads the CLIs after a sign-in or an update.
  The same page asks the addresses local model servers usually use (llama.cpp,
  Ollama, LM Studio, vLLM and the like) and any address you give it, and sets up
  what answers the same way: every model a server lists, or a whisper.cpp
  server's speech to text, as a model with a flow of its own.
- **Tray icon.** The menu opens the dashboard, shows what is left of each plan's
  allowance as last reported (a CLI says so with each reply, so the figure is as
  fresh as the last request, and it survives a restart), pauses and resumes
  models, and restarts or quits. The icon turns amber-heavy while requests run
  and red-flecked when a model isn't answering. Windows puts new icons under the
  `^` arrow; drag it out to keep it in view.
  Where llmanifold already runs without an icon (a service, or `llmanifold serve`),
  `llmanifold tray` shows one for it, and closing that icon leaves the server
  running. `llmanifold tray --attach http://box:1240` does the same for a
  llmanifold on another machine that lets this one [in](#admin-access).
- **Start when I sign in.** A switch on the Setup page and in the tray menu. On
  Windows it is an entry in your own *Startup apps* (the user's `Run` key), on
  Linux desktops an XDG autostart file. Started this way it stays out of the way:
  no browser, unless setup is still to do.
- **Letting other devices in.** *Who can reach the API* on the Setup page moves the
  API between this computer only and every network connection, without a restart,
  and offers to make every flow require a token first, including flows added
  later (`default_auth: token` in the config). Going back closes the
  connections other devices still hold. The dashboard stays on this computer; see
  [Admin access](#admin-access) to change that.

## What it does

- **Pools.** Put several endpoints behind one model name. Requests go to the
  least-loaded one, and a conversation sticks to the endpoint that served it
  last (warm prompt cache). Choosing and reserving a lane happen atomically, so
  two requests arriving together never land on the same single-sequence engine.
- **Fallbacks as rules.** Each model lists fallback endpoints and the failures
  that trigger them: `connect`, `timeout`, `slow`, `5xx`, `429`, `4xx`,
  `context`, `empty`, `schema`, `queue`. Fallback only happens before any content reaches
  the client; streams are held until the first token so a failed start can be
  retried elsewhere. A fallback can also help with load: `overflow_at: 5` sends
  requests to it once five are waiting for a lane, so the queue never grows
  past four while it has room. A remote API that accepts requests but sends
  nothing before its `first_token_timeout` is skipped for a minute, then gets one
  request at a time until one is answered; requests it held go back to wait for
  the pool instead of failing.
- **Metered endpoints.** Mark paid APIs `metered: true`. Open models don't fall
  back to them for anonymous callers unless you allow it, and a webhook fires
  whenever one serves a request (so a bot can tell you).
- **Structured output where the API lacks it.** DeepSeek accepts JSON mode but
  not `response_format: json_schema`. For such endpoints (`json_schema: emulate`,
  the default for DeepSeek URLs) llmanifold sends the schema in the prompt, checks
  the reply against it, and sends a reply that doesn't fit back to the model with
  what was wrong. After three tries the request moves on to the next fallback
  (trigger `schema`). The client only ever sees a reply that fits, so a streaming
  client gets it in one piece.
- **Dialects.** `/v1/chat/completions` and `/v1/messages` both work against
  either kind of upstream, streaming included: messages, system prompts, tools
  and tool results, images, stop sequences, usage.
- **Providers: one key or sign-in, many models.** A provider is an account
  with a remote API (URL plus key, or a ChatGPT sign-in). Endpoints that name
  it take the connection from it and set only their own model name, thinking
  level and limits, so adding another model from DeepSeek or Codex is one
  short form, not another key or another sign-in. The balance or plan quota is
  checked once per provider, and an optional `max_concurrency` on the provider
  caps requests across all its models.
- **ChatGPT plans via Codex.** A provider (or endpoint) with `dialect: responses`
  speaks OpenAI's Responses API; add `login: chatgpt` and point it at
  `https://chatgpt.com/backend-api/codex` to serve requests from a ChatGPT
  plan, the way the Codex CLI does. Sign in from the admin site with a device
  code (or paste a Codex `auth.json`); tokens refresh by themselves and are
  stored in `<data_dir>/chatgpt/` (mode 600).
- **Claude Code, Codex and OpenCode as engines.** `dialect: claude-code`,
  `codex-cli` or `opencode` runs that CLI on the llmanifold host for each
  request, headless and with its own tools, plugins, MCP servers and session
  files off, so a Claude plan, a ChatGPT plan or any provider OpenCode knows can
  answer like a plain model. See [Agent CLIs](#agent-clis).
- **Limits per flow.** An endpoint's requests at once, requests per minute
  (`rate_limit`), give-up time and backlog help are its defaults; each flow
  can set its own for any of its endpoints (`limits:`), for example letting
  one flow use only four of a paid API's lanes, or thirty requests a minute.
  The endpoint's own figures still cap the total across flows. A model at its
  limit counts as busy: requests wait for a lane or go to the flow's fallbacks.
- **Priorities.** Requests marked background (by token, or the
  `X-LLManifold-Priority: background` header) queue behind interactive ones and
  can be limited to N lanes per model.
- **Tokens per model.** A model is `open` or needs a token. Tokens are created,
  scoped and revoked in the admin site.
- **Per-endpoint request defaults.** `reasoning_effort` sets an endpoint's
  thinking level when the client doesn't name one (`none` through `max`), and
  `service_tier` is passed upstream (e.g. `priority` on the Codex backend).
- **Dashboard.** Live alias flows and lanes, charts of traffic, speed and
  time to first token (SQLite history, 30 days by default), and token
  management, on a separate admin listener. From the admin site you can add,
  edit, pause and remove models (including paid APIs, with a connection test)
  and build alias flows: rename them, give them aliases, pick the default.
  Changes are written back to the YAML file with comments kept, and API keys
  go to files only llmanifold can read. Prometheus metrics at `/metrics`.
- **Speech.** Transcription, text to speech and live voice sessions are routed
  like chat: by flow, with the same pools, fallbacks, limits and tokens. A
  whisper.cpp server is spoken to in its own form and answers in OpenAI's. See
  [Speech](#speech).
- **Decisions.** Typed questions (which of these, true or false, how much)
  answered with a probability for each option, by an engine made for that or by
  any model you have. Answers that aren't sure enough go on to a bigger model.
  See [Decisions](#decisions).
- **Chains.** A model can be a list of steps, each sent to a flow: transcribe,
  let a small model pick who answers, answer, speak. Clients see one model. See
  [Chains](#chains).
- **Proxy-friendly.** Keepalives (SSE comments, or leading whitespace on JSON)
  stop proxies like Cloudflare from cutting long generations at ~100 s.

## The dashboard

The admin listener serves a dashboard that shows what llmanifold is doing and
lets you change it. It is separate from the API listener, so you can keep it
private (see [Admin access](#admin-access)).

**Overview** draws each alias flow as a manifold: the name clients ask for on the
left, a pipe to every lane that can serve it on the right. Each lane is labelled
with the engine and the model name it is asked for, as in `gpu0 (local-large)`;
an engine with no `model` set is sent the name the client used. Busy pipes run
amber, fallbacks are dashed, and anything waiting for a lane is listed
underneath. Pause a model from here and it finishes what it has and takes
nothing new. **Limits** on a lane sets that flow's own requests at once,
requests per minute, give-up time and backlog help for the model; blank fields
fall back to the model's settings.

Flows answered by a [chain](#chains) come first, with the chain's steps drawn
under its lane in order: what each step does, the model that does it and the flow
it goes through. A deciding step forks into the flows it can pick. Steps light up
while they run, and a flow that chains use says which.

<p align="center">
  <img src="docs/img/flow-limits.png" alt="Limits dialog for a model in one flow, with the model's defaults greyed" width="78%">
</p>

A flow's **Settings** rename it, change the other names it answers to, and make
it the default flow (the one that gets requests naming no model, or a model
llmanifold doesn't know). A rename moves everything with the flow: its place in
the config, its open/token setting and the tokens scoped to it. The old name
can stay on as an alias, so clients still using it keep working.

<p align="center">
  <img src="docs/img/flow-settings.png" alt="Flow settings dialog: name, aliases, default flow and queue limits, mid-rename" width="78%">
</p>

**Requests** charts traffic by the model that answered, output speed, and time to
first token (typical and 95th percentile) over the last hour, six hours, day or
week. Below the charts, **By caller** shows who sent what (a token's label, or
the address of a caller without one): requests, failures, fallbacks, paid
requests, tokens and the flows used. The latest failures and fallbacks are
listed last.

<p align="center">
  <img src="docs/img/requests.png" alt="Requests view: traffic per model, output speed and time to first token over 24 hours" width="100%">
</p>

**Models and tokens** lists the providers (API accounts), everything a request
can be sent to, which flows are open and which need a token, and the tokens
themselves. Tokens are created, scoped and revoked here.

<p align="center">
  <img src="docs/img/models.png" alt="Models and tokens view: endpoints, per-flow access and tokens" width="100%">
</p>

Adding a paid API starts with a provider: a form with presets and a connection
test, where you type the key or sign in to ChatGPT once. The key is written to a
file only llmanifold can read, never to the config file.

<p align="center">
  <img src="docs/img/add-provider.png" alt="Add a provider dialog with the ChatGPT (Codex) preset" width="78%">
</p>

Then **Add model** on the provider asks only for what differs per model: its
name, the model to ask for (picked from the list the API offers), lanes,
thinking level and fallback behaviour.

<p align="center">
  <img src="docs/img/add-from-provider.png" alt="Add a model from the deepseek provider, with the models the API offers" width="78%">
</p>

An engine on your own network, or an API you only use once, can still be added
with its own address and key. **New chain**, here and on the Overview,
builds a [chain](#chains): start from a voice assistant, a model that picks who
answers, or an empty one, and choose who does each step. The chain is drawn as
you build it. A step can go to a flow or straight to a model; picking a model
makes a flow of the same name for it. **Edit steps** on its lane changes it later.

**Test** sends a real request from the page, to a flow or to one model with the
flow skipped: a chat (typed or spoken, with a spoken answer if the model or
chain gives one), a transcription of a file or a recording, text to speech, or
a live voice session. The reply is shown or played, with who served it, how
long it took and what it used. These requests need no token and are listed
under Requests as *admin test*. The microphone works when the page is open on
the computer running llmanifold, or over https.

<img src="docs/img/dashboard-mobile.png" align="right" width="230" alt="The dashboard on a phone">

It works on a phone too. The artwork behind the page is the mark at the top of
this file: an impossible triangle built from voxels that bursts apart and
reassembles, with amber bands that multiply as requests come in. It can be paused
from the sidebar and stays still for anyone who asks their system for reduced
motion.

The images in this file are generated from the real dashboard and made-up data by
[`docs/screenshots/make_screenshots.py`](docs/screenshots/make_screenshots.py).

<br clear="right">

## Configuration

Everything lives in one YAML file; see
[`config.example.yaml`](config.example.yaml) for every option with comments.
The file is watched and reloaded on change (or `llmanifold ctl reload`); a
broken edit is rejected and the running config stays in place, with the
error shown in the dashboard.

Changes made in the admin site are written to the same file: comments, order
and list style are kept, the previous version is saved next to it as
`config.yaml.bak-<time>` (the last 20 are kept), and keys typed into the site
are stored in `<data_dir>/keys/` (mode 600) and referenced with `key_file`.
The admin site calls endpoints **models** and config models **alias flows**.
Pausing a model (from the site, `ctl drain`, or Rook) survives restarts.

```yaml
providers:
  deepseek: {url: https://api.deepseek.com, key_env: DEEPSEEK_API_KEY, metered: true}
  codex: {url: https://chatgpt.com/backend-api/codex, dialect: responses, login: chatgpt, max_concurrency: 6}

endpoints:
  gpu0: {url: http://127.0.0.1:8080, max_concurrency: 1, context: 262144, probe: llamacpp}
  gpu1: {url: http://127.0.0.1:8081, max_concurrency: 1, context: 262144, probe: llamacpp}
  ds-flash: {provider: deepseek, model: deepseek-chat, fallback: true}
  codex-a: {provider: codex, model: gpt-5.5, fallback: true}
  codex-b: {provider: codex, model: gpt-5.5-mini, reasoning_effort: low, fallback: true}

models:
  local-large:
    aliases: [default]
    pool: [gpu0, gpu1]
    fallback: [ds-flash, codex-a]
    background_max_lanes: 1
    limits:                     # this flow's own limits; the endpoint's are the defaults
      codex-a: {max_concurrency: 2, rate_limit: 30}
```

API keys come from `key_env` or `key_file`; avoid literal `key:` values. An
endpoint that names a `provider` takes `url`, `dialect`, `login`, the key and
`headers` from it and may not set them itself; `probe`, `metered`, timeouts and
`json_schema` also come from the provider unless the endpoint sets its own.
Endpoints sharing a ChatGPT provider share its one sign-in.

Set `default_model` to route requests that name no model, or one llmanifold
doesn't know, instead of answering 404 (handy when replacing a single-model
server whose clients send whatever name they were configured with). The
"Default flow" checkbox in a flow's Settings sets it from the dashboard.

### Agent CLIs

An endpoint or provider with `dialect: claude-code`, `codex-cli` or `opencode`
has no URL. Each request runs the CLI once on the llmanifold host
(`claude -p`, `codex exec`, `opencode run`), signed in the way the CLI is for
the user llmanifold runs as: run `claude auth login`, `codex login` or
`opencode auth login` as that user first. For a server without a browser,
`claude setup-token` makes a long-lived token; give it to the endpoint as its
key (`key_file`). `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` are removed from
the CLI's environment so a plan, not an API account, is used.

```yaml
providers:
  claude-cli: {dialect: claude-code, max_concurrency: 3, metered: false}
endpoints:
  haiku-cli: {provider: claude-cli, model: haiku, fallback: true}
  codex-cli: {dialect: codex-cli, reasoning_effort: low, fallback: true}
  opencode:  {dialect: opencode, model: box/qwen3-32b, fallback: true}
```

- `model`: Claude Code takes an alias (`opus`, `sonnet`, `haiku`: whatever is
  newest) or a full model id; Codex its model slugs (`codex debug models`);
  OpenCode `provider/model` (`opencode models`). Blank uses the CLI's default.
  llmanifold keeps no list of its own: **Setup** and **Test connection** in the
  admin site show what the installed CLI offers the signed-in account, so a new
  model appears when the CLI learns of it.
- `reasoning_effort` becomes `--effort`, `model_reasoning_effort` or
  `--variant`.
- Each CLI runs with no tools of its own: Claude Code with `--tools ""`, no
  settings or MCP servers; Codex read-only with approvals, web search,
  apply_patch and the shell off, ignoring `~/.codex/config.toml`; OpenCode
  with a generated config holding only your model providers (your own config,
  with its MCP servers and agents, is not loaded). Each run gets a private
  working directory under `<data_dir>/harness/` that is removed afterwards.
- They answer text only. A request that offers tools or sends images is
  refused with a 400 before the CLI starts, so put these behind a flow with
  `4xx` in `fallback_on` if such clients use it. The conversation is sent as
  one prompt, and system messages become the system prompt.
- Claude Code streams tokens; Codex and OpenCode send each finished message
  whole. A plan's usage limit counts as `429`, a signed-out CLI as `connect`.
  Claude Code's plan usage shows on the dashboard like a ChatGPT plan's, as of
  the last reply.
- On Windows a CLI installed with npm is a `.cmd` shim; llmanifold starts the
  program behind it directly, so arguments reach it intact.
- Health is the CLI being installed and not signed out, re-checked every five
  minutes and after a failed request.

### Probes

`probe` decides how health and busy state are checked between requests:
`models` (GET `/v1/models`, or `/healthz` for a `decide` engine), `llamacpp` (`/slots`), `strata` (`/status`), or
`none`. Engines that report busy state let llmanifold route around work it
didn't send itself.

### Admin access

The admin listener only accepts addresses in `admin.allow_from` (loopback by
default), and anyone it accepts has full control: editing models and flows,
tokens and sign-ins. llmanifold does no login of its own, so to reach the
dashboard from elsewhere, widen `allow_from` to a network you trust or put
your own authenticating proxy in front. Keep the API and the admin site on
separate hostnames if the proxy's login would get in the way of API clients.

Because there is no login, a web page open in the same browser must not be able
to act as you. The admin site refuses any request to its API, and any WebSocket,
that a browser marks as coming from another site (`Sec-Fetch-Site`, or an `Origin`
that isn't the admin site's own address). Scripts and tools such
as `curl` and `llmanifold ctl`, which send neither, are not affected. Behind a
proxy, pass the original `Host` on (or set `X-Forwarded-Host`) so the two match.

It also answers only to names that are its own, since another site can point its
domain at your computer. IP addresses, `localhost` and names without a dot always
work. If you open it by a domain name, list that name:

```yaml
admin:
  hosts: [llm.example.com]
```

The model API has no pages of its own, so a `POST` or WebSocket that a browser
sends for a web page needs a valid token there, even for an open flow. Programs,
desktop apps and browser extensions are not affected.

## Command line

```sh
llmanifold serve [-c config.yaml] [--open]   # --open: show the dashboard in a browser once it is up
llmanifold tray  [-c config.yaml]            # the same with a tray icon and no console (the tray extra)
llmanifold tray  --attach [URL]              # only the icon, for a llmanifold that is already running
llmanifold check [-c config.yaml]
llmanifold ctl status | endpoints | models | queue | requests [N]
llmanifold ctl drain gpu1      # stop new requests to an endpoint; in-flight ones finish
llmanifold ctl undrain gpu1
llmanifold ctl reload
```

`ctl` talks to the admin API (`--admin`, or `LLMANIFOLD_ADMIN`).

Without `-c`, the config is `$LLMANIFOLD_CONFIG`, else `./config.yaml` when there
is one, else this user's own (see [On your own computer](#on-your-own-computer)).
`llmanifoldw` is `llmanifold tray` as a windowless program, for shortcuts.

## API surface

| Path | |
|---|---|
| `POST /v1/chat/completions` | OpenAI chat, streaming or not |
| `POST /v1/messages` | Anthropic messages, streaming or not |
| `POST /v1/messages/count_tokens` | estimate |
| `GET /v1/models` | models and aliases, with context length |
| `POST /v1/audio/transcriptions`, `/v1/audio/translations` | speech to text (OpenAI form upload) |
| `POST /v1/audio/speech` | text to speech |
| `GET /v1/realtime` | live voice session over a WebSocket (OpenAI Realtime events) |
| `POST /v1/systemone`, `/decide` | typed questions answered with probabilities |
| `GET /healthz`, `/slots`, `/props` | health and lane state, llama.cpp-style |
| `POST /v1/*` (other) | passed through to the model's first pool endpoint |

Clients authenticate to `token` models with `Authorization: Bearer llm_…` or
`x-api-key: llm_…`. A browser cannot set headers on a WebSocket, so a live
session also accepts the token as the subprotocol
`openai-insecure-api-key.llm_…`, as OpenAI's own clients send it.

### Speech

Speech requests are routed like chat. `model` names a flow; its pool, fallbacks,
limits and tokens apply, and each request shows up in the history. llmanifold
runs no speech model and never decodes the audio: it picks the endpoint, puts
the endpoint's own model name in the request, and relays the reply as it comes.

```yaml
endpoints:
  speech-box:
    url: http://127.0.0.1:8080     # any engine with OpenAI-style audio routes
    model: my-audio-model
    voices: {alloy: female, "*": male}   # the names clients ask for -> this engine's own
  ears:
    url: http://127.0.0.1:8081     # a whisper.cpp server
    dialect: whisper-cpp
models:
  voice:
    pool: [speech-box]
    aliases: [tts-1]               # the names existing OpenAI clients ask for
  listen:
    pool: [ears]
    aliases: [whisper-1]
```

```sh
curl http://localhost:1234/v1/audio/transcriptions -F file=@note.wav -F model=whisper-1
curl http://localhost:1234/v1/audio/speech -d '{"model": "tts-1", "input": "Hello."}' -o hello.wav
```

- The endpoint decides what it accepts. Voices, output formats and transcript
  formats differ between engines, and a refusal reaches the client as the
  endpoint worded it.
- A flow can pool engines that do different things, such as one that only
  transcribes and one that only speaks: each request goes to the endpoints of
  the flow that can do it.
- A live session (`ws://localhost:1234/v1/realtime?model=voice`) holds one of
  the endpoint's lanes until either side closes it. It can fall back to another
  endpoint only before it opens.
- Name the model. With none named, the `default_model` is used; a name no flow
  has is an error rather than a silent switch to the default.
- `dialect: whisper-cpp` is a whisper.cpp server, which has its own upload form
  (`/inference`) and no model names. llmanifold sends it the file with the
  fields it knows (`language`, `prompt`, `temperature`, `response_format`) and
  tidies the reply into OpenAI's shape: one line of text, `words` at the top
  level of `verbose_json`, a `usage` in seconds. It transcribes and translates;
  a request to speak goes to the flow's other endpoints.
- `voices` maps voice names for text to speech, since engines name their voices
  differently and clients mostly ask for OpenAI's. `"*"` stands for any name not
  listed; a name the engine itself uses passes through. Without `voices` the
  client's choice is sent as it is.
- Speech needs `dialect: openai` or `whisper-cpp`; a live session needs `openai`.

### Decisions

Much of what software asks a model is a small decision: which team gets this
ticket, is this message spam, what to do next. `POST /v1/systemone` takes the
input and typed questions, and answers each with a probability for every option.
The format is that of TypeSafe's Jev, so clients written for it can be pointed
at llmanifold; what answers can be any endpoint.

```sh
curl http://localhost:1234/v1/systemone -d '{
  "model": "judge",
  "state": "My card was charged twice for the same order.",
  "questions": {
    "team":    {"type": "choice", "instructions": "Who handles this?",
                "criteria": {"billing": "payments and refunds", "shipping": null}},
    "angry":   {"type": "noul", "instructions": "Is the writer angry?"},
    "urgency": {"type": "score", "instructions": "How urgent is it?",
                "criteria": ["can wait", "today", "now"]}
  }}'
```

| Type | Asks | Answer |
|---|---|---|
| `choice` | which of 2 to 255 options (`criteria`: option to description, or `null`) | `choice` |
| `noul` | true or false (`criteria` may say what each means) | `noul`: the probability of true |
| `score` | a level on a scale (`criteria`: the levels, lowest first) | `score`: the average level, weighted by probability |

Each answer also has `probabilities` and a `confidence` from 0 to 1. `state` is
text or any JSON. Questions sent as a list (`{"id", "type", "instructions",
"options" or "levels"}`, up to 64) are answered with a list, on this path or on
`/decide`. Image questions (`box`) are not supported.

```yaml
endpoints:
  judge-local: {url: http://127.0.0.1:8000, dialect: decide}
models:
  judge:
    pool: [judge-local]
    fallback: [sonnet-api]
    min_confidence: 0.6
```

- **Unsure answers go up.** With `min_confidence`, the questions answered with
  less than that are asked again of the flow's fallbacks, in order; the ones
  already answered are not. When no fallback is sure either, or none can be
  used, the last answer is returned with `"unsure": true` rather than an error.
- **What each kind of endpoint does.**
  - `dialect: systemone` (Jev and others like it) and `dialect: decide` (engines
    that take the questions as a list at `/decide`) get all the questions in one
    request. They only decide: a chat to their flow goes to its other endpoints.
  - `dialect: openai` is asked for one token per question and the odds are read
    from its log-probabilities. That is quick on a local engine.
  - Anything else, and engines without log-probabilities or that think before
    answering, get all the questions in one chat. They name an option but give no
    odds: `confidence` is `null`, the named option's probability is written as 1,
    and `min_confidence` takes the answer as it is.
- **Confidence is not comparable between engines.** An engine's own figure is
  passed on; where it gives none, or one that isn't between 0 and 1, it is how far the first option is ahead of the
  second. General language models tend to be surer than they are right, so set
  `min_confidence` from a sample of your own questions.
- **In chains**, a `decide` step whose flow has a decision engine, or sets
  `min_confidence`, is asked this way. An answer that stays unsure takes the
  step's `default` route.

### Chains

A chain is an endpoint with steps in place of an address. Each step is sent to a
flow, as a request of its own: that flow's pool, fallbacks and limits apply, and
the step has its own line under Requests (from `<caller> via <chain>`). Put the
chain in a flow and clients use it like any other model.

```yaml
endpoints:
  talker:
    chain:
      - transcribe: listen             # speech in the request becomes text
        language: en
      - chat: local-large              # the answer
        system: Answer in a sentence or two; it will be read aloud.
      - speak: voice                   # ...spoken, when the client asks for audio
        voice: female
  smart:
    chain:
      - decide: local-small            # a small model reads the request and answers with a label
        routes:
          code: {to: local-large, when: programming work or long reasoning}
          chat: local-small            # the first route is used when the answer names none
models:
  assistant: {pool: [talker]}
  auto: {pool: [smart], fallback: [deepseek]}
```

| Step | Does | Options |
|---|---|---|
| `transcribe: flow` | turns speech into text; first step only | `language`, `prompt` |
| `decide: flow` | asks the flow which route fits, then sends the request there | `routes` (label: flow, or `{to, when}`), `default`, `prompt` |
| `chat: flow` | answers; a later chat step is given the one before's reply | `system` |
| `speak: flow` | turns the answer into speech; last step only | `voice`, `format` |

- **As a chat** (`/v1/chat/completions`, `/v1/messages`): `input_audio` parts in
  the messages are transcribed, the chats answer, and with
  `"modalities": ["text", "audio"]` the answer comes back spoken as well, in
  `message.audio` as OpenAI's audio models return it. The client's `audio.voice`
  and `audio.format` win over the step's own.
- **As speech to text** (`/v1/audio/transcriptions`): a chain starting with
  `transcribe`. With chat steps after it the reply is their answer, so a chain
  can clean up or summarise what it hears.
- **As text to speech** (`/v1/audio/speech`): a chain ending with `speak`. With
  chat steps before it, the text is answered first and the answer spoken.
- **A chain that only picks** (`decide` alone) hands the request to the chosen
  flow untouched, and that flow answers the client itself: streaming, tools and
  everything else work as if the client had asked for it by name. The deciding
  model is shown the last user message and the labels with their `when` hints,
  and is asked for a label alone; when it is down or names none, the `default`
  route (the first, unless named) is used and the request goes on.
- Nothing reaches the client until the last step has something to send, so a
  step that fails leaves the chain's own flow free to fall back, like any
  endpoint that failed to start.
- A chain holds one of its own lanes (`max_concurrency`, 16 unless set) for the
  whole request, and each step waits for a lane of the flow it goes to.
- Chains can use flows that contain chains, six deep, but not one that leads
  back to itself; the config is refused if one would.
- An open chain does not open the flows it uses: if one of them needs a token, so
  does the chain.
- A chain cannot hold a live session: `/v1/realtime` needs a model that speaks
  that protocol itself.
- The client's reply reports the tokens its steps used, added together (from a
  chain that only picks: the answering flow's). The chain's own line under
  Requests shows none, since each step's line has its own.

## Rook

llmanifold ships a [Rook](https://github.com/Bake-Ware/rook) worker plugin
(`llmanifold_rook`, entry point `rook.plugins`). On a worker with the plugin
API (core API 1.1+) and llmanifold installed in the same environment, the
worker gains `llmanifold.status`, `.endpoints`, `.queue`, `.requests`,
`.drain`, `.undrain` and `.reload`. The plugin loads only where an admin
listener answers (`admin_url` setting, or `LLMANIFOLD_ADMIN`).

Older workers without the plugin API can use custom caps instead:

```sh
llmanifold rook-caps --format calls   # one customcap.add call per line
```

## Development

```sh
pip install -e '.[dev,tray]'
pytest
```

The tests run on Linux and Windows.

## License

MIT
