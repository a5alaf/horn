"""Horn's window. It never writes settings itself: Apply runs horn.py through pkexec."""
import json
import os
import re
import shlex
import subprocess
from pathlib import Path

import horn
import horn_apps
import horn_launchers

if horn.BUNDLE:
    # Everything from the bundle and nothing from the system: its GTK plugins and graphics drivers
    # may need another C library. This simple window draws fast enough without a graphics card.
    horn.ENV = {k: v for k, v in os.environ.items() if k not in ("APPIMAGE", "APPDIR", "ARGV0", "OWD")}
    os.environ.update(
        GTK_EXE_PREFIX=horn.BUNDLE, GIO_MODULE_DIR=horn.BUNDLE + "/gio-modules",
        GDK_PIXBUF_MODULE_FILE=horn.BUNDLE + "/loaders.cache",
        GSETTINGS_SCHEMA_DIR=horn.BUNDLE + "/schemas",
        FONTCONFIG_FILE=horn.BUNDLE + "/fonts.conf",
        GDK_DISABLE="gl,vulkan", GSK_RENDERER="cairo")

import gi  # noqa: E402
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

LEVELS = {1: "Safe", 2: "Trade-off", 3: "Extreme"}
CSS = """
window { background: #14181b; color: #e9e4d8; }
headerbar, .foot { background: #1b2125; color: #e9e4d8; box-shadow: none; }
.foot { padding: 12px 18px; }
.side { background: #1b2125; }
.nav { background: #1b2125; padding: 8px; }
.nav row { background: none; border-radius: 8px; padding: 6px 14px; color: #b9b8b0; }
.nav row:selected { background: #e3a13a; color: #14181b; font-weight: 700; }
.card { background: #1f262a; border-radius: 12px; padding: 14px 18px; }
.name { font-size: 15px; font-weight: 700; }
.heading { font-size: 24px; font-weight: 800; }
.soft { color: #a9aaa3; }
.tag { border-radius: 6px; padding: 1px 8px; font-size: 12px; font-weight: 700; }
.l1 { background: #24483d; color: #a5e3c8; }
.l2 { background: #4d3c1c; color: #f5cf87; }
.l3 { background: #57281f; color: #ffb9a6; }
.pad { background: #28323a; border: 2px dashed #e3a13a; border-radius: 16px; }
.big { font-size: 32px; font-weight: 800; }
button { background: #2b343a; color: #e9e4d8; border: none; padding: 6px 14px; box-shadow: none; text-shadow: none; }
button:hover { background: #374249; }
button.go { background: #e3a13a; color: #14181b; font-weight: 700; }
.bugs { background: none; color: #6fdc97; font-weight: 700; padding: 8px 12px; }
.bugs:hover { background: #24483d; }
.old { color: #ffb9a6; }
.new { color: #6fdc97; font-weight: 700; }
.hint { color: #a9aaa3; font-size: 12px; }
button:disabled { opacity: 0.45; }
windowcontrols button, windowcontrols button:hover { background: none; padding: 4px; }
windowcontrols button image { color: #e9e4d8; background: #2b343a; }
switch:checked { background: #e3a13a; }
"""


def label(text, *classes, wrap=True, **props):
    w = Gtk.Label(label=text, xalign=0, wrap=wrap, **props)
    for c in classes:
        w.add_css_class(c)
    return w


def box(vertical=True, spacing=8, *children):
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
                spacing=spacing)
    for c in children:
        b.append(c)
    return b


def clear(parent):
    while child := parent.get_first_child():
        parent.remove(child)


def button(text, action, *classes):
    b = Gtk.Button(label=text, valign=Gtk.Align.CENTER)
    b.connect("clicked", lambda *_: action())
    for c in classes:
        b.add_css_class(c)
    return b


class Window(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Horn", default_width=1000, default_height=820)
        self.switches, self.notes = {}, {}
        self.supported = {t.id for t in horn.TWEAKS if horn.targets(t)}
        self.pending_user = None
        self.last_click = None
        self.presses, self.fast, self.shortest = 0, 0, None

        self.stack = Gtk.Stack(hexpand=True, vexpand=True)
        self.nav = Gtk.ListBox()
        self.nav.add_css_class("nav")
        self.nav.connect("row-selected", lambda _, row: row and
                         self.stack.set_visible_child_name(row.page))
        for group in dict.fromkeys(t.group for t in horn.TWEAKS):
            self.add_page(group, [self.tweak_card(t) for t in horn.TWEAKS if t.group == group])
        self.add_page("Games", self.games_page())
        self.add_page("Install apps", self.apps_page())
        self.add_page("Startup apps", self.startup_page())
        self.add_page("Click test", self.click_page())
        self.add_page("Boot flags", self.flag_page())
        self.add_page("Before and after", self.compare_page())

        head = Gtk.HeaderBar()
        self.profiles = box(False, 6, *[button(n.capitalize(), lambda n=n: self.pick(n))
                                        for n in horn.PROFILES],
                            button("None", lambda: self.pick(None)))
        battery = self.profiles.get_last_child().get_prev_sibling()
        battery.set_tooltip_text("For the longest time on one charge. The laptop gets slower")
        battery.get_prev_sibling().set_tooltip_text(
            "For AI models, game servers and other programs that run around the clock")
        head.pack_start(self.profiles)
        self.set_titlebar(head)

        self.status = label("", "soft", hexpand=True)
        self.keep = Gtk.CheckButton(label="Keep after reboot")
        self.keep.set_active(horn.persistent())
        self.keep.set_sensitive(horn.can_persist())
        self.keep.set_tooltip_text("Needs an installed package or install.sh")
        self.keep_handler = self.keep.connect("toggled", self.set_persistent)
        self.go = button("Apply", self.apply, "go")
        self.undo = button("Revert all", self.revert_all)
        self.undo.set_tooltip_text("Turns off every tweak and puts your original settings back")
        foot = box(False, 14, self.status, self.keep, self.undo, self.go)
        foot.add_css_class("foot")

        # The list scrolls on small screens, so Report Bugs always stays visible below it.
        nav = Gtk.ScrolledWindow(child=self.nav, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                 vexpand=True)
        side = box(True, 0, self.logo(), nav, self.bug_link())
        side.add_css_class("side")
        self.set_child(box(True, 0, box(False, 0, side, self.stack), foot))
        self.nav.select_row(self.nav.get_row_at_index(0))
        self.refresh()

    def logo(self):
        icon = Gtk.Image.new_from_file(str(Path(__file__).with_name("logo.png")))
        icon.set_pixel_size(44)
        out = box(False, 10, icon, box(True, 0, label("Horn", "name", wrap=False),
                                       label(horn.VERSION, "hint", wrap=False)))
        out.set_margin_top(12)
        out.set_margin_start(14)
        return out

    def bug_link(self):
        icon = Gtk.Image.new_from_file(str(Path(__file__).with_name("bug.png")))
        icon.set_pixel_size(24)
        link = Gtk.Button(child=box(False, 8, icon, label("Report Bugs", wrap=False)),
                          tooltip_text=horn.BUGS_URL)
        link.add_css_class("bugs")
        link.connect("clicked", lambda *_: subprocess.Popen(["xdg-open", horn.BUGS_URL], env=horn.ENV)
                     if horn.has_tool("xdg-open")
                     else Gtk.UriLauncher(uri=horn.BUGS_URL).launch(self))
        hint = label("Found a bug?\nReport it here on GitHub.", "hint", wrap=False, margin_start=12)
        out = box(True, 4, link, hint)
        for side in ("top", "bottom", "start", "end"):
            getattr(out, f"set_margin_{side}")(10)
        return out

    def add_page(self, title, cards):
        page = box(True, 10, label(title, "heading"), *cards)
        for side in ("top", "bottom", "start", "end"):
            getattr(page, f"set_margin_{side}")(20)
        self.stack.add_named(Gtk.ScrolledWindow(child=page, hscrollbar_policy=2), title)
        row = Gtk.ListBoxRow(child=label(title, wrap=False))
        row.page = title
        self.nav.append(row)

    def card(self, main, side=None):
        main.set_hexpand(True)
        c = box(False, 16, main)
        if side:
            side.set_valign(Gtk.Align.CENTER)
            c.append(side)
        c.add_css_class("card")
        return c

    # ----- tweaks -----

    def tweak_card(self, t):
        sw = Gtk.Switch(sensitive=t.id in self.supported)
        sw.update_property([Gtk.AccessibleProperty.LABEL], [t.title])
        sw.connect("notify::active", lambda *_: self.switched(t.id))
        note = label("", "soft")
        self.switches[t.id], self.notes[t.id] = sw, note
        title = box(False, 10, label(t.title, "name", wrap=False),
                    label(LEVELS[t.level], "tag", f"l{t.level}", wrap=False,
                          valign=Gtk.Align.CENTER))
        return self.card(box(True, 4, title, label(t.info, "soft"), note), sw)

    def switched(self, i):
        if self.switches[i].get_active():
            for other in horn.rivals([i]):
                if other in self.switches:  # the window is still being built
                    self.switches[other].set_active(False)
        self.count()

    def chosen(self):
        return [i for i, sw in self.switches.items() if sw.get_active()]

    def pick(self, profile):
        for i, sw in self.switches.items():
            sw.set_active(profile is not None and i in self.supported
                          and horn.in_profile(horn.BY_ID[i], profile))

    def refresh(self):
        saved = {i: old for scope in horn.STATE for i, old in horn.load(scope)["saved"].items()
                 if i in horn.BY_ID}
        self.active = set(saved)
        # Chosen, but the kernel forgot them at the restart. They stay switched on here, so Apply
        # brings them back and does not forget them.
        self.lost = {i for scope in horn.STATE for i in horn.load(scope)["wanted"]
                     if i in self.supported} - self.active
        self.drifted = {i for i in self.active if horn.drifted(horn.BY_ID[i])}
        for i, sw in self.switches.items():
            t = horn.BY_ID[i]
            sw.set_active(i in self.active or i in self.lost)
            sw.set_sensitive(i in self.supported or i in self.active)
            self.notes[i].set_text(
                "Not available on this machine" if i not in self.supported
                else "On, but the system uses another value now. Press Apply to set it again."
                if i in self.drifted
                else "Went off at the restart. Press Apply to turn it on again." if i in self.lost
                else "On" if i in self.active
                else "Your system already uses this value" if horn.is_live(t) else "Off")
        self.show_changes(saved)
        self.count()

    def count(self):
        if not hasattr(self, "active"):
            return
        chosen = set(self.chosen())
        n = len((chosen ^ self.active) | self.drifted | self.lost)
        self.go.set_sensitive(n > 0)
        self.undo.set_sensitive(bool(self.active | self.lost))
        if self.lost and chosen == self.active | self.lost:
            self.status.set_text(f"{len(self.lost)} tweak{'s' * (len(self.lost) != 1)} went off at the "
                                 "restart. Press Apply to turn them on again.")
            return
        self.status.set_text(f"{n} change{'s' * (n != 1)} not applied" if n
                             else f"{len(self.active)} tweaks on")

    def apply(self):
        scopes = {s: {i for i in self.chosen() if horn.BY_ID[i].scope == s} for s in horn.STATE}
        intact = self.active - self.drifted
        # A tweak that drifted differs from "chosen" either way, so it is applied or reverted.
        now = {s: {i for i in intact if horn.BY_ID[i].scope == s}
               | {i + " drifted" for i in self.drifted | self.lost if horn.BY_ID[i].scope == s}
               for s in horn.STATE}
        self.pending_user = scopes["user"] if scopes["user"] != now["user"] else None
        if scopes["system"] != now["system"]:
            self.run_root(["set", *(i for i in self.chosen() if i in scopes["system"])])
        else:
            self.finish(0, "")

    def revert_all(self):
        self.pick(None)
        self.apply()

    def apply_user(self):
        """Desktop settings belong to this user, so they are written here and not as root."""
        problems = horn.change(self.pending_user, None, "user")
        self.pending_user = None
        return "\n".join(f"{i}: {e[0]}" for i, e in problems.items())

    def set_persistent(self, check):
        self.run_root(["persist", "on" if check.get_active() else "off"], self.persistent_done)

    def persistent_done(self, code, err):
        """Unlike finish(), this keeps switches that are not applied yet."""
        self.idle()
        self.count()
        if code in (126, 127):
            self.status.set_text("Cancelled. Nothing changed.")
        elif code:
            self.show_problem(err)

    def run_root(self, args, done=None):
        done = done or self.finish
        self.set_busy(True)
        self.status.set_text("Working…")
        cmd = ["pkexec", *horn.self_command(), *args]
        try:
            proc = Gio.Subprocess.new(cmd, Gio.SubprocessFlags.STDOUT_PIPE
                                      | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as e:
            done(1, e.message)
            return
        proc.communicate_utf8_async(None, None, self.root_done, done)

    def root_done(self, proc, result, done):
        try:
            _, self.root_out, err = proc.communicate_utf8_finish(result)
            code = proc.get_exit_status() if proc.get_if_exited() else 1
        except GLib.Error as e:
            code, err = 1, e.message
        done(code, err or "")

    def idle(self):
        self.set_busy(False)
        with self.keep.handler_block(self.keep_handler):
            self.keep.set_active(horn.persistent())

    def show_problem(self, text, title="Some changes did not apply"):
        Gtk.AlertDialog(message=title,
                        detail=text.strip()[:2000]).show(self)

    def finish(self, code, err):
        self.idle()
        if code in (126, 127):  # pkexec: dismissed or not authorised; keep the user's choices
            self.pending_user = None
            self.count() if self.chosen() else self.refresh()  # after Revert all, show what is on
            self.status.set_text("Cancelled. Nothing changed.")
            return
        if self.pending_user is not None:
            try:
                failed = self.apply_user()
            except OSError as e:
                failed = str(e)
            if failed:
                code, err = code or 2, f"{err}\n{failed}"
        self.refresh()
        if code:
            self.show_problem(err)
        elif "debounce" in self.active:
            self.status.set_text(f"{len(self.active)} tweaks on. Log out and in once to load "
                                 "the debounce setting.")

    def set_busy(self, busy):
        self.stack.set_sensitive(not busy)
        self.profiles.set_sensitive(not busy)
        self.go.set_sensitive(not busy)
        self.undo.set_sensitive(not busy)
        self.keep.set_sensitive(not busy and horn.can_persist())

    # ----- games and startup apps -----

    def games_page(self):
        self.no_vsync = Gtk.CheckButton(label="No vsync (lowest delay, may tear)")
        self.pin = Gtk.CheckButton(label="Only use the fastest cores",
                                   sensitive=horn.fast_cores() is not None)
        self.prefer_amd = Gtk.CheckButton(label="Use the AMD graphics card", active=True)
        self.prefer_amd.set_tooltip_text("Turn this off if the AMD graphics are the small ones "
                                         "built into the processor and another card is faster.")
        # Only a question when there is an AMD card and another one.
        self.prefer_amd.set_visible(horn.has_card(horn.AMD) and len(horn.graphics_cards()) > 1)
        cards = [label("Games started through Horn get CPU and disk priority, exact timers, a "
                       "large shader cache and no screen blanking. It ends with the game and "
                       "needs no password.", "soft"),
                 box(False, 18, self.prefer_amd, self.no_vsync, self.pin),
                 label("Games from Steam, Heroic, Lutris, Bottles and Prism Launcher", "name", margin_top=8),
                 label("Use Horn changes the run command of the game in its launcher, following the "
                       "boxes above. Then start the game there as always. Remove puts the old command "
                       "back. Close the launcher first.", "soft")]
        self.games = box(True, 10)
        refresh = button("Refresh", self.refresh_games)
        self.all_games = button("Use Horn for all", self.all_with_horn, "go")
        refresh.connect("map", lambda _: self.refresh_games())
        cards += [box(False, 8, self.all_games, refresh), self.games]
        above = len(cards)
        for app in sorted(Gio.AppInfo.get_all(), key=lambda a: a.get_display_name().lower()):
            is_game = (isinstance(app, Gio.DesktopAppInfo) and app.should_show()
                       and "Game" in (app.get_categories() or "").split(";"))
            # Shortcuts to a launcher's games are in the list above.
            if is_game and app.get_commandline() and not re.search(r"(steam|heroic)://|lutris:|bottles-cli",
                                                                   app.get_commandline()):
                cards.append(self.card(label(app.get_display_name(), "name"),
                                       button("Play", lambda a=app: self.play(a))))
        if len(cards) > above:
            cards.insert(above, label("Other games", "name", margin_top=8))
        return cards

    def refresh_games(self):
        clear(self.games)
        self.found, problems = horn_launchers.games()
        notes = horn_launchers.read_json(horn_launchers.notes_file())
        self.without = []
        for game in self.found:
            try:
                state = horn_launchers.state(game, notes)
            except (OSError, ValueError) as e:
                problems.append(f"{game.title}: {e}")
                continue
            if state == "off":
                self.without.append(game)
            info = box(True, 4, label(game.title, "name"), label(game.launcher, "soft"))
            if game.boxed:
                info.append(label(f"horn run does not work here, because {game.launcher} is installed through "
                                  f"{game.boxed}. Use Horn only sets the graphics options.", "old"))
            side = (label("Set by you", "tag", "l1", wrap=False) if state == "manual"
                    else button("Remove", lambda g=game: self.change_games([g], horn_launchers.remove))
                    if state == "on"
                    else button("Use Horn", lambda g=game: self.change_games([g], self.add_horn), "go"))
            self.games.append(self.card(info, side))
        self.all_games.set_sensitive(bool(self.without))
        if not self.found:
            self.games.append(label("No installed games found.", "soft"))
        if self.found and self.game_command()[0] == os.environ.get("APPIMAGE"):
            problems.append("Your games start this Horn AppImage. Press Remove before you move, rename or delete "
                            "it, or they will not start.")
        for text in problems:
            self.games.append(label(text, "soft"))

    def add_horn(self, game):
        horn_launchers.add(game, self.game_command(), self.no_vsync.get_active(),
                           not self.prefer_amd.get_active())

    def all_with_horn(self):
        self.change_games(self.without, self.add_horn)

    def change_games(self, games, action):
        problems = {}
        for game in games:
            try:
                action(game)
            except (OSError, ValueError) as e:
                problems.setdefault(str(e), []).append(game.title)
        self.refresh_games()
        if problems:
            self.show_problem("\n\n".join(f"{', '.join(t)}: {e}" for e, t in problems.items()),
                              "Some games were not changed")
        else:
            self.status.set_text("Done. Start the game in its launcher as always.")

    def game_command(self):
        program = ["horn"] if horn.has_tool("horn") else horn.self_command()
        return [*program, "run", *(["--no-vsync"] if self.no_vsync.get_active() else []),
                *(["--pin"] if self.pin.get_active() else []),
                *([] if self.prefer_amd.get_active() else ["--any-card"]), "--"]

    def play(self, app):
        args = [a for a in shlex.split(app.get_commandline()) if not a.startswith("%")]
        subprocess.Popen([*self.game_command(), *args], start_new_session=True, env=horn.ENV)
        self.status.set_text(f"Started {app.get_display_name()}")

    # ----- install apps -----

    def apps_page(self):
        self.app_checks, self.app_notes = {}, {}
        self.extra = Gtk.Entry(placeholder_text="Other packages, for example: krita inkscape",
                               hexpand=True)
        go = button("Install selected", self.install_apps, "go")
        cards = [label("Tick what you want. A terminal opens, shows every command and asks before it "
                       "installs anything. Packages come from your distribution, the AUR or "
                       "Flathub, not from Horn.", "soft"),
                 box(False, 8, self.extra, go, button("Refresh", self.refresh_apps))]
        for group, apps in horn_apps.APPS.items():
            cards.append(label(group, "name", margin_top=8))
            for app in apps:
                check = Gtk.CheckButton()
                check.update_property([Gtk.AccessibleProperty.LABEL], [app.title])
                note = label("", "tag", "l1", wrap=False)
                self.app_checks[app], self.app_notes[app] = check, note
                cards.append(self.card(box(True, 4, label(app.title, "name"),
                                           label(app.info, "soft")), box(False, 12, note, check)))
        # Asking the package manager takes a moment, so only when the page is opened.
        go.connect("map", lambda _: self.refresh_apps())
        return cards

    def refresh_apps(self):
        have = horn_apps.installed()
        titles = {"aur": "AUR", "aur-helper": "Arch", "flatpak": "Flathub", "pacman": "Arch",
                  "apt": "apt", "dnf": "dnf", "zypper": "zypper"}
        for app, check in self.app_checks.items():
            found = horn_apps.source(app)
            names = set(filter(None, app.names.values()))
            done = bool(have & (names | {n + "-bin" for n in names}))
            check.set_sensitive(bool(found) and not done)
            if not check.get_sensitive():
                check.set_active(False)
            self.app_notes[app].set_text(
                "Installed" if done else titles[found[0]] if found
                else "Needs paru or yay" if "aur" in app.names and horn_apps.native() == "pacman"
                else "Needs Flatpak" if "flatpak" in app.names else "Not for this system")

    def install_apps(self):
        apps = [a for a, check in self.app_checks.items() if check.get_active()]
        try:
            cmds = horn_apps.commands(apps, self.extra.get_text())
        except ValueError as e:
            self.show_problem(str(e), "Nothing was installed")
            return
        if not cmds:
            self.status.set_text("Tick an app or type a package name first.")
        elif horn_apps.open_terminal(cmds):
            self.status.set_text("Continue in the terminal. Press Refresh when it is done.")
        else:
            self.get_clipboard().set(" && ".join(cmds))
            self.show_problem("The command was copied. Paste it into a terminal:\n\n"
                              + " && ".join(cmds), "No terminal program found")

    def startup_page(self):
        cards = [label("Programs that start when you log in. A change takes effect at the next "
                       "login. Parts of the desktop itself are not listed.", "soft")]
        for name, title, enabled in horn.startup_apps():
            sw = Gtk.Switch(active=enabled)
            sw.update_property([Gtk.AccessibleProperty.LABEL], [title])
            sw.connect("notify::active",
                       lambda sw, _, name=name: self.set_startup(name, sw.get_active()))
            cards.append(self.card(box(True, 4, label(title, "name"), label(name, "soft")), sw))
        return cards

    def set_startup(self, name, enabled):
        try:
            horn.set_startup(name, enabled)
        except (OSError, ValueError) as e:
            self.show_problem(str(e))

    # ----- click test -----

    def click_page(self):
        self.gap = label("Click here as fast as you can", "big", wrap=False,
                         halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, vexpand=True)
        pad = box(True, 0, self.gap)
        pad.set_size_request(-1, 260)
        pad.add_css_class("pad")
        ctl = Gtk.EventControllerLegacy()
        ctl.connect("event", self.on_click)
        pad.add_controller(ctl)
        self.stats = label("No clicks yet", "name")
        return [pad, self.stats,
                label("The number is the time since the previous press or release. While libinput's "
                      "debounce is on, bounces under 25 ms are filtered and rarely show up here. "
                      "With debounce off they all arrive. If one slow click counts as two "
                      "presses, the switch is worn: turn debounce back on.", "soft"),
                button("Start over", self.reset_clicks)]

    def on_click(self, controller, _):
        event = controller.get_current_event()  # PyGObject passes None as the signal's event
        kind = event.get_event_type() if event else None
        if kind not in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.BUTTON_RELEASE):
            return False
        now, button_no = event.get_time(), event.get_button()
        self.presses += kind == Gdk.EventType.BUTTON_PRESS
        if self.last_click and self.last_click[1] == button_no:
            gap = now - self.last_click[0]
            self.fast += gap < 25
            self.shortest = gap if self.shortest is None else min(gap, self.shortest)
            self.gap.set_text(f"{gap} ms")
        self.last_click = now, button_no
        shortest = "–" if self.shortest is None else f"{self.shortest} ms"
        self.stats.set_text(f"Presses: {self.presses}    Shortest gap: {shortest}    "
                            f"Under 25 ms: {self.fast}")
        return False

    def reset_clicks(self):
        self.last_click = self.shortest = None
        self.presses = self.fast = 0
        self.gap.set_text("Click here as fast as you can")
        self.stats.set_text("No clicks yet")

    # ----- before and after -----

    def compare_page(self):
        self.speed = box(True, 8)
        self.changes = box(True, 8)
        go = button("Compare now", self.compare, "go")
        go.set_halign(Gtk.Align.START)
        self.show_speed(horn.load_comparison())
        return [label("Speed", "name"),
                label("Horn switches your tweaks off and on 7 times and measures both. It takes up to a "
                      "minute, asks for your password, and leaves the tweaks on. Do not use the "
                      "computer meanwhile. These are delays inside the system, not FPS.", "soft"),
                go, self.speed,
                label("Settings changed by Horn", "name", margin_top=12), self.changes]

    def compare(self):
        if not any(horn.BY_ID[i].scope == "system" for i in self.active):
            self.show_problem("Turn on some tweaks and press Apply first.", "Nothing to compare yet")
            return
        self.run_root(["compare", "--json"], self.compared)
        self.status.set_text("Measuring for up to a minute. Do not use the computer…")

    def compared(self, code, err):
        self.idle()
        self.refresh()
        if code in (126, 127):
            self.status.set_text("Cancelled. Nothing changed.")
        elif code:
            self.show_problem(err, "The comparison did not finish")
        else:
            data = json.loads(self.root_out)
            horn.save_comparison(data)
            self.show_speed(data)
            if data["problems"]:
                self.show_problem("\n".join(data["problems"]))

    def show_speed(self, data):
        clear(self.speed)
        if not data:
            self.speed.append(label("Not measured yet.", "soft"))
            return
        grid = Gtk.Grid(column_spacing=28, row_spacing=6, hexpand=True)
        rows = [("", "Tweaks off", "Tweaks on", "Difference")]
        percents = [0]
        for key, (title, unit) in horn.SPEEDS.items():
            off, on = data["off"][key], data["on"][key]
            percents.append(horn.difference(off, on))
            rows.append((title, *(f"{min(v):.{0 if unit == 'µs' else 2}f} {unit}" for v in (off, on)),
                         horn.difference_text(percents[-1])))
        for y, row in enumerate(rows):
            for x, text in enumerate(row):
                style = "name" if y and x in (0, 3) else "soft"
                if x == 3 and abs(percents[y]) >= horn.NOISE:
                    style = "new" if percents[y] > 0 else "old"
                grid.attach(label(text, style, wrap=False), x, y, 1, 1)
        self.speed.append(self.card(grid))
        self.speed.append(label(f"{data['date']}, {data['tweaks']} tweaks compared, best of "
                                f"{len(data['on']['wake'])} runs each. Differences under {horn.NOISE}% can be chance.", "soft"))

    def show_changes(self, saved):
        clear(self.changes)
        unchanged = 0
        for t in horn.TWEAKS:
            lines = horn.value_changes(saved[t.id]) if t.id in saved else []
            unchanged += t.id in saved and not lines
            if not lines:
                continue
            grid = Gtk.Grid(column_spacing=14, row_spacing=4)
            for y, (name, before, now, n) in enumerate(lines):
                cells = [(name + (f"  ×{n}" if n > 1 else ""), "soft"), (before, "old"),
                         ("→", "soft"), (now, "new")]
                for x, (text, style) in enumerate(cells):
                    grid.attach(label(text, style, wrap=False, tooltip_text=text,
                                      ellipsize=Pango.EllipsizeMode.MIDDLE,
                                      max_width_chars=56), x, y, 1, 1)
            self.changes.append(self.card(box(True, 6, label(t.title, "name"), grid)))
        if unchanged:
            self.changes.append(label(f"{unchanged} more tweaks are on, but your system already "
                                      "used those values.", "soft"))
        if not saved:
            self.changes.append(label("Nothing yet. Turn on some tweaks and press Apply.", "soft"))

    # ----- boot flags -----

    def flag_page(self):
        try:
            with open("/proc/cmdline") as f:
                current = f.read().split()
        except OSError:
            current = []
        cards = [label("These only work from the kernel command line. Horn does not edit your "
                       "bootloader: copy the ones you want and add them yourself.", "soft")]
        for flag, info in horn.boot_flags():
            side = (label("Active", "tag", "l1", wrap=False) if flag in current
                    else button("Copy", lambda f=flag: self.get_clipboard().set(f)))
            cards.append(self.card(box(True, 4, label(flag, "name", selectable=True),
                                       label(info, "soft")), side))
        return cards


def run():
    GLib.set_prgname("local.horn.Horn")  # X11 finds the icon by this name
    app = Gtk.Application(application_id="local.horn.Horn")

    def activate(app):
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, 600)
        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", True)
        (app.get_active_window() or Window(app)).present()
    app.connect("activate", activate)
    return app.run([])
