# Hermes Agent on Umbrel
# Thin Umbrel context layer on the official Hermes Agent image

# To update: docker buildx imagetools inspect nousresearch/hermes-agent:v1.1.1
FROM nousresearch/hermes-agent:v1.1.1@sha256:ddd4943cdf27b97202d3d045490bc4413cddfffd7d91ba7b04f06964b977ec6f

USER root

# GPU acceleration for Hermes' built-in local model runtime. On Intel and AMD
# GPUs Hermes installs llama.cpp's Vulkan build, which needs the Vulkan loader
# and Mesa's drivers; without them it silently falls back to the CPU. NVIDIA's
# CUDA and Vulkan userspace comes from the host's container toolkit when
# umbrelOS grants the app the GPU permission.
RUN apt-get update && \
    apt-get install -y --no-install-recommends libvulkan1 mesa-vulkan-drivers && \
    rm -rf /var/lib/apt/lists/*

# Voice out of the box: bake Hermes' own [voice] extra (faster-whisper, the
# "Local Whisper" speech-to-text provider), [piper] extra (Piper text to speech)
# and [tts-premium] extra (ElevenLabs' SDK, which its voices can't speak
# without) into the image's environment. Installed on demand, each lands in a
# new copy of the whole environment under /opt/data and only loads after a
# restart. Add exactly the versions Hermes' uv.lock pins, with Hermes' own uv,
# leaving everything upstream baked untouched. Then record them in the shipped
# selection like upstream's --record-selection, so later on-demand installs
# keep them. Models aren't baked: Hermes downloads the Whisper model and Piper
# voice into /opt/data on first use.
RUN set -eu; \
    uv="$(python3 -c 'import pm; print(pm.uv_launcher("uv"))')"; \
    UV_PROJECT_ENVIRONMENT=/opt/hermes/.venv "$uv" sync --frozen --inexact --no-cache \
        --compile-bytecode --no-install-project --python /opt/hermes/.venv/bin/python \
        --extra voice --extra piper --extra tts-premium; \
    python3 -c 'from pathlib import Path; from pm.build_env import _record_selection; \
        from pm.lock import Facts; from pm.paths import facts_path; \
        shipped = Facts(facts_path()).get("venv")["extras"]; \
        _record_selection(Path("/opt/hermes"), [*shipped, "voice", "piper", "tts-premium"])'; \
    chmod 0644 /opt/hermes/tools/facts.json; \
    rm -f /opt/hermes/.venv/.lock

# The screen the agent's browser runs on (Hermes's Bot Screen), so a person can
# watch it live and take over for a CAPTCHA or a login. The packages are
# Hermes's own list (tools/bot_desktop/runtime.py), without the second Chromium
# its -desktop tags add: the browser stays Hermes's pinned one. Nothing runs
# until an agent's browser opens on it, and it stops when idle. Plus emoji and
# Chinese, Japanese and Korean fonts (WenQuanYi Micro Hei: 5 MB, where Noto's
# are 93 MB), so pages, and the 🐴 Browser Use puts on the agent's tab, don't
# show empty boxes (in the agent's screenshots too).
RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      tigervnc-standalone-server xfce4-panel xfwm4 xfdesktop4 xfce4-settings xfce4-terminal \
      dbus-x11 x11-xserver-utils x11-utils x11-xkb-utils xauth fonts-dejavu-core \
      fonts-noto-color-emoji fonts-wqy-microhei && \
    rm -rf /var/lib/apt/lists/*

# Bundle Umbrel-managed context in the image. Hermes enables the runtime plugin
# and external skill directory from config.yaml at startup; the files themselves
# stay outside /opt/data so the agent cannot edit managed instructions.
COPY bootstrap-umbrel-context.sh render-umbrel-context.py umbrel-webapp-config.py patch-umbrel-update-message.py patch-umbrel-webapp-page.py patch-umbrel-wake-word.py patch-umbrel-local-memory.py patch-umbrel-local-window.py patch-umbrel-local-reuse.py patch-umbrel-local-load.py patch-umbrel-load-mode.py patch-umbrel-local-delete.py patch-umbrel-gpu-jobs.py patch-umbrel-cuda-12.py patch-umbrel-better-engine.py patch-umbrel-export-vault-values.py patch-umbrel-card-values.py patch-umbrel-any-site-cards.patch patch-umbrel-late-steer.py patch-umbrel-thread-interrupts.py patch-umbrel-folded-wakes.py patch-umbrel-expired-signin.py patch-umbrel-app-signin.py patch-umbrel-group-file-names.py patch-umbrel-openai-speech.py patch-umbrel-search-links.py patch-umbrel-store-lock.patch /app/
COPY umbrel-context-cont-init.sh /etc/cont-init.d/50-umbrel-context
COPY umbrel-webapp-cont-init.sh /etc/cont-init.d/55-umbrel-webapp
COPY umbrel-gpu-cont-init.sh /etc/cont-init.d/40-umbrel-gpu
# A browser stopped with its container leaves a lock on the agent's screen profile, and Hermes
# then keeps that browser closed in every later container: clear a stale one at start.
# Drop it once upstream fixes https://github.com/NousResearch/hermes-agent/issues/147739.
COPY umbrel-browser-cont-init.sh /etc/cont-init.d/45-umbrel-browser
# Clear what local models that are gone left on disk, from before a delete took it along.
# Drop it together with patch-umbrel-local-delete.py.
COPY umbrel-local-models-cont-init.sh /etc/cont-init.d/46-umbrel-local-models
# Skills are templates naming the Umbrel app ({{UMBREL_APP_NAME}}). Render the
# default "Hermes Agent" copy now; cont-init re-renders it for UMBREL_APP_NAME.
COPY umbrel-context/skills /app/umbrel-context-template/skills
RUN /opt/hermes/.venv/bin/python /app/render-umbrel-context.py
COPY umbrel-context/plugins/umbrel-runtime /opt/hermes/plugins/umbrel-runtime
# Voice for agents: Hermes's `murmur` speech providers, which use one pair of
# models per language (English and Chinese, downloaded into /opt/data on first
# use, pinned by sha256) and the baked-in Whisper and Piper until then and in
# every other language; and Murmur's voice calls on an agent's ChatGPT plan, which
# keep the ChatGPT sign-in inside Hermes. A bundled backend plugin, so it loads
# for every agent by itself (see its README section).
COPY umbrel-context/plugins/murmur-voice /opt/hermes/plugins/murmur-voice
# Email for agents, through an account's app password: a small plugin with the
# agent's search, read, draft and send tools (sending waits for the person's
# approval) and the routes Murmur uses to check an account. The account lives
# in each agent's own .env; the bootstrap enables the plugin for every agent,
# and its tools stay out of sight until an agent has an account (see its mail.py).
COPY umbrel-context/plugins/murmur-mail /opt/hermes/plugins/murmur-mail
# Lets an agent ask the person to take over its browser for a step only they
# can do, and wait until they hand it back, and opens the browser maximized on
# the screen (headless off it). Murmur switches it on for an agent along with
# its browser's screen, and adds it to a Hermes without it.
COPY umbrel-context/plugins/murmur-screen /opt/hermes/plugins/murmur-screen
# The Hermes Agent app's sign-in: umbrelOS's own login is in front of its Webapp, so the Webapp
# signs a browser in by itself. Every sign-in ends after 30 days, or when that login is turned off
# and on again. Inert unless the app sets HERMES_UMBREL_SIGNIN=1.
COPY umbrel-context/plugins/umbrel-signin /opt/hermes/plugins/umbrel-signin
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-update-message.py && rm /app/patch-umbrel-update-message.py
# The Webapp as the Hermes Agent app's face: no sign out (umbrelOS's login is the sign-in), no
# microphone buttons where the browser has no microphone, no false remote-display notice, and
# About says where updates come from. Hermes serves the bundle as this image leaves it.
ENV HERMES_WEBAPP_DIST=/opt/hermes/apps/desktop/dist-webapp
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-webapp-page.py && rm /app/patch-umbrel-webapp-page.py
# A sign-in that has ended is replaced without a screen, like a missing one.
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-expired-signin.py && rm /app/patch-umbrel-expired-signin.py
# An app's sign-in gets back to the app from umbrelOS's login page, which stops a redirect to it.
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-app-signin.py && rm /app/patch-umbrel-app-signin.py
# No wake word: nothing here can hear one, and turning it on installed an engine and restarted the
# gateway. It reports unavailable instead, and the switch stays off.
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-wake-word.py && rm /app/patch-umbrel-wake-word.py
# Size local model windows to the memory that's free (and inside the container's
# limit), not the memory installed, so small Umbrels don't OOM on a 256K window.
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-local-memory.py && rm /app/patch-umbrel-local-memory.py
# Give each request to a local model the whole window, so chats running at once wait their turn
# instead of failing, and keep the chats waiting their turn in the RAM that's free. Read llama.cpp's
# refusal when a chat outgrows its window, so the chat is summarized instead of refused again.
# Drop it once upstream does all three (see the file).
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-local-window.py && rm /app/patch-umbrel-local-window.py
# Let a local model reuse what it has already read: the same tools before and after it loads, so
# a chat doesn't read the agent's ~13K-token start again (minutes on a CPU or integrated graphics).
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-local-reuse.py && rm /app/patch-umbrel-local-reuse.py
# Keep the projector in RAM when weights spill and stop retrying loads that exhaust graphics memory.
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-local-load.py && rm /app/patch-umbrel-local-load.py
# Load models through mmap on the Vulkan build (AMD and Intel graphics). Hermes asks for direct I/O,
# which Linux refuses there, and on ZFS llama.cpp then reads past its buffer: a model didn't load on
# AMD's graphics, and loaded with parts of it damaged on Intel's.
# Drop it once llama.cpp stays inside its buffer or upstream stops asking for it (see the file).
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-load-mode.py && rm /app/patch-umbrel-load-mode.py
# Delete all of a local model: Hermes left the projector or MTP head it had fetched with one, up to
# 1.4 GB, and what the model had read of a chat stayed as well.
# Drop it once upstream fixes https://github.com/NousResearch/hermes-agent/issues/180186 (see the file).
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-local-delete.py && rm /app/patch-umbrel-local-delete.py
# Keep each GPU job shorter than the graphics driver allows: 20 s on Intel's integrated graphics, and
# 2 s on AMD since Linux 6.19. Past that the job is cut off: on Intel the model reads garbage
# ("!#!#!#") once a prompt is a few thousand tokens long, and on AMD the reply never comes. And put no
# more than 16 operations in a job, where llama.cpp packs up to 100.
# Drop both once upstream bounds how long a job takes (see the file).
ENV GGML_VK_MAX_NODES_PER_SUBMIT=16
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-gpu-jobs.py && rm /app/patch-umbrel-gpu-jobs.py
# Run local models on CUDA on GTX 16 and RTX 20 cards: x64 Linux installs llama.cpp's CUDA 12.8
# build, which their driver can load (umbrelOS's supports CUDA 13.2), where the 13.5 build Hermes pins
# needs a 13.5 driver for them and Hermes fell back to the integrated graphics or the CPU.
# Drop it once upstream picks a CUDA build the machine's driver can load (see the file).
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-cuda-12.py && rm /app/patch-umbrel-cuda-12.py
# A machine that fell back to a lesser llama.cpp build (the integrated graphics on a GTX 16 card,
# before the patch above) hears that a better one runs here, so choosing a model moves it up.
# Drop it once upstream counts a better build as an update (see the file).
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-better-engine.py && rm /app/patch-umbrel-better-engine.py
# Keep an agent's export as it is after its browser filled a saved card: the card's values are kept
# from the model, and that scrub ran over the exported files too ("hue": 120 lost its "12").
# Drop it once upstream fixes https://github.com/NousResearch/hermes-agent/issues/149596.
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-export-vault-values.py && rm /app/patch-umbrel-export-vault-values.py
# Hide a saved card's number and code from an agent, and nothing else: once its browser had filled a card
# in, the card's month, year and name were blanked out of all the agent read and said ("12:30" lost its "12").
# Drop it once upstream fixes https://github.com/NousResearch/hermes-agent/issues/120655.
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-card-values.py && rm /app/patch-umbrel-card-values.py
# Let a saved card be for any website, asked about before each use, and fill it in where a shop has its
# card fields in a payment company's frame. A card was for one website, the exact one it was saved for.
# Drop it once upstream has such cards: https://github.com/NousResearch/hermes-agent/pull/146282 (see the file).
RUN git -C /opt/hermes apply /app/patch-umbrel-any-site-cards.patch && rm /app/patch-umbrel-any-site-cards.patch
# Turn away a nudge that comes after the reply's last word, so it's asked next: taken in then, it
# went unanswered until the person sent something else.
# Drop it once upstream no longer holds a nudge that arrives as a reply ends.
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-late-steer.py && rm /app/patch-umbrel-late-steer.py
# Keep a stop with the thread it was meant for: a routine removed while it ran left its stop behind
# on a thread that had ended, and a later step of any agent's, on a new thread given that thread's
# number, failed at once ("MCP call interrupted: user sent a new message").
# Drop it once upstream keeps a stop with its thread.
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-thread-interrupts.py && rm /app/patch-umbrel-thread-interrupts.py
# Keep a wake a wake once Hermes summarizes a long chat: the gateway replayed the chat to the agent
# without its messages' marks and notes, a summary saved the messages it kept again from that copy,
# and a wake it folded the summary into lost its mark on every read. A helpers-back wake read as a
# message the person sent, its raw report shown, and its helpers never came back; reactions and a
# group room's task names went with the notes.
# Drop it once upstream's gateway replay keeps display_kind and display_metadata (gateway/run.py,
# _build_replay_entry) and its summary projections keep a wake's kind (see the file for the issue).
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-folded-wakes.py && rm /app/patch-umbrel-folded-wakes.py
# Say what a file shared in a group is called: agents there read it under a short name of Hermes's,
# with nothing of its own. Drop it once upstream names it (see the file).
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-group-file-names.py && rm /app/patch-umbrel-group-file-names.py
# Keep an OpenAI voice speaking after 6 January 2027, when OpenAI shuts down its text-to-speech models:
# once it turns one away, Hermes reads over the Realtime API instead. Upstream's own fix, before its release.
# Drop it once a release has https://github.com/NousResearch/hermes-agent/pull/175660.
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-openai-speech.py && rm /app/patch-umbrel-openai-speech.py
# Give an agent search results it can open: Brave Search encrypts where its results lead, and an agent
# searching with no key of its own was handed those links as they are. Drop it once the ddgs that Hermes
# pins leaves Brave out or can read its links (see the file).
RUN /opt/hermes/.venv/bin/python /app/patch-umbrel-search-links.py && rm /app/patch-umbrel-search-links.py
# Keep Hermes from waiting for itself: when a chat's first reply had failed, the clean-up of the thread that
# would have named the chat could wait for a lock its own thread held. Every chat of every agent then stood
# still until Hermes was restarted. Upstream's own fix, before its release.
# Drop it once a release has https://github.com/NousResearch/hermes-agent/pull/177822.
RUN git -C /opt/hermes apply /app/patch-umbrel-store-lock.patch && rm /app/patch-umbrel-store-lock.patch
RUN chmod +x /app/bootstrap-umbrel-context.sh /etc/cont-init.d/50-umbrel-context /etc/cont-init.d/55-umbrel-webapp /etc/cont-init.d/40-umbrel-gpu \
    /etc/cont-init.d/45-umbrel-browser /etc/cont-init.d/46-umbrel-local-models

# Umbrel runs the upstream hermes user as UID/GID 1000. Bake that identity into
# the image, but keep the upstream /opt/hermes install tree root-owned and
# non-writable so v0.17+ Docker hardening remains intact. Record 1000 as the
# build UID too: upstream's start re-owns the files its build UID left in
# /opt/data to the UID hermes runs as, so with its 10000 every Umbrel install
# would walk its whole data folder once for files that were never 10000's, and
# a container run with another HERMES_UID would leave this image's 1000-owned
# files behind.
RUN groupmod -o -g 1000 hermes && \
    usermod -u 1000 -g 1000 hermes && \
    id -u hermes > /etc/hermes/build-uid

# Preserve the upstream /init entrypoint and command wrapper.
EXPOSE 18789
