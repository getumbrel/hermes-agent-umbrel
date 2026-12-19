"""Run local models on GTX 16 and RTX 20 cards with the NVIDIA driver the machine has.

Hermes pins llama.cpp's CUDA 13.5 build. It carries device code only for RTX 30 cards and newer
(compute capability 8.6, 8.9, 10.3, 12.0 and 12.1). Any other card compiles the build's PTX when
the engine loads, and a driver older than the toolkit refuses PTX that new. umbrelOS 2.1 ships
NVIDIA's 595.91.07, which supports CUDA 13.2, so Hermes passed over CUDA on every GTX 16 and
RTX 20 card (compute capability 7.5) and ran the model with its Vulkan build. In the container
that finds only the integrated graphics, where the model ran out of memory, or the CPU. Drivers
older than 13.0, common off umbrelOS, passed over CUDA on every card.

llama.cpp publishes a CUDA 12.8 build beside it for x64 Linux, built from the same sources by the
same release job. A driver runs a build from any toolkit up to its own, so this one loads on every
driver from 12.8 on, PTX included, and on older 12.x drivers for the cards it carries device code
for (8.6, 8.9 and 12.0). Its PTX reaches back to 5.0, where 13.5's stops at 7.5. It carries no
device code for 10.3 and 12.1 (GB300 and GB10, neither an x64 desktop card), which compile its PTX,
as 8.0 and 9.0 already did on 13.5.

pm/packages.py, LlamaCppCuda: on x64 Linux, from the tag this image first pinned, the toolkit is
12.8, so the archives are the 12.8 build and its CUDA runtime, and driver_reason reads 12.8's
architectures. Windows and arm64 Linux keep upstream's 13.5 build (llama.cpp ships no 12.8 build
for arm64 Linux).
pm/lock.json: llamacpp-cuda's linux-x64 archives are the 12.8 ones, by the digests GitHub
publishes for them.

An engine installed from the 13.5 build keeps serving: PM counts it outdated, and the next install
replaces it. Where the 13.5 build was passed over, the next runtime install puts in the CUDA build.

Carried until upstream Hermes picks a CUDA build the machine's driver can load; then drop this
file and its COPY and RUN lines in the Dockerfile. Check on every Hermes bump: a bump that moves
llama.cpp's pin stops the image build here until its 12.8 digests are added to DIGESTS, from
`gh api repos/ggml-org/llama.cpp/releases/tags/b<tag> --jq '.assets[] | select(.name |
test("ubuntu-cuda-12.8-x64")) | .name + " " + .digest'`.
"""

import json
import os
import sys
from pathlib import Path


PM_DIR = Path(os.environ.get("HERMES_PM_DIR", "/opt/hermes/pm"))
PACKAGES_PATH = PM_DIR / "packages.py"
LOCK_PATH = PM_DIR / "lock.json"

TARGET = "linux-x64"
# GitHub's digests for each llama.cpp tag's CUDA 12.8 x64 Linux build and its CUDA runtime.
DIGESTS = {
    "12969": {
        "llama-b12969-bin-ubuntu-cuda-12.8-x64.tar.gz":
            "f99de6cc7da105eb0d2fecdde6d203f9f9a5aa8304fdeb2e2e08d7e4b290edc6",
        "cudart-llama-b12969-bin-ubuntu-cuda-12.8-x64.tar.gz":
            "0e17a31a933d76ab555ac1c825760a7d821759755048755f501f0495a0b6cabd",
    },
}
FIRST_TAG = min(DIGESTS, key=int)

TOOLKIT = '''    def toolkit(self, version: str) -> tuple[int, int]:
        """The CUDA toolkit upstream built this tag with."""
        return (13, 5) if int(version) >= self._FIRST_CUDA_13_5 else (13, 4)
'''
TOOLKIT_12_8 = f'''    # x64 Linux installs llama.cpp's CUDA 12.8 build, which loads on the drivers that refuse 13.5's
    # PTX (GTX 16 and RTX 20 on umbrelOS's 13.2). (Umbrel patch; see patch-umbrel-cuda-12.py)
    _UMBREL_CUDA_12_8 = {{"{TARGET}": {FIRST_TAG}}}
    _NATIVE_COMPUTE_12_8 = frozenset({{(8, 6), (8, 9), (12, 0)}})
    _OLDEST_COMPUTE_12_8 = (5, 0)

    def toolkit(self, version: str, target: str | None = None) -> tuple[int, int]:
        """The CUDA toolkit of the build this image installs for this tag on ``target`` (this
        machine's when None)."""
        first = self._UMBREL_CUDA_12_8.get(target or current_target())
        if first is not None and int(version) >= first:
            return (12, 8)
        return (13, 5) if int(version) >= self._FIRST_CUDA_13_5 else (13, 4)
'''

ARCHITECTURES = """        native = self._NATIVE_COMPUTE | ({(10, 3)} if int(version) >= self._FIRST_NATIVE_10_3 else set())
        found = set(capabilities)
"""
ARCHITECTURES_12_8 = """        if toolkit == (12, 8):  # (Umbrel patch)
            native, oldest = self._NATIVE_COMPUTE_12_8, self._OLDEST_COMPUTE_12_8
        else:
            native = self._NATIVE_COMPUTE | ({(10, 3)} if int(version) >= self._FIRST_NATIVE_10_3 else set())
            oldest = self._OLDEST_COMPUTE
        found = set(capabilities)
"""

OLDEST = """        if unsupported := {card for card in found if card < self._OLDEST_COMPUTE}:
"""
OLDEST_12_8 = """        if unsupported := {card for card in found if card < oldest}:
"""

ASSET_TOOLKIT = """        toolkit = "{}.{}".format(*self.toolkit(version))
"""
ASSET_TOOLKIT_12_8 = """        toolkit = "{}.{}".format(*self.toolkit(version, target))
"""


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(
            f"Expected upstream {what} anchor not found exactly once: upstream changed this code. "
            "Check whether it now installs a CUDA build the machine's driver can load, and drop or "
            "update patch-umbrel-cuda-12.py."
        )
    return text.replace(old, new)


def patch_packages() -> None:
    text = PACKAGES_PATH.read_text(encoding="utf-8")
    text = replace_once(text, TOOLKIT, TOOLKIT_12_8, "CUDA toolkit")
    text = replace_once(text, ARCHITECTURES, ARCHITECTURES_12_8, "CUDA architectures")
    text = replace_once(text, OLDEST, OLDEST_12_8, "oldest CUDA architecture")
    text = replace_once(text, ASSET_TOOLKIT, ASSET_TOOLKIT_12_8, "CUDA archive names")
    PACKAGES_PATH.write_text(text, encoding="utf-8")


def patch_lock() -> None:
    raw = LOCK_PATH.read_text(encoding="utf-8")
    lock = json.loads(raw)
    cuda = lock["packages"]["llamacpp-cuda"]
    version = cuda["version"]
    if version not in DIGESTS:
        raise RuntimeError(
            f"Hermes now pins llama.cpp b{version}: add its CUDA 12.8 build's digests to DIGESTS in "
            "patch-umbrel-cuda-12.py (the command is in its docstring)."
        )
    base = f"https://github.com/ggml-org/llama.cpp/releases/download/b{version}/"
    runtime = [a for a in cuda["artifacts"][TARGET] if not a["url"].startswith(base)]
    cuda["artifacts"][TARGET] = [{"sha256": digest, "url": base + name}
                                 for name, digest in DIGESTS[version].items()] + runtime
    LOCK_PATH.write_text(json.dumps(lock, indent=2, sort_keys=True) + ("\n" if raw.endswith("\n") else ""),
                         encoding="utf-8")


def check() -> None:
    """PM fetches exactly what the lock pins, and reads the driver the way this patch means."""
    sys.path.insert(0, str(PM_DIR.parent))
    import pm

    package = pm.get_package("llamacpp-cuda")
    version = pm.Lockfile(LOCK_PATH).version("llamacpp-cuda")
    pinned = [a["url"] for a in pm.Lockfile(LOCK_PATH).artifacts("llamacpp-cuda", TARGET)]
    if package.fetch_urls(version, TARGET) != pinned:
        raise RuntimeError(f"llamacpp-cuda would fetch {package.fetch_urls(version, TARGET)}, "
                           f"where the lock pins {pinned}")
    if package.toolkit(version, TARGET) != (12, 8) or package.toolkit(version, "linux-arm64") != (13, 5):
        raise RuntimeError("the CUDA toolkit per target is not what patch-umbrel-cuda-12.py means")


def main() -> None:
    patch_packages()
    patch_lock()
    check()


if __name__ == "__main__":
    main()
