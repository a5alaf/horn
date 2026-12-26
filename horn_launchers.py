"""Finds the games of Steam, Heroic, Lutris, Bottles and Prism Launcher, and puts Horn into the
command that the launcher starts them with. The old command is kept, so it can go back."""
import functools
import glob
import json
import os
import re
import shlex
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import horn

COMMAND = "%command%"  # Steam and Bottles put the game here


@dataclass
class Game:
    title: str
    launcher: str
    key: str  # unique, for Horn's own notes
    boxed: str  # Flatpak or Snap: a sandbox, which cannot see or start Horn. Or empty
    file: Path
    get: Callable  # () -> the game's own setting, or None when it has none
    put: Callable  # (setting or None)
    inherited: object = ""  # what the launcher uses for games without their own setting


def home(path):
    return horn.ROOT + os.path.expanduser("~/") + path


def existing(folders):
    """[(folder, boxed)] without links to a folder that is already in the list."""
    seen = {}
    for path, boxed in folders:
        if os.path.isdir(home(path)):
            seen.setdefault(os.path.realpath(home(path)), boxed)
    return seen.items()


def read_text(file):
    return Path(file).read_bytes().decode("utf-8", "surrogateescape")


def write_text(file, text):
    """The launcher's own file: keep one untouched copy and its permissions."""
    file = Path(os.path.realpath(file))
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_name(file.name + ".horn-tmp")
    with open(tmp, "wb") as f:
        f.write(text.encode("utf-8", "surrogateescape"))
        f.flush()
        os.fsync(f.fileno())
    if file.exists():
        shutil.copymode(file, tmp)
        backup = file.with_name(file.name + ".horn-backup")
        if not backup.exists():
            shutil.copy2(file, backup)
    os.replace(tmp, file)


def read_json(file):
    try:
        return json.loads(read_text(file))
    except (OSError, ValueError):
        return {}


# ---------- Steam ----------

@functools.lru_cache(maxsize=4)
def vdf_index(text):
    """Valve's text format as {path: (start, end) of the value} and {path: start of the block}. Names
    are not case-sensitive. Kept, because a large library asks the same file for every game."""
    values, blocks, path, name = {}, {(): 0}, [], None
    for m in re.finditer(r'"((?:\\.|[^"\\])*)"|[{}]', text):
        if m[0] == "{":
            path.append((name or "").lower())
            blocks.setdefault(tuple(path), m.end())
            name = None
        elif m[0] == "}":
            if not path:
                raise ValueError("unexpected }")
            path.pop()
        elif name is None:
            name = m[1]
        else:
            values.setdefault((*path, name.lower()), m.span(1))
            name = None
    if path:
        raise ValueError("the file is not complete")
    return values, blocks


def vdf_find(text, path):
    """((start, end) of the value or None, where to insert, how many names of the path exist)"""
    values, blocks = vdf_index(text)
    path = tuple(p.lower() for p in path)
    depth = next(n for n in reversed(range(len(path))) if path[:n] in blocks)
    return values.get(path), blocks[path[:depth]], depth


def vdf_get(text, path):
    span = vdf_find(text, path)[0]
    return re.sub(r"\\(.)", r"\1", text[slice(*span)]) if span else None


def vdf_put(text, path, value):
    quoted = (value or "").replace("\\", "\\\\").replace('"', '\\"')
    span, at, depth = vdf_find(text, path)
    if span:
        return text[:span[0]] + quoted + text[span[1]:]
    if value is None:
        return text
    if not depth:
        raise ValueError("this is not a Steam settings file")
    out = ""
    for n in range(depth, len(path) - 1):
        out += "\n{0}\"{1}\"\n{0}{{".format("\t" * n, path[n])
    out += "\n" + "\t" * (len(path) - 1) + f'"{path[-1]}"\t\t"{quoted}"'
    for n in reversed(range(depth, len(path) - 1)):
        out += "\n" + "\t" * n + "}"
    return text[:at] + out + text[at:]


def steam_game(title, file, number, boxed=""):
    path = ["UserLocalConfigStore", "Software", "Valve", "Steam", "apps", number, "LaunchOptions"]
    return Game(title, "Steam", f"steam:{file}:{number}", boxed, file, lambda: vdf_get(read_text(file), path),
                lambda value: write_text(file, vdf_put(read_text(file), path, value)))


def steam():
    for root, boxed in existing([(".local/share/Steam", ""), (".steam/steam", ""),
                                 (".steam/debian-installation", ""),
                                 (".var/app/com.valvesoftware.Steam/.local/share/Steam", "Flatpak"),
                                 ("snap/steam/common/.local/share/Steam", "Snap")]):
        # The account that was used last.
        accounts = sorted((f for f in glob.glob(glob.escape(root) + "/userdata/[1-9]*/config/localconfig.vdf")),
                          key=os.path.getmtime)
        try:
            libraries = read_text(root + "/steamapps/libraryfolders.vdf")
        except OSError:
            libraries = ""
        if not accounts:
            continue
        file = Path(accounts[-1])
        folders = {os.path.realpath(p) for p in (root, *re.findall(r'"path"\s+"([^"]+)"', libraries))}
        for folder in folders:
            for manifest in glob.glob(glob.escape(folder) + "/steamapps/appmanifest_*.acf"):
                try:
                    text = read_text(manifest)
                    number, title = (vdf_get(text, ["AppState", k]) for k in ("appid", "name"))
                except (OSError, ValueError):
                    continue
                if not number or not title or re.match(r"Proton|Steam Linux Runtime|Steamworks", title):
                    continue
                yield steam_game(title, file, number, boxed)


# ---------- Heroic: Epic, GOG, Amazon and the user's own ----------

def heroic():
    for root, boxed in existing([(".config/heroic", ""),
                                 (".var/app/com.heroicgameslauncher.hgl/config/heroic", "Flatpak")]):
        root = Path(root)
        titles = {}
        for name, game in read_json(root / "legendaryConfig/legendary/installed.json").items():
            if not game.get("is_dlc"):
                titles[name] = game.get("title", name)
        known = {g.get("app_name"): g.get("title") for store, key in (("gog", "games"), ("nile", "library"))
                 for g in read_json(root / f"store_cache/{store}_library.json").get(key, [])}
        for g in read_json(root / "gog_store/installed.json").get("installed", []):
            if not g.get("is_dlc"):
                titles[g["appName"]] = known.get(g["appName"]) or os.path.basename(g.get("install_path", g["appName"]))
        for g in read_json(root / "nile_config/nile/installed.json") or []:
            titles[g["id"]] = known.get(g["id"]) or os.path.basename(g.get("path", g["id"]))
        for g in read_json(root / "sideload_apps/library.json").get("games", []):
            titles[g["app_name"]] = g.get("title", g["app_name"])
        shared = read_json(root / "config.json").get("defaultSettings", {}).get("wrapperOptions", [])
        for name, title in titles.items():
            file = root / "GamesConfig" / f"{name}.json"

            def get(file=file, name=name):
                return read_json(file).get(name, {}).get("wrapperOptions")

            def put(value, file=file, name=name):
                data = json.loads(read_text(file)) if file.exists() else {"version": "v0", "explicit": True}
                settings = data.setdefault(name, {})
                settings.pop("wrapperOptions", None)
                if value is not None:
                    settings["wrapperOptions"] = value
                write_text(file, json.dumps(data, indent=2, ensure_ascii=False))
            yield Game(title, "Heroic", f"heroic:{file}", boxed, file, get, put, shared)


# ---------- Lutris and Bottles keep YAML ----------

def yaml_find(lines, keys):
    """(line of the last key or None, line to insert at, indent there, names found)."""
    start, end, indent = 0, len(lines), 0
    for depth, key in enumerate(keys):
        name = re.compile(rf"""\s{{{indent}}}(["']?){re.escape(key)}\1:(\s|$)""")
        at = next((i for i in range(start, end) if name.match(lines[i])), None)
        if at is None:
            return None, start, indent, depth
        if depth == len(keys) - 1:
            return at, at, indent, len(keys)
        start = at + 1
        end = next((i for i in range(start, end) if lines[i].strip()
                    and len(lines[i]) - len(lines[i].lstrip()) <= indent), end)
        inner = next((line for line in lines[start:end] if line.strip()), None)
        indent = len(inner) - len(inner.lstrip()) if inner else indent + 2


def yaml_end(lines, at, indent):
    """The line after a value. Launchers split long values over several lines."""
    return next((i for i in range(at + 1, len(lines))
                 if len(lines[i]) - len(lines[i].lstrip()) <= indent), len(lines))


def yaml_get(text, keys):
    lines = text.splitlines()
    at, _, indent, _ = yaml_find(lines, keys)
    if at is None:
        return None
    raw = lines[at].split(":", 1)[1].strip()
    more = [line.strip() for line in lines[at + 1:yaml_end(lines, at, indent)]]
    if raw[:1] in ("|", ">", "{", "[", "&", "*", "!") or more and not raw:
        raise ValueError("this setting is written in a way Horn does not change")
    for line in more:
        # In double quotes, a backslash joins two lines and another one protects a space.
        raw = raw[:-1] + re.sub(r"^\\ ", " ", line) if raw[0] == '"' and raw.endswith("\\") else f"{raw} {line}"
    if raw.startswith("'"):
        return raw[1:-1].replace("''", "'")
    if raw.startswith('"'):
        # YAML has two more ways to write a letter than JSON.
        raw = re.sub(r"\\(?:x(..)|U(.{8})|.)", lambda m: chr(int(m[1] or m[2], 16)) if m[1] or m[2] else m[0], raw)
        return json.loads(raw, strict=False)
    return None if raw in ("null", "~") else raw


def yaml_put(text, keys, value):
    yaml_get(text, keys)  # refuses what it cannot change
    lines = text.splitlines()
    at, insert, indent, depth = yaml_find(lines, keys)
    if value is None:
        if at is not None:
            del lines[at:yaml_end(lines, at, indent)]
    elif at is not None:
        lines[at:yaml_end(lines, at, indent)] = [
            lines[at].split(":", 1)[0] + ": " + json.dumps(value, ensure_ascii=False)]
    else:
        if depth and insert and (tail := lines[insert - 1].split(":", 1)[1].strip()):
            if tail not in ("{}", "null"):
                raise ValueError("this setting is written in a way Horn does not change")
            lines[insert - 1] = lines[insert - 1].split(":", 1)[0] + ":"
        new = [" " * (indent + 2 * n) + key + ":" for n, key in enumerate(keys[depth:])]
        new[-1] += " " + json.dumps(value, ensure_ascii=False)
        lines[insert:insert] = new
    return "\n".join(lines) + "\n"


def yaml_setting(file, keys):
    def get():
        return yaml_get(read_text(file), keys) if os.path.exists(file) else None

    def put(value):
        write_text(file, yaml_put(read_text(file) if os.path.exists(file) else "", keys, value))
    return get, put


def lutris():
    for base, boxed in ((".", ""), (".var/app/net.lutris.Lutris", "Flatpak")):
        data = Path(home(base), "data/lutris" if boxed else ".local/share/lutris")
        config = Path(home(base), "config/lutris" if boxed else ".config/lutris")
        if not (data / "pga.db").exists():
            continue
        config = config if config.is_dir() else data  # newer versions keep both in one place
        db = sqlite3.connect(f"{(data / 'pga.db').as_uri()}?mode=ro", uri=True)
        try:
            rows = db.execute("SELECT name, configpath, runner FROM games WHERE installed = 1 AND configpath != ''"
                              " AND runner NOT IN ('steam', 'flatpak')").fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            db.close()
        keys = ["system", "prefix_command"]
        for title, path, runner in rows:
            file = config / "games" / f"{path}.yml"
            shared = None
            for name in (f"runners/{runner}.yml", "system.yml"):  # the runner's setting wins
                try:
                    shared = yaml_setting(config / name, keys)[0]() if shared is None else shared
                except (OSError, ValueError):
                    pass
            if file.exists():
                yield Game(title, "Lutris", f"lutris:{file}", boxed, file, *yaml_setting(file, keys), shared or "")


def bottles():
    for root, boxed in existing([(".local/share/bottles/bottles", ""),
                                 (".var/app/com.usebottles.bottles/data/bottles/bottles", "Flatpak")]):
        for file in map(Path, glob.glob(glob.escape(root) + "/*/bottle.yml")):
            text = read_text(file)
            lines = text.splitlines()
            at, _, _, _ = yaml_find(lines, ["External_Programs"])
            block = lines[at + 1:yaml_end(lines, at, 0)] if at is not None else []
            indent = len(block[0]) - len(block[0].lstrip()) if block else 0
            for line in block:
                if m := re.fullmatch(rf"""\s{{{indent}}}(["']?)([\w-]+)\1:""", line):
                    program = ["External_Programs", m[2]]
                    try:
                        title = yaml_get(text, [*program, "name"])
                    except ValueError:
                        continue
                    if title and yaml_get(text, [*program, "removed"]) != "true":
                        yield Game(title, "Bottles", f"bottles:{file}:{m[2]}", boxed, file,
                                   *yaml_setting(file, [*program, "arguments"]))


# ---------- Prism Launcher: Minecraft ----------

PRISM = ("PreLoadCommand", "PreLaunchCommand", "WrapperCommand", "PostExitCommand")


def ini_get(text, key):
    m = re.search(rf"(?m)^{key}=(.*?)\r?$", text)
    if not m:
        return None
    value = m[1][1:-1] if re.fullmatch('".*"', m[1]) else m[1]
    return re.sub(r'\\(["\\])', r"\1", value)


def ini_put(text, key, value):
    text = re.sub(rf"(?m)^{key}=.*\n?", "", text)
    if value is None:
        return text
    if re.search(r'[;,="\\]', value):  # Prism itself puts these in quotes
        value = '"' + re.sub(r'(["\\])', r"\\\1", value) + '"'
    head = re.match(r"\s*\[General\][ \t\r]*\n", text)
    at = head.end() if head else 0
    return f"{text[:at]}{key}={value}\n{text[at:]}"


def prism():
    for root, boxed in existing([(".local/share/PrismLauncher", ""),
                                 (".var/app/org.prismlauncher.PrismLauncher/data/PrismLauncher", "Flatpak")]):
        try:
            shared = read_text(root + "/prismlauncher.cfg")
        except OSError:
            continue
        folder = os.path.join(root, ini_get(shared, "InstanceDir") or "instances")
        for file in map(Path, glob.glob(glob.escape(folder) + "/*/instance.cfg")):

            def get(file=file):
                text = read_text(file)
                return ini_get(text, "WrapperCommand") or "" if ini_get(text, "OverrideCommands") == "true" else None

            def put(value, file=file, shared=shared):
                text = read_text(file)
                if value is None:
                    text = ini_put(text, "OverrideCommands", "false")
                elif ini_get(text, "OverrideCommands") != "true":
                    # An instance with its own commands ignores all the shared ones, so copy them.
                    for key in PRISM:
                        text = ini_put(text, key, ini_get(shared, key))
                    text = ini_put(text, "OverrideCommands", "true")
                write_text(file, ini_put(text, "WrapperCommand", value))
            title = ini_get(read_text(file), "name") or file.parent.name
            yield Game(title, "Prism Launcher", f"prism:{file}", boxed, file, get, put,
                       ini_get(shared, "WrapperCommand") or "")


# ---------- turning Horn on and off ----------

LAUNCHERS = {"Steam": (steam, "steam"), "Heroic": (heroic, "heroic"), "Lutris": (lutris, "lutris"),
             "Bottles": (bottles, "bottles"), "Prism Launcher": (prism, "prismlauncher")}


def games():
    """(every game found, sorted; messages about launchers that could not be read)"""
    found, problems = [], []
    for name, (find, _) in LAUNCHERS.items():
        try:
            found += find()
        except Exception as e:  # another program's files: one odd launcher must not hide the rest
            problems.append(f"{name}: {e}")
    return sorted(found, key=lambda g: g.title.lower()), problems


def notes_file():
    return Path(horn.ROOT + horn.STATE["user"]).with_name("launchers.json")


def save_notes(notes):
    file = notes_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    horn.replace_file(file, json.dumps(notes, indent=1))


def prefix(game, command, no_vsync=False, any_card=False):
    """What goes in front of the game, as a list. A sandbox cannot start Horn, but it can use the
    same graphics settings."""
    if not game.boxed:
        return command
    return ["env", *(f"{k}={v}" for k, v in horn.game_env({}, no_vsync, any_card).items())]


def with_prefix(game, setting, words):
    if game.launcher == "Heroic":
        return [{"exe": words[0], "args": shlex.join(words[1:])}, *setting]
    text = shlex.join(words)
    if game.launcher in ("Steam", "Bottles"):
        if COMMAND not in setting:
            setting = f"{COMMAND} {setting}".strip()
        # Right in front of the game, because the user may set variables before it.
        return re.sub(f"[\"']?{COMMAND}", lambda m: f"{text} {m[0]}", setting, count=1)
    return f"{text} {setting}".strip()


def state(game, notes=None):
    """"on", "off" or "manual" (the user wrote Horn into the command)."""
    notes = read_json(notes_file()) if notes is None else notes
    now = game.get()
    if game.key in notes and contains(now, notes[game.key]["words"]):
        return "on"
    return "manual" if re.search(r"horn['\"]? run\b|\"exe\": \"[^\"]*horn\"", json.dumps(now)) else "off"


def contains(setting, words):
    if isinstance(setting, list):
        return {"exe": words[0], "args": shlex.join(words[1:])} in setting
    return shlex.join(words) in (setting or "")


def check_closed(game):
    """A launcher writes its settings when it closes, and would undo the change."""
    if any(horn.own_processes({LAUNCHERS[game.launcher][1]})):
        raise ValueError(f"Close {game.launcher} completely first, also in the system tray. "
                         "It would overwrite the change.")


def add(game, command, no_vsync=False, any_card=False):
    check_closed(game)
    notes = read_json(notes_file())
    if state(game, notes) != "off":
        return
    old = game.get()
    words = prefix(game, command, no_vsync, any_card)
    new = with_prefix(game, game.inherited if old is None else old, words)
    notes[game.key] = {"old": old, "new": new, "words": words}
    save_notes(notes)  # the old command reaches the disk before anything changes
    game.put(new)


def remove(game):
    check_closed(game)
    notes = read_json(notes_file())
    note = notes.get(game.key)
    if not note:
        return
    now = game.get()
    if now == note["new"]:
        game.put(note["old"])
    elif isinstance(now, list):  # changed by the user since then: take out only Horn
        ours = {"exe": note["words"][0], "args": shlex.join(note["words"][1:])}
        game.put([w for w in now if w != ours])
    elif contains(now, note["words"]):
        game.put(now.replace(shlex.join(note["words"]), "", 1).strip())
    del notes[game.key]
    save_notes(notes)


def remove_all():
    """{game: [problem]}"""
    problems = {}
    if notes := read_json(notes_file()):
        found = games()[0]
        for key in notes.keys() - {g.key for g in found}:
            if key.startswith("steam:"):  # Steam keeps the command of a game that was uninstalled
                file, number = key.removeprefix("steam:").rsplit(":", 1)
                if os.path.exists(file):
                    found.append(steam_game(f"Steam game {number}", Path(file), number))
        for game in found:
            if game.key in notes:
                try:
                    remove(game)
                except (OSError, ValueError) as e:
                    problems[game.title] = [str(e)]
    return problems
