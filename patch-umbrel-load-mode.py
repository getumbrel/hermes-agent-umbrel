"""Load local models through mmap on the Vulkan engine, so all of a model arrives.

Hermes starts llama.cpp with --load-mode dio. The Vulkan engine (AMD and Intel graphics) reads a
model into memory that belongs to the graphics driver, and Linux refuses direct I/O into that
("falling back to buffered I/O due to Bad address"), so dio gains nothing there. It still does harm:
for direct I/O llama.cpp rounds the start of its 64 MB buffer up to the disk's block size, then
fills a whole buffer from there, and the GPU copies past the buffer's end. Blocks of 4 KB, as on
ext4, never need rounding. ZFS, which an Umbrel Pro keeps its data on, has blocks of 128 KB, and up
to 124 KB of every 64 MB of the model's biggest tensor is read from memory that isn't the model's.

AMD's graphics stop at that read ("GPUVM fault", then "device lost"), so the model never loads.
Intel's carry on without an error, with a damaged model. Measured on an Intel N150 with ZFS: with
dio, Qwen3.5 4B scored 311 of its 248,320 tokens wrong, in the seven places the rounding puts them,
and with mmap none.

hermes_cli/local_runtime/supervisor.py: an engine with llama.cpp's Vulkan library gets --load-mode
mmap, which copies out of the file's own pages and never uses those buffers. It is llama.cpp's
default on discrete cards, and what Ollama picks for integrated graphics on Vulkan. That 4B took 500
MB less graphics memory and loaded as fast. Short of memory to hold the file's pages too, a load
takes longer: 13 s for a 5 GB model that dio loaded in 5. An older engine without --load-mode gets
no option, which leaves direct I/O off. Other engines keep it on.

Carried until llama.cpp keeps that read inside its buffer (load_all_data in
src/llama-model-loader.cpp) or Hermes stops asking Vulkan for direct I/O (related:
https://github.com/NousResearch/hermes-agent/issues/178107); then drop this file and its COPY and
RUN lines in the Dockerfile. Check on every Hermes bump: a failed apply here ("anchor not found")
means upstream changed this code, maybe to fix it.
"""

from pathlib import Path
import os


SUPERVISOR_PATH = Path(
    os.environ.get("HERMES_SUPERVISOR_PATH", "/opt/hermes/hermes_cli/local_runtime/supervisor.py")
)

DIRECT_IO = """    help_text = _engine_help(executable)
    if "--load-mode" in help_text:
        return ("--load-mode", "dio")
    return ("-dio",) if "--direct-io" in help_text else ()
"""
MMAP_ON_VULKAN = """    help_text = _engine_help(executable)
    # Vulkan gains nothing from direct I/O, and on ZFS it loads a damaged model or none at all.
    # (Umbrel patch; see patch-umbrel-load-mode.py)
    vulkan = (executable.parent / "libggml-vulkan.so").exists()
    if "--load-mode" in help_text:
        return ("--load-mode", "mmap" if vulkan else "dio")
    return ("-dio",) if "--direct-io" in help_text and not vulkan else ()
"""


def main() -> None:
    text = SUPERVISOR_PATH.read_text(encoding="utf-8")
    if text.count(DIRECT_IO) != 1:
        raise RuntimeError(
            "Expected upstream load mode anchor not found exactly once: upstream changed this code. "
            "Check whether it now answers this itself, and drop or update patch-umbrel-load-mode.py."
        )
    SUPERVISOR_PATH.write_text(text.replace(DIRECT_IO, MMAP_ON_VULKAN), encoding="utf-8")


if __name__ == "__main__":
    main()
