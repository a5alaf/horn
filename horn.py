#!/usr/bin/python3
"""Horn: free, reversible Linux performance tuner. Run with no arguments for the GUI."""
import argparse
import ctypes
import fcntl
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

VERSION = "1.0.3"
BUGS_URL = "https://github.com/a5alaf/horn/issues/new"
ROOT = ""  # tests point this at a fake system tree
STATE = {  # desktop tweaks belong to one user and never need root
    "system": "/var/lib/horn/state.json",
    "user": os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                         "horn/state.json"),
}
QUIRKS = "/etc/libinput/local-overrides.quirks"
UNIT = "horn.service"
UNIT_DIRS = ("/usr/lib/systemd/system", "/lib/systemd/system", "/etc/systemd/system")
DEBOUNCE = "quirk:mouse-debounce"
QUIRK_BLOCK = """# >>> horn: mouse debounce off
[Horn mouse debounce off]
MatchUdevType=mouse
ModelBouncingKeys=1
# <<< horn
"""
QUIRK_RE = re.compile(r"# >>> horn:.*?# <<< horn\n?", re.S)

CPU = "/sys/devices/system/cpu"
SYSCTL = "/proc/sys/"
# Setting one of a pair zeroes the other, and writing the zero back is rejected or
# harmful. So both are saved, and only the non-zero one is restored.
PAIRS = {
    SYSCTL + "vm/dirty_bytes": SYSCTL + "vm/dirty_ratio",
    SYSCTL + "vm/dirty_background_bytes": SYSCTL + "vm/dirty_background_ratio",
}
PAIRED = set(PAIRS) | set(PAIRS.values())

CHROMIUM_POLICY = '{"MetricsReportingEnabled": false}\n'
# Whole files that Horn adds. A file somebody else wrote is never replaced.
OWN_FILES = {
    "/etc/firefox/policies/policies.json":
        '{"policies": {"DisableTelemetry": true, "DisableFirefoxStudies": true}}\n',
    "/etc/opt/chrome/policies/managed/horn.json": CHROMIUM_POLICY,
    "/etc/chromium/policies/managed/horn.json": CHROMIUM_POLICY,
    "/etc/brave/policies/managed/horn.json": CHROMIUM_POLICY,
    "/etc/environment.d/90-horn-privacy.conf":
        "DO_NOT_TRACK=1\nDOTNET_CLI_TELEMETRY_OPTOUT=1\nPOWERSHELL_TELEMETRY_OPTOUT=1\n"
        "HOMEBREW_NO_ANALYTICS=1\nNEXT_TELEMETRY_DISABLED=1\n",
}
KWIN = ("org.kde.KWin", "/org/kde/KWin/InputDevice")


# ---------- reading and writing knobs ----------

def tool(*cmd):
    if ROOT:
        raise OSError("external tools are disabled in tests")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise OSError(str(e)) from None
    if r.returncode:
        raise OSError((r.stderr or r.stdout).strip() or f"{cmd[0]} failed")
    return r.stdout


def read(path):
    if path == DEBOUNCE:
        try:
            return "off" if QUIRK_RE.search(Path(ROOT + QUIRKS).read_text()) else "on"
        except FileNotFoundError:
            return "on"
    kind, _, name = path.partition(":")
    if kind in READERS:
        return READERS[kind](name)
    if path == "scx:":
        try:
            ops = Path(ROOT + "/sys/kernel/sched_ext/root/ops").read_text()
        except FileNotFoundError:
            return "none"
        m = re.match(r"[a-z0-9]+", ops)
        return m[0] if m else "none"
    text = Path(ROOT + path).read_text().strip()
    # Menus look like "always [madvise] never"; sched/preempt uses "(full)".
    m = re.search(r"\[([^\]]+)\]|\(([^)]+)\)", text)
    return (m[1] or m[2]) if m else " ".join(text.split())


def write(path, value):
    if path == DEBOUNCE:
        return write_debounce(value)
    kind, _, name = path.partition(":")
    if kind in WRITERS:
        return WRITERS[kind](name, value)
    if path == "scx:":
        current = read(path)
        if value == "none":
            tool("scxctl", "stop")
        else:
            verb = "start" if current == "none" else "switch"
            tool("scxctl", verb, "--sched", value, "--mode", "gaming")
        for _ in range(50):  # scxctl returns before the scheduler is attached
            if read(path) == value:
                break
            time.sleep(0.1)
        return
    # No O_CREAT: a missing knob must be an error, never a new file.
    fd = os.open(ROOT + path, os.O_WRONLY | os.O_TRUNC)
    try:
        os.write(fd, value.encode())
    finally:
        os.close(fd)


def field(text, name):
    m = re.search(rf"^\s*{re.escape(name)}:\s*(\S+)", text, re.M)
    if not m or m[1] in ("n/a", "not"):
        raise OSError(f"{name} is not supported")
    return m[1]


def read_unit(name):
    # is-enabled exits non-zero for "disabled", so tool() does not fit here.
    if ROOT:
        raise OSError("external tools are disabled in tests")
    r = subprocess.run(["systemctl", "is-enabled", name], capture_output=True, text=True)
    state = r.stdout.strip()
    if state not in ("enabled", "disabled"):
        raise OSError(f"{name} is {state or 'missing'}")
    return "on" if state == "enabled" else "off"


def read_file(name):
    try:
        return "on" if Path(ROOT + name).read_text() == OWN_FILES[name] else "other"
    except FileNotFoundError:
        return "off"


def write_file(name, value):
    file = Path(ROOT + name)
    if read_file(name) == "other":
        raise OSError("the file was written by someone else, leaving it alone")
    if value == "on":
        file.parent.mkdir(parents=True, exist_ok=True)
        replace_file(file, OWN_FILES[name])
    else:
        file.unlink(missing_ok=True)


def read_nvidia(name):
    gpu, key = name.split(":")
    return tool("nvidia-smi", "-i", gpu, f"--query-gpu={key}",
                "--format=csv,noheader,nounits").strip()


def write_nvidia(name, value):
    gpu, key = name.split(":")
    if key == "persistence_mode":
        return tool("nvidia-smi", "-i", gpu, "-pm", "1" if value == "Enabled" else "0")
    return tool("nvidia-smi", "-i", gpu, "-pl", value)


def read_eth(name):
    dev, key = name.split(":")
    if key == "eee":
        state = field(tool("ethtool", "--show-eee", dev), "EEE status")
        return "on" if state == "enabled" else "off"
    return field(tool("ethtool", "-c", dev), key)


def write_eth(name, value):
    dev, key = name.split(":")
    if key == "eee":
        return tool("ethtool", "--set-eee", dev, "eee", value)
    return tool("ethtool", "-C", dev, key, value)


def kwin_get(device, prop):
    return tool("busctl", "--user", "get-property", KWIN[0], device,
                "org.kde.KWin.InputDevice", prop).strip().split(" ", 1)[1]


def kwin_pointers():
    """Mice and trackpoints as {name: [D-Bus paths]}. Event numbers change at reboot, names do
    not. One mouse can show up as several devices with the same name."""
    found = re.findall(r"event\d+", tool("busctl", "--user", "get-property", *KWIN,
                                         "org.kde.KWin.InputDeviceManager", "devicesSysNames"))
    out = {}
    for event in found:
        device = f"{KWIN[1]}/{event}"
        if (kwin_get(device, "pointer") == "true" and kwin_get(device, "touchpad") == "false"
                and kwin_get(device, "supportsPointerAccelerationProfileFlat") == "true"):
            out.setdefault(kwin_get(device, "name").strip('"'), []).append(device)
    return out


def kwin_devices(name):
    try:
        return kwin_pointers()[name]
    except KeyError:
        # Not FileNotFoundError: KDE remembers the setting, so the revert must stay pending.
        raise OSError("not connected, plug it in and try again") from None


def read_kwin(name):
    flat = [kwin_get(d, "pointerAccelerationProfileFlat") == "true" for d in kwin_devices(name)]
    return "flat" if all(flat) else "adaptive"


def write_kwin(name, value):
    for device in kwin_devices(name):
        tool("busctl", "--user", "set-property", KWIN[0], device, "org.kde.KWin.InputDevice",
             f"pointerAccelerationProfile{value.capitalize()}", "b", "true")


def kconf_args(name):
    file, group, key = name.split("|")
    return ["--file", file, "--group", group, "--key", key]


def write_kconf(name, value):
    # An empty original means the key was not set at all.
    tool("kwriteconfig6", "--notify", *kconf_args(name), *([value] if value else ["--delete", ""]))


READERS = {
    "wifi": lambda n: tool("iw", "dev", n, "get", "power_save").split()[-1],
    "unit": read_unit,
    "file": read_file,
    "nvidia": read_nvidia,
    "eth": read_eth,
    "kwin": read_kwin,
    "kconf": lambda n: tool("kreadconfig6", *kconf_args(n)).strip(),
    "gset": lambda n: tool("gsettings", "get", *n.split("|")).strip().strip("'"),
}
WRITERS = {
    "wifi": lambda n, v: tool("iw", "dev", n, "set", "power_save", v),
    "unit": lambda n, v: tool("systemctl", "enable" if v == "on" else "disable", "--now", n),
    "file": write_file,
    "nvidia": write_nvidia,
    "eth": write_eth,
    "kwin": write_kwin,
    "kconf": write_kconf,
    "gset": lambda n, v: tool("gsettings", "set", *n.split("|"), v),
}
FORGOTTEN_AT_REBOOT = ("/", "wifi:", "scx:", "nvidia:", "eth:")


def write_debounce(value):
    """Add or remove only Horn's own block; the user's other quirks stay."""
    file = Path(ROOT + QUIRKS)
    old = file.read_text() if file.exists() else ""
    new = QUIRK_RE.sub("", old)
    if value == "off":
        if new and not new.endswith("\n"):
            new += "\n"
        new += QUIRK_BLOCK
    if new:
        file.parent.mkdir(parents=True, exist_ok=True)
        replace_file(file, new)
    elif file.exists():
        file.unlink()


def replace_file(file, text):
    tmp = file.with_name(file.name + ".horn-tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, file)


def same(a, b):
    try:
        return int(a, 0) == int(b, 0)
    except (ValueError, TypeError):
        return a == b


# ---------- finding targets on this machine ----------

def paths(pattern):
    return sorted(p[len(ROOT):] for p in glob.glob(ROOT + pattern))


def each(pattern, value):
    return lambda: [(p, value) for p in paths(pattern)]


def sysctl(**values):
    return lambda: [(SYSCTL + k.replace("__", "/"), str(v)) for k, v in values.items()]


def join(*finders):
    return lambda: [t for f in finders for t in f()]


def at_least(path, floor):
    """Raise a limit, but never lower one that is already higher."""
    def find():
        try:
            return [(path, str(max(floor, int(read(path)))))]
        except (OSError, ValueError):
            return []
    return find


def menu(pattern, value):
    """Only offer a value the kernel lists as a choice."""
    def find():
        out = []
        for p in paths(pattern):
            try:
                if value in re.findall(r"[\w+-]+", Path(ROOT + p).read_text()):
                    out.append((p, value))
            except OSError:
                pass
        return out
    return find


def copy_from(pattern, source):
    """Set each file to the value held by a sibling file, e.g. min clock = max clock."""
    def find():
        out = []
        for p in paths(pattern):
            try:
                out.append((p, read(os.path.join(os.path.dirname(p), source))))
            except OSError:
                pass
        return out
    return find


def offered(pattern, name, options):
    """Offer "performance" where the sibling options file lists it."""
    def find():
        out = []
        for p in paths(pattern):
            try:
                if "performance" in read(p.removesuffix(name) + options).split():
                    out.append((p, "performance"))
            except OSError:
                pass
        return out
    return find


def platform_profile():
    base = "/sys/firmware/acpi/platform_profile"
    try:
        return [(base, "performance")] if "performance" in read(base + "_choices").split() else []
    except OSError:
        return []


def deep_idle():
    out = []
    for p in paths(CPU + "/cpu[0-9]*/cpuidle/state*/disable"):
        try:
            if int(read(p.replace("/disable", "/latency"))) > 10:
                out.append((p, "1"))
        except (OSError, ValueError):
            pass
    return out


def real_disks():
    return [os.path.dirname(p) for p in paths("/sys/block/*/device")
            if not re.match(r"sr\d|fd\d", p.split("/")[3])]  # optical and floppy drives


def disk_scheduler():
    out = []
    for disk in real_disks():
        try:
            if os.path.basename(disk).startswith("nvme"):
                want = "none"
            else:
                want = "bfq" if read(disk + "/queue/rotational") == "1" else "mq-deadline"
            out += menu(disk + "/queue/scheduler", want)()
        except OSError:
            pass
    return out


def disk_overhead():
    knobs = (("iostats", "0"), ("add_random", "0"), ("rq_affinity", "2"))
    return [(f"{d}/queue/{k}", v) for d in real_disks() for k, v in knobs]


def read_ahead():
    return [t for d in real_disks() for t in at_least(d + "/queue/read_ahead_kb", 1024)()]


def swap_tuning():
    try:
        swaps = Path(ROOT + "/proc/swaps").read_text().splitlines()[1:]
    except OSError:
        return []
    zram = bool(swaps) and all("zram" in s.split()[0] for s in swaps)
    # Compressed RAM is cheap to swap to, a disk is not.
    return [(SYSCTL + "vm/swappiness", "150" if zram else "10"),
            (SYSCTL + "vm/page-cluster", "0")]


def mglru():
    path = "/sys/kernel/mm/lru_gen/enabled"
    try:
        # Which bits stick depends on the CPU, so only touch it when it is fully off.
        return [(path, "7")] if same(read(path), "0") else []
    except OSError:
        return []


def wifi():
    if not ROOT and not has_tool("iw"):
        return []
    return [("wifi:" + p.split("/")[4], "off") for p in paths("/sys/class/net/*/wireless")]


def scx():
    ok = os.path.exists(ROOT + "/sys/kernel/sched_ext/state") and has_tool("scxctl")
    return [("scx:", "lavd")] if ok else []


def preempt():
    # Only root can look in debugfs, but the version string says whether the switch exists.
    dynamic = ROOT or "PREEMPT_DYNAMIC" in os.uname().version
    return [("/sys/kernel/debug/sched/preempt", "full")] if dynamic else []


def zswap():
    """zswap in front of zram compresses everything twice."""
    try:
        text = Path(ROOT + "/proc/swaps").read_text()
    except OSError:
        return []
    return [("/sys/module/zswap/parameters/enabled", "N")] if "zram" in text else []


def units(value, *names):
    def find():
        if ROOT or not has_tool("systemctl"):
            return []
        r = subprocess.run(["systemctl", "list-unit-files", "--no-legend", *names],
                           capture_output=True, text=True)
        rows = [line.split() for line in r.stdout.splitlines()]
        return [("unit:" + row[0], value) for row in rows
                if len(row) > 1 and row[1] in ("enabled", "disabled")]
    return find


def own_files(*pairs):
    """(programs, file) pairs: only where a program is installed and the file is free."""
    return lambda: [("file:" + f, "on") for programs, f in pairs
                    if (not programs or any(map(has_tool, programs))) and read_file(f) != "other"]


def readable(path):
    try:
        read(path)
        return True
    except OSError:
        return False


def wired(key, value):
    def find():
        if ROOT or not has_tool("ethtool"):
            return []
        names = [p.split("/")[4] for p in paths("/sys/class/net/*/device")]
        found = [f"eth:{n}:{key}" for n in names if not paths(f"/sys/class/net/{n}/wireless")]
        return [(p, value) for p in found if readable(p)]
    return find


def nvidia():
    if ROOT or not has_tool("nvidia-smi"):
        return []
    out = []
    rows = tool("nvidia-smi", "--query-gpu=index,power.max_limit",
                "--format=csv,noheader,nounits").splitlines()
    for row in rows:
        gpu, limit = (c.strip() for c in row.split(","))
        out.append((f"nvidia:{gpu}:persistence_mode", "Enabled"))
        if re.fullmatch(r"[\d.]+", limit):
            out.append((f"nvidia:{gpu}:power.limit", limit))
    return out


def desktop(kde=(), gnome=()):
    def find():
        here = os.environ.get("XDG_CURRENT_DESKTOP", "")
        if "KDE" in here and has_tool("kwriteconfig6"):
            return [("kconf:" + k, v) for k, v in kde]
        if "GNOME" in here and has_tool("gsettings"):
            return [t for t in (("gset:" + k, v) for k, v in gnome) if readable(t[0])]
        return []
    return find


def flat_pointer():
    if "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "") and has_tool("busctl"):
        return [("kwin:" + name, "flat") for name in kwin_pointers()]
    return desktop(gnome=[("org.gnome.desktop.peripherals.mouse|accel-profile", "flat")])()


def has_tool(name):
    return any(os.access(f"{d}/{name}", os.X_OK) for d in ("/usr/bin", "/usr/sbin", "/usr/local/bin"))


# ---------- the tweaks ----------

@dataclass(frozen=True)
class Tweak:
    id: str
    group: str
    title: str
    info: str
    level: int  # 1 safe, 2 costs heat/battery or has a side effect, 3 extreme
    find: Callable
    scope: str = "system"


TWEAKS = [
    Tweak("debounce", "Input", "Mouse debounce off",
          "Stops libinput filtering clicks that land within 25 ms of the last one. Fast double "
          "clicks and 0 ms debounce mice get through. Log out and back in to load it. A worn "
          "switch may start to double click by itself.", 2,
          lambda: [(DEBOUNCE, "off")]),
    Tweak("usb-poll", "Input", "Fastest USB polling",
          "Asks for the shortest polling interval for mice, keyboards and gamepads (1000 Hz on "
          "full-speed devices). Replug the device to load it.", 2,
          each("/sys/module/usbhid/parameters/[mkj]*poll", "1")),
    Tweak("raw-pointer", "Input", "Raw mouse movement",
          "Turns off mouse acceleration, so the same hand movement always moves the pointer the "
          "same distance.", 2, flat_pointer, "user"),
    Tweak("usb-sleep", "Input", "No USB sleep",
          "USB devices never suspend, so there is no wake-up lag. Uses more battery.", 2,
          join(each("/sys/module/usbcore/parameters/autosuspend", "-1"),
               each("/sys/bus/usb/devices/*/power/control", "on"))),

    Tweak("cpu-performance", "CPU", "Performance governor",
          "CPU governor, energy preference and firmware profile all set to performance.", 2,
          # Order matters: intel_pstate rejects some energy values until the governor is set.
          join(platform_profile,
               offered(CPU + "/cpufreq/policy*/scaling_governor",
                       "governor", "available_governors"),
               offered(CPU + "/cpufreq/policy*/energy_performance_preference",
                       "preference", "available_preferences"))),
    Tweak("cpu-boost", "CPU", "Turbo boost on",
          "Makes sure turbo clocks are allowed.", 1,
          join(each(CPU + "/intel_pstate/no_turbo", "0"), each(CPU + "/cpufreq/boost", "1"))),
    Tweak("cpu-pin-clock", "CPU", "Hold maximum clock",
          "Minimum frequency = maximum frequency. Hot and loud; can throttle a laptop and end "
          "up slower.", 3,
          copy_from(CPU + "/cpufreq/policy*/scaling_min_freq", "cpuinfo_max_freq")),
    Tweak("cpu-idle", "CPU", "No deep idle states",
          "Cores never enter sleep states slower than 10 µs to leave. Lowest wake-up latency, "
          "high idle power, and it can reduce single-core turbo.", 3, deep_idle),
    Tweak("split-lock", "CPU", "No split-lock slowdown",
          "The kernel stops deliberately stalling programs that use split locks. Some games "
          "do.", 1, sysctl(kernel__split_lock_mitigate=0)),
    Tweak("watchdog", "CPU", "Watchdogs off",
          "Removes periodic lockup checks. A hard kernel hang will no longer be reported.", 2,
          sysctl(kernel__watchdog=0, kernel__nmi_watchdog=0)),

    Tweak("best-cores", "CPU", "Prefer the fastest cores",
          "Light loads go to the cores with the highest turbo clock.", 1,
          sysctl(kernel__sched_itmt_enabled=1)),
    Tweak("io-boost", "CPU", "Boost clocks after disk waits",
          "Intel CPUs raise the clock when a task wakes up from I/O.", 1,
          each(CPU + "/intel_pstate/hwp_dynamic_boost", "1")),

    Tweak("scx-lavd", "Scheduler", "LAVD gaming scheduler",
          "Switches to the sched_ext LAVD scheduler in gaming mode through scxctl.", 2, scx),
    Tweak("preempt", "Scheduler", "Full kernel preemption",
          "Urgent tasks interrupt kernel work at once. Smoother, with slightly less "
          "throughput.", 2, preempt),
    Tweak("autogroup", "Scheduler", "Group tasks by session",
          "Background builds take less CPU time from what you are using.", 1,
          sysctl(kernel__sched_autogroup_enabled=1)),
    Tweak("numa", "Scheduler", "NUMA balancing off",
          "Stops page scanning that only helps multi-socket machines.", 1,
          sysctl(kernel__numa_balancing=0)),

    Tweak("hugepages", "Memory", "Huge pages always",
          "Fewer TLB misses in games and big programs, for a little more memory use.", 1,
          join(menu("/sys/kernel/mm/transparent_hugepage/enabled", "always"),
               menu("/sys/kernel/mm/transparent_hugepage/defrag", "defer+madvise"))),
    Tweak("swap", "Memory", "Swap tuned to your setup",
          "Swappiness 150 when swap is zram, 10 when it is on disk. No swap read-ahead.", 1,
          swap_tuning),
    Tweak("mglru", "Memory", "Protect the working set",
          "Multi-gen LRU keeps the last second of used memory from being evicted. If memory "
          "runs out, a program is killed sooner instead of the system freezing.", 2,
          join(mglru, each("/sys/kernel/mm/lru_gen/min_ttl_ms", "1000"))),
    Tweak("mem-stalls", "Memory", "Fewer memory stalls",
          "No background compaction, more free memory kept ready, file caches kept longer, "
          "statistics updated less often.", 1,
          sysctl(vm__compaction_proactiveness=0, vm__watermark_boost_factor=0,
                 vm__watermark_scale_factor=125, vm__vfs_cache_pressure=50, vm__stat_interval=10)),
    Tweak("writeback", "Memory", "Smaller write bursts",
          "Writes start at 64 MB and block at 256 MB, so big copies do not freeze the "
          "desktop.", 1,
          sysctl(vm__dirty_background_bytes=64 << 20, vm__dirty_bytes=256 << 20)),
    Tweak("zswap", "Memory", "No double swap compression",
          "Turns off zswap when swap is already compressed by zram.", 1, zswap),
    Tweak("ksm", "Memory", "Page merging off",
          "Stops the kernel spending CPU time to find identical memory pages. Virtual machine "
          "hosts may want it on.", 1, each("/sys/kernel/mm/ksm/run", "0")),
    Tweak("max-maps", "Memory", "Higher memory map limit",
          "Some Windows games crash under Proton without it.", 1,
          at_least(SYSCTL + "vm/max_map_count", 1048576)),

    Tweak("io-scheduler", "Storage", "Best I/O scheduler per disk",
          "none for NVMe, mq-deadline for SATA SSDs, bfq for hard disks.", 1, disk_scheduler),
    Tweak("io-overhead", "Storage", "Less I/O bookkeeping",
          "Turns off per-request statistics and finishes requests on the core that asked. "
          "Disk graphs in system monitors stop working.", 2, disk_overhead),
    Tweak("read-ahead", "Storage", "Larger read-ahead",
          "1 MB read-ahead for faster sequential loading.", 1, read_ahead),
    Tweak("trim", "Storage", "Weekly SSD trim",
          "Keeps SSD write speed up over time.", 1, units("on", "fstrim.timer")),
    Tweak("write-throttle", "Storage", "No write throttling",
          "Background writes are no longer held back to protect reads. More throughput, but the "
          "desktop can lag during big copies.", 3,
          # The file exists but cannot be read on disks without write throttling.
          lambda: [(p, "0") for d in real_disks() if readable(p := d + "/queue/wbt_lat_usec")]),
    Tweak("nvme-sleep", "Storage", "No NVMe sleep",
          "The drive stays out of its slow power states. Uses more battery.", 2,
          each("/sys/class/nvme/nvme*/power/pm_qos_latency_tolerance_us", "0")),

    Tweak("gpu-clock", "GPU", "Hold high GPU clocks",
          "AMD: high performance level. Intel: minimum clock = maximum. Hot; on integrated "
          "graphics it takes power away from the CPU.", 3,
          join(each("/sys/class/drm/card[0-9]/device/power_dpm_force_performance_level", "high"),
               copy_from("/sys/class/drm/card[0-9]/gt_min_freq_mhz", "gt_RP0_freq_mhz"),
               copy_from("/sys/class/drm/card[0-9]/device/tile*/gt*/freq0/min_freq", "rp0_freq"))),
    Tweak("nvidia-power", "GPU", "NVIDIA at full power limit",
          "Keeps the driver loaded and raises the power limit to the maximum the card allows. "
          "Hotter and louder.", 3, nvidia),
    Tweak("pcie", "GPU", "No PCIe link sleep",
          "Links to the GPU, SSD and network card stay at full power.", 2,
          menu("/sys/module/pcie_aspm/parameters/policy", "performance")),
    Tweak("pci-sleep", "GPU", "No PCI device sleep",
          "Runtime power management off for every PCI device. Large battery cost.", 3,
          each("/sys/bus/pci/devices/*/power/control", "on")),
    Tweak("audio-sleep", "GPU", "No audio chip sleep",
          "No pop or delay when sound starts.", 1,
          each("/sys/module/snd_hda_intel/parameters/power_save", "0")),

    Tweak("bbr", "Network", "BBR congestion control",
          "Better speed on lossy or busy links. The fq queue applies to interfaces brought up "
          "afterwards.", 1,
          sysctl(net__core__default_qdisc="fq", net__ipv4__tcp_congestion_control="bbr")),
    Tweak("tcp", "Network", "Faster TCP",
          "Fast Open, no slow start after idle, MTU probing, and small packets are sent at "
          "once instead of being held back.", 1,
          sysctl(net__ipv4__tcp_fastopen=3, net__ipv4__tcp_slow_start_after_idle=0,
                 net__ipv4__tcp_mtu_probing=1, net__ipv4__tcp_notsent_lowat=131072,
                 net__ipv4__tcp_autocorking=0)),
    Tweak("net-buffers", "Network", "Larger network buffers",
          "16 MB socket limits and a deeper receive queue.", 1,
          join(at_least(SYSCTL + "net/core/rmem_max", 16 << 20),
               at_least(SYSCTL + "net/core/wmem_max", 16 << 20),
               at_least(SYSCTL + "net/core/netdev_max_backlog", 16384))),
    Tweak("nic-eee", "Network", "No Ethernet power saving",
          "Turns off Energy-Efficient Ethernet. The link drops for a moment when it "
          "changes.", 2, wired("eee", "off")),
    Tweak("nic-irq", "Network", "Instant network interrupts",
          "The wired card reports every packet at once instead of in groups. Lower ping, more "
          "CPU use at high speed.", 3, wired("rx-usecs", "0")),
    Tweak("busy-poll", "Network", "Poll for packets",
          "Programs spin for up to 50 µs waiting for data instead of sleeping. Uses CPU "
          "time.", 3, sysctl(net__core__busy_poll=50, net__core__busy_read=50)),
    Tweak("wifi-sleep", "Network", "No Wi-Fi sleep",
          "Removes ping spikes caused by Wi-Fi power saving. Uses more battery.", 2, wifi),

    Tweak("crash-dumps", "Background", "No crash dumps",
          "Crashing programs no longer write their memory to disk. Bug reports get harder to "
          "make.", 2, lambda: [(SYSCTL + "kernel/core_pattern", "|/bin/false")]),
    Tweak("maintenance", "Background", "No background index jobs",
          "Stops timers that rebuild the manual, file name and package indexes. Security update "
          "timers stay on.", 2,
          units("off", "man-db.timer", "plocate-updatedb.timer", "updatedb.timer",
                "mlocate-updatedb.timer", "dnf-makecache.timer", "dnf5-makecache.timer")),
    Tweak("print-modem", "Background", "No printing or modem services",
          "Leave this off if you print or use a mobile network card.", 3,
          units("off", "cups.service", "cups.socket", "cups.path", "cups-browsed.service",
                "ModemManager.service")),
    Tweak("file-index", "Background", "KDE file indexing off",
          "Stops Baloo. File content search in KDE stops working. Loads at the next login.", 2,
          desktop(kde=[("baloofilerc|Basic Settings|Indexing-Enabled", "false")]), "user"),
    Tweak("animations", "Background", "Desktop animations off",
          "Windows and menus appear at once.", 2,
          desktop(kde=[("kdeglobals|KDE|AnimationDurationFactor", "0")],
                  gnome=[("org.gnome.desktop.interface|enable-animations", "false")]), "user"),

    Tweak("crash-reports", "Privacy", "No crash reporting services",
          "Turns off the Ubuntu and Fedora crash reporters and the login news download.", 1,
          units("off", "apport.service", "whoopsie.service", "whoopsie.path", "abrtd.service",
                "abrt-journal-core.service", "abrt-oops.service", "abrt-xorg.service",
                "kerneloops.service", "motd-news.timer")),
    Tweak("browser-telemetry", "Privacy", "Browser usage reports off",
          "Adds a policy file for Firefox, Chrome, Chromium and Brave. The browser will say it "
          "is managed by your organisation.", 2,
          own_files((("firefox", "firefox-esr"), "/etc/firefox/policies/policies.json"),
                    (("google-chrome-stable", "google-chrome"), "/etc/opt/chrome/policies/managed/horn.json"),
                    (("chromium", "chromium-browser"), "/etc/chromium/policies/managed/horn.json"),
                    (("brave", "brave-browser"), "/etc/brave/policies/managed/horn.json"))),
    Tweak("tool-telemetry", "Privacy", "Developer tool telemetry off",
          "Sets the opt-out variables for .NET, PowerShell, Homebrew, Next.js and tools that "
          "follow DO_NOT_TRACK. Loads at the next login.", 1,
          own_files((None, "/etc/environment.d/90-horn-privacy.conf"))),
    Tweak("desktop-feedback", "Privacy", "Desktop usage reports off",
          "KDE and GNOME stop sending usage statistics and problem reports.", 1,
          desktop(kde=[("PlasmaUserFeedback|Global|FeedbackLevel", "0")],
                  gnome=[("org.gnome.desktop.privacy|send-software-usage-stats", "false"),
                         ("org.gnome.desktop.privacy|report-technical-problems", "false")]),
          "user"),
]
BY_ID = {t.id: t for t in TWEAKS}
PROFILES = {"safe": 1, "gaming": 2, "extreme": 3}

# Horn only shows these. A mistake in bootloader config can stop a machine booting.
BOOT_FLAGS = [
    ("mitigations=off", "Turns off CPU vulnerability protections. The gain is large on older CPUs "
     "and small on new ones. DANGER: web pages and other programs may be able to read your "
     "passwords from memory."),
    ("preempt=full", "Full preemption from the first second of boot."),
    ("nowatchdog", "Never starts the lockup watchdogs."),
    ("split_lock_detect=off", "No split-lock trap at all."),
    ("workqueue.power_efficient=0", "Kernel work stays on the core that queued it."),
    ("skew_tick=1", "Spreads timer ticks across cores to cut lock contention. Uses more power."),
    ("threadirqs", "Interrupt handlers become threads that the scheduler can prioritise."),
    ("audit=0", "Turns off the audit system. Security logging tools stop working."),
    ("init_on_alloc=0", "The kernel stops clearing memory before use. Faster, but it removes a "
     "protection against memory bugs."),
    ("amd_pstate=active", "AMD Zen 2 and newer only: the CPU picks its own clocks."),
    ("nvme_core.default_ps_max_latency_us=0", "Keeps NVMe drives out of power saving from boot."),
    ("usbcore.autosuspend=-1", "Keeps every USB device awake from boot."),
]


def targets(tweak):
    """(path, value) pairs that exist and can be written on this kernel."""
    out = []
    try:
        found = tweak.find()
    except OSError:
        return []
    for path, value in found:
        if not path.startswith("/"):
            out.append((path, value))
            continue
        try:
            if os.stat(ROOT + path).st_mode & 0o200:
                out.append((path, value))
        except PermissionError:
            out.append((path, value))  # debugfs: only root can tell
        except OSError:
            pass
    return out


def is_live(tweak):
    """True when every knob already holds the tuned value, whoever set it."""
    found = targets(tweak)
    try:
        return bool(found) and all(same(read(p), v) for p, v in found)
    except (OSError, subprocess.SubprocessError):
        return False


def drifted(tweak):
    """True when a knob of a tweak that is on holds another value: a failed write, or another
    tool changed it. Knobs that only root can read do not count."""
    for path, value in targets(tweak):
        try:
            if not same(read(path), value):
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


# ---------- state, apply, revert ----------

def boot_id():
    return Path(ROOT + "/proc/sys/kernel/random/boot_id").read_text().strip()


def load(scope="system"):
    """wanted = chosen ids. saved = {id: {path: original value}} for what is applied now."""
    try:
        state = json.loads(Path(ROOT + STATE[scope]).read_text())
    except FileNotFoundError:
        return {"scope": scope, "boot": boot_id(), "wanted": [], "saved": {}}
    if state["boot"] != boot_id():
        # The kernel forgot its settings at reboot. Files, services and desktop settings stay.
        kept = {i: {p: v for p, v in old.items() if not p.startswith(FORGOTTEN_AT_REBOOT)}
                for i, old in state["saved"].items()}
        state["saved"] = {i: old for i, old in kept.items() if old}
        state["boot"] = boot_id()
    return state


def store(state):
    file = Path(ROOT + STATE[state["scope"]])
    file.parent.mkdir(parents=True, exist_ok=True)
    replace_file(file, json.dumps(state, indent=1))


def apply(state, tweak):
    errors = []
    found = targets(tweak)
    if not found:
        return ["not supported on this machine"]
    old = state["saved"].setdefault(tweak.id, {})
    usable = []
    for path, value in found:
        try:
            for p in (path, PAIRS.get(path)):
                if p and p not in old:
                    old[p] = read(p)
            usable.append((path, value))
        except (OSError, subprocess.SubprocessError) as e:
            errors.append(f"{path}: {e}")
    store(state)  # originals reach the disk before anything changes
    for path, value in usable:
        try:
            if not same(read(path), value):
                write(path, value)
                if not same(read(path), value):
                    errors.append(f"{path}: kernel kept {read(path)}, wanted {value}")
        except (OSError, subprocess.SubprocessError) as e:
            errors.append(f"{path}: {e}")
    return errors


def revert(state, tweak_id):
    errors = []
    left = {}
    for path, value in state["saved"].get(tweak_id, {}).items():
        if path in PAIRED and value == "0":
            continue
        try:
            if not same(read(path), value):
                write(path, value)
        except FileNotFoundError:
            pass  # device was unplugged
        except (OSError, subprocess.SubprocessError) as e:
            errors.append(f"{path}: {e}")
            left[path] = value
    if left:
        state["saved"][tweak_id] = left  # keep it, so revert can be tried again
    else:
        state["saved"].pop(tweak_id, None)
    store(state)
    return errors


def change(on=(), off=(), scope="system"):
    """Turn tweaks on and off. off=None means everything that is not in on."""
    folder = Path(ROOT + STATE[scope]).parent
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load(scope)
        on = [t.id for t in TWEAKS if t.id in on and t.scope == scope]
        if off is None:
            off = {*state["saved"], *state["wanted"]} - set(on)
        problems = {i: revert(state, i) for i in list(state["saved"]) if i in off}
        wanted = {*state["wanted"], *on} - set(off)
        state["wanted"] = [t.id for t in TWEAKS if t.id in wanted]
        store(state)
        for i in on:
            problems[i] = apply(state, BY_ID[i])
        return {i: e for i, e in problems.items() if e}


# ---------- extras ----------

def can_persist():
    return any(os.path.exists(f"{d}/{UNIT}") for d in UNIT_DIRS)


def self_command():
    """How to start Horn again. Root cannot see inside a user's mounted AppImage, so use the file."""
    if os.environ.get("APPIMAGE"):
        return [os.environ["APPIMAGE"]]
    return [sys.executable, os.path.realpath(__file__)]


def cpu_list(text):
    cpus = set()
    for part in filter(None, text.strip().split(",")):
        first, _, last = part.partition("-")
        cpus.update(range(int(first), int(last or first) + 1))
    return cpus


def fast_cores():
    """Intel P-cores, or the AMD cores with the largest L3 cache. None if all are alike."""
    try:
        cores = cpu_list(Path(ROOT + "/sys/devices/cpu_core/cpus").read_text())
        return cores if cores and len(cores) < os.cpu_count() else None
    except OSError:
        pass
    caches = {}
    for p in paths(CPU + "/cpu[0-9]*/cache/index3/size"):
        size = int(read(p).rstrip("KM"))
        caches.setdefault(size, set()).update(
            cpu_list(read(p.replace("/size", "/shared_cpu_list"))))
    return caches[max(caches)] if len(caches) > 1 else None


def own_processes(names):
    names = {n[:15] for n in names}  # the kernel cuts process names off there
    for stat in glob.glob("/proc/[0-9]*/comm"):
        pid = int(stat.split("/")[2])
        try:
            if (os.stat(f"/proc/{pid}").st_uid == os.getuid() and pid != os.getpid()
                    and Path(stat).read_text().strip() in names):
                yield pid
        except OSError:
            pass


def run_game(cmd, no_vsync=False, pin=False, pause=()):
    """Run cmd with priority over other programs. Needs no root and ends with the game."""
    game_env = {
        "__GL_MaxFramesAllowed": "1",  # NVIDIA: do not queue finished frames
        "__GL_SHADER_DISK_CACHE_SKIP_CLEANUP": "1",
        "MESA_SHADER_CACHE_MAX_SIZE": "12G",
        "mesa_glthread": "true",
    }
    if no_vsync:
        game_env.update(vblank_mode="0", __GL_SYNC_TO_VBLANK="0",
                        MESA_VK_WSI_PRESENT_MODE="immediate")
    env = {**game_env, **os.environ}  # what the user set wins
    for name in ("APPIMAGE", "APPDIR", "ARGV0", "OWD"):
        env.pop(name, None)  # these describe Horn, not the game
    # Children inherit both. The default timer slack lets sleeps run 50 µs late.
    PR_SET_TIMERSLACK = 29
    ctypes.CDLL(None).prctl(PR_SET_TIMERSLACK, ctypes.c_ulong(1), 0, 0, 0)
    # Every extra below is optional: if one is refused, the game must still start.
    try:
        if pin and fast_cores():
            os.sched_setaffinity(0, fast_cores())
    except OSError as e:
        print(f"horn: cannot pin to the fastest cores: {e}", file=sys.stderr)
    inhibit = ["systemd-inhibit", "--what=idle", "--who=Horn", "--why=Game running"]
    try:
        tool(*inhibit, "true")
        cmd = [*inhibit, *cmd]
    except OSError:
        pass
    scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
             "-p", "CPUWeight=1000", "-p", "IOWeight=1000", "--"]
    # Newer systemd-run rewrites "$" in arguments unless told not to; older ones lack the option.
    for option in (["--expand-environment=no"], []):
        prefix = [scope[0], *option, *scope[1:]]
        try:
            tool(*prefix, "true")
            cmd = prefix + cmd
            break
        except OSError:
            pass
    else:
        print("horn: no systemd user session, running without priority", file=sys.stderr)

    paused = []
    child = None

    def forward(number, _):
        if child:
            child.send_signal(number)
        else:
            sys.exit(128 + number)
    # Always reach the finally block, or paused programs would stay frozen.
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, forward)
    signal.signal(signal.SIGINT, lambda *_: None)  # Ctrl+C reaches the game by itself
    try:
        for pid in own_processes(set(pause)):
            os.kill(pid, signal.SIGSTOP)
            paused.append(pid)
        try:
            child = subprocess.Popen(cmd, env=env)
        except OSError as e:
            print(f"horn: {e}", file=sys.stderr)
            return 127
        code = child.wait()
        return code if code >= 0 else 128 - code
    finally:
        for pid in paused:
            try:
                os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass


def steam_games():
    home = os.path.expanduser("~")
    roots = [home + "/.local/share/Steam", home + "/.steam/steam",
             home + "/.var/app/com.valvesoftware.Steam/.local/share/Steam"]
    names = set()
    for root in roots:
        try:
            text = Path(root + "/steamapps/libraryfolders.vdf").read_text(errors="replace")
        except OSError:
            continue
        for library in {root, *re.findall(r'"path"\s+"([^"]+)"', text)}:
            for manifest in glob.glob(glob.escape(library) + "/steamapps/appmanifest_*.acf"):
                try:
                    text = Path(manifest).read_text(errors="replace")
                except OSError:
                    continue
                m = re.search(r'"name"\s+"([^"]+)"', text)
                if m and not re.match(r"Proton|Steam Linux Runtime|Steamworks", m[1]):
                    names.add(m[1])
    return sorted(names, key=str.lower)


# Parts of the desktop itself. Switching these off breaks a session.
ESSENTIAL = re.compile(r"org\.kde\.(plasma|polkit)|polkit|gnome-|org\.gnome|at-spi|pam_|"
                       r"powerdevil|kaccess|xdg-|snap-userd|gmenudbus|xembedsni|nm-applet")


OFF_LINE = r"(?mi)^(Hidden=true|X-GNOME-Autostart-enabled=false)"


def autostart_dirs():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(ROOT + base + "/autostart"), Path(ROOT + "/etc/xdg/autostart")


def startup_apps():
    """[(file name, title, enabled)] for programs that start at login."""
    mine, system = autostart_dirs()
    files = {f.name: f for d in (system, mine) for f in sorted(d.glob("*.desktop"))
             if f.is_file()}  # false for a broken link
    out = []
    for name, file in files.items():
        if ESSENTIAL.match(name):
            continue
        text = file.read_text(errors="replace")
        original = system / name
        title_text = original.read_text(errors="replace") if original.exists() else text
        title = re.search(r"^Name=(.+)$", title_text, re.M)
        out.append((name, title[1] if title else name, not re.search(OFF_LINE, text)))
    return sorted(out, key=lambda a: a[1].lower())


def set_startup(name, enabled):
    """Hidden=true in the user's own folder is the standard way to switch an entry off."""
    mine, system = autostart_dirs()
    file = mine / name
    stub = "[Desktop Entry]\nHidden=true\n"
    if not file.exists():
        if not enabled:
            mine.mkdir(parents=True, exist_ok=True)
            file.write_text(stub)
        return
    text = file.read_text()
    if enabled and text == stub and (system / name).exists():
        file.unlink()
        return
    text = re.sub(OFF_LINE + r".*\n?", "", text)
    if not enabled:
        text = text.replace("[Desktop Entry]\n", "[Desktop Entry]\nHidden=true\n", 1)
    replace_file(file, text)


def persistent():
    return subprocess.run(["systemctl", "is-enabled", "--quiet", UNIT],
                          capture_output=True).returncode == 0


def measure(samples=2000):
    """How late a 1 ms sleep wakes up, in µs: (median, 99th percentile, worst)."""
    late = []
    for _ in range(samples):
        start = time.perf_counter_ns()
        time.sleep(0.001)
        late.append((time.perf_counter_ns() - start - 1_000_000) / 1000)
    late.sort()
    return late[samples // 2], late[samples * 99 // 100], late[-1]


def measurements_file():
    return Path(ROOT + STATE["user"]).with_name("measurements.json")


def load_measurements():
    """{"before": ..., "after": ...}; each has the date, tweak count and values per round."""
    try:
        return json.loads(measurements_file().read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_measurement(which, tweaks_on, rounds=5):
    """Several short rounds, because one alone says nothing about the noise."""
    results = [measure(1000) for _ in range(rounds)]
    data = load_measurements()
    data[which] = {"date": time.strftime("%Y-%m-%d %H:%M"), "tweaks": tweaks_on,
                   "median": [r[0] for r in results], "p99": [r[1] for r in results]}
    file = measurements_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    replace_file(file, json.dumps(data, indent=1))
    return data


def middle(values):
    return sorted(values)[len(values) // 2]


def verdict(before, after):
    """Only call a winner when every round of one side beats every round of the other."""
    if max(after) < min(before):
        return f"{100 * (1 - middle(after) / middle(before)):.0f}% lower delay"
    if min(after) > max(before):
        return f"{100 * (middle(after) / middle(before) - 1):.0f}% higher delay"
    return "Too close to call"


def value_changes(saved):
    """[(setting, before, now, how many)] for one tweak. Knobs that did not change are left out,
    and the same change on many cores or devices becomes one line."""
    counts = {}
    for path, before in saved.items():
        try:
            now = read(path)
        except (OSError, subprocess.SubprocessError):
            now = "unknown"
        if same(before, now):
            continue
        name = path.removeprefix(SYSCTL).removeprefix("/sys/")
        key = (re.sub(r"(cpu|policy|state|devices/)[\d:.-]+", r"\1*", name),
               before or "not set", now or "not set")
        counts[key] = counts.get(key, 0) + 1
    return [(*key, n) for key, n in counts.items()]


def main():
    ap = argparse.ArgumentParser(prog="horn", description="Free, reversible Linux performance "
                                 "tuner. With no command it opens the GUI.")
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list", help="show every tweak and its state")
    p = sub.add_parser("plan", help="show what a tweak or profile would write; changes nothing")
    p.add_argument("names", nargs="+")
    p = sub.add_parser("on", help="turn on tweaks or a profile (safe, gaming, extreme)")
    p.add_argument("names", nargs="+")
    p = sub.add_parser("off", help="revert the named tweaks")
    p.add_argument("names", nargs="+")
    p = sub.add_parser("set", help="turn on exactly these tweaks and revert the rest")
    p.add_argument("names", nargs="*")
    sub.add_parser("reset", help="revert everything")
    p = sub.add_parser("persist", help="re-apply your tweaks at every boot")
    p.add_argument("state", choices=["on", "off"])
    p = sub.add_parser("run", help="run a game with priority. Steam: horn run -- %%command%%")
    p.add_argument("--no-vsync", action="store_true", help="show frames at once; may tear")
    p.add_argument("--pin", action="store_true", help="use only the fastest cores")
    p.add_argument("--pause", action="append", default=[], metavar="PROCESS",
                   help="freeze this program of yours until the game ends (repeatable)")
    p.add_argument("game", nargs=argparse.REMAINDER, metavar="-- COMMAND")
    sub.add_parser("measure", help="measure wake-up latency")
    sub.add_parser("boot", help=argparse.SUPPRESS)
    argv, game = sys.argv[1:], []
    if argv[:1] == ["run"] and "--" in argv:
        # Everything after the first "--" is the game's, including any "--" of its own.
        cut = argv.index("--")
        argv, game = argv[:cut], argv[cut + 1:]
    args = ap.parse_args(argv)
    if args.cmd == "run":
        args.game += game
        if not args.game:
            ap.error("run needs a command: horn run -- COMMAND")

    if args.cmd is None:
        sys.dont_write_bytecode = True  # package removal would leave the cache behind
        try:
            from horn_gui import run
        except ImportError as e:
            sys.exit(f"The GUI needs GTK 4 and PyGObject ({e}). Commands still work: horn --help")
        return run()

    ids = []
    for name in getattr(args, "names", []):
        if name in PROFILES:
            ids += [t.id for t in TWEAKS if t.level <= PROFILES[name]
                    and (args.cmd == "off" or targets(t))]
        elif name in BY_ID:
            ids.append(name)
        else:
            ap.error(f"unknown tweak or profile: {name}")

    if args.cmd == "run":
        sys.exit(run_game(args.game, args.no_vsync, args.pin, args.pause))
    if args.cmd == "measure":
        print("Late by: median %.0f µs, p99 %.0f µs, worst %.0f µs" % measure())
        return
    if args.cmd == "list":
        saved = {**load()["saved"], **load("user")["saved"]}
        for t in TWEAKS:
            status = (("overridden" if drifted(t) else "on") if t.id in saved else "already set" if is_live(t)
                      else "off" if targets(t) else "unsupported")
            print(f"{t.id:16} {status:12} {list(PROFILES)[t.level - 1]:8} {t.title}")
        return
    if args.cmd == "plan":
        for i in dict.fromkeys(ids):
            print(i)
            for path, value in targets(BY_ID[i]) or [("unsupported here", "")]:
                try:
                    now = read(path)
                except (OSError, subprocess.SubprocessError):
                    now = "?"
                print(f"  {path}: {now} -> {value}")
        return

    os.umask(0o022)  # the window runs as a normal user and must be able to read the state
    root = os.geteuid() == 0
    scope = "system" if root else "user"
    if not root and args.cmd in ("persist", "boot"):
        sys.exit("This command changes the system. Run it with sudo.")
    if args.cmd == "persist":
        if not can_persist():
            sys.exit("Install Horn first: the boot service is missing.")
        verb = "enable" if args.state == "on" else "disable"
        sys.exit(subprocess.run(["systemctl", verb, UNIT]).returncode)

    other = [i for i in ids if BY_ID[i].scope != scope]
    if other:
        print(("Desktop tweaks, run again without sudo: " if root
               else "System tweaks, run again with sudo: ") + " ".join(other), file=sys.stderr)
        if len(other) == len(ids):
            sys.exit(1)
    if args.cmd == "on":
        problems = change(ids, scope=scope)
    elif args.cmd == "off":
        problems = change(off=ids, scope=scope)
    elif args.cmd == "boot":
        problems = change(load()["wanted"])
    else:
        problems = change(ids, None, scope)  # "reset" keeps no ids
    for i, errors in problems.items():
        # One line per tweak: a per-core failure repeats 16 times or more.
        more = f" (+{len(errors) - 1} more)" if len(errors) > 1 else ""
        print(f"{i}: {errors[0]}{more}", file=sys.stderr)
    print("Done." if not problems else f"Finished with problems in {len(problems)} tweak(s).")
    sys.exit(2 if problems else 0)


if __name__ == "__main__":
    main()
