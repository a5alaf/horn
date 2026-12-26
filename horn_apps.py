"""The Install apps page: which package manager this system has, and the commands to install with.
Horn never installs by itself. A terminal opens, and the package manager asks there."""
import functools
import glob
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field

import horn

FLATHUB = "https://dl.flathub.org/repo/flathub.flatpakrepo"
# Never starts with "-", which would be an option, or ends with it: "apt install vlc-" removes VLC.
PACKAGE = r"[A-Za-z0-9]([A-Za-z0-9@._+:-]*[A-Za-z0-9+])?"


@dataclass(frozen=True)
class App:
    title: str
    info: str
    names: dict = field(hash=False)  # {source: package}; "*" is every other package manager


APPS = {
    "Video, sound and pictures": [
        App("VLC", "Plays almost any video or sound file",
            {"*": "vlc", "flatpak": "org.videolan.VLC"}),
        App("OBS Studio", "Records and streams your screen",
            {"*": "obs-studio", "zypper": None, "flatpak": "com.obsproject.Studio"}),
        App("Kdenlive", "Video editor", {"*": "kdenlive", "flatpak": "org.kde.kdenlive"}),
        App("Audacity", "Sound recorder and editor",
            {"*": "audacity", "flatpak": "org.audacityteam.Audacity"}),
        App("GIMP", "Picture editor", {"*": "gimp", "flatpak": "org.gimp.GIMP"}),
        App("Blender", "3D models and animation",
            {"*": "blender", "flatpak": "org.blender.Blender"}),
        App("ArtCraft", "Makes images and videos with AI. Builds for a while on first install",
            {"aur": "artcraft"}),
    ],
    "Games": [
        App("Steam", "Game store and launcher",
            {"pacman": "steam", "zypper": "steam", "flatpak": "com.valvesoftware.Steam"}),
        App("Lutris", "Runs games from many stores",
            {"*": "lutris", "flatpak": "net.lutris.Lutris"}),
        App("Heroic", "Epic, GOG and Amazon games",
            {"aur": "heroic-games-launcher-bin", "flatpak": "com.heroicgameslauncher.hgl"}),
        App("MangoHud", "Shows FPS and temperatures in games", {"*": "mangohud"}),
    ],
    "Everyday": [
        App("Firefox", "Web browser", {"pacman": "firefox", "dnf": "firefox",
                                       "zypper": "MozillaFirefox", "flatpak": "org.mozilla.firefox"}),
        App("LibreOffice", "Documents, tables and slides",
            {"*": "libreoffice", "pacman": "libreoffice-fresh",
             "flatpak": "org.libreoffice.LibreOffice"}),
        App("Thunderbird", "Email", {"*": "thunderbird", "zypper": "MozillaThunderbird",
                                     "flatpak": "org.mozilla.Thunderbird"}),
        App("Discord", "Chat and voice", {"pacman": "discord", "zypper": "discord",
                                          "flatpak": "com.discordapp.Discord"}),
    ],
    "Tools": [
        App("Git", "Tracks changes in code", {"*": "git"}),
        App("btop", "Shows what uses your processor and memory", {"*": "btop"}),
        App("7-Zip", "Opens and makes archives", {"*": "7zip"}),
        App("FFmpeg", "Converts video and sound", {"*": "ffmpeg", "dnf": "ffmpeg-free"}),
        App("Timeshift", "System snapshots, to go back after a bad update", {"*": "timeshift"}),
    ],
    "Package managers": [
        App("paru", "Installs from the AUR, the community collection for Arch", {"aur-helper": "paru"}),
        App("yay", "Also installs from the AUR. One of the two is enough", {"aur-helper": "yay"}),
        App("Flatpak", "Apps that work the same on every distribution", {"*": "flatpak"}),
        App("Zypper", "openSUSE's package manager. On other systems it is only for looking after "
            "openSUSE containers: installing with it here can break the system",
            {"pacman": "zypper", "apt": "zypper", "dnf": "zypper"}),
    ],
}
INSTALL = {"pacman": ["sudo", "pacman", "-S", "--needed"], "apt": ["sudo", "apt", "install"],
           "dnf": ["sudo", "dnf", "install"], "zypper": ["sudo", "zypper", "install"],
           "paru": ["paru", "-S", "--needed"], "yay": ["yay", "-S", "--needed"]}
QUERY = {"pacman": ["pacman", "-Qq"], "dnf": ["rpm", "-qa", "--qf", "%{NAME}\\n"],
         "zypper": ["rpm", "-qa", "--qf", "%{NAME}\\n"],
         "apt": ["dpkg-query", "-W", "-f", "${db:Status-Status} ${Package}\\n"]}


def native():
    """The package manager this system was built with. Others may be installed too, but mixing them
    breaks a system. None where the system files are read-only: installing there fails or is lost."""
    try:
        with open(horn.ROOT + "/etc/os-release") as f:
            text = f.read()
    except OSError:
        return None
    if horn.has_tool("transactional-update") or os.path.exists(horn.ROOT + "/run/ostree-booted"):
        return None
    ids = " ".join(re.findall(r'^ID(?:_LIKE)?="?([^"\n]+)', text, re.M)).split()
    if "steamos" in ids:
        return None
    for tool, families in (("pacman", {"arch"}), ("apt", {"debian", "ubuntu"}), ("dnf", {"fedora"}),
                           ("zypper", {"suse", "opensuse"})):
        if families & set(ids) and horn.has_tool(tool):
            return tool
    return None


def aur_helper():
    return next((t for t in ("paru", "yay") if horn.has_tool(t)), None) if native() == "pacman" else None


@functools.cache
def available(tool):
    """Every package name the system offers, or None when that is unknown. One missing name would
    stop the whole installation. dnf and zypper take too long to ask."""
    if tool == "apt" and not glob.glob("/var/lib/apt/lists/*_Packages*"):
        return None  # never updated: apt only knows what is installed
    cmd = {"pacman": ["pacman", "-Slq"], "apt": ["apt-cache", "pkgnames"]}.get(tool)
    try:
        return set(horn.tool(*cmd).split()) or None if cmd else None
    except OSError:
        return None


def source(app):
    """(where from, package name), or None when this system cannot install it."""
    tool = native()
    name = app.names.get(tool, app.names.get("*")) if tool else None
    if name and (not (offered := available(tool)) or name in offered):
        return tool, name
    if "aur-helper" in app.names and tool == "pacman":
        return "aur-helper", app.names["aur-helper"]
    if "aur" in app.names and aur_helper():
        return "aur", app.names["aur"]
    if "flatpak" in app.names and horn.has_tool("flatpak"):
        return "flatpak", app.names["flatpak"]
    return None


def installed():
    """Names of everything installed, from the system's own manager and from Flatpak."""
    names = set()
    for cmd in (QUERY.get(native()), ["flatpak", "list", "--app", "--columns=application"]):
        try:
            lines = horn.tool(*cmd).splitlines() if cmd else []
        except OSError:
            continue
        # dpkg also lists removed packages that left settings behind.
        names.update(line.split()[-1] for line in lines
                     if line.strip() and not line.startswith(("config-files ", "not-installed ")))
    return names


def helper_command(name):
    """CachyOS and a few others offer paru and yay as normal packages. Plain Arch does not."""
    try:
        horn.tool("pacman", "-Si", name)
        return shlex.join([*INSTALL["pacman"], name])
    except OSError:
        return (f"{shlex.join([*INSTALL['pacman'], 'git', 'base-devel'])} && d=$(mktemp -d) && "
                f"git clone https://aur.archlinux.org/{name}-bin.git \"$d\" && "
                "(cd \"$d\" && cat PKGBUILD && printf '\\nThis is the build script. Press Enter to run it, "
                "or Ctrl+C to stop. ' && read -r _ && makepkg -si)")


def commands(apps, extra=""):
    """Shell commands that install these apps, plus package names the user typed."""
    typed = extra.replace(",", " ").split()
    for name in typed:
        if not re.fullmatch(PACKAGE, name):
            raise ValueError(f"“{name}” is not a package name")
    groups = {}
    for where, name in filter(None, map(source, apps)):
        groups.setdefault(where, []).append(name)
    if typed:
        if not native():
            raise ValueError("Horn has no package manager for typed names on this system")
        groups.setdefault("aur" if aur_helper() else native(), []).extend(typed)
    out = []
    for where, names in groups.items():
        if where == "aur-helper":
            out += map(helper_command, names)
        elif where == "flatpak":
            out += [shlex.join(["flatpak", "remote-add", "--user", "--if-not-exists", "flathub", FLATHUB]),
                    shlex.join(["flatpak", "install", "--user", "flathub", *names])]
        else:
            if where == "apt":
                out.append("sudo apt update")
            out.append(shlex.join([*INSTALL[aur_helper() if where == "aur" else where], *names]))
    return out


TERMINALS = {"konsole": ["-e"], "gnome-terminal": ["--"], "ptyxis": ["--"], "kgx": ["--"],
             "xfce4-terminal": ["-x"], "mate-terminal": ["-x"], "alacritty": ["-e"], "kitty": [],
             "ghostty": ["-e"], "foot": [], "wezterm": ["start", "--"], "xterm": ["-e"]}


def open_terminal(cmds):
    """Show and run the commands in a terminal. False when there is none."""
    name = next((t for t in TERMINALS if horn.has_tool(t)), None)
    if not name:
        return False
    script = ('for c in "$@"; do printf "\\n> %s\\n" "$c"; sh -c "$c" || { echo "This step failed."; break; }; '
              'done; printf "\\nPress Enter to close. "; read -r _')
    subprocess.Popen([name, *TERMINALS[name], "sh", "-c", script, "horn", *cmds],
                     start_new_session=True, env=horn.ENV, cwd=os.path.expanduser("~"))
    return True
