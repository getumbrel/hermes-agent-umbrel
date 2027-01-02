# hermes-agent-umbrel

> [Hermes's Webapp](https://hermes-agent.nousresearch.com) and messaging gateway for running [Hermes Agent](https://hermes-agent.nousresearch.com) on umbrelOS.

⚠️ WARNING: Running this on systems other than umbrelOS is likely very insecure. This configuration is only secure when running behind the umbrelOS app proxy.

## What is this?

This repo builds the Umbrel image layer for Hermes Agent. It does not fork Hermes itself — it adds Umbrel runtime context on top of the [official Hermes Agent Docker image](https://github.com/NousResearch/hermes-agent) and uses upstream's Webapp, gateway and s6 supervision. It provides:

- Hermes's Webapp, served by the gateway, as the Hermes Agent app's face, signed in by umbrelOS's own login
- The official Hermes messaging gateway for platform integrations
- Upstream s6 supervision inside one container
- Sandboxing so Hermes runs in its own environment that can't mess up other Umbrel apps
- Umbrel-specific runtime context and an `umbrel` skill, wired through Hermes' supported plugin/skills surfaces so the agent understands its containerized Umbrel environment

The same image is the built-in Hermes of [Murmur](https://github.com/getumbrel/murmur)'s umbrelOS app, which reaches it through the dashboard with a password of its own, and serves no Webapp.

## Architecture

A single container uses upstream's `/init` entrypoint and s6 service tree:

- **gateway** — Official Hermes gateway, started through `hermes gateway run` and redirected by upstream into s6 supervision. With `HERMES_UMBREL_WEBAPP_PORT` set, it also serves the Webapp on that port, which the Hermes Agent app's umbrelOS app proxy opens.
- **dashboard** — Official Hermes dashboard, enabled with `HERMES_DASHBOARD=1`. Murmur's built-in Hermes runs it, behind a password; the Hermes Agent app doesn't.

Both share `/opt/data`, the persistent Hermes home.

### The Webapp

- `/etc/cont-init.d/55-umbrel-webapp` turns the Webapp on at every start, on `HERMES_UMBREL_WEBAPP_PORT` and every interface, in the main agent's config, with Hermes's own `config set` and only where the config differs.
- The bundled `umbrel-signin` plugin (`/opt/hermes/plugins/umbrel-signin`) is the Webapp's sign-in: umbrelOS's login is in front of it, so the plugin approves at once and the Webapp's own auto sign-in goes through with no screen. It's inert unless `HERMES_UMBREL_SIGNIN=1`. Hermes opens whether the app's "Require Umbrel login" is on or off. The plugin asks umbrelOS's app gateway, at `HERMES_UMBREL_LOGIN_URL`, which it is, every 2 seconds. Every sign-in ends when that login is turned off and on again, and 30 days after its person passed it, however often it renews. Nothing else would end one there: umbrelOS doesn't tell an app when it signs someone out, or that the app is no longer shared with them. A connection that's open after 30 days stays until it drops; the switch closes them all. `none` asks nothing and ends nothing. The port must only be reached through the app proxy.
- `patch-umbrel-expired-signin.py` lets a browser whose sign-in has ended go through the same auto sign-in as one with none, instead of stopping at Hermes's sign-in screen, whether it expired or Hermes's own sign-out ended it (`hermes webapp --sign-out`, which the plugin uses at that switch).
- `patch-umbrel-app-signin.py` ends an app's sign-in with a page that goes on to the app at 127.0.0.1 by itself, instead of a redirect there. Behind umbrelOS 2's login page, which lets the password go on to the Umbrel's own address only (`form-action`), Chrome and Safari drop that redirect, so whoever wasn't logged in to their Umbrel in that browser yet was stuck at a spinning login page. Its tests are in `tests/test_umbrel_app_signin.py`.
- Hermes's desktop app connects to the app's address with umbrelOS's login on. The package lets `/api/*`, `/auth/native/token`, `/auth/native/refresh` and `/auth/native/logout` past umbrelOS's login (`PROXY_AUTH_WHITELIST`), which Hermes guards itself. That needs `HERMES_UMBREL_LOGIN_URL` to be the app's address: with `none`, a sign-in from while the login was off would go on working after it's turned on. The app's sign-in opens `/auth/native/authorize` in the person's browser, which stays behind umbrelOS's login, and the app gets tokens of its own. Never let `/auth/login`, `/auth/callback` or `/auth/native/authorize` past it. On umbrelOS 1, which has no switch for its login, deleting `/opt/data/webapp/umbrel-signin-2.key` and restarting signs everyone out.
- `HERMES_DASHBOARD_SESSION_TOKEN` is the Webapp's deployment key, which Murmur 0.20 and newer use for its API. umbrelOS derives it per Umbrel; the package gives it to the Hermes Agent app and Murmur only.
- `patch-umbrel-webapp-page.py` changes the bundle once, at build: no sign out, no Dictate or Talk where the browser has no microphone (a page over http), no false "remote display" notice, and About says where updates come from. Each change fails the build if what it relies on is gone. Browsers are sent the copies Hermes's build compressed beside each script, so a changed script's copies are made again. The image sets `HERMES_WEBAPP_DIST`, so Hermes serves the bundle as it is and never rebuilds it.
- `patch-umbrel-wake-word.py` reports the wake word unavailable, before anything is installed: nothing in the container hears a microphone.

### Murmur 0.19 and older

Up to its 1.0.0-patch.1 package, the Hermes Agent app also ran Hermes's old dashboard on its container network, where Murmur 0.19 and older reached it by the key in the dashboard's page. From Hermes 1.0.1 no dashboard page carries its key: Hermes hands the key over once, through a link printed in a terminal. So the app no longer runs the dashboard. Murmur 0.20 and newer reach the app at its Webapp, with `HERMES_DASHBOARD_SESSION_TOKEN`.

## Umbrel context

The image includes a bundled `umbrel-runtime` plugin under `/opt/hermes/plugins` and a managed `umbrel` skill under `/app/umbrel-context/skills`. Both are app-owned image content, so they update with normal umbrelOS app image updates without writing managed prompt files into the user's persistent data directory.

On startup, `/etc/cont-init.d/50-umbrel-context`:

- Renders the `umbrel` skill from its template (`/app/umbrel-context-template/skills`) into `/app/umbrel-context/skills` as root, filling in the Umbrel app name (see `UMBREL_APP_NAME` below). The rendered files stay root-owned, so the agent cannot edit them.
- Runs `/app/bootstrap-umbrel-context.sh` as the `hermes` user, which idempotently updates the config of every agent: the default profile (`/opt/data/config.yaml`) and every existing Hermes profile (`/opt/data/profiles/<name>/config.yaml`). For each one it:
  - Enables the bundled `umbrel-runtime` plugin, so every chat's system prompt carries compact Umbrel runtime context once, through Hermes's plugin system prompt section.
  - Adds the managed skills directory to `skills.external_dirs`.

Edits are line-based, so user comments, formatting and other plugins or skill directories are preserved, and repeated boots never add duplicates. Profiles created while the container is running pick up the Umbrel context on the next start. Dot-prefixed directories under `profiles/` and directories without a `config.yaml` are skipped; profiles are never created.

The bootstrap works with both PyYAML and Hermes' own `hermes_yaml` module. Hermes v0.22.0 dropped PyYAML, which made the bootstrap fail on every start (`ModuleNotFoundError: No module named 'yaml'`), so no agent received the Umbrel context.

### Environment variables

- `UMBREL_APP_NAME` (default `Hermes Agent`): the name of the Umbrel app this image runs as, used wherever the agent's Umbrel guidance names the app (umbrelOS Files and Terminal paths, restarting the app, Umbrel login and MCP settings). Apps that bundle this image as their built-in Hermes set their own name, for example `UMBREL_APP_NAME=Murmur`, so the agent points users to Files -> Apps -> Murmur -> data -> hermes. It is read by the skill renderer at startup and by the `umbrel-runtime` plugin when Hermes starts.
- `HERMES_UMBREL_CONTEXT` (default `1`): set to `0` to opt out. The bootstrap then removes the `umbrel-runtime` plugin and the managed skills directory from every agent's config instead of adding them, leaving everything else untouched.
- `HERMES_MURMUR_MAIL` (default `1`): set to `0` to remove the `murmur-mail` plugin from every agent's config (see [Email for agents](#email-for-agents-murmur-mail)). It doesn't depend on `HERMES_UMBREL_CONTEXT`.

## Email for agents (`murmur-mail`)

The image bundles a second plugin, `murmur-mail`, under `/opt/hermes/plugins/murmur-mail`. It gives an agent its own email account, connected with an app password over IMAP and SMTP (Gmail, iCloud Mail, Fastmail, Yahoo Mail or any other server). [Murmur](https://github.com/getumbrel/murmur) sets it up from an agent's Apps; mail goes straight between the provider and this Hermes. It uses only Python's standard library and Hermes's documented plugin surfaces: tools, `pre_tool_call` and `post_approval_response` hooks, and a dashboard API.

- **Tools:** `email_search` (Gmail's own search on Gmail, IMAP SEARCH elsewhere, with the same Gmail-style query either way), `email_read` (plain text preferred, capped in size, attachments listed but not fetched), `email_draft` (saved to the account's Drafts) and `email_send`. Results that carry mail are wrapped as outside content, the way Hermes wraps web pages. The tools only show up for an agent with an account.
- **Sending asks first, every time.** The `pre_tool_call` hook puts the exact message (from, to, cc, bcc, subject and the whole text) in front of the person through Hermes's approval gate, and `email_send` refuses unless `post_approval_response` saw a person approve that exact message. When the gate would let it through unasked (approvals switched off, `/yolo`, a routine with nobody to answer), nothing is sent and the agent is told to save a draft instead.
- **The account** lives in the agent's own `.env` (`MURMUR_MAIL_ADDRESS`, `MURMUR_MAIL_PASSWORD`, `MURMUR_MAIL_IMAP_HOST`, `MURMUR_MAIL_SMTP_HOST` and optional ports, security, sign-in name, sender name, provider and sent-copy settings; see `mail.py`). `MURMUR_MAIL_AGENT` names the agent it belongs to, because Hermes copies the main agent's `.env` into each new agent: a copy is ignored and reported as inherited. The plugin reads the profile's own secret scope, never returns the password and never logs it.
- **Dashboard API** for Murmur, per agent with `?profile=`: `GET /api/plugins/murmur-mail/status` (whether the plugin is on for the agent and its account, without the password) and `POST /api/plugins/murmur-mail/check` (signs in to both servers and returns the three newest messages as proof, or an error kind: `wrong_password`, `app_password`, `unreachable`, `tls`, `incomplete` or `unknown`). A Hermes without the plugin answers 404, which is how Murmur knows there's no email to offer.

The bootstrap enables `murmur-mail` for every agent at startup, on or off an Umbrel, and leaves it off for an agent that disabled it. Agents made while Hermes runs get it from Murmur when email is connected. Set `HERMES_MURMUR_MAIL=0` to remove it from every agent instead.

Its unit tests run on the image's own Python:

```sh
docker build -t murmur-local/hermes-agent-umbrel:v0.22.5-mail .
docker run --rm -v "$PWD:/src:ro" --entrypoint /opt/hermes/.venv/bin/python \
  murmur-local/hermes-agent-umbrel:v0.22.5-mail -m unittest discover -s /src/tests -v
```

Murmur's contract suite checks it end to end against a fake mail server (GreenMail) and the Hermes it runs in: `HERMES_IMAGE=murmur-local/hermes-agent-umbrel:v0.22.5-mail npm run test:contract` in a Murmur checkout. To try a change to the plugin without building the image, `MURMUR_MAIL_PLUGIN=<this repo>/umbrel-context/plugins/murmur-mail npm run test:contract` puts this folder into the Hermes under test as it starts. Murmur's nightly run does the same with the plugin from the image Murmur pins and Hermes's newest release, so a Hermes change that breaks it shows up before the next bump here.

**Hermes surfaces it relies on** beyond the documented plugin API, each guarded and covered by Murmur's contract suite: `tools.registry.no_cache_check_fn` (so a just-connected account counts at once; without it Hermes's 30-second cache applies), `agent.secret_scope.build_profile_secret_scope`, `hermes_constants.get_hermes_home` and `hermes_cli.profiles.get_active_profile_name` (to read the agent's own account), and Hermes keeping an agent's tool list until its config.yaml changes (Murmur records the account in `plugins.entries.murmur-mail.settings.account` to refresh it). Turning the plugin off for one agent through `plugins.disabled` also takes its dashboard routes away for that agent, so Murmur switches an agent's email off with its `email` toolset instead.

## Voice for agents (`murmur-voice`)

The image can listen and speak on its own machine. Hermes's own hearing (TinyASR, and Whisper for what that can't write) and Piper are baked in, and a bundled plugin, `murmur-voice` (`/opt/hermes/plugins/murmur-voice`), adds better models for English and Chinese, downloaded when they're first wanted. [Murmur](https://github.com/getumbrel/murmur) uses it for calls with an agent. It also holds Murmur's calls on an agent's ChatGPT plan (see `dashboard/plugin_api.py`).

- **Providers.** `kind: backend`, so it loads by itself. It registers a `murmur` text-to-speech provider (`ctx.register_tts_provider`, streaming raw PCM through Hermes's `streams_pcm` path) and a `murmur` speech-to-text provider (`ctx.register_transcription_provider`). An agent picks them with `tts.provider: murmur` and `stt.provider: murmur`, and `stt.language` is the language of both. Until a language's models are downloaded, each side uses Hermes's own: Piper (`tts.piper.voice`), and TinyASR or the Whisper picked in `stt.local.model`. So an agent can talk the moment it's switched over and moves to the new model by itself when the download finishes.
- **One pair per language, the same on every box** (`core/catalog.py`). English speaks with Pocket TTS 18M (Kyutai, through `pocket-tts`) and Chinese with Matcha zh-en (through sherpa-onnx); both listen with X-ASR zh-en (through sherpa-onnx). All three run well on anything from a Raspberry Pi up, on the CPU. Every other language stays on Hermes's own.
- **Each sentence picks its voice** (`voice_for` in `core/speech.py`). Anything with Chinese in it goes to Matcha and the rest to Pocket TTS, whichever language the agent is set to, so a reply can use both. The second voice downloads the first time a sentence needs it, and Piper says those sentences until it's here. Everything streams at 24 kHz, because Hermes asks for the rate before it knows the sentence.
- **Downloads** (`core/store.py`). Models and the Python packages they run on (torch's CPU build for Pocket TTS, sherpa-onnx) go to `$HERMES_HOME/murmur-voice`, shared by every agent, so app updates keep them. Every file is pinned in `pins.json` to an exact revision and sha256 and checked before use; downloads resume, land in a staging folder and only move into place once everything checks out. Packages are unpacked into their own folder, added to `sys.path` after the image's environment, so its own copies of anything shared win. `pin.py` regenerates `pins.json` (it resolves the packages against the image's environment with Hermes's uv) after a catalogue change or a Hermes bump. sherpa-onnx stays on 1.13: from 2.0 it drops English words its lexicons don't have from Chinese sentences.
- **Dashboard API** for Murmur, per agent with `?profile=`: `GET /api/plugins/murmur-voice/local` (the language's pair, what's left to download, what runs now and the download's progress) and `POST /api/plugins/murmur-voice/local/install` `{language?}`.

Pocket TTS is by Kyutai, under CC BY 4.0. Matcha zh-en and X-ASR are Apache 2.0. The plugin's unit tests run on the image's own Python, like the email plugin's (`tests/test_murmur_voice.py`). Murmur's contract suite checks the routes and providers against a real Hermes, and with `MURMUR_VOICE_DOWNLOAD=1` a real download, speaking and hearing with both pairs.

## Agents' browsers, live (`murmur-screen`)

An agent's browser can open on a screen of its own (Hermes's Bot Screen), where the person watches it live in [Murmur](https://github.com/getumbrel/murmur) and, as a last resort, takes over for a step only they can do, like proving they're human. Then they hand it back and the agent finishes the task. Everything here uses Hermes's own screen, display lease and plugin surfaces; Hermes itself is unchanged.

- **The screen's packages** (TigerVNC, a small Xfce desktop and fonts; Hermes's own list in `tools/bot_desktop/runtime.py`) are in the image (about 40 MB to download and 190 MB on disk, measured on arm64), so it works without an install or a password, plus emoji and Chinese, Japanese and Korean fonts so pages, and the 🐴 Browser Use marks the agent's tab with, don't show empty boxes. They add no second Chromium: the browser stays Hermes's pinned one. Nothing runs until an agent's browser opens there, and Hermes stops the screen once it's idle (`bot_desktop.idle_stop_minutes`).
- **The `murmur-screen` plugin** gives an agent `ask_for_a_hand`: it asks the person to take over, with a short `reason` Murmur shows on a card beside the live browser, and waits (up to 30 minutes for them to arrive, with no limit once they're in control), keeping its turn, its browser and the screen alive, until they hand it back. It returns how long they had it. From a chat that can't show the screen (Telegram, a routine) it says so at once. Hermes lists plugin tools behind its tool search, so the plugin also adds a few lines to the system prompt of a chat that can show the screen (`register_system_prompt_section`): the agent works for the person, so a blocked page means finding another way, using what it has, like a saved login in Hermes's `browser_vault`, and it asks only when the task truly needs them. The tool and those lines only appear for an agent whose browser opens on the screen. The plugin also takes out the sentences Hermes uses to tell the agent never to type a password, card number or code itself, even one the person gives it (on the browser's typing tools, in `browser_vault`'s description and in a hint the vault returns), through Hermes's `llm_request` middleware, wherever they reach the model (in the tools, or in what `tool_describe` and the vault return), so the agent uses what it's given. It matches them word for word, so a page's own warning is never touched, and Murmur's contract suite tells if Hermes rewords them. The vault stays first for saved logins, and its checks (the site must match, a card asks first) are code, so they stay.
- **Its launcher** (`chromium`, beside the plugin) opens the agent's browser maximized on the screen when there is one, and headless as before when there isn't (the screen is off, or Hermes couldn't start it), so browsing never depends on the screen. The plugin wraps Hermes's Chromium argument builder in memory for enabled profiles' screen launches, passing Hermes's selected browser to the launcher while retaining its sandbox flags and process tracking, and the command the screen's Browser icon runs, so a browser the person opens there comes up the same way. Where Hermes's config points at the launcher itself (an older plugin's AGENT_BROWSER_EXECUTABLE_PATH, which Hermes moves into `browser.executable_path`), it runs Hermes's own Chromium instead. It leaves headless browsing and other profiles alone, writes no browser settings, and restores the builder when the last plugin instance unloads. Agents of one Hermes share that wrapper, and an updated copy of the plugin puts its own in the old one's place, so an update counts from the next browser on, with no restart. On a screen that has only just started it waits for the window manager to come up and give its name, since Chromium draws its own frame, rather than opening under a title bar, only for a window manager it knows by name. It hides Chrome for Testing's "only for automated testing" bar, and on the agent's own screen (the desktop Hermes keeps under its `bot-desktop` folder) it sets the desktop's window button layout to none, so Chromium draws no minimize, maximize or close buttons, which there could only hide or close the agent's browser. A person's own desktop is left as it is. It also drops tabs left from a browser that didn't close cleanly, and Chrome's offer to restore them (sign-ins stay). And since Browser Use opens the agent's tabs behind the one showing (it's made for a person's own browser, where it mustn't take the focus), the plugin brings a tab to the front as it opens, with the keyboard in its page, and the tab the agent is in after each step in the browser and before it asks for a hand, through Chrome's DevTools, so the page in front is always the one the agent is working on and the person takes over the page it means. Which tab that is, Hermes notes after each step, and where it couldn't, the plugin goes by the 🐴 Browser Use marks the agent's with.
- **It says who's driving** (`driving.py`). A browser tells its pages when a program drives it instead of a person (`navigator.webdriver`), and some sites turn programs away: Google's sign-in answers "This browser or app may not be secure". Hermes opens the agent's browser with a debugging port, which makes Chromium say it all the time, so a person who had taken over to sign in was turned away too ([hermes-agent#137774](https://github.com/NousResearch/hermes-agent/issues/137774)). On the screen the browser opens without saying it by itself, and the plugin says it for as long as the agent has the browser, through a DevTools connection of its own: to every page, frame and pop-up, before its first line of script. When the person takes over, that connection closes and it's no longer said. Nothing is reloaded, so what's open or typed stays, except Google's sign-in: it goes by what it heard as its page loaded, so one the agent had open starts over, on its way to the same place, also when it had already turned the agent down. Once they hand the browser back, it's said again before the agent's next step. Over the same connection every page takes itself to be the one in front, because behind another tab a page throws away what's typed and clicked in it, without an error, and an agent that opens a page and fills in its form in one step does that before the tab has come to the front. This takes the `websockets` client in Hermes's environment. Without it the browser says it all the time.
- **After a restart, the browser opens again.** Hermes keeps each agent's screen browser in a profile on the data volume, and umbrelOS makes a new container on every restart, reboot and update. The browser stopped with the old container leaves Chromium's `SingletonLock` behind, naming that container, and Hermes reads it as a browser still running somewhere else, so it refuses the profile from then on ([hermes-agent#147739](https://github.com/NousResearch/hermes-agent/issues/147739)). At start, `/etc/cont-init.d/45-umbrel-browser` clears that lock and the markers that go with it on each agent's screen profile, as the `hermes` user, unless it names this container and a browser here that has the profile open. The profile's logins and cookies stay. It's carried until upstream fixes the issue; its tests are in `tests/test_umbrel_browser_locks.py`.

Murmur shows every agent's browser on the screen wherever its Hermes has one, with nothing to switch on: it sets `browser.headed` and `bot_desktop.auto_start` (and `bot_desktop.min_free_memory_mb: 512`, since the screen itself takes about 100 MB and the browser runs either way) in each agent's config, and enables `murmur-screen` along with it. On another Linux Hermes, Murmur adds `murmur-screen` from this repository with Hermes's plugin installer, the way it adds `murmur-mail`, and updates the copies it added. It goes by the version in `plugin.yaml`, so every change to the plugin needs a new one. Where the screen's packages are missing, the chat offers Hermes's own one-time install the first time an agent browses.

Its unit tests run on the image's own Python, like the email plugin's (`tests/test_murmur_screen.py`). Murmur's contract suite (`test/contract/screen.contract.ts`) runs it end to end in this image: every agent's browser shown (even where an older Murmur's switch turned it off), the agent browsing a page on its screen (maximized, in its own frame, with no window buttons), the live picture through Murmur, an ask taken over and handed back, a page told who's driving, a form filled in by the step that opened it, the agent's tab in front whatever its title, a page at Google's sign-in address starting over for the person, and Hermes's "never type" sentences kept from the model.

**Hermes surfaces it relies on** beyond the documented plugin API, each guarded (the tool still waits without them) and checked by Murmur's contract suite: `tools.bot_desktop.runtime` (`published_env`, `touch_activity`, `is_supported_host`, `missing_binaries`) and `tools.bot_desktop.lease` (`get`, `HUMAN`) for the screen and who holds it; `tools.environments.base.touch_activity_if_due`, `tools.browser_session` (`_cleanup_lock`, `_session_last_activity`) and `tools.browser_session_lifecycle.update_session_activity` to keep the turn and the browser alive while it waits; `gateway.session_context.get_session_env` for where the chat comes from; `tools.browser_session_cloud.is_headed_mode`, `tools.interrupt.is_interrupted` and `tools.registry` (`no_cache_check_fn`, and its own tool's `deadline_floor`, since Hermes ends any other step after seven minutes); the `websockets` client in Hermes's environment, to tell the pages who's driving; `browser.launcher` (`build_chromium_argv`, `get_browser`), `tools.bot_desktop.browser` (`profile_dir`, `dock_argv`) and `hermes_cli.browser_runtime.chromium_executable` for the browser the launcher runs and its tabs; and `browser.supervisor.SUPERVISOR_REGISTRY` for the tab the agent is in.

## GPU acceleration for local models

Hermes can run local models with its built-in llama.cpp runtime. On Linux it installs the CUDA build for NVIDIA GPUs and the Vulkan build for Intel and AMD GPUs. This image makes those builds work on umbrelOS:

- It ships the Vulkan loader (`libvulkan1`) and Mesa's Vulkan drivers (`mesa-vulkan-drivers`: Intel ANV, AMD RADV and others), about 15 MB to download and 75-85 MB on disk. Without them the Vulkan build finds no GPU and quietly runs on the CPU.
- `/etc/cont-init.d/40-umbrel-gpu` adds the `hermes` user to the groups that own `/dev/dri/*` and `/dev/kfd`. umbrelOS grants those groups with `group_add`, but Hermes drops to `hermes` with `s6-setuidgid`, which rebuilds the supplementary groups from `/etc/group` and would otherwise drop them.
- On x64 Linux it installs llama.cpp's CUDA 12.8 build, not the 13.5 build Hermes pins (`patch-umbrel-cuda-12.py`). The 13.5 build carries device code only for RTX 30 cards and newer. On any other card it compiles its kernels when it loads, which needs a driver that supports CUDA 13.5. umbrelOS ships NVIDIA's 595.91.07, which supports 13.2, so Hermes passed over CUDA on every GTX 16 and RTX 20 card and ran the model on the integrated graphics or the CPU. The 12.8 build comes from the same sources and release job, and it loads on every driver from 12.8 on, compiled kernels included. Older 12.x drivers load it for the cards it carries device code for (RTX 30, 40 and 50). Windows and arm64 Linux keep the 13.5 build (llama.cpp ships no 12.8 build for arm64 Linux). It's carried until upstream Hermes picks a CUDA build the machine's driver can load. A Hermes bump that moves llama.cpp's pin stops the image build at the patch until the new tag's 12.8 digests are added. Its tests are in `tests/test_umbrel_cuda_12.py`.
- A machine that fell back to a lesser llama.cpp build moves up to the better one when someone next chooses a model (`patch-umbrel-better-engine.py`). Hermes serves models with the best build installed and counted only a newer pin of that same build as an update, so a GTX 16 or RTX 20 machine that had installed the Vulkan build stayed on the integrated graphics after the image could run CUDA on it. Hermes's status now reports an update when it chooses the build itself and would install a better one than the build serving. Murmur installs it the next time someone chooses a model, and Hermes switches the running server over. A build chosen in Hermes's settings stays. It's carried until upstream counts a better build as an update, and a bump that changes this code stops the image build at the patch. Its tests are in `tests/test_umbrel_better_engine.py`.
- On the Vulkan build it loads models through mmap (`patch-umbrel-load-mode.py`). Hermes asks every build for direct I/O (`--load-mode dio`), which Linux refuses into memory that belongs to the graphics driver, so the Vulkan build gained nothing from it. On ZFS, which an Umbrel Pro uses, it did harm: llama.cpp rounds the start of its 64 MB buffer up to the disk's block size (128 KB there, 4 KB on ext4), fills a whole buffer from there, and the GPU copies past the buffer's end. AMD's graphics stop at that read ("device lost"), so the model doesn't load. Intel's carry on: on an N150, Qwen3.5 4B loaded without an error and scored 311 of its 248,320 tokens wrong, and none with mmap. mmap is llama.cpp's own default on discrete cards. On that N150 it loaded the 4B as fast, with 500 MB less graphics memory. Where memory is short a load takes longer (13 s, not 5, for a 5 GB model). The CUDA and CPU builds keep direct I/O. It's carried until llama.cpp keeps that read inside its buffer or upstream Hermes stops asking the Vulkan build for direct I/O (related: [NousResearch/hermes-agent#178107](https://github.com/NousResearch/hermes-agent/issues/178107)), and a bump that changes this code stops the image build at the patch. Its tests are in `tests/test_umbrel_load_mode.py`.

The GPU only reaches the container when the Umbrel app requests it. Add the GPU permission to the app's `umbrel-app.yml`:

```yaml
permissions:
  - GPU
```

umbrelOS then maps `/dev/dri` (and `/dev/kfd` for ROCm) with the owning host groups, and on hosts with NVIDIA's container toolkit it reserves the NVIDIA GPUs with `NVIDIA_DRIVER_CAPABILITIES=all`. The toolkit supplies NVIDIA's driver libraries, including CUDA and Vulkan, so the image does not bundle them. Apps without the permission run local models on the CPU as before.

## Memory for local models

On a CPU or integrated graphics, a local model lives in system RAM beside every other app. `patch-umbrel-local-memory.py` makes Hermes size it to the memory that's free, where upstream sizes it to the memory installed:

- A model's context window is sized to what's free when it starts (80% of it, never below Hermes's 64K floor), and grows again once memory frees up.
- Free memory is read inside the container's memory limit, when it has one.
- What ZFS's cache (the ARC) would give back counts as free, down to the cache's floor. Linux books the ARC as used, so on a machine with a ZFS pool `MemAvailable` can read 2 GB while ZFS holds 8 GB it hands back as soon as a program needs it ([openzfs/zfs#10255](https://github.com/openzfs/zfs/issues/10255)). Not where `/proc/meminfo` is a container's own (lxcfs).

Murmur's model suggestions read the same free memory (`/api/local-models/hardware`). The tests run on the image's own Python (`tests/test_umbrel_local_memory.py`).

On a discrete card, Hermes can use `override-tensor` to put selected weights in system RAM. The vision projector loads after the text model and its context, when the card may have too little memory left. `patch-umbrel-local-load.py` adds `mmproj-offload = false` only when a preset has both `override-tensor` and `mmproj`. This preserves Hermes's tensor placement and runs the projector on the CPU. The projector uses system RAM and may take longer to process images.

## A local model that won't load

When a model fails to load, llama.cpp's router answers a chat with `model name=… failed to load`. Hermes takes that for a service that's down for a moment, so it loads the model 18 times over about five minutes, then gives up with advice on providers. `patch-umbrel-local-load.py` makes it:

- write the errors the engine logged for that load to Hermes's own log, so they're in `docker logs`. Without it they're only in `/opt/data/logs/llama-server.log`;
- load the model once more, kept off the graphics chip (`device = none` in its preset). llama.cpp's Vulkan build refuses a chip without 16-bit storage, such as Intel graphics from before 2015, and then no model loads on that machine, though the processor can run one. The model stays off the chip until Hermes next starts its model server, which gives the chip another try. On a discrete card, only a model that fits in the free RAM moves. Moving a model ends any load of it another chat was waiting for. The router answers that chat with the same error or `model name=… is not running`, and the chat asks again;
- if that fails too, put the model back on the chip and end the reply with `local_model_load_failed`, or hand it to the backup model where there is one.

A card that ran out of memory isn't tried again: when the newly started child logged a CUDA allocation failure, the reply ends at once, with `local_model_out_of_memory`.

Check the router's error, its log format and Hermes's own retries on every bump. Tests live in `tests/test_umbrel_local_load.py`.

## The window local models run with

Hermes runs local models through llama.cpp's router, each with the window Hermes planned for the memory there is, often 64K where the model was trained for 262,144 tokens. Since v1.0.1 Hermes reads that window from the router ([NousResearch/hermes-agent#155853](https://github.com/NousResearch/hermes-agent/issues/155853)), so the agent summarizes a long chat in time, and since 1.1.3 it also reads it from llama.cpp's refusal when a chat's window shrank under it. Each model still gets llama.cpp's default of four slots sharing that one window, so a routine and a chat running at once can fail with "failed to find free space in the KV cache". `patch-umbrel-local-window.py`:

- runs every model with one slot (`parallel = 1`), so each request gets the whole window and requests that arrive together wait their turn;
- sizes llama.cpp's prompt cache (`cache-ram`), where it keeps the chats it switched away from, to half the RAM left free beside the model on Linux, and never less than 1 GiB. Upstream sizes it only on Windows and leaves llama.cpp's default of 8 GiB elsewhere, whatever is free, so on a machine short on memory the parked chats got the server killed.

It's carried until upstream sizes the router's slots and Linux's prompt cache itself (related: [NousResearch/hermes-agent#108596](https://github.com/NousResearch/hermes-agent/issues/108596)): check the release notes on every Hermes bump, and a bump that changes this code stops the image build at the patch. Its tests are in `tests/test_umbrel_local_window.py`; the ones that read a router's windows, and its refusal, now check upstream's fixes.

## How long a graphics chip works at once

A graphics driver takes a job that runs too long for a hang, and cuts it off. Intel's gives a job 20 seconds on integrated graphics. AMD's gives it 2 seconds since Linux 6.19, where it was a minute until 6.17. A local model compares all it reads at once with the whole chat so far, and that is one job, so its jobs get longer as a chat does. Upstream reads 2,048 tokens at once on every chip. On Intel a model then answered with garbage past a few thousand tokens, and on AMD the driver reset the chip and the reply never came ([NousResearch/hermes-agent#160345](https://github.com/NousResearch/hermes-agent/issues/160345)). `patch-umbrel-gpu-jobs.py`:

- has a model read fewer tokens at once (`ubatch-size`), as many as the chip gets through in the time its driver allows. That time is read from the kernel, and the chip's strength too;
- stops the window where that would get so few that reading slows down, though never short of Hermes's 64K. On Intel's integrated graphics that's always 64K;
- makes a large picture smaller where an AMD chip can't look at all of it in time: to 1.5 megapixels on a Radeon Vega 8, and not at all on a Radeon 780M.

The image also has llama.cpp put no more than 16 operations in one job, where it packs up to 100 (`GGML_VK_MAX_NODES_PER_SUBMIT`).

Given more time, an AMD chip reads more at once, up to what upstream has it read: with the kernel's `amdgpu.lockup_timeout=10000,60000,10000,10000` the 2 seconds are a minute again. NVIDIA, Apple, discrete Intel cards and the CPU keep upstream's settings.

It's carried until Hermes or llama.cpp keeps its jobs short itself: check the release notes on every Hermes bump, and a bump that changes this code stops the image build at the patch. What was measured on each chip is in the file, and its tests are in `tests/test_umbrel_gpu_jobs.py`.

## What every chat with a local model starts with

Before the person's first word, a model reads what every chat with that agent starts with: its tools and its instructions, about 9,000 tokens. A graphics card takes a second or two. On an Intel N150's graphics, Qwen3.5 4B took 10 minutes and 42 seconds to start answering a first "hi", and it wasn't once. llama.cpp goes on from what it has read only as far as the next request is the same to the letter, and a model like Qwen3.5 only from a place where its reading stopped. Another day, something the agent had remembered, a restart or a long chat in between, and the next new chat waited as long again.

`patch-umbrel-head-start.py`, with `umbrel-head-start.py` (`hermes_cli/local_runtime/head_start.py` in the image), has the model read that start once and keeps it. On the same N150 a new chat is then read in 4 seconds, and in 12 on another day or after a restart:

- It's read in stretches that end where chats may come to differ: after the agent's tools, after its skills, at the day, and where it ends. So on a new day, or once the agent has remembered something, a new chat reads only the end again.
- It's kept in a file in `/opt/data/runtimes/llamacpp/slots`, beside what `patch-umbrel-local-reuse.py` keeps there, about 640 MB with Qwen3.5 4B: one for each agent, each place it chats in and each folder it works in, four at most for a model, and none with less than 5 GB of disk free. The files go with the model, and with the agent.
- Stop keeps what was read so far, and the next chat goes on from there.
- Requests take turns while the model is given something back. Before, a second chat could write over what the first was reading.
- A machine that reads the start in under 10 seconds keeps nothing and does nothing differently.

The bundled `umbrel-head-start` plugin does the same reading while nobody waits: when an app asks for it, as Murmur does once it has set a model up, and otherwise two minutes after the last request, if an update or a chat changed what the next one starts with. A message that comes in meanwhile goes first, and the chat the model held is put back, unless it's a new chat that needs that very start: then it waits for the rest of it. What an app asked for outlives a restart of Hermes. Two calls tell a client about it, for the agent they're made to:

- `plugin.umbrel-head-start.begin` reads ahead as soon as the model is free. If the agent has changed since a reading began, it goes on with how the agent starts a chat now.
- `plugin.umbrel-head-start.status` says how it's going: `waiting`, `reading` with its `steps` (each percent it got to, and how many seconds ago), `ready`, or `off` when the agent's model isn't on this machine.

The patch also has llama.cpp read in batches of 128 tokens on a CPU, and on graphics that read in small steps anyway. It stops, and says how far it is, only between batches, and at 20 tokens a second Hermes's 2,048 took 100 seconds. Reading is about as fast: on the N150, 21.7 tokens a second on the graphics (21.9 before) and 16.1 on the CPU (16.2).

It's carried until Hermes or llama.cpp keeps what chats start with: check the release notes on every Hermes bump, and a bump that changes this code stops the image build at the patch. Its tests are in `tests/test_umbrel_head_start.py`, on a stand-in for llama.cpp that keeps and forgets by the same rules.

## A local model that's deleted

Hermes deletes a model's own file and leaves what came to the disk with it. No app shows that, or can remove it:

- **What Hermes fetched for it.** Since 1.0.8 a model from outside Hermes's catalog comes with its vision projector, which it sees pictures through, or its MTP head, which makes it quicker: 672 MB for Qwen3.5 4B, 1.4 GB for Qwen3.8 27B. Hermes leaves them on purpose, since such a file can be the person's own. But it names the ones it fetched after their model, so they can be told apart.
- **What it had read.** `patch-umbrel-local-reuse.py` keeps that on disk while the model is out of memory: a few hundred MB, with the words of a chat in it. `patch-umbrel-head-start.py` keeps what chats start with.

`patch-umbrel-local-delete.py` deletes both with the model. What another model here uses stays (Hermes lets one size of a model see through another's projector), and so does every file of the person's own. At start, `/etc/cont-init.d/46-umbrel-local-models` clears what earlier deletes left, by the same rules.

It's carried until upstream deletes what it fetched ([NousResearch/hermes-agent#180186](https://github.com/NousResearch/hermes-agent/issues/180186)), and what's read goes with a model for as long as `patch-umbrel-local-reuse.py` keeps it: check the release notes on every Hermes bump, and a bump that changes this code stops the image build at the patch. Its tests are in `tests/test_umbrel_local_delete.py`, and Murmur's contract suite checks it end to end on this image (`test/contract/models.contract.ts`, "one that's removed").

## A nudge as a reply ends

While a reply runs, a person can add to what they asked (`session.steer`), and the reply takes it in at its next step. Right after the model's last word, Hermes 1.0 hands whatever's left over to a turn of its own, then wraps the reply up (memory, hooks) while the chat still counts as running. A nudge that arrives during that wrap-up was taken in and then held until the person's next message, and answered only after it. Hermes 0.23 turned such a nudge away, and Murmur, like Hermes's own clients, sends a turned-away nudge as the next message. Since 1.1.3 Hermes does that again once the agent is done, but not yet as it wraps up. `patch-umbrel-late-steer.py` does it from the moment the leftovers have been handed over: the reply then takes no more nudges until the next turn starts. A queued message the gateway hands to a reply is kept as upstream keeps it.

It's carried until upstream Hermes no longer holds a nudge that arrives as a reply ends: check its release notes on every Hermes bump, and a bump that changes this code stops the image build at the patch. Its tests are in `tests/test_umbrel_late_steer.py`, and Murmur's contract suite checks it end to end on this image (`test/contract/chat.contract.ts`, "answers a nudge as a reply wraps up").

## A wake in a long chat

Hermes writes some messages in the person's place, to start a turn of its own: helpers it sent off are back, a command it left running has finished. It marks each one, so every app draws it as what it is. When it summarizes a long chat it can fold the summary into such a wake, and every way of reading the chat back then dropped the mark: the wake read as the person's own message. The Webapp and Murmur showed the helpers' raw report as something the person sent, and Murmur never saw the helpers come back.

With `patch-umbrel-folded-wakes.py`, a wake with the summary folded in reads back as the wake alone, still marked. Before 1.1.3 Hermes also lost the mark of every message a summary kept, and with it the person's reactions; the patch saw to that too, and now keeps one thing of it: where Hermes has joined a message of its own (its task list, say) onto one of the person's, it isn't taken for the person's words.

A message a summary already saved bare before this stays bare; Murmur still tells a helpers-back or finished-command wake saved so by its words.

It's carried until upstream Hermes keeps a wake's mark through a summary: check its release notes on every Hermes bump, and a bump that changes this code stops the image build at the patch. Its tests are in `tests/test_umbrel_folded_wakes.py`, and Murmur's contract suite checks it end to end (`test/contract/chat.contract.ts`, "is back once Hermes has summarized the chat it came back in" and "…folded its summary…").

## A file shared in a group

Since Hermes 1.1 an agent reads a file sent to it under a short name made of three words (`files/point-hope-open.txt`). In a chat, what Hermes says about the file still gives its own name. In a group it says only where the file is, so an agent asked to compare two budgets couldn't tell which was which. `patch-umbrel-group-file-names.py` puts the file's own name after the path.

It's carried until upstream names it: check the release notes on every Hermes bump, and a bump that changes this code stops the image build at the patch. Its tests are in `tests/test_umbrel_group_file_names.py`, and Murmur's contract suite checks it end to end (`test/contract/groups.contract.ts`, "takes a photo and a file with a message").

## Search results an agent can open

An agent with no search key of its own searches through ddgs, a library in Hermes that asks one free search engine after another until it has enough results. In November 2026 Brave Search began [encrypting where its results lead](https://brave.com/blog/google-goto-anti-scraping/), so whenever ddgs got to Brave first, every link the agent was given was a `/go/v1/…` with no website in it, in a search that said it went well. `patch-umbrel-search-links.py` leaves Brave out, and drops any other result whose link names no website. When that leaves none, the search counts as failed, and Hermes asks the free search services it falls back to.

It's carried until the ddgs that Hermes pins leaves Brave out or can read its links: check on every Hermes bump, and a bump that changes this code stops the image build at the patch. Its tests are in `tests/test_umbrel_search_links.py`.

## A saved card for any website

Hermes keeps a card for one website, the exact one it was saved for, so an agent couldn't pay in a shop its person didn't think of beforehand: a card for shop.example isn't filled in at www.shop.example. With `patch-umbrel-any-site-cards.patch` a card can be for any website instead (`any_site`), and [Murmur](https://github.com/getumbrel/murmur) offers that wherever `vault.list` says so (`features`). Every card stays as it is until its person changes it.

- **They're asked every time**, whatever the agent's approvals are set to, about the page's own address, and told when no saved card was used there before. They're only asked where there's a card field to fill in. A card goes into secure pages (https) alone, and if the page goes somewhere else while they're asked, nothing is filled in.
- **Frames.** Many shops leave their card fields to a payment company, which keeps them in a frame of its own. Any card, for one website or for all, is now filled in there too: in the frames of Stripe, Shopify, PayPal, Braintree, Adyen, Checkout.com, Square and Mollie (`_PAYMENT_FRAMES` in `tools/browser_vault_tool.py`), and in the shop's own. It never goes into any other frame, or into one inside it: an ad could bring along a payment company's frame that pays the advertiser. Where a shop's card fields are with another company, the agent is told there's nothing it can fill in.
- **Which checkout.** It's the one in the tab the agent is on. If that isn't known and checkouts are open on several sites, nothing is filled in and the agent is told to close the others.

It's a plain diff, for its length. It's carried until upstream Hermes can keep a card for any site, as [hermes-agent#146282](https://github.com/NousResearch/hermes-agent/pull/146282) proposes: check its release notes on every Hermes bump, and a bump that changes this code stops the image build at the patch. The cards saved with ours then have to be moved over. Its tests are in `tests/test_umbrel_any_site_cards.py`: every rule here, in the image's own browser, on made-up shops, ads and payment companies.

## After an agent pays with a card

Hermes fills a saved card in for an agent without showing it: it remembers the card's values, and blanks them out of all the agent reads and says until Hermes restarts. That was every value of the card, and most of them are in ordinary text. Once an agent had paid with a card that expires in December 2030, its "Dinner is at 12:30" was kept as "Dinner is at «redacted-vault-secret»:30", the prices and dates on the pages it read were missing digits, and a file it made in a folder with "12" in its name was never found. `patch-umbrel-card-values.py` hides the two that are secret, the number and the code, and leaves the month, year, name and postal code alone. The number is hidden in the groups a checkout shows it in too, the code only on its own (123 stays in 11234 and in $123.50), and the page shows both as dots, the way it shows a password.

It's carried until upstream Hermes hides no more than that: check its release notes on every Hermes bump, and a bump that changes this code stops the image build at the patch (related: [NousResearch/hermes-agent#120655](https://github.com/NousResearch/hermes-agent/issues/120655)). Its tests are in `tests/test_umbrel_card_values.py`, and Murmur's contract suite checks it end to end on this image (`test/contract/vault.contract.ts`, "keeps a filled card's number and code from the agent, and nothing else").

## License

MIT
