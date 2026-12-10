#!/command/with-contenv sh
# The Hermes Agent app's face: Hermes's Webapp, served by the gateway on the port umbrelOS's app
# proxy opens (HERMES_UMBREL_WEBAPP_PORT, set by the Hermes Agent package). Murmur's built-in
# Hermes uses this image too and sets no port, so it never serves one.
set -e
[ -n "${HERMES_UMBREL_WEBAPP_PORT:-}" ] || exit 0
export HOME=/opt/data
cd /opt/data
exec s6-setuidgid hermes /opt/hermes/.venv/bin/python /app/umbrel-webapp-config.py "$HERMES_UMBREL_WEBAPP_PORT"
