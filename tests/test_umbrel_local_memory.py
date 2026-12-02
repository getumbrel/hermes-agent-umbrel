"""patch-umbrel-local-memory.py: the memory a local model may use counts ZFS's cache as free,
inside a container's limit, and a model's window is sized from it.

Run on the image's Python, like the plugin suites. A developer environment without
Hermes skips them.
"""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if importlib.util.find_spec("hermes_cli") is not None:
    from hermes_cli.local_runtime import hardware
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
else:
    hardware = None

KIB, GIB = 1 << 10, 1 << 30

# The Umbrel Pro in getumbrel/murmur#60: 15.36 GiB of RAM, 2.10 GiB of it MemAvailable while
# ZFS's cache held 7.84 GiB (its floor 0.24 GiB, its ceiling 14.36 GiB).
TOTAL = int(15.36 * GIB) // KIB * KIB
AVAILABLE = int(2.10 * GIB) // KIB * KIB
ARC, ARC_MIN, ARC_MAX = int(7.84 * GIB), int(0.24 * GIB), int(14.36 * GIB)

MEMINFO = f"""MemTotal:       {TOTAL // KIB} kB
MemFree:          412344 kB
MemAvailable:   {AVAILABLE // KIB} kB
Buffers:           20480 kB
Cached:          1650688 kB
"""


def arcstats(size, c_min=ARC_MIN, c_max=ARC_MAX):
    return f"""13 1 0x01 147 39984 5394722155 1795312372617
name                            type data
hits                            4    91287355
misses                          4    1204522
c                               4    {size}
c_min                           4    {c_min}
c_max                           4    {c_max}
size                            4    {size}
compressed_size                 4    {size * 2 // 3}
memory_available_bytes          3    1073741824
"""


# /proc/self/mountinfo in a Docker container, and in an LXC container whose /proc/meminfo is lxcfs's.
DOCKER_MOUNTS = """812 701 0:203 / / rw,relatime master:350 - overlay overlay rw,lowerdir=/var/lib/docker/overlay2/l/A
813 812 0:206 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw
814 812 0:207 / /dev rw,nosuid - tmpfs tmpfs rw,size=65536k,mode=755
820 812 0:31 / /opt/data rw,relatime master:1 - zfs umbrelos/data rw,xattr,posixacl,casesensitive
"""
LXCFS_MOUNTS = DOCKER_MOUNTS + (
    "830 813 0:52 /proc/meminfo /proc/meminfo rw,nosuid,nodev,relatime master:30 - fuse.lxcfs lxcfs "
    "rw,user_id=0,group_id=0,allow_other\n"
)


@unittest.skipIf(hardware is None, "Requires the Hermes image")
class FreeMemory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(self.root / "home"))
        self.arcstats = self.root / "arcstats"
        self.mountinfo = self.root / "mountinfo"
        self.mountinfo.write_text(DOCKER_MOUNTS)
        self.cgroup = None
        for patch in (
            mock.patch.object(hardware, "_ZFS_ARCSTATS", self.arcstats),
            mock.patch.object(hardware, "_MOUNTINFO", self.mountinfo),
            mock.patch.object(hardware, "_linux_meminfo_text", lambda: MEMINFO),
            mock.patch.object(hardware, "_cgroup_ram_limit", lambda: self.cgroup),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_zfs_cache_counts_as_free_down_to_its_floor(self):
        self.arcstats.write_text(arcstats(ARC))
        self.assertEqual(hardware._ram_bytes(), (TOTAL, AVAILABLE + ARC - ARC_MIN))

    def test_without_zfs_free_memory_is_memavailable(self):
        self.assertEqual(hardware._ram_bytes(), (TOTAL, AVAILABLE))

    def test_a_cache_at_its_floor_gives_nothing_back(self):
        self.arcstats.write_text(arcstats(ARC_MIN // 2))
        self.assertEqual(hardware._ram_bytes(), (TOTAL, AVAILABLE))

    def test_free_memory_never_tops_the_machine(self):
        self.arcstats.write_text(arcstats(2 * TOTAL))
        self.assertEqual(hardware._ram_bytes(), (TOTAL, TOTAL))

    def test_a_container_with_its_own_meminfo_leaves_the_hosts_cache_out(self):
        self.mountinfo.write_text(LXCFS_MOUNTS)
        self.arcstats.write_text(arcstats(ARC))
        self.assertEqual(hardware._ram_bytes(), (TOTAL, AVAILABLE))

    def test_unreadable_zfs_stats_count_for_nothing(self):
        self.arcstats.write_text(arcstats(ARC).replace(f"size                            4    {ARC}",
                                                       "size                            4    lots"))
        self.assertEqual(hardware._ram_bytes(), (TOTAL, AVAILABLE))
        self.arcstats.write_text("name type data\nsize 4 1\n")  # no floor
        self.assertEqual(hardware._ram_bytes(), (TOTAL, AVAILABLE))

    def test_a_container_limit_still_caps_it(self):
        self.arcstats.write_text(arcstats(ARC))
        self.cgroup = (8 * GIB, 3 * GIB)
        self.assertEqual(hardware._ram_bytes(), (TOTAL, 3 * GIB))

    def test_what_murmur_reads_and_the_room_a_model_starts_in(self):
        from hermes_cli.web_routers.local_models import local_models_hardware

        self.arcstats.write_text(arcstats(ARC))
        free = AVAILABLE + ARC - ARC_MIN
        shown = local_models_hardware()
        self.assertEqual((shown["ram_total_bytes"], shown["ram_available_bytes"]), (TOTAL, free))
        # On a CPU or integrated graphics, a launch gets 80% of what's free, ZFS's cache included.
        capacity = hardware._uma_budget(TOTAL, TOTAL)
        live = hardware.launch_budget(capacity)
        self.assertEqual(live.usable_vram_bytes, int(free * (1 - hardware._UMA_HEADROOM_FRACTION)))


@unittest.skipIf(hardware is None, "Requires the Hermes image")
class ThisMachine(unittest.TestCase):
    @unittest.skipIf(Path("/proc/spl/kstat/zfs/arcstats").exists(), "ZFS is loaded here")
    def test_without_zfs_nothing_changes(self):
        self.assertEqual(hardware._zfs_arc_reclaimable(), 0)
        total, available = hardware._ram_bytes()
        self.assertGreater(total, 0)
        self.assertLessEqual(available, total)


if __name__ == "__main__":
    unittest.main()
