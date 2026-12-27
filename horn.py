#!/usr/bin/python3
"""Horn: free, reversible Linux performance tuner. Run with no arguments for the GUI."""
import argparse
import ctypes
import fcntl
import functools
import glob
import json
import mmap
import os
import re
import select
import signal
import socket
import statistics
import struct
import subprocess
import sys
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

VERSION = "1.0.7"
BUGS_URL = "https://github.com/a5alaf/horn/issues/new"
# The folder of the standalone version, which is compiled and brings its own libraries.
BUNDLE = os.path.dirname(os.path.realpath(__file__)) if "__compiled__" in globals() else None
ENV = None  # for programs Horn starts; the window sets variables that only its own libraries need
ROOT = ""  # tests point this at a fake system tree
STATE = {  # desktop tweaks belong to one user and never need root
    "system": "/var/lib/horn/state.json",
    "user": os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                         "horn/state.json"),
}
QUIRKS = "/etc/libinput/local-overrides.quirks"
UNIT = "horn.service"
AUTO_UNIT = "horn-auto.service"
AUTO = "/var/lib/horn/auto.json"
SOCKET = "/run/horn/game.sock"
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
    "/etc/systemd/sleep.conf.d/90-horn.conf":
        "[Sleep]\nAllowSuspend=no\nAllowHibernation=no\nAllowHybridSleep=no\n"
        "AllowSuspendThenHibernate=no\n",
    # Services and desktop sessions get the limit from systemd, SSH and console logins from PAM.
    "/etc/systemd/system.conf.d/90-horn.conf": "[Manager]\nDefaultLimitMEMLOCK=infinity\n",
    "/etc/security/limits.d/90-horn.conf": "* soft memlock unlimited\n* hard memlock unlimited\n",
}
KWIN = ("org.kde.KWin", "/org/kde/KWin/InputDevice")


# ---------- reading and writing knobs ----------

def tool(*cmd):
    if ROOT:
        raise OSError("external tools are disabled in tests")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env=ENV)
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
    r = subprocess.run(["systemctl", "is-enabled", name], capture_output=True, text=True,
                       env=ENV)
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


def nvidia_clock_note(gpu):
    return Path(f"{ROOT}/run/horn/nvidia-clock-{gpu}")


def read_nvidia(name):
    gpu, key = name.split(":")
    if key == "clock":
        # The driver cannot report a clock lock, so Horn notes its own. /run is emptied at reboot,
        # and so is the lock.
        try:
            return nvidia_clock_note(gpu).read_text()
        except FileNotFoundError:
            return "auto"
    return tool("nvidia-smi", "-i", gpu, f"--query-gpu={key}",
                "--format=csv,noheader,nounits").strip()


def write_nvidia(name, value):
    gpu, key = name.split(":")
    if key == "clock":
        note = nvidia_clock_note(gpu)
        if value == "auto":
            tool("nvidia-smi", "-i", gpu, "-rgc")
            note.unlink(missing_ok=True)
        else:
            tool("nvidia-smi", "-i", gpu, "-lgc", f"{value},{value}")
            note.parent.mkdir(parents=True, exist_ok=True)
            note.write_text(value)
        return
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
CHARGE = "/charge_control_"  # the battery's own chip remembers this one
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


def offered(pattern, name, options, value="performance"):
    """Offer a value where the sibling options file lists it."""
    def find():
        out = []
        for p in paths(pattern):
            try:
                if value in read(p.removesuffix(name) + options).split():
                    out.append((p, value))
            except OSError:
                pass
        return out
    return find


def platform_profile(*values):
    """The first of these firmware profiles that the machine has."""
    def find():
        base = "/sys/firmware/acpi/platform_profile"
        try:
            choices = read(base + "_choices").split()
        except OSError:
            return []
        return [(base, v) for v in values if v in choices][:1]
    return find


def on_battery_pc(find):
    return lambda: find() if paths("/sys/class/power_supply/BAT*") else []


def quiet_governor():
    """With these drivers "powersave" still follows the load. With others it means the lowest clock."""
    out = []
    for p in paths(CPU + "/cpufreq/policy*/scaling_driver"):
        if read(p) in ("intel_pstate", "amd-pstate-epp"):
            out.append((p.replace("scaling_driver", "scaling_governor"), "powersave"))
    return out


def usb_may_sleep():
    """Not mice, keyboards (03) and sound (01): those lag or click when they wake up."""
    out = []
    for p in paths("/sys/bus/usb/devices/*/power/control"):
        kinds = {read(c) for c in paths(os.path.dirname(p)[:-len("/power")] + "/*/bInterfaceClass")}
        if not kinds & {"01", "03"}:
            out.append((p, "auto"))
    return out


def pci_may_sleep():
    """Without the drivers that TLP also leaves out, because they have trouble waking up."""
    return [(p, "auto") for p in paths("/sys/bus/pci/devices/*/power/control")
            if os.path.basename(os.path.realpath(ROOT + p.replace("/power/control", "/driver")))
            not in ("mei_me", "nouveau", "radeon", "xhci_hcd")]


def charge_limit():
    out = []
    for p in paths("/sys/class/power_supply/BAT*/charge_control_end_threshold"):
        start = p.replace("_end_", "_start_")
        # shortcut: the firmware refuses an end below the start, so a battery with a high start is
        # left alone. Set the start too when someone reports one.
        if not os.path.exists(ROOT + start) or int(read(start)) < 80:
            out.append((p, "80"))
    return out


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
            # Virtual disks call themselves rotational, but the host does the real scheduling.
            if os.path.basename(disk).startswith(("nvme", "vd", "xvd")):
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


def wifi(power_save):
    def find():
        if not ROOT and not has_tool("iw"):
            return []
        return [("wifi:" + p.split("/")[4], power_save) for p in paths("/sys/class/net/*/wireless")]
    return find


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
                           capture_output=True, text=True, env=ENV)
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


AMD, NVIDIA, INTEL = "0x1002", "0x10de", "0x8086"


@dataclass(frozen=True)
class Card:
    vendor: str
    device: str
    address: str
    memory: int
    integrated: bool  # built into the processor, sharing its power and memory


def graphics_cards():
    """AMD first, then real cards before integrated graphics, then most video memory."""
    cards = []
    for p in paths("/sys/class/drm/card[0-9]*/device/vendor"):
        if "-" in p.split("/")[4]:
            continue  # card1-DP-1 is a connector, not a card
        folder = os.path.dirname(p)
        try:
            vendor, device = read(p), read(folder + "/device")
        except OSError:
            continue
        try:
            memory = int(read(folder + "/mem_info_vram_total"))
        except (OSError, ValueError):
            memory = 0
        address = os.path.basename(os.path.realpath(ROOT + folder))
        if vendor == INTEL:
            integrated = address == "0000:00:02.0"  # always this slot, and never an Arc card
        else:
            # amdgpu leaves these two counters out for graphics inside a processor.
            integrated = vendor == AMD and not any(
                os.path.exists(f"{ROOT}{folder}/{f}") for f in ("mem_busy_percent", "pcie_bw"))
        cards.append(Card(vendor, device, address, memory, integrated))
    return sorted(cards, key=lambda c: (c.vendor != AMD, c.integrated, -c.memory))


def has_card(vendor):
    return any(c.vendor == vendor for c in graphics_cards())


def only_integrated():
    cards = graphics_cards()
    return bool(cards) and all(c.integrated for c in cards)


def chip_power():
    """The long-term limit of the whole processor, raised to what its maker rates it for."""
    out = []
    for p in paths("/sys/class/powercap/intel-rapl*:0/constraint_0_power_limit_uw"):
        folder = os.path.dirname(p)
        try:
            if (read(folder + "/name").startswith("package")
                    and read(folder + "/constraint_0_name") == "long_term"):
                rated = int(read(folder + "/constraint_0_max_power_uw"))
                if rated > 0:
                    out += at_least(p, rated)()  # some firmware already allows more
        except (OSError, ValueError):
            pass
    return out


def asus_limits(*names):
    """ASUS gaming laptops: limits kept by the firmware, raised to the maximum ASUS allows."""
    def find():
        out = []
        for name in names:
            folder = "/sys/class/firmware-attributes/asus-armoury/attributes/" + name
            try:
                out += at_least(folder + "/current_value", int(read(folder + "/max_value")))()
            except (OSError, ValueError):
                pass
        return out
    return find


def arc_power():
    out = []
    for p in paths("/sys/class/drm/card[0-9]/device/hwmon/hwmon*/power1_max"):
        try:
            if read(p) != "0":  # 0 means there is no limit
                out += at_least(p, int(read(os.path.dirname(p) + "/power1_rated_max")))()
        except (OSError, ValueError):
            pass
    return out


def pci_sleep(graphics):
    """Power switches of the graphics cards, or of every other PCI device."""
    def find():
        out = []
        for p in paths("/sys/bus/pci/devices/*/power/control"):
            try:
                kind = read(p.replace("/power/control", "/class"))
            except OSError:
                kind = ""
            if kind.startswith("0x03") == graphics:
                out.append((p, "on"))
        return out
    return find


def is_laptop():
    try:
        return read("/sys/class/dmi/id/chassis_type") in ("8", "9", "10", "14", "31", "32")
    except OSError:
        return False


def nvidia_boost():
    return units("on", "nvidia-powerd.service")() if is_laptop() else []


def amd_pstate():
    path = CPU + "/amd_pstate/status"
    try:
        # From "disable" the driver may lack firmware support, so that needs the boot flag.
        return [(path, "active")] if read(path) in ("passive", "guided", "active") else []
    except OSError:
        return []


def amd_power_cap():
    out = []
    for p in paths("/sys/class/drm/card[0-9]*/device/hwmon/hwmon*/power1_cap"):
        try:
            limit = read(p + "_max")
            if read(p.split("/hwmon/")[0] + "/vendor") == AMD and int(limit) > 0:
                out.append((p, limit))
        except (OSError, ValueError):
            pass
    return out


@functools.cache
def nvidia_cards():
    """[(card number, top clock, top power limit)]. These never change, so ask only once: every
    question starts a slow program. Laptops answer [N/A] where the firmware owns a setting."""
    if not has_tool("nvidia-smi"):
        return []
    rows = tool("nvidia-smi", "--query-gpu=index,clocks.max.graphics,power.max_limit",
                "--format=csv,noheader,nounits")
    return [[c.strip() for c in row.split(",")] for row in rows.splitlines()]


def nvidia_clock():
    return [(f"nvidia:{gpu}:clock", mhz) for gpu, mhz, _ in nvidia_cards() if mhz.isdigit()]


def nvidia_persistence():
    return [(f"nvidia:{gpu}:persistence_mode", "Enabled") for gpu, *_ in nvidia_cards()]


def nvidia_power():
    return [(f"nvidia:{gpu}:power.limit", limit) for gpu, _, limit in nvidia_cards()
            if re.fullmatch(r"[\d.]+", limit)]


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

    # Before the governor: changing the driver resets it.
    Tweak("amd-pstate", "CPU", "AMD: CPU picks its own clocks",
          "Ryzen: switches the amd-pstate driver to active mode, so the processor reacts to load "
          "faster than the kernel can.", 1, amd_pstate),
    Tweak("amd-x3d", "CPU", "AMD: prefer 3D V-Cache cores",
          "Ryzen X3D chips with two core groups: programs go to the group with the large cache "
          "first. Best for most games. Programs that only need clock speed can get slower.", 2,
          each("/sys/bus/platform/drivers/amd_x3d_vcache/*/amd_x3d_mode", "cache")),
    Tweak("cpu-performance", "CPU", "Performance governor",
          "CPU governor, energy preference and firmware profile all set to performance.", 2,
          # Order matters: intel_pstate rejects some energy values until the governor is set.
          join(platform_profile("performance"),
               offered(CPU + "/cpufreq/policy*/scaling_governor",
                       "governor", "available_governors"),
               offered(CPU + "/cpufreq/policy*/energy_performance_preference",
                       "preference", "available_preferences"))),
    Tweak("cpu-boost", "CPU", "Turbo boost on",
          "Makes sure turbo clocks are allowed.", 1,
          join(each(CPU + "/intel_pstate/no_turbo", "0"), each(CPU + "/cpufreq/boost", "1"),
               each(CPU + "/cpufreq/policy*/boost", "1"))),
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
          "none for NVMe and virtual disks, mq-deadline for SATA SSDs, bfq for hard disks.", 1,
          disk_scheduler),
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

    Tweak("intel-gpu", "GPU", "Intel: full graphics speed range",
          "Integrated and Arc: removes any cap below the chip's top graphics clock or an Arc "
          "card's rated power, and leaves the power-saving profile.", 1,
          join(copy_from("/sys/class/drm/card[0-9]/gt_max_freq_mhz", "gt_RP0_freq_mhz"),
               copy_from("/sys/class/drm/card[0-9]/gt_boost_freq_mhz", "gt_RP0_freq_mhz"),
               menu("/sys/class/drm/card[0-9]/gt/gt*/slpc_power_profile", "base"),
               # 1 would let the clock drop below its efficient point.
               each("/sys/class/drm/card[0-9]/gt/gt*/slpc_ignore_eff_freq", "0"),
               copy_from("/sys/class/drm/card[0-9]/device/tile*/gt*/freq0/max_freq", "rp0_freq"),
               menu("/sys/class/drm/card[0-9]/device/tile*/gt*/freq0/power_profile", "base"),
               arc_power)),
    Tweak("chip-power", "GPU", "Integrated: full rated chip power",
          "The processor and its built-in graphics share one power limit, and laptop makers often "
          "set it low. Intel: raises the long-term limit to the chip's rating. ASUS gaming laptops, "
          "AMD too: raises the limits to the maximum ASUS allows. Hotter and louder; heat "
          "protection stays on.", 3,
          join(chip_power, asus_limits("ppt_pl1_spl", "ppt_pl2_sppt", "ppt_pl3_fppt"))),
    Tweak("amd-panel", "GPU", "AMD integrated: no screen power saving",
          "Laptops: stops the driver dimming the backlight and changing colours to save "
          "battery.", 2, each("/sys/class/drm/card*-eDP-*/amdgpu/panel_power_savings", "0")),
    Tweak("gpu-clock", "GPU", "Hold high GPU clocks",
          "AMD: high performance level. Intel: minimum clock = maximum. Works on cards and on "
          "integrated graphics, where it takes power away from the CPU. Hot.", 3,
          join(each("/sys/class/drm/card[0-9]/device/power_dpm_force_performance_level", "high"),
               copy_from("/sys/class/drm/card[0-9]/gt_min_freq_mhz", "gt_RP0_freq_mhz"),
               copy_from("/sys/class/drm/card[0-9]/device/tile*/gt*/freq0/min_freq", "rp0_freq"))),
    Tweak("amd-power", "GPU", "AMD: full power limit",
          "Raises a Radeon card's power limit to the maximum its firmware allows. Hotter and "
          "louder.", 3, amd_power_cap),
    Tweak("nvidia-persist", "GPU", "NVIDIA: driver stays loaded",
          "Programs that use the card start faster, such as AI models. Uses a little more power "
          "when idle.", 2, nvidia_persistence),
    Tweak("nvidia-power", "GPU", "NVIDIA at full power limit",
          "Raises the power limit to the maximum the card allows. Many laptops do not allow it. "
          "Hotter and louder.", 3, nvidia_power),
    Tweak("nvidia-clock", "GPU", "NVIDIA: hold maximum clock",
          "Locks the graphics clock to the card's maximum, on desktops and laptops. The card still "
          "slows down when it gets too hot or reaches its power limit. Hot, and a large battery "
          "cost.", 3, nvidia_clock),
    Tweak("nvidia-boost", "GPU", "NVIDIA laptops: Dynamic Boost",
          "Starts NVIDIA's own service, which moves power from the processor to the graphics card "
          "when a game needs it. RTX 30 series and newer.", 2, nvidia_boost),
    Tweak("nvidia-laptop", "GPU", "NVIDIA in ASUS laptops: full graphics power",
          "Raises the card's power, its Dynamic Boost share and its temperature target to the "
          "maximum ASUS allows. Hotter and louder.", 3,
          asus_limits("nv_tgp", "nv_dynamic_boost", "nv_temp_target")),
    Tweak("gpu-sleep", "GPU", "No graphics card sleep",
          "AMD, Intel and NVIDIA: a laptop's second graphics card never switches off, so games "
          "start without a wake-up delay. Large battery cost.", 3, pci_sleep(True)),
    Tweak("pcie", "GPU", "No PCIe link sleep",
          "Links to the GPU, SSD and network card stay at full power.", 2,
          menu("/sys/module/pcie_aspm/parameters/policy", "performance")),
    Tweak("pci-sleep", "GPU", "No PCI device sleep",
          "Runtime power management off for every PCI device except graphics cards, which have "
          "their own switch. Large battery cost.", 3, pci_sleep(False)),
    Tweak("audio-sleep", "GPU", "No audio chip sleep",
          "No pop or delay when sound starts.", 1,
          each("/sys/module/snd_hda_intel/parameters/power_save", "0")),

    Tweak("bbr", "Network", "BBR congestion control",
          "Better speed on lossy or busy links, but less between programs on this PC. The fq "
          "queue applies to interfaces brought up afterwards.", 1,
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
          "Removes ping spikes caused by Wi-Fi power saving. Uses more battery.", 2, wifi("off")),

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

    Tweak("bat-cpu", "Battery", "Processor saves energy",
          "Clocks rise later and fall sooner, and the firmware uses its low power profile. The PC feels "
          "slower under load.", 2,
          on_battery_pc(join(platform_profile("low-power", "quiet"), quiet_governor,
                             offered(CPU + "/cpufreq/policy*/energy_performance_preference",
                                     "preference", "available_preferences", "power")))),
    Tweak("bat-turbo", "Battery", "No turbo boost",
          "The processor never goes above its base clock. Cooler and quieter, but clearly slower in "
          "games and big programs.", 3,
          on_battery_pc(join(each(CPU + "/intel_pstate/no_turbo", "1"), each(CPU + "/cpufreq/boost", "0")))),
    Tweak("bat-gpu", "Battery", "Graphics save energy",
          "Intel: the graphics use their power-saving profile. AMD: the driver dims the backlight a little "
          "and corrects the colours, so they can look different.", 2,
          on_battery_pc(join(
              menu("/sys/class/drm/card[0-9]/gt/gt*/slpc_power_profile", "power_saving"),
              menu("/sys/class/drm/card[0-9]/device/tile*/gt*/freq0/power_profile", "power_saving"),
              each("/sys/class/drm/card*-eDP-*/amdgpu/panel_power_savings", "2")))),
    Tweak("bat-pci", "Battery", "Idle devices sleep",
          "Card readers, network cards and other built-in devices switch off while nothing uses them.", 2,
          on_battery_pc(pci_may_sleep)),
    Tweak("bat-usb", "Battery", "Idle USB devices sleep",
          "Not for mice, keyboards and sound devices, which would lag.", 2, on_battery_pc(usb_may_sleep)),
    Tweak("bat-pcie", "Battery", "PCIe links sleep",
          "Links to the SSD and other devices save power between uses. A few devices do not cope with it: "
          "turn it off if the PC freezes or a device disappears.", 3,
          on_battery_pc(menu("/sys/module/pcie_aspm/parameters/policy", "powersave"))),
    Tweak("bat-wifi", "Battery", "Wi-Fi sleeps between packets",
          "Can add short delays in online games and calls.", 2, on_battery_pc(wifi("on"))),
    Tweak("bat-audio", "Battery", "Sound chip sleeps",
          "It switches off after a second of silence. Some laptops make a soft click.", 1,
          on_battery_pc(each("/sys/module/snd_hda_intel/parameters/power_save", "1"))),
    Tweak("bat-disk", "Battery", "Write to disk less often",
          "Collects changes for 15 seconds instead of 5. If the power fails, those last seconds are "
          "lost.", 2, on_battery_pc(at_least(SYSCTL + "vm/dirty_writeback_centisecs", 1500))),
    Tweak("bat-charge", "Battery", "Stop charging at 80%",
          "The battery wears out more slowly over the years, but each charge lasts less long. Good for "
          "a laptop that is mostly plugged in.", 2, on_battery_pc(charge_limit)),

    Tweak("srv-memlock", "Server", "AI: models may stay in memory",
          "Lets programs lock any amount of memory, so options such as --mlock in llama.cpp work "
          "and a model is never swapped out. A program that locks too much can freeze the PC. "
          "Loads after a restart.", 2,
          own_files((("systemctl",), "/etc/systemd/system.conf.d/90-horn.conf"),
                    (None, "/etc/security/limits.d/90-horn.conf"))),
    Tweak("srv-udp", "Server", "Game servers: larger UDP buffers",
          "1 MB for programs that do not ask for a size. Fewer lost packets when many players are "
          "active. Restart the server program to use it.", 1,
          join(at_least(SYSCTL + "net/core/rmem_default", 1 << 20),
               at_least(SYSCTL + "net/core/wmem_default", 1 << 20),
               at_least(SYSCTL + "net/ipv4/udp_rmem_min", 16384),
               at_least(SYSCTL + "net/ipv4/udp_wmem_min", 16384))),
    Tweak("srv-connections", "Server", "Longer connection queues",
          "Bursts of players or API requests wait in line instead of being refused. Restart the "
          "server program to use it.", 1,
          join(at_least(SYSCTL + "net/core/somaxconn", 65535),
               at_least(SYSCTL + "net/ipv4/tcp_max_syn_backlog", 8192),
               at_least(SYSCTL + "net/netfilter/nf_conntrack_max", 262144))),
    Tweak("srv-files", "Server", "Higher file limits",
          "More watched files and more disk requests at once, for containers, databases and game "
          "panels.", 1,
          join(at_least(SYSCTL + "fs/inotify/max_user_watches", 1048576),
               at_least(SYSCTL + "fs/inotify/max_user_instances", 8192),
               at_least(SYSCTL + "fs/aio-max-nr", 1048576))),
    Tweak("srv-awake", "Server", "Never sleep",
          "Blocks suspend and hibernation, so the server stays reachable. A laptop also stays on "
          "with the lid closed: do not put it in a bag. The battery can run empty.", 2,
          own_files((("systemctl",), "/etc/systemd/sleep.conf.d/90-horn.conf"))),
]
BY_ID = {t.id: t for t in TWEAKS}
PROFILES = {"safe": 1, "gaming": 2, "extreme": 3, "server": None, "battery": None}  # highest level, or a list
# Longest time on one charge. Left out: what makes the PC much slower, may upset devices, or lowers the charge.
BATTERY = {"bat-cpu", "bat-gpu", "bat-pci", "bat-usb", "bat-wifi", "bat-audio", "bat-disk", "amd-pstate",
           "watchdog", "zswap", "ksm"}
# Battery tweaks and the speed tweaks that want the opposite. Only one side can be on.
RIVALS = {"bat-cpu": {"cpu-performance", "cpu-pin-clock"}, "bat-turbo": {"cpu-boost"},
          "bat-gpu": {"intel-gpu", "amd-panel", "gpu-clock"}, "bat-pci": {"pci-sleep", "gpu-sleep"},
          "bat-usb": {"usb-sleep"}, "bat-pcie": {"pcie"}, "bat-wifi": {"wifi-sleep"},
          "bat-audio": {"audio-sleep"}}
# Steady speed around the clock: nothing that runs hot, risks a crash or only helps games.
SERVER = {"amd-pstate", "cpu-performance", "cpu-boost", "split-lock", "best-cores", "io-boost",
          "hugepages", "swap", "mem-stalls", "writeback", "zswap", "max-maps", "io-scheduler",
          "read-ahead", "trim", "intel-gpu", "nvidia-persist", "bbr", "tcp", "net-buffers",
          "nic-eee", "wifi-sleep", "srv-memlock", "srv-udp", "srv-connections", "srv-files",
          "srv-awake"}


def rivals(ids):
    return {r for b, speed in RIVALS.items() for r in (speed if b in ids else {b} if speed & set(ids) else ())}


def belongs(tweak, name):
    if name in ("server", "battery"):
        return tweak.id in (SERVER if name == "server" else BATTERY)
    return tweak.group not in ("Server", "Battery") and tweak.level <= PROFILES[name]


def in_profile(tweak, name):
    """Whether a profile turns a tweak on here. Single switches can still turn on anything."""
    if name == "server":
        # A laptop that cannot sleep may overheat in a bag, so that needs a choice of its own.
        return belongs(tweak, name) and not (tweak.id == "srv-awake" and is_laptop())
    if tweak.id.startswith("nvidia-") and has_card(AMD):
        return False  # AMD first
    if tweak.id == "cpu-pin-clock" and only_integrated():
        return False  # the processor would take the power that its own graphics need
    return belongs(tweak, name)


# Horn only shows these. A mistake in bootloader config can stop a machine booting.
BOOT_FLAGS = [
    ("mitigations=off", "Turns off CPU vulnerability protections. The gain is large on older CPUs "
     "and small on new ones. DANGER: web pages and other programs may be able to read your "
     "passwords from memory."),
    ("amd_pstate=active", "AMD Zen 2 and newer only: the CPU picks its own clocks."),
    ("amdgpu.runpm=0", "AMD: the graphics card never switches itself off. No wake-up delay, but a "
     "large battery cost on laptops."),
    ("amdgpu.ppfeaturemask=0xffffffff", "AMD: unlocks clock and voltage controls for tools such as "
     "LACT and CoreCtrl. It does nothing alone, and wrong values there can crash the card."),
    ("amdgpu.dcdebugmask=0x10", "AMD integrated: no panel self-refresh. Try it if a laptop screen "
     "stutters or flickers. Uses more battery."),
    ("amdgpu.abmlevel=0", "AMD integrated: the driver never dims a laptop screen to save power."),
    ("amdgpu.sg_display=0", "AMD integrated: keeps the screen image in reserved video memory. Try it "
     "if the screen flickers or turns white."),
    ("amdgpu.aspm=0", "AMD: no link power saving inside the graphics driver. Uses more battery."),
    ("i915.enable_psr=0", "Intel integrated: no panel self-refresh. Try it if a laptop screen "
     "stutters or flickers. Uses more battery."),
    ("i915.enable_dc=0", "Intel: no display sleep states. Try it if the screen stutters after being "
     "idle. Uses more battery."),
    ("i915.enable_fbc=0", "Intel: no screen image compression. Try it if you see broken lines or "
     "flicker. Uses more battery."),
    ("i915.mitigations=off", "Intel: turns off the graphics driver's security protections. Mostly "
     "matters on older chips. DANGER: programs may be able to read each other's graphics data."),
    ("xe.enable_psr=0", "Intel with the newer xe driver: no panel self-refresh. Try it if a laptop "
     "screen stutters or flickers. Uses more battery."),
    ("nvidia.NVreg_DynamicPowerManagement=0x00", "NVIDIA laptops: the card never switches itself "
     "off. No wake-up delay, but a large battery cost."),
    ("nvidia.NVreg_EnableGpuFirmware=0", "NVIDIA: runs driver work on the processor instead of the "
     "card. Try it if the desktop stutters. It only works with the closed kernel module."),
    ("nvidia.NVreg_EnableResizableBar=1", "NVIDIA: the driver asks for access to all video memory at "
     "once. It needs Above 4G Decoding in the BIOS. Remove it if the PC does not start properly."),
    ("preempt=full", "Full preemption from the first second of boot."),
    ("nowatchdog", "Never starts the lockup watchdogs."),
    ("split_lock_detect=off", "No split-lock trap at all."),
    ("workqueue.power_efficient=0", "Kernel work stays on the core that queued it."),
    ("skew_tick=1", "Spreads timer ticks across cores to cut lock contention. Uses more power."),
    ("threadirqs", "Interrupt handlers become threads that the scheduler can prioritise."),
    ("audit=0", "Turns off the audit system. Security logging tools stop working."),
    ("init_on_alloc=0", "The kernel stops clearing memory before use. Faster, but it removes a "
     "protection against memory bugs."),
    ("nvme_core.default_ps_max_latency_us=0", "Keeps NVMe drives out of power saving from boot."),
    ("usbcore.autosuspend=-1", "Keeps every USB device awake from boot."),
]


def boot_flags():
    """The flags for this machine: graphics driver flags only show when that driver is loaded."""
    def fits(flag):
        driver = flag.split(".")[0]
        return (driver not in ("amdgpu", "i915", "xe", "nvidia")
                or os.path.exists(f"{ROOT}/sys/module/{driver}"))
    out = [(flag, info) for flag, info in BOOT_FLAGS if fits(flag)]
    if any(c.vendor == AMD and c.integrated for c in graphics_cards()):
        total = re.search(r"MemTotal:\s+(\d+)", Path(ROOT + "/proc/meminfo").read_text())
        pages = int(total[1]) * 3 // 4 // (os.sysconf("SC_PAGE_SIZE") // 1024)
        out.append((f"ttm.pages_limit={pages}", "AMD integrated: graphics may use up to 75% of this "
                    "PC's memory, so larger AI models fit. The usual limit is about half. Other "
                    "programs can run out of memory while a model is loaded."))
    return out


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
        kept = {i: {p: v for p, v in old.items()
                    if CHARGE in p or not p.startswith(FORGOTTEN_AT_REBOOT)}
                for i, old in state["saved"].items()}
        state["saved"] = {i: old for i, old in kept.items() if old}
        state.update(auto=[], paused=[], tuned={})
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


def read_all(names):
    out = {}
    for path in names:
        try:
            out[path] = read(path)
        except (OSError, subprocess.SubprocessError):
            pass
    return out


def revert(state, tweak_id, respect=False):
    """respect: a setting that no longer has Horn's value was changed by another program, such as TLP when the
    charger went out during a game. Its value is newer than the saved one, so it stays."""
    errors = []
    left = {}
    tuned = state.get("tuned", {}).pop(tweak_id, {}) if respect else {}
    for path, value in state["saved"].get(tweak_id, {}).items():
        if path in PAIRED and value == "0":
            continue
        try:
            now = read(path)
            if not same(now, value) and (path in PAIRED or same(now, tuned.get(path, now))):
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


def effective(state):
    """What should be on now: the user's choice, then what horn-auto.service adds for the power source
    and for a game. A later one wins over its rivals in an earlier one, which only pause."""
    out = set(state["wanted"])
    for layer in state.get("auto", []):
        out = out - rivals(layer) | set(layer)
    return out


def change(on=(), off=(), scope="system", auto=None):
    """Turn tweaks on and off. off=None means everything that is not in on. auto replaces what the
    service adds and leaves the user's choice alone."""
    folder = Path(ROOT + STATE[scope]).parent
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load(scope)
        on = [t.id for t in TWEAKS if t.id in on and t.scope == scope]
        on = [i for i in on if i not in rivals([i for i in on if i in RIVALS])]  # battery wins
        if off is None:
            off = {*state["saved"], *state["wanted"]} - set(on)
        off = {*off, *rivals(on)}
        before = effective(state)
        wanted = {*state["wanted"], *on} - set(off)
        state["wanted"] = [t.id for t in TWEAKS if t.id in wanted]
        if auto is not None:
            state["auto"] = auto
        after = effective(state)
        gone = (before | off if auto is None else set(state["saved"])) - after
        # A tweak that went off at a restart is not paused, so it does not come back by itself either.
        was_paused = set(state.get("paused", []))
        state["paused"] = sorted((was_paused | {*on} | set(state["saved"]) & before) & wanted - after)
        problems = {i: revert(state, i, auto is not None and i not in wanted) for i in list(state["saved"]) if i in gone}
        store(state)
        by_itself = was_paused.union(*state.get("auto", [])) - set(state["saved"])
        todo = [t.id for t in TWEAKS if t.id in after and (t.id in on or t.id in by_itself)]
        for i in todo:
            problems[i] = apply(state, BY_ID[i])
        # Read again at the end: writing one setting can change another, for example governor and energy preference.
        state["tuned"] = {**{i: v for i, v in state.get("tuned", {}).items() if i in after},
                          **{i: read_all(state["saved"].get(i, {})) for i in todo}}
        new = {i: e for i, e in problems.items() if e}
        old = {i: e for i, e in state.get("problems", {}).items() if i in after and i not in problems}
        state["problems"] = {**old, **new}  # for the bug report
        store(state)
        return new


# ---------- switching by itself: horn-auto.service ----------

def layer(profile):
    """The part of a profile that can go on and off at any moment. Services, files and the charge limit
    stay as the user chose them."""
    def quick(tweak):
        found = targets(tweak) if tweak.scope == "system" and in_profile(tweak, profile) else []
        return found and all(p.startswith(FORGOTTEN_AT_REBOOT) and CHARGE not in p for p, _ in found)
    return [t.id for t in TWEAKS if quick(t)] if profile else []


def plugged_in():
    if not paths("/sys/class/power_supply/BAT*"):
        return True  # a desktop PC. Its USB-C ports are listed as chargers that are out
    supplies = []
    for p in paths("/sys/class/power_supply/*/type"):
        base = os.path.dirname(p)
        try:
            if read(base + "/scope") == "Device":
                continue  # the battery of a mouse or headset
        except OSError:
            pass
        supplies.append((read(p), base))
    # Some laptops show a USB-C charger only at the port. A port that feeds a phone counts as off there.
    chargers = [read(base + "/online") for k, base in supplies if k in ("Mains", "USB")]
    if chargers:
        return any(v != "0" for v in chargers)
    return not any(k == "Battery" and read(base + "/status") == "Discharging" for k, base in supplies)


def is_active(unit):
    return has_tool("systemctl") and subprocess.run(
        ["systemctl", "is-active", "--quiet", unit], capture_output=True, env=ENV).returncode == 0


def power_manager():
    """A program that changes the same settings when the charger goes in or out. Horn would then save that
    program's battery values as "original" and put them back at the wrong moment."""
    # TLP also works without its service, through a udev rule.
    if has_tool("tlp"):
        files = [*paths("/etc/tlp.d/*.conf"), "/etc/tlp.conf"]  # the last one wins
        text = "\n".join(Path(ROOT + f).read_text(errors="replace") for f in files if os.path.exists(ROOT + f))
        if (re.findall(r"(?m)^\s*TLP_ENABLE=[\"']?(\d)", text) or ["1"])[-1] != "0":
            return "TLP"
    for unit, name in (("tuned.service", "TuneD"), ("auto-cpufreq.service", "auto-cpufreq"),
                       ("com.system76.PowerDaemon.service", "System76 Power")):
        if is_active(unit):
            return name
    return None


# power-profiles-daemon and the desktop switch these. Horn leaves them alone when the charger goes in or out.
DESKTOP_POWER = {"cpu-performance", "cpu-pin-clock", "bat-cpu", "cpu-boost", "bat-turbo", "bat-gpu", "amd-panel"}


def power_layer(profile):
    if not profile or power_manager():
        return []
    skip = DESKTOP_POWER if is_active("power-profiles-daemon.service") else ()
    return [i for i in layer(profile) if i not in skip]


def load_auto():
    """{"battery", "plugged", "game": profile or None, "uid": whose games count}"""
    try:
        data = json.loads(Path(ROOT + AUTO).read_text())
    except (FileNotFoundError, ValueError):
        data = {}
    return {k: data.get(k) for k in ("battery", "plugged", "game", "uid")}


def set_auto(battery, plugged, game):
    """Root only. Saves the choice and starts or stops the service."""
    if not any((battery, plugged, game)):
        if os.path.exists(ROOT + AUTO):
            tool("systemctl", "disable", "--now", AUTO_UNIT)
            os.unlink(ROOT + AUTO)
        return change(auto=[]) if load().get("auto") else {}
    if not can_persist(AUTO_UNIT) or not has_tool("systemctl"):
        raise ValueError("This needs systemd and an installed Horn package.")
    if (battery or plugged) and (name := power_manager()):
        how = "Remove it or put TLP_ENABLE=0 in /etc/tlp.conf" if name == "TLP" else f"Turn {name} off"
        raise ValueError(f"{name} already switches settings when you plug in or unplug. Both together would "
                         f"undo each other. {how} first, or only use the setting for games.")
    uid = int(os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID") or 0)
    if game and not uid:
        raise ValueError("Run this with sudo from your own account, so Horn knows whose games count.")
    file = Path(ROOT + AUTO)
    file.parent.mkdir(parents=True, exist_ok=True)
    replace_file(file, json.dumps({"battery": battery, "plugged": plugged, "game": game, "uid": uid}))
    tool("systemctl", "enable", AUTO_UNIT)
    tool("systemctl", "restart", AUTO_UNIT)
    return {}


def watch():
    """The service. Horn's own user can only say "a game runs", by keeping a connection open. Which tweaks
    that turns on was decided by root in AUTO, and nothing that arrives here is read as a command."""
    config = load_auto()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # so the finally block runs
    events = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, 15)  # NETLINK_KOBJECT_UEVENT
    events.bind((0, 1))
    door = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    Path(SOCKET).unlink(missing_ok=True)
    door.bind(SOCKET)
    os.chmod(SOCKET, 0o666)  # who may stay is checked below
    door.listen()
    games, waiting, now = [], [], None
    try:
        while True:
            state = plugged_in(), bool(games)
            if now and state[0] != now[0]:
                time.sleep(1)  # a loose plug or a dock switches more than once
                state = plugged_in(), bool(games)
            if state != now:
                now = state
                power = power_layer(config["plugged" if now[0] else "battery"])
                problems = change(auto=[power, layer(config["game"]) if games else []])
                print("plugged in," if now[0] else "on battery,", "game running" if games else "no game", flush=True)
                for i, errors in problems.items():
                    print(f"{i}: {errors[0]}", flush=True)
            for game in waiting:
                try:
                    game.send(b"1", socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL)  # ready: the game may start
                except OSError:
                    pass
            waiting = []
            # The minute is for power changes during sleep, which can go by without an event.
            ready = select.select([events, door, *games], [], [], 60)[0]
            for s in ready:
                if s is events:
                    try:
                        s.recv(65536)
                    except OSError:
                        pass  # too many at once: the state is read again anyway
                elif s is door:
                    game = s.accept()[0]
                    uid = struct.unpack("3i", game.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
                    if config["game"] and uid == config["uid"] and len(games) < 50:
                        games.append(game)
                        waiting.append(game)
                    else:
                        game.close()
                else:
                    games.remove(s)  # the game ended. Nobody has a reason to send anything
                    s.close()
    finally:
        change(auto=[])


def tell_service():
    """Says that a game runs, for as long as the result stays open. Waits until the tweaks are on."""
    try:
        line = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        line.settimeout(10)
        line.connect(ROOT + SOCKET)
        line.recv(1)
        return line
    except OSError:
        return None  # not set up, or too slow: the game starts anyway


# ---------- extras ----------

def can_persist(unit=UNIT):
    return any(os.path.exists(f"{d}/{unit}") for d in UNIT_DIRS)


def self_command():
    """How to start Horn again. Root cannot see inside a user's mounted AppImage, so use the file."""
    here = os.path.dirname(os.path.realpath(__file__))
    mount = os.environ.get("APPDIR")
    # A program started from another AppImage inherits that one's variables.
    if os.environ.get("APPIMAGE") and mount and Path(here).is_relative_to(os.path.realpath(mount)):
        return [os.environ["APPIMAGE"]]
    if BUNDLE:
        return [BUNDLE + "/horn"]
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


def pick_card(cards, any_card=False):
    """The card a game should move to, or None to leave the choice to the system."""
    if len(cards) < 2:
        return None
    if cards[0].vendor == AMD and not any_card:
        return cards[0]
    # Laptops start games on the slow graphics inside the processor unless told otherwise.
    real = [c for c in cards if not c.integrated and not (any_card and c.vendor == AMD)]
    return real[0] if real and len(real) < len(cards) else None


def card_env(user_env, any_card=False):
    """Variables for the card a game runs on. An AMD card always wins over other brands."""
    cards = graphics_cards()
    env = {}
    if has_card(AMD):
        env["AMD_VULKAN_ICD"] = "RADV"  # Mesa's driver, where AMD's own is installed as well
    if has_card(NVIDIA) and (any_card or not has_card(AMD)):
        env.update({"__GL_MaxFramesAllowed": "1",  # do not queue finished frames
                    "__GL_SHADER_DISK_CACHE_SKIP_CLEANUP": "1"})
    # Tools such as prime-run set these: then the user already chose a card.
    chosen = {"DRI_PRIME", "MESA_VK_DEVICE_SELECT", "__NV_PRIME_RENDER_OFFLOAD"} & set(user_env)
    card = None if chosen else pick_card(cards, any_card)
    if not card:
        return env
    if card.vendor == NVIDIA and os.path.exists(ROOT + "/sys/module/nvidia"):
        env.update({"__NV_PRIME_RENDER_OFFLOAD": "1", "__GLX_VENDOR_LIBRARY_NAME": "nvidia",
                    "__VK_LAYER_NV_optimus": "NVIDIA_only"})
        return env
    env.update({
        "DRI_PRIME": "pci-" + re.sub(r"[:.]", "_", card.address),
        "MESA_VK_DEVICE_SELECT": f"{card.vendor[2:]}:{card.device[2:]}",
        # Show Vulkan games only this card. Many pick "the discrete one" by themselves.
        "MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE": "1",
    })
    if has_card(NVIDIA):
        env["__GLX_VENDOR_LIBRARY_NAME"] = "mesa"
    return env


def game_env(user_env, no_vsync=False, any_card=False):
    env = {"MESA_SHADER_CACHE_MAX_SIZE": "12G", "mesa_glthread": "true",
           **card_env(user_env, any_card)}
    if no_vsync:
        env.update(vblank_mode="0", __GL_SYNC_TO_VBLANK="0", MESA_VK_WSI_PRESENT_MODE="immediate")
    return env


def run_game(cmd, no_vsync=False, pin=False, pause=(), any_card=False, log_fps=False):
    """Run cmd with priority over other programs. Needs no root and ends with the game."""
    env = {**game_env(os.environ, no_vsync, any_card), **os.environ}  # what the user set wins
    if "HORN_PRELOAD" in env:  # packaging/launcher.sh kept it away from Horn itself
        env["LD_PRELOAD"] = env.pop("HORN_PRELOAD")
    for name in ("APPIMAGE", "APPDIR", "ARGV0", "OWD"):
        env.pop(name, None)  # these describe Horn, not the game
    if log_fps and has_tool("mangohud"):
        fps_folder().mkdir(parents=True, exist_ok=True)
        env.setdefault("MANGOHUD_CONFIG", f"read_cfg,output_folder={fps_folder()}")
        cmd = ["mangohud", *cmd]
    elif log_fps:
        print("horn: MangoHud is not installed, so there is no FPS log", file=sys.stderr)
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
    line = tell_service()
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
        if line:
            line.close()
        for pid in paused:
            try:
                os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass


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
        text = re.sub(r"(?m)^\[Desktop Entry\][ \t\r]*$", "[Desktop Entry]\nHidden=true", text, count=1)
    replace_file(file, text)


def persistent():
    if not has_tool("systemctl"):
        return False
    return subprocess.run(["systemctl", "is-enabled", "--quiet", UNIT],
                          capture_output=True, env=ENV).returncode == 0


def measure(samples=2000):
    """How late a 1 ms sleep wakes up, in µs: (median, 99th percentile, worst)."""
    late = []
    for _ in range(samples):
        start = time.perf_counter_ns()
        time.sleep(0.001)
        late.append((time.perf_counter_ns() - start - 1_000_000) / 1000)
    late.sort()
    return late[samples // 2], late[samples * 99 // 100], late[-1]


SPEEDS = {"wake": ("A waiting program wakes up", "µs"),
          "busy": ("The same while every core is busy", "µs"),
          "burst": ("A short job right after a pause", "ms"),
          "memory": ("A program gets 128 MB of memory", "ms")}


WORK = bytes(range(256)) * 4096


def measure_burst(samples=40):
    """A processor that was resting needs time to reach its full speed. In ms."""
    took = []
    for _ in range(samples):
        time.sleep(0.015)
        start = time.perf_counter_ns()
        for _ in range(8):
            zlib.crc32(WORK)  # the compiler would remove a calculation with no result
        took.append((time.perf_counter_ns() - start) / 1e6)
    return statistics.median(took)


def measure_memory(samples=5, size=128 << 20):
    took = []
    for _ in range(samples):
        area = mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
        view = ctypes.c_char.from_buffer(area)
        start = time.perf_counter_ns()
        ctypes.memset(ctypes.addressof(view), 1, size)
        took.append((time.perf_counter_ns() - start) / 1e6)
        del view
        area.close()
    return statistics.median(took)


def measure_busy():
    parent, workers = os.getpid(), []
    try:
        for _ in range(os.cpu_count()):
            pid = os.fork()
            if not pid:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                while os.getppid() == parent:  # never outlive Horn
                    zlib.crc32(WORK)
                os._exit(0)
            workers.append(pid)
        time.sleep(0.2)
        return measure(700)[0]
    finally:
        for pid in workers:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


def measure_all():
    """One value for each of SPEEDS. Lower is better."""
    return {"wake": measure(700)[0], "busy": measure_busy(), "burst": measure_burst(),
            "memory": measure_memory()}


def compare(cycles=7):
    """Switch the tweaks that are on off and on again, and measure both sides several times. Taking
    turns keeps heat and background work from looking like a difference. Services and files stay as
    they are, and the user's choice is never touched, so even a crash here loses nothing."""
    with open(Path(ROOT + STATE["system"]).parent / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load()
        ids = [t.id for t in TWEAKS if state["saved"].get(t.id)
               and all(p.startswith(("/proc/", "/sys/")) and CHARGE not in p for p in state["saved"][t.id])]
        if not ids:
            raise ValueError("Turn on some tweaks first.")
        out = {"date": time.strftime("%Y-%m-%d %H:%M"), "tweaks": len(ids),
               "off": {k: [] for k in SPEEDS}, "on": {k: [] for k in SPEEDS}}
        try:
            measure_all()  # warm up
            for n in range(cycles):
                for side in ("off", "on") if n % 2 else ("on", "off"):
                    for i in ids:
                        apply(state, BY_ID[i]) if side == "on" else revert(state, i)
                    time.sleep(0.3)
                    for key, value in measure_all().items():
                        out[side][key].append(value)
        finally:
            problems = {i: apply(state, BY_ID[i]) for i in ids}
        out["problems"] = [f"{i}: {e[0]}" for i, e in problems.items() if e]
        return out


NOISE = 10  # %. With nothing changed, the test showed up to 8 % on a laptop in use.


def difference(off, on):
    """How much less time the tweaks need, in %. The best run of each side, because background work
    only ever adds time."""
    return 100 * (1 - min(on) / min(off))


def difference_text(percent):
    number = f"{abs(percent):.{0 if abs(percent) >= 10 else 1}f}"
    return "same" if number == "0.0" else f"{number}% {'faster' if percent > 0 else 'slower'}"


def measurements_file():
    return Path(ROOT + STATE["user"]).with_name("comparison.json")


def load_comparison():
    try:
        return json.loads(measurements_file().read_text())
    except (FileNotFoundError, ValueError):
        return None


def save_comparison(data):
    file = measurements_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    replace_file(file, json.dumps(data, indent=1))


# ---------- FPS from MangoHud logs ----------

def fps_folder():
    return Path(ROOT + STATE["user"]).with_name("fps")


@functools.lru_cache(maxsize=32)
def frame_times(file, changed):
    """How long each frame took, in ms. Kept, because a long recording has many and is asked for often."""
    times, column = [], None
    for line in Path(file).read_text(errors="replace").splitlines():
        cells = line.split(",")
        if column is None:
            column = cells.index("fps") if "fps" in cells and "frametime" in cells else None
            continue
        try:
            fps = float(cells[column])
        except (ValueError, IndexError):
            continue  # the last line can be cut off
        if 0 < fps < float("inf"):
            times.append(1000 / fps)
    if column is None:
        raise ValueError(f"{Path(file).name} is not a MangoHud log.")
    return times


def read_fps(files):
    """{"average", "low" (1% low), "seconds"} over all these MangoHud logs."""
    times = [t for f in files for t in frame_times(f, os.stat(f).st_mtime_ns)]
    if len(times) < 100:
        raise ValueError("The log is too short. Record at least 30 seconds.")
    times.sort()
    return {"average": 1000 * len(times) / sum(times), "low": 1000 / times[len(times) * 99 // 100],
            "seconds": sum(times) / 1000}


FPS_NOISE = 3  # %. Even careful runs of the same scene differ this much without any change.


def compare_fps(off, on):
    """[(name, fps off, fps on, difference in %)]"""
    a, b = read_fps(off), read_fps(on)
    return [(name, a[k], b[k], 100 * (b[k] / a[k] - 1)) for k, name in (("average", "Average FPS"), ("low", "1% low"))]


def fps_warnings(off, on):
    out = []
    games = {re.sub(r"_\d{4}-\d\d-\d\d_.*", "", Path(f).name) for f in (*off, *on)}
    if len(games) > 1:
        out.append("These logs are from different programs: " + ", ".join(sorted(games)))
    if min(read_fps(off)["seconds"], read_fps(on)["seconds"]) < 30:
        out.append("Less than 30 seconds were recorded, so chance plays a large part.")
    a, b = ([read_fps([f])["average"] for f in side] for side in (off, on))
    if min(len(a), len(b)) < 2:
        out.append("One recording proves little: the same settings can differ a lot from run to run. Record both sides "
                   "2 or 3 times, taking turns, and choose all files of a side together.")
    elif max(min(a), min(b)) <= min(max(a), max(b)):
        out.append("Recordings with the same settings differ as much as the two sides do, so this can be chance.")
    return out


# ---------- sharing: settings and bug reports ----------

def export_settings():
    auto = load_auto()
    return json.dumps({"horn": VERSION, "tweaks": [*load()["wanted"], *load("user")["wanted"]],
                       "auto": {k: auto[k] for k in ("battery", "plugged", "game")}}, indent=1) + "\n"


def import_settings(text):
    """(tweak ids, {"battery", "plugged", "game"}, unknown names). Only names that Horn knows get through."""
    try:
        data = json.loads(text)
        ids, auto = data["tweaks"], data.get("auto") or {}
        names = [*ids, *(auto[k] for k in ("battery", "plugged", "game") if auto.get(k) is not None)]
        if not isinstance(ids, list) or not all(isinstance(n, str) for n in names):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError("This is not a file that Horn exported.") from None
    known = {k: auto.get(k) if auto.get(k) in PROFILES else None for k in ("battery", "plugged", "game")}
    return ([i for i in ids if i in BY_ID], known,
            [n for n in names if n not in BY_ID and n not in PROFILES])


def status_of(tweak, states):
    state = states[tweak.scope]
    if tweak.id in state["saved"]:
        return "overridden" if drifted(tweak) else "on"
    if tweak.id in state.get("paused", []):
        return "paused"
    return "already set" if is_live(tweak) else "off" if targets(tweak) else "unsupported"


def report():
    """For a bug report: the machine and Horn's state, without names, addresses or serial numbers."""
    def first(file, pattern):
        try:
            m = re.search(pattern, Path(ROOT + file).read_text(errors="replace"), re.M)
        except OSError:
            m = None
        return m[1].strip().strip('"') if m else "unknown"
    states = {s: load(s) for s in STATE}
    auto = load_auto()
    cards = []
    for c in graphics_cards():
        driver = os.path.basename(os.path.realpath(f"{ROOT}/sys/bus/pci/devices/{c.address}/driver"))
        cards.append(f"{c.vendor[2:]}:{c.device[2:]} ({driver}{', integrated' if c.integrated else ''})")
    managers = [n for n in (power_manager(), "power-profiles-daemon" if is_active("power-profiles-daemon.service")
                            else None) if n]
    kind = "AppImage" if len(self_command()) == 1 and self_command()[0] == os.environ.get("APPIMAGE") \
        else "standalone" if BUNDLE else "source"
    memory = first("/proc/meminfo", r"^MemTotal:\s+(\d+)")
    lines = [
        f"Horn: {VERSION} ({kind})",
        "System: " + first("/etc/os-release", r"^PRETTY_NAME=(.+)$"),
        f"Kernel: {os.uname().release} {os.uname().machine}",
        f"Desktop: {os.environ.get('XDG_CURRENT_DESKTOP', 'unknown')}, {os.environ.get('XDG_SESSION_TYPE', 'unknown')}",
        "Processor: " + first("/proc/cpuinfo", r"^model name\s*:\s*(.+)$"),
        "Graphics: " + (", ".join(cards) or "none found"),
        f"Memory: {round(int(memory) / (1 << 20)) if memory.isdigit() else memory} GB",
        f"Laptop: {'yes' if is_laptop() else 'no'}, {'plugged in' if plugged_in() else 'on battery'}",
        "Other power tools: " + (", ".join(managers) or "none"),
        "Keep after reboot: " + ("on" if persistent() else "off"),
        "Automatic: " + (", ".join(f"{k} {auto[k]}" for k in ("battery", "plugged", "game") if auto[k]) or "off"),
        "", "Tweaks:"]
    shown = [(t.id, status_of(t, states)) for t in TWEAKS]
    lines += [f"  {i}: {s}" for i, s in shown if s in ("on", "overridden", "paused")] or ["  none on"]
    problems = [f"  {i}: {e[0]}" for s in states.values() for i, e in s.get("problems", {}).items()]
    lines += ["", "Problems at the last change:", *(problems or ["  none"])]
    text = "\n".join(lines)
    text = text.replace(os.path.expanduser("~"), "~")
    text = re.sub(r"enx[0-9a-f]{12}|([0-9a-f]{2}:){5}[0-9a-f]{2}", "[address]", text, flags=re.I)
    return re.sub(rf"\b{re.escape(os.uname().nodename)}\b", "[name]", text) if os.uname().nodename else text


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
    p = sub.add_parser("on", help="turn on tweaks or a profile (safe, gaming, extreme, server, battery)")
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
    p.add_argument("--log-fps", action="store_true", help="let MangoHud record FPS: left Shift+F2 starts and stops")
    p.add_argument("--any-card", action="store_true",
                   help="prefer another graphics card over the AMD one")
    p.add_argument("--pause", action="append", default=[], metavar="PROCESS",
                   help="freeze this program of yours until the game ends (repeatable)")
    p.add_argument("game", nargs=argparse.REMAINDER, metavar="-- COMMAND")
    sub.add_parser("measure", help="measure wake-up latency")
    p = sub.add_parser("compare", help="measure the speed with your tweaks off and on")
    p.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    p = sub.add_parser("fps", help="compare MangoHud recordings: horn fps --off A.csv B.csv --on C.csv D.csv")
    p.add_argument("--off", nargs="+", required=True, metavar="FILE", help="with your tweaks off")
    p.add_argument("--on", nargs="+", required=True, metavar="FILE", help="with your tweaks on")
    p = sub.add_parser("auto", help="switch profiles by itself; with no options it shows the current choice")
    for option, text in (("--battery", "on battery"), ("--plugged", "while plugged in"), ("--game", "while a game runs")):
        p.add_argument(option, choices=[*PROFILES, "none"], help=f"profile {text}")
    sub.add_parser("export", help="print your settings: horn export > horn.json")
    p = sub.add_parser("import", help="use exactly the settings from such a file")
    p.add_argument("file")
    sub.add_parser("report", help="print what a bug report needs, without personal data")
    sub.add_parser("boot", help=argparse.SUPPRESS)
    sub.add_parser("watch", help=argparse.SUPPRESS)
    if BUNDLE:  # or task managers would show the name of the bundled loader
        Path("/proc/self/comm").write_text("horn")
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
            ids += [t.id for t in TWEAKS if (belongs(t, name) if args.cmd == "off"
                                             else in_profile(t, name) and targets(t))]
        elif name in BY_ID:
            ids.append(name)
        else:
            ap.error(f"unknown tweak or profile: {name}")

    if args.cmd == "run":
        sys.exit(run_game(args.game, args.no_vsync, args.pin, args.pause, args.any_card, args.log_fps))
    if args.cmd == "measure":
        print("Late by: median %.0f µs, p99 %.0f µs, worst %.0f µs" % measure())
        return
    if args.cmd == "list":
        states = {s: load(s) for s in STATE}
        for t in TWEAKS:
            print(f"{t.id:16} {status_of(t, states):12} {list(PROFILES)[t.level - 1]:8} {t.title}")
        return
    if args.cmd == "report":
        print(report())
        return
    if args.cmd == "export":
        print(export_settings(), end="")
        return
    if args.cmd == "fps":
        try:
            rows = compare_fps(args.off, args.on)
        except (OSError, ValueError) as e:
            sys.exit(str(e))
        for name, off, on, percent in rows:
            print(f"{name:12} {off:7.1f} -> {on:7.1f}  {percent:+.1f}%")
        print(*fps_warnings(args.off, args.on), f"Differences under {FPS_NOISE}% can be chance.", sep="\n")
        return
    if args.cmd == "auto" and not (args.battery or args.plugged or args.game):
        auto = load_auto()
        print(*(f"{k}: {auto[k] or 'none'}" for k in ("battery", "plugged", "game")), sep="\n")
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
    if not root and args.cmd in ("persist", "boot", "compare", "auto", "watch"):
        sys.exit("This command changes the system. Run it with sudo.")
    if args.cmd == "persist":
        if not can_persist():
            sys.exit("Install Horn first: the boot service is missing.")
        if not has_tool("systemctl"):
            sys.exit("This needs systemd.")
        verb = "enable" if args.state == "on" else "disable"
        sys.exit(subprocess.run(["systemctl", verb, UNIT]).returncode)

    if args.cmd == "watch":
        return watch()

    auto = None
    if args.cmd == "auto":
        auto = {k: None if getattr(args, k) == "none" else getattr(args, k) or load_auto()[k]
                for k in ("battery", "plugged", "game")}
    if args.cmd == "import":
        try:
            ids, auto, unknown = import_settings(Path(args.file).read_text(errors="replace"))
        except (OSError, ValueError) as e:
            sys.exit(str(e))
        if unknown:
            print("Not known to this version: " + " ".join(unknown), file=sys.stderr)

    if args.cmd == "compare":
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # so the tweaks go back on
        try:
            data = compare()
        except FileNotFoundError:  # nothing was ever turned on
            sys.exit("Turn on some tweaks first.")
        except (OSError, ValueError) as e:
            sys.exit(str(e))
        if args.json:
            print(json.dumps(data))
            return
        for key, (title, unit) in SPEEDS.items():
            off, on = data["off"][key], data["on"][key]
            print("%-36s %8.2f -> %8.2f %s  %s" % (
                title, min(off), min(on), unit, difference_text(difference(off, on))))
        print(f"Differences under {NOISE}% can be chance.")
        print(*data["problems"], sep="\n", end="")
        return

    other = [i for i in ids if BY_ID[i].scope != scope]
    if other:
        print(("Desktop tweaks, run again without sudo: " if root
               else "System tweaks, run again with sudo: ") + " ".join(other), file=sys.stderr)
        if len(other) == len(ids) and args.cmd != "import":  # it also turns the rest off
            sys.exit(1)
    if args.cmd == "reset" and root:
        auto = dict.fromkeys(("battery", "plugged", "game"))
    problems = {}
    if auto and root:  # before the tweaks, so the service does not switch at the same time
        try:
            problems = set_auto(**auto)
        except (OSError, ValueError) as e:
            if args.cmd == "auto":
                sys.exit(str(e))
            problems = {"automatic": [str(e)]}
    if args.cmd == "auto":
        pass
    elif args.cmd == "on":
        before = set(load(scope)["wanted"])
        problems = change(ids, scope=scope)
        if gone := before - set(load(scope)["wanted"]):
            print("Turned off, because they do the opposite: " + " ".join(sorted(gone)))
        if paused := set(ids) & set(load(scope).get("paused", [])):
            print("Paused for now, because Horn switched to another profile by itself: " + " ".join(sorted(paused)))
    elif args.cmd == "off":
        problems = change(off=ids, scope=scope)
        if still := set(ids) & effective(load(scope)):
            print("Still on, because Horn switches these by itself (see horn auto): " + " ".join(sorted(still)))
    elif args.cmd == "boot":
        problems = change(load()["wanted"])
    else:
        problems.update(change(ids, None, scope))  # "reset" keeps no ids
        if args.cmd == "reset" and not root:
            import horn_launchers
            problems.update(horn_launchers.remove_all())
    for i, errors in problems.items():
        # One line per tweak: a per-core failure repeats 16 times or more.
        more = f" (+{len(errors) - 1} more)" if len(errors) > 1 else ""
        print(f"{i}: {errors[0]}{more}", file=sys.stderr)
    print("Done." if not problems else f"Finished with problems in {len(problems)} tweak(s).")
    sys.exit(2 if problems else 0)


if __name__ == "__main__":
    main()
