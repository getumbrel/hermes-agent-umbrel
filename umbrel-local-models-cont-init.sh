#!/command/with-contenv sh
# Delete what local models that are gone left on disk: the vision projector or MTP head that Hermes
# fetched with one, up to 1.4 GB, and what one had read of a chat.
#
# A delete takes both along since patch-umbrel-local-delete.py, which has the rules. This is for the
# models that were deleted before that, replaced, or removed by hand. It runs before Hermes does, so
# nothing is being downloaded or saved. Drop this file and its COPY line in the Dockerfile together
# with that patch.

home="${HERMES_HOME:-/opt/data}"
# Most people have no such files: don't start Python for them.
[ -n "$(find "$home/models/assets" "$home/runtimes/llamacpp/slots" -type f -print -quit 2>/dev/null)" ] || exit 0

s6-setuidgid hermes env HOME="$home" "${HERMES_PYTHON:-/opt/hermes/.venv/bin/python}" -c '
import logging
from hermes_cli.local_runtime import bootstrap

logging.basicConfig(level=logging.INFO, format="[umbrel-local-models] %(message)s")
bootstrap.clear_leftovers()
' || echo "[umbrel-local-models] Warning: could not look for what deleted models left"
