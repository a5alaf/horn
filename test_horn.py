"""Runs the engine on a fake system tree. Needs no root and never touches the real system."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import horn
import horn_apps
import horn_launchers

CPU0 = "/sys/devices/system/cpu/cpufreq/policy0/"
FILES = {
    "/proc/sys/kernel/random/boot_id": "boot-1",
    "/proc/swaps": "Filename Type Size Used Priority\n/dev/zram0 partition 1 0 100\n",
    "/proc/sys/vm/swappiness": "60",
    "/proc/sys/vm/page-cluster": "3",
    "/proc/sys/vm/max_map_count": "2000000",
    "/proc/sys/vm/dirty_bytes": "0",
    "/proc/sys/vm/dirty_ratio": "20",
    "/proc/sys/vm/dirty_background_bytes": "0",
    "/proc/sys/vm/dirty_background_ratio": "10",
    CPU0 + "scaling_governor": "powersave",
    CPU0 + "scaling_available_governors": "performance powersave",
    CPU0 + "energy_performance_preference": "balance_power",
    CPU0 + "energy_performance_available_preferences": "default performance balance_power",
    "/sys/block/nvme0n1/device/x": "",
    "/sys/block/nvme0n1/queue/scheduler": "none [bfq] kyber",
    "/sys/block/loop0/queue/scheduler": "none [bfq] kyber",
}


class HornTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(horn, "ROOT", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)
        horn.nvidia_cards.cache_clear()
        horn_apps.available.cache_clear()
        for path, text in FILES.items():
            self.put(path, text)

    def put(self, path, text):
        file = Path(horn.ROOT + path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def get(self, path):
        return Path(horn.ROOT + path).read_text()

    def test_virtual_disk_is_not_taken_for_a_hard_disk(self):
        for disk, rotational in (("vda", "1"), ("sda", "1"), ("sdb", "0")):
            self.put(f"/sys/block/{disk}/device/x", "")
            self.put(f"/sys/block/{disk}/queue/rotational", rotational)
            self.put(f"/sys/block/{disk}/queue/scheduler", "[kyber] none mq-deadline bfq")
        horn.change(["io-scheduler"], None)
        self.assertEqual([self.get(f"/sys/block/{d}/queue/scheduler") for d in ("vda", "sda", "sdb")],
                         ["none", "bfq", "mq-deadline"])

    def test_every_supported_tweak_applies_and_reverts(self):
        ids = [t.id for t in horn.TWEAKS if t.id != "writeback" and horn.targets(t)]
        self.assertIn("cpu-performance", ids)
        self.assertEqual(horn.change(ids, None), {})
        self.assertEqual(self.get(CPU0 + "scaling_governor"), "performance")
        self.assertEqual(self.get("/proc/sys/vm/swappiness"), "150")
        self.assertEqual(self.get("/sys/block/nvme0n1/queue/scheduler"), "none")
        self.assertEqual(self.get("/sys/block/loop0/queue/scheduler"), "none [bfq] kyber")
        self.assertEqual(horn.change([], None), {})
        self.assertEqual(self.get(CPU0 + "scaling_governor"), "powersave")
        self.assertEqual(self.get(CPU0 + "energy_performance_preference"), "balance_power")
        self.assertEqual(self.get("/proc/sys/vm/swappiness"), "60")
        self.assertEqual(self.get("/sys/block/nvme0n1/queue/scheduler"), "bfq")
        self.assertEqual(horn.load()["saved"], {})

    def test_reapplying_keeps_first_original(self):
        horn.change(["swap"])
        horn.change(["swap"])
        horn.change([], None)
        self.assertEqual(self.get("/proc/sys/vm/swappiness"), "60")

    def test_never_lowers_a_limit(self):
        horn.change(["max-maps"], None)
        self.assertEqual(self.get("/proc/sys/vm/max_map_count"), "2000000")

    def test_dirty_limits_restore_the_ratio_not_a_zero(self):
        horn.change(["writeback"], None)
        self.put("/proc/sys/vm/dirty_ratio", "0")  # what the real kernel does
        self.put("/proc/sys/vm/dirty_background_ratio", "0")
        horn.change([], None)
        self.assertEqual(self.get("/proc/sys/vm/dirty_ratio"), "20")
        self.assertEqual(self.get("/proc/sys/vm/dirty_background_ratio"), "10")
        self.assertNotEqual(self.get("/proc/sys/vm/dirty_bytes"), "0")

    def test_policy_file_never_replaces_someone_elses(self):
        path = "/etc/firefox/policies/policies.json"
        with mock.patch.object(horn, "has_tool", lambda name: name == "firefox"):
            self.put(path, "{}")
            self.assertIn("browser-telemetry", horn.change(["browser-telemetry"], None))
            self.assertEqual(self.get(path), "{}")
            Path(horn.ROOT + path).unlink()
            self.assertEqual(horn.change(["browser-telemetry"], None), {})
            self.assertIn("DisableTelemetry", self.get(path))
            self.put("/proc/sys/kernel/random/boot_id", "boot-2")  # files survive a reboot
            horn.change([], None)
        self.assertFalse(Path(horn.ROOT + path).exists())

    def test_user_and_system_state_are_separate(self):
        store = {"kconf:kdeglobals|KDE|AnimationDurationFactor": "0.5"}
        with mock.patch.dict(horn.READERS, kconf=lambda n: store["kconf:" + n]), \
             mock.patch.dict(horn.WRITERS, kconf=lambda n, v: store.update({"kconf:" + n: v})), \
             mock.patch.object(horn, "has_tool", lambda name: name == "kwriteconfig6"), \
             mock.patch.dict("os.environ", XDG_CURRENT_DESKTOP="KDE"):
            horn.change(["animations", "swap"], None, "user")
            self.assertEqual(list(store.values()), ["0"])
            self.assertEqual(self.get("/proc/sys/vm/swappiness"), "60")
            horn.change([], None, "system")
            self.assertEqual(list(horn.load("user")["saved"]), ["animations"])
            horn.change([], None, "user")
        self.assertEqual(list(store.values()), ["0.5"])

    def test_startup_apps_switch_off_and_back(self):
        mine, system = horn.autostart_dirs()
        self.put("/etc/xdg/autostart/tray.desktop", "[Desktop Entry]\nName=Tray\n")
        self.put("/etc/xdg/autostart/org.kde.plasmashell.desktop", "[Desktop Entry]\nName=P\n")
        mine.mkdir(parents=True)
        own = "[Desktop Entry]\nName=Chat\nExec=chat\n"
        (mine / "chat.desktop").write_text(own)
        for name in ("tray.desktop", "chat.desktop"):
            horn.set_startup(name, False)
        self.assertEqual(horn.startup_apps(),
                         [("chat.desktop", "Chat", False), ("tray.desktop", "Tray", False)])
        for name in ("tray.desktop", "chat.desktop"):
            horn.set_startup(name, True)
        self.assertEqual((mine / "chat.desktop").read_text(), own)
        self.assertFalse((mine / "tray.desktop").exists())

    def test_off_after_a_reboot_leaves_the_rest_alone(self):
        self.put("/proc/sys/kernel/numa_balancing", "1")
        horn.change(["swap", "numa"], None)
        self.put("/proc/sys/kernel/random/boot_id", "boot-2")
        self.put("/proc/sys/kernel/numa_balancing", "1")
        horn.change(off=["swap"])
        self.assertEqual(self.get("/proc/sys/kernel/numa_balancing"), "1")
        self.assertEqual(horn.load()["wanted"], ["numa"])

    def test_drift_is_noticed(self):
        horn.change(["swap"])
        self.assertFalse(horn.drifted(horn.BY_ID["swap"]))
        self.put("/proc/sys/vm/swappiness", "42")
        self.assertTrue(horn.drifted(horn.BY_ID["swap"]))
        horn.change(["swap"])
        self.assertEqual(self.get("/proc/sys/vm/swappiness"), "150")
        horn.change([], None)
        self.assertEqual(self.get("/proc/sys/vm/swappiness"), "60")

    def test_startup_app_with_a_space_after_its_header(self):
        mine, _ = horn.autostart_dirs()
        mine.mkdir(parents=True)
        (mine / "a.desktop").write_text("[Desktop Entry] \nName=A\n")
        horn.set_startup("a.desktop", False)
        self.assertEqual(horn.startup_apps(), [("a.desktop", "A", False)])

    def test_broken_autostart_link_is_skipped(self):
        mine, _ = horn.autostart_dirs()
        mine.mkdir(parents=True)
        (mine / "gone.desktop").symlink_to("/nowhere")
        self.assertEqual(horn.startup_apps(), [])

    def test_mouse_with_two_devices_and_unplugged_mouse(self):
        flat = {"a": False, "b": False}
        name = "Mouse"

        def fake(*cmd):
            if "devicesSysNames" in cmd:
                return "as 2 \"event1\" \"event2\"" if flat else "as 0"
            device = "a" if cmd[4].endswith("1") else "b"
            if "set-property" in cmd:
                flat[device] = "Flat" in cmd[6]
                return ""
            answers = {"pointer": "b true", "touchpad": "b false", "name": f's "{name}"',
                       "supportsPointerAccelerationProfileFlat": "b true",
                       "pointerAccelerationProfileFlat": f"b {str(flat[device]).lower()}"}
            return answers[cmd[6]]
        with mock.patch.object(horn, "tool", fake), \
             mock.patch.object(horn, "has_tool", lambda n: True), \
             mock.patch.dict("os.environ", XDG_CURRENT_DESKTOP="KDE"):
            self.assertEqual(horn.change(["raw-pointer"], None, "user"), {})
            self.assertEqual(flat, {"a": True, "b": True})
            flat.clear()  # unplugged: the original must not be forgotten
            self.assertIn("raw-pointer", horn.change([], None, "user"))
            self.assertIn("raw-pointer", horn.load("user")["saved"])
            flat.update(a=True, b=True)
            self.assertEqual(horn.change([], None, "user"), {})
            self.assertEqual(flat, {"a": False, "b": False})

    def test_value_changes_lists_only_real_changes_and_groups_cores(self):
        for n in range(3):
            self.put(f"/sys/devices/system/cpu/cpu{n}/cpuidle/state2/disable", "1")
        saved = {f"/sys/devices/system/cpu/cpu{n}/cpuidle/state2/disable": "0" for n in range(3)}
        saved["/proc/sys/vm/swappiness"] = "60"  # still 60
        self.assertEqual(horn.value_changes(saved),
                         [("devices/system/cpu/cpu*/cpuidle/state*/disable", "0", "1", 3)])

    def test_difference_always_gives_a_number(self):
        for off, on, text in (([100, 110, 900], [50, 700, 45], "55% faster"),
                              ([50, 55], [100, 110], "100% slower"),
                              ([100, 100], [98, 103], "2.0% faster"), ([50, 60], [50, 50], "same")):
            self.assertEqual(horn.difference_text(horn.difference(off, on)), text)

    def test_compare_measures_both_sides_and_leaves_the_tweaks_on(self):
        self.assertEqual(horn.change(["swap", "max-maps"]), {})
        wanted = horn.load()["wanted"]

        def values():
            return dict.fromkeys(horn.SPEEDS, float(self.get("/proc/sys/vm/swappiness")))
        with mock.patch.object(horn, "measure_all", values), mock.patch.object(horn.time, "sleep"):
            data = horn.compare(2)
            self.assertEqual((data["off"]["wake"], data["on"]["wake"]), ([60, 60], [150, 150]))
            with mock.patch.object(horn, "measure_all", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    horn.compare(2)
        self.assertEqual(self.get("/proc/sys/vm/swappiness"), "150")
        self.assertEqual((horn.load()["wanted"], set(horn.load()["saved"])), (wanted, set(wanted)))
        horn.change([], None)
        self.assertEqual(self.get("/proc/sys/vm/swappiness"), "60")

    def test_real_measurements_work(self):
        self.assertTrue(all(v > 0 for v in horn.measure_all().values()))

    def test_root_never_starts_another_appimage(self):
        with mock.patch.dict(horn.os.environ, APPIMAGE="/opt/Other.AppImage", APPDIR="/tmp/.mount_Other"):
            self.assertNotIn("/opt/Other.AppImage", horn.self_command())
        with mock.patch.dict(horn.os.environ, APPIMAGE="/opt/Horn.AppImage",
                             APPDIR=str(Path(horn.__file__).resolve().parent)):
            self.assertEqual(horn.self_command(), ["/opt/Horn.AppImage"])

    # ----- launchers -----

    def launcher_game(self, launcher):
        found, problems = horn_launchers.games()
        self.assertEqual(problems, [])
        return next(g for g in found if g.launcher == launcher)

    def switch(self, launcher, file, expected, command=("horn", "run", "--"), saved=str):
        """Add Horn, compare the setting, remove Horn, and expect the old setting. saved() rewrites the
        file the way the launcher does."""
        file = horn_launchers.home(file)
        old = self.launcher_game(launcher).get()
        with mock.patch.object(horn, "own_processes", lambda _: []):
            horn_launchers.add(self.launcher_game(launcher), list(command))
            Path(file).write_text(saved(Path(file).read_text()))
            game = self.launcher_game(launcher)
            self.assertEqual((game.get(), horn_launchers.state(game)), (expected, "on"))
            changed = Path(file).read_text()
            horn_launchers.add(game, list(command))  # a second press changes nothing
            self.assertEqual(Path(file).read_text(), changed)
            self.assertEqual(horn_launchers.remove_all(), {})
        self.assertEqual(self.launcher_game(launcher).get() or None, old or None)
        return changed

    def home_file(self, path, text):
        file = Path(horn_launchers.home(path))
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def steam(self, root, options):
        self.home_file(root + "/steamapps/libraryfolders.vdf", '"libraryfolders"\n{\n}\n')
        self.home_file(root + "/steamapps/appmanifest_10.acf",
                       '"AppState"\n{\n\t"appid"\t\t"10"\n\t"name"\t\t"Counter-Strike"\n}\n')
        self.home_file(root + "/userdata/7/config/localconfig.vdf",
                       '"UserLocalConfigStore"\n{\n\t"Software"\n\t{\n\t\t"valve"\n\t\t{\n\t\t\t"Steam"\n'
                       '\t\t\t{\n\t\t\t\t"apps"\n\t\t\t\t{\n\t\t\t\t\t"20"\n\t\t\t\t\t{\n\t\t\t\t\t}\n'
                       + options + '\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n\t"other"\t\t"a \\"{\\" b"\n}\n')

    def test_steam_run_command(self):
        root, file = ".local/share/Steam", ".local/share/Steam/userdata/7/config/localconfig.vdf"
        entry = '\t\t\t\t\t"10"\n\t\t\t\t\t{\n\t\t\t\t\t\t"LaunchOptions"\t\t"%s"\n\t\t\t\t\t}\n'
        for options, expected in (
                ("", "horn run -- %command%"),
                (entry % "-novid", "horn run -- %command% -novid"),
                (entry % "A=\\\"x y\\\" %command% -w", 'A="x y" horn run -- %command% -w')):
            self.steam(root, options)
            before = Path(horn_launchers.home(file)).read_text()
            self.switch("Steam", file, expected)
            if options:
                self.assertEqual(Path(horn_launchers.home(file)).read_text(), before)

    def test_open_steam_is_not_changed(self):
        self.steam(".local/share/Steam", "")
        with mock.patch.object(horn, "own_processes", lambda _: [1]), self.assertRaises(ValueError):
            horn_launchers.add(self.launcher_game("Steam"), ["horn", "run", "--"])
        self.assertIsNone(self.launcher_game("Steam").get())

    def test_flatpak_steam_gets_settings_and_not_horn(self):
        root = ".var/app/com.valvesoftware.Steam/.local/share/Steam"
        self.steam(root, "")
        self.switch("Steam", root + "/userdata/7/config/localconfig.vdf",
                    "env MESA_SHADER_CACHE_MAX_SIZE=12G mesa_glthread=true %command%")

    def test_user_edits_survive_removal(self):
        self.steam(".local/share/Steam", "")
        with mock.patch.object(horn, "own_processes", lambda _: []):
            horn_launchers.add(self.launcher_game("Steam"), ["horn", "run", "--"])
            game = self.launcher_game("Steam")
            game.put(game.get() + " -novid")
            horn_launchers.remove(game)
        self.assertEqual(self.launcher_game("Steam").get(), "%command% -novid")

    def test_heroic_run_command(self):
        root = ".config/heroic/"
        self.home_file(root + "legendaryConfig/legendary/installed.json", '{"Fox": {"title": "Fox Game"}}')
        self.home_file(root + "config.json", '{"defaultSettings": {"wrapperOptions": [{"exe": "x", "args": ""}]}}')
        changed = self.switch("Heroic", root + "GamesConfig/Fox.json",
                              [{"exe": "horn", "args": "run --"}, {"exe": "x", "args": ""}])
        self.assertIn('"explicit": true', changed)

    def lutris_game(self, root, text):
        self.home_file(root + "games/fox-1.yml", text)
        Path(horn_launchers.home(root + "pga.db")).unlink(missing_ok=True)
        db = horn_launchers.sqlite3.connect(horn_launchers.home(root + "pga.db"))
        db.execute("CREATE TABLE games (name, configpath, installed, runner)")
        db.execute("INSERT INTO games VALUES ('Fox', 'fox-1', 1, 'linux')")
        db.commit()
        db.close()

    def test_lutris_run_command(self):
        root = ".local/share/lutris/"
        for text in ("game:\n  exe: /g\nsystem: {}\n", "game:\n  exe: /g\n",
                     "system:\n  env:\n    A: b\n  prefix_command: 'mangohud'\ngame:\n  exe: /g\n"):
            self.lutris_game(root, text)
            changed = self.switch("Lutris", root + "games/fox-1.yml",
                                  "horn run -- mangohud" if "mangohud" in text else "horn run --")
            self.assertIn("  exe: /g\n", changed)
            self.assertIn('\n  prefix_command: "horn run --', "\n" + changed)

    def test_bottles_run_command(self):
        root = ".var/app/com.usebottles.bottles/data/bottles/bottles/B/bottle.yml"
        self.home_file(root, "Name: B\nExternal_Programs:\n  ab-1:\n    arguments: ''\n    name: Fox\n"
                             "    path: C:\\fox.exe\nRunner: wine\n")
        changed = self.switch("Bottles", root,
                              "env MESA_SHADER_CACHE_MAX_SIZE=12G mesa_glthread=true %command%")
        self.assertIn("    name: Fox\n    path: C:\\fox.exe\nRunner: wine\n", changed)

    def test_bottles_file_as_bottles_writes_it(self):
        """4 spaces, and long values on two lines, in each of YAML's three styles."""
        root = ".var/app/com.usebottles.bottles/data/bottles/bottles/B/bottle.yml"
        command = "env MESA_SHADER_CACHE_MAX_SIZE=12G mesa_glthread=true %command%"
        for first, second in (("", ""), ("'", "'"), ('"', '"')):
            old = "External_Programs:\n    ab-1:\n        arguments: ''\n        name: Fox\nName: B\n"
            self.home_file(root, old)
            split = command.replace(" mesa", ("\\\n            \\ " if first == '"' else "\n            ") + "mesa")
            changed = self.switch("Bottles", root, command, saved=lambda text: text.replace(
                f'"{command}"', first + split + second))
            self.assertIn("\n            ", changed)
            self.assertEqual(self.launcher_game("Bottles").get(), "")
            self.assertEqual(Path(horn_launchers.home(root)).read_text(), old.replace("''", '""'))

    def test_prism_run_command(self):
        root = ".local/share/PrismLauncher/"
        self.home_file(root + "prismlauncher.cfg", "[General]\nPreLaunchCommand=hello\nInstanceDir=instances\n")
        self.home_file(root + "instances/a/instance.cfg", "[General]\nOverrideCommands=false\nname=Fox\n")
        changed = self.switch("Prism Launcher", root + "instances/a/instance.cfg", "horn run --")
        self.assertIn("PreLaunchCommand=hello\n", changed)

    def test_yaml_letters(self):
        self.assertEqual(horn_launchers.yaml_get('name: "Pok\\xE9mon \\U0001F525 C:\\\\xE9"\n', ["name"]),
                         "Pok\u00e9mon \U0001f525 C:\\xE9")

    def test_prism_puts_the_command_in_quotes(self):
        root = ".var/app/org.prismlauncher.PrismLauncher/data/PrismLauncher/"
        file = root + "instances/a/instance.cfg"
        self.home_file(root + "prismlauncher.cfg", '[General]\nWrapperCommand="x --a=\\"b c\\""\n')
        self.home_file(file, "[General]\nOverrideCommands=false\nname=Fox\n")
        changed = self.switch("Prism Launcher", file,
                              'env MESA_SHADER_CACHE_MAX_SIZE=12G mesa_glthread=true x --a="b c"')
        self.assertIn('WrapperCommand="env MESA', changed)
        self.assertIn("OverrideCommands=false", Path(horn_launchers.home(file)).read_text())

    def test_lutris_keeps_the_wrapper_of_the_runner(self):
        root = ".local/share/lutris/"
        self.home_file(root + "system.yml", "system:\n  prefix_command: other\n")
        self.home_file(root + "runners/linux.yml", "system:\n  prefix_command: mangohud\n")
        self.lutris_game(root, "game:\n  exe: /g\n")
        self.switch("Lutris", root + "games/fox-1.yml", "horn run -- mangohud")

    def test_uninstalled_steam_game_lets_go_of_horn(self):
        self.steam(".local/share/Steam", "")
        with mock.patch.object(horn, "own_processes", lambda _: []):
            game = self.launcher_game("Steam")
            horn_launchers.add(game, ["horn", "run", "--"])
            Path(horn_launchers.home(".local/share/Steam/steamapps/appmanifest_10.acf")).unlink()
            self.assertEqual(horn_launchers.remove_all(), {})
        self.assertEqual(game.get(), "")
        self.assertEqual(horn_launchers.read_json(horn_launchers.notes_file()), {})

    def card(self, number, address, vendor, device, memory=None, discrete=False):
        real = f"/sys/devices/pci0000:00/{address}"
        if discrete:
            self.put(real + "/mem_busy_percent", "0")
        self.put(real + "/vendor", vendor)
        self.put(real + "/device", device)
        if memory:
            self.put(real + "/mem_info_vram_total", str(memory))
        link = Path(horn.ROOT + f"/sys/class/drm/card{number}")
        link.mkdir(parents=True)
        (link / "device").symlink_to(horn.ROOT + real)
        return real

    def test_amd_card_wins_over_nvidia(self):
        self.card(0, "0000:01:00.0", "0x10de", "0x2684")
        self.assertIn("__GL_MaxFramesAllowed", horn.card_env({}))
        self.assertNotIn("DRI_PRIME", horn.card_env({}))  # NVIDIA only: nothing to choose
        self.assertTrue(horn.in_profile(horn.BY_ID["nvidia-power"], "extreme"))
        self.card(1, "0000:0c:00.0", "0x1002", "0x164e", 32 << 30)  # built into the CPU
        self.card(2, "0000:03:00.0", "0x1002", "0x744c", 24 << 30, True)
        env = horn.card_env({})
        self.assertEqual(env["DRI_PRIME"], "pci-0000_03_00_0")
        self.assertEqual(env["MESA_VK_DEVICE_SELECT"], "1002:744c")
        self.assertEqual(env["__GLX_VENDOR_LIBRARY_NAME"], "mesa")
        self.assertNotIn("__GL_MaxFramesAllowed", env)
        self.assertFalse(horn.in_profile(horn.BY_ID["nvidia-power"], "extreme"))
        self.assertTrue(horn.in_profile(horn.BY_ID["amd-power"], "extreme"))
        self.assertNotIn("DRI_PRIME", horn.card_env({"__NV_PRIME_RENDER_OFFLOAD": "1"}))
        self.assertEqual(horn.card_env({}, any_card=True)["MESA_VK_DEVICE_SELECT"], "10de:2684")

    def test_laptop_games_move_to_the_nvidia_card(self):
        self.card(0, "0000:00:02.0", "0x8086", "0x46a6")
        self.assertEqual(horn.card_env({}), {})  # one card: nothing to choose
        self.card(1, "0000:01:00.0", "0x10de", "0x28a0")
        self.assertEqual(horn.card_env({})["DRI_PRIME"], "pci-0000_01_00_0")  # open Mesa driver
        self.put("/sys/module/nvidia/version", "580")
        env = horn.card_env({})
        self.assertEqual(env["__NV_PRIME_RENDER_OFFLOAD"], "1")
        self.assertEqual(env["__GLX_VENDOR_LIBRARY_NAME"], "nvidia")
        self.assertNotIn("DRI_PRIME", env)
        self.assertNotIn("__NV_PRIME_RENDER_OFFLOAD", horn.card_env({"DRI_PRIME": "0"}))

    def test_amd_and_nvidia_laptop_follows_the_choice(self):
        self.put("/sys/module/nvidia/version", "580")
        self.card(0, "0000:05:00.0", "0x1002", "0x1900", 512 << 20)
        self.card(1, "0000:01:00.0", "0x10de", "0x28a0")
        self.assertEqual(horn.card_env({})["DRI_PRIME"], "pci-0000_05_00_0")
        self.assertEqual(horn.card_env({}, any_card=True)["__NV_PRIME_RENDER_OFFLOAD"], "1")

    def test_arc_card_wins_over_integrated_and_gets_its_rated_power(self):
        self.card(0, "0000:00:02.0", "0x8086", "0x46a6")
        arc = self.card(1, "0000:03:00.0", "0x8086", "0x56a0")
        self.assertEqual(horn.card_env({})["MESA_VK_DEVICE_SELECT"], "8086:56a0")
        self.put(arc + "/hwmon/hwmon2/power1_rated_max", "190000000")
        self.put(arc + "/hwmon/hwmon2/power1_max", "0")
        self.assertEqual(horn.arc_power(), [])  # 0 is "no limit", which is better
        self.put(arc + "/hwmon/hwmon2/power1_max", "120000000")
        self.assertEqual(horn.change(["intel-gpu"]), {})
        self.assertEqual(self.get(arc + "/hwmon/hwmon2/power1_max"), "190000000")

    def test_nvidia_clock_lock_and_release(self):
        calls = []

        def smi(*cmd):
            calls.append(cmd[1:])
            return "0, 2100, 300.00\n1, [N/A], [N/A]\n"
        with mock.patch.object(horn, "tool", smi), mock.patch.object(horn, "has_tool", bool):
            self.assertEqual(horn.change(["nvidia-clock"]), {})
            self.assertIn(("-i", "0", "-lgc", "2100,2100"), calls)
            self.assertTrue(horn.is_live(horn.BY_ID["nvidia-clock"]))
            self.assertEqual(horn.change([], None), {})
            self.assertEqual(calls[-1], ("-i", "0", "-rgc"))
            self.assertFalse(horn.is_live(horn.BY_ID["nvidia-clock"]))

    def test_asus_laptop_limits(self):
        base = "/sys/class/firmware-attributes/asus-armoury/attributes/"
        for name, now, most in (("nv_dynamic_boost", "5", "25"), ("nv_temp_target", "75", "87"),
                                ("ppt_pl1_spl", "45", "80")):
            self.put(f"{base}{name}/current_value", now)
            self.put(f"{base}{name}/max_value", most)
        self.assertEqual(horn.change(["nvidia-laptop", "chip-power"]), {})
        self.assertEqual(self.get(base + "nv_dynamic_boost/current_value"), "25")
        self.assertEqual(self.get(base + "ppt_pl1_spl/current_value"), "80")
        self.assertEqual(horn.change([], None), {})
        self.assertEqual(self.get(base + "nv_temp_target/current_value"), "75")

    def test_dynamic_boost_is_only_for_laptops(self):
        with mock.patch.object(horn, "units", lambda *a: lambda: [("unit:x", "on")]):
            self.put("/sys/class/dmi/id/chassis_type", "3")
            self.assertEqual(horn.nvidia_boost(), [])
            self.put("/sys/class/dmi/id/chassis_type", "10")
            self.assertEqual(horn.nvidia_boost(), [("unit:x", "on")])

    def test_graphics_cards_have_their_own_sleep_switch(self):
        for address, kind in (("0000:01:00.0", "0x030200"), ("0000:02:00.0", "0x010802")):
            self.put(f"/sys/bus/pci/devices/{address}/class", kind)
            self.put(f"/sys/bus/pci/devices/{address}/power/control", "auto")
        self.assertEqual([len(horn.targets(horn.BY_ID[i])) for i in ("gpu-sleep", "pci-sleep")], [1, 1])
        self.assertEqual(horn.change(["gpu-sleep"]), {})
        self.assertEqual(self.get("/sys/bus/pci/devices/0000:01:00.0/power/control"), "on")
        self.assertEqual(self.get("/sys/bus/pci/devices/0000:02:00.0/power/control"), "auto")

    def test_boot_flags_follow_the_loaded_driver(self):
        self.put("/sys/module/nvidia/version", "580")
        drivers = {f.split(".")[0] for f, _ in horn.boot_flags()}
        self.assertIn("nvidia", drivers)
        self.assertFalse(drivers & {"amdgpu", "i915", "xe"})

    def test_server_profile(self):
        self.assertEqual(horn.SERVER - set(horn.BY_ID), set())
        server = [t for t in horn.TWEAKS if t.group == "Server"]
        self.assertTrue(all(t.id in horn.SERVER for t in server))
        self.assertFalse(any(horn.in_profile(t, "extreme") for t in server))
        self.assertTrue(all(t.level < 3 for t in horn.TWEAKS if t.id in horn.SERVER))
        chassis = "/sys/class/dmi/id/chassis_type"
        self.put(chassis, "3")
        self.assertTrue(horn.in_profile(horn.BY_ID["srv-awake"], "server"))
        self.put(chassis, "10")
        self.assertFalse(horn.in_profile(horn.BY_ID["srv-awake"], "server"))

    def test_server_tweaks_apply_and_revert(self):
        self.put("/proc/sys/net/core/somaxconn", "4096")
        self.put("/proc/sys/net/core/rmem_default", "4194304")
        ids = ["srv-memlock", "srv-connections", "srv-udp"]
        self.assertEqual(horn.change(ids), {})
        self.assertEqual(self.get("/proc/sys/net/core/somaxconn"), "65535")
        self.assertEqual(self.get("/proc/sys/net/core/rmem_default"), "4194304")  # never lowered
        limits = Path(horn.ROOT + "/etc/security/limits.d/90-horn.conf")
        self.assertIn("memlock unlimited", limits.read_text())
        self.assertEqual(horn.change([], None), {})
        self.assertFalse(limits.exists())
        self.assertEqual(self.get("/proc/sys/net/core/somaxconn"), "4096")

    def test_amd_integrated_memory_flag_fits_the_pc(self):
        self.put("/proc/meminfo", "MemTotal:       67108864 kB\n")
        self.assertFalse(any(f.startswith("ttm.") for f, _ in horn.boot_flags()))
        self.card(0, "0000:05:00.0", "0x1002", "0x1900", 512 << 20)
        with mock.patch.object(horn.os, "sysconf", lambda _: 4096):
            self.assertIn("ttm.pages_limit=12582912", dict(horn.boot_flags()))  # 48 of 64 GB

    def test_window_helpers_work_without_systemd(self):
        with mock.patch.object(horn, "has_tool", lambda _: False):
            self.assertFalse(horn.persistent())

    def system(self, os_release, *tools):
        self.put("/etc/os-release", os_release)
        patch = mock.patch.object(horn, "has_tool", lambda t: t in tools)
        patch.start()
        self.addCleanup(patch.stop)

    def app(self, title):
        return next(a for group in horn_apps.APPS.values() for a in group if a.title == title)

    def test_apps_use_the_systems_own_package_manager(self):
        # Zypper and apt can be installed on Arch, but using them there breaks it.
        self.system("ID=cachyos\nID_LIKE=arch\n", "pacman", "paru", "zypper", "apt", "flatpak")
        self.assertEqual(horn_apps.source(self.app("VLC")), ("pacman", "vlc"))
        self.assertEqual(horn_apps.commands([self.app("VLC"), self.app("ArtCraft")], "krita"),
                         ["sudo pacman -S --needed vlc", "paru -S --needed artcraft krita"])

    def test_apps_on_ubuntu_and_unknown_systems(self):
        self.system('ID=ubuntu\nID_LIKE=debian\n', "apt", "flatpak")
        self.assertIsNone(horn_apps.source(self.app("ArtCraft")))
        cmds = horn_apps.commands([self.app("VLC"), self.app("Discord")])
        self.assertEqual(cmds[:2], ["sudo apt update", "sudo apt install vlc"])
        self.assertIn("com.discordapp.Discord", cmds[-1])
        self.put("/etc/os-release", "ID=nixos\n")
        self.assertEqual(horn_apps.source(self.app("VLC")), ("flatpak", "org.videolan.VLC"))
        with self.assertRaises(ValueError):
            horn_apps.commands([], "krita")

    def test_systems_with_read_only_files_use_flatpak(self):
        self.system("ID=steamos\nID_LIKE=arch\n", "pacman", "flatpak")
        self.assertEqual(horn_apps.source(self.app("VLC"))[0], "flatpak")
        self.system("ID=bazzite\nID_LIKE=fedora\n", "dnf", "flatpak")
        self.put("/run/ostree-booted", "")
        self.assertEqual(horn_apps.source(self.app("VLC"))[0], "flatpak")

    def test_a_package_the_system_lacks_does_not_stop_the_rest(self):
        self.system("ID=debian\n", "apt", "flatpak")
        with mock.patch.object(horn_apps, "available", lambda _: {"vlc"}):
            cmds = horn_apps.commands([self.app("VLC"), self.app("Lutris")])
        self.assertIn("sudo apt install vlc", cmds)
        self.assertIn("net.lutris.Lutris", cmds[-1])

    def test_typed_package_names_cannot_run_commands(self):
        self.system("ID=arch\n", "pacman")
        for bad in ("vlc;reboot", "$(reboot)", "--overwrite=*", "a&&b", "`id`", "vlc-"):
            with self.assertRaises(ValueError):
                horn_apps.commands([], bad)
        self.assertEqual(horn_apps.commands([], ""), [])

    def test_single_amd_card_is_left_as_default(self):
        self.card(0, "0000:03:00.0", "0x1002", "0x744c", 24 << 30, True)
        self.assertEqual(horn.card_env({}), {"AMD_VULKAN_ICD": "RADV"})

    def test_amd_tweaks_apply_and_revert(self):
        amd = self.card(0, "0000:03:00.0", "0x1002", "0x744c", 24 << 30, True)
        nvidia = self.card(1, "0000:01:00.0", "0x10de", "0x2684")
        for card in (amd, nvidia):
            self.put(card + "/hwmon/hwmon3/power1_cap", "300000000")
            self.put(card + "/hwmon/hwmon3/power1_cap_max", "350000000")
        status = "/sys/devices/system/cpu/amd_pstate/status"
        x3d = "/sys/bus/platform/drivers/amd_x3d_vcache/AMDI0101:00/amd_x3d_mode"
        self.put(status, "passive")
        self.put(x3d, "frequency")
        ids = ["amd-pstate", "amd-x3d", "amd-power"]
        self.assertEqual(horn.change(ids), {})
        self.assertEqual([self.get(status), self.get(x3d)], ["active", "cache"])
        self.assertEqual(self.get(amd + "/hwmon/hwmon3/power1_cap"), "350000000")
        self.assertEqual(self.get(nvidia + "/hwmon/hwmon3/power1_cap"), "300000000")
        self.assertEqual(horn.change([], None), {})
        self.assertEqual([self.get(status), self.get(x3d)], ["passive", "frequency"])
        self.assertEqual(self.get(amd + "/hwmon/hwmon3/power1_cap"), "300000000")

    def test_intel_integrated_graphics(self):
        self.card(0, "0000:00:02.0", "0x8086", "0x46a6")
        card = "/sys/class/drm/card0"
        for name, value in {"gt_RP0_freq_mhz": "1400", "gt_max_freq_mhz": "900",
                            "gt_boost_freq_mhz": "1400", "gt/gt0/slpc_ignore_eff_freq": "1",
                            "gt/gt0/slpc_power_profile": "base    [power_saving]"}.items():
            self.put(f"{card}/{name}", value)
        for zone, rated, limit in (("intel-rapl", "28000000", "64000000"),
                                   ("intel-rapl-mmio", "28000000", "20000000")):
            for name, value in {"name": "package-0", "constraint_0_name": "long_term",
                                "constraint_0_max_power_uw": rated,
                                "constraint_0_power_limit_uw": limit}.items():
                self.put(f"/sys/class/powercap/{zone}:0/{name}", value)
        self.assertTrue(horn.only_integrated())
        self.assertFalse(horn.in_profile(horn.BY_ID["cpu-pin-clock"], "extreme"))
        self.assertEqual(horn.change(["intel-gpu", "chip-power"]), {})
        self.assertEqual(self.get(card + "/gt_max_freq_mhz"), "1400")
        self.assertEqual(self.get(card + "/gt/gt0/slpc_power_profile"), "base")
        limit = "/sys/class/powercap/{}:0/constraint_0_power_limit_uw"
        self.assertEqual(self.get(limit.format("intel-rapl-mmio")), "28000000")
        self.assertEqual(self.get(limit.format("intel-rapl")), "64000000")  # never lowered
        self.assertEqual(horn.change([], None), {})
        self.assertEqual(self.get(card + "/gt_max_freq_mhz"), "900")
        self.assertEqual(self.get(card + "/gt/gt0/slpc_power_profile"), "power_saving")
        self.assertEqual(self.get(limit.format("intel-rapl-mmio")), "20000000")

    def test_integrated_or_not(self):
        self.card(0, "0000:00:02.0", "0x8086", "0x46a6")
        self.card(1, "0000:03:00.0", "0x8086", "0x56a0")  # Arc
        self.card(2, "0000:04:00.0", "0x1002", "0x15bf", 4 << 30)
        self.card(3, "0000:05:00.0", "0x1002", "0x744c", 24 << 30, True)
        self.assertEqual({c.device: c.integrated for c in horn.graphics_cards()},
                         {"0x46a6": True, "0x56a0": False, "0x15bf": True, "0x744c": False})
        self.assertFalse(horn.only_integrated())
        self.assertTrue(horn.in_profile(horn.BY_ID["cpu-pin-clock"], "extreme"))

    def test_amd_laptop_panel(self):
        path = "/sys/class/drm/card1-eDP-1/amdgpu/panel_power_savings"
        self.put(path, "3")
        horn.change(["amd-panel"])
        self.assertEqual(self.get(path), "0")
        horn.change([], None)
        self.assertEqual(self.get(path), "3")

    def test_disabled_amd_pstate_is_not_offered(self):
        self.put("/sys/devices/system/cpu/amd_pstate/status", "disable")
        self.assertEqual(horn.targets(horn.BY_ID["amd-pstate"]), [])

    def test_cpu_list(self):
        self.assertEqual(horn.cpu_list("\n"), set())
        self.assertEqual(horn.cpu_list("0-2,8\n"), {0, 1, 2, 8})

    def test_debounce_keeps_other_quirks(self):
        mine = "[My mouse]\nMatchName=Thing\nModelBouncingKeys=1"  # no final newline
        self.put(horn.QUIRKS, mine)
        horn.change(["debounce"], None)
        horn.change(["debounce"], None)
        text = self.get(horn.QUIRKS)
        self.assertTrue(text.startswith(mine + "\n# >>> horn"))
        self.assertEqual(text.count("MatchUdevType=mouse"), 1)
        horn.change([], None)
        self.assertEqual(self.get(horn.QUIRKS), mine + "\n")

    def test_debounce_file_removed_when_only_ours(self):
        horn.change(["debounce"], None)
        horn.change([], None)
        self.assertFalse(Path(horn.ROOT + horn.QUIRKS).exists())

    def test_reboot(self):
        horn.change(["swap", "debounce"], None)
        self.put("/proc/sys/kernel/random/boot_id", "boot-2")
        self.put("/proc/sys/vm/swappiness", "80")
        state = horn.load()
        self.assertEqual(list(state["saved"]), ["debounce"])
        self.assertEqual(horn.change(state["wanted"]), {})
        self.assertEqual(self.get("/proc/sys/vm/swappiness"), "150")
        horn.change([], None)
        self.assertEqual(self.get("/proc/sys/vm/swappiness"), "80")
        self.assertFalse(Path(horn.ROOT + horn.QUIRKS).exists())

    def test_failed_write_is_reported_and_failed_revert_is_kept(self):
        real = horn.write

        def broken(path, value):
            if path.endswith("swappiness"):
                raise OSError("denied")
            real(path, value)
        with mock.patch.object(horn, "write", broken):
            self.assertIn("denied", horn.change(["swap"], None)["swap"][0])
        horn.change(["swap"], None)
        with mock.patch.object(horn, "write", broken):
            self.assertIn("swap", horn.change([], None))
        self.assertIn("swap", horn.load()["saved"])
        self.assertEqual(horn.change([], None), {})
        self.assertEqual(self.get("/proc/sys/vm/swappiness"), "60")

    def test_only_rivals_write_the_same_knob(self):
        seen = {}
        with mock.patch.object(horn, "ROOT", ""):  # read-only look at the real machine
            for t in horn.TWEAKS:
                for path, _ in horn.targets(t):
                    self.assertLessEqual(seen.get(path, set()), horn.rivals([t.id]), f"{t.id}: {path}")
                    seen.setdefault(path, set()).add(t.id)

    def laptop(self, end="100"):
        self.put("/sys/class/power_supply/BAT0/charge_control_end_threshold", end)
        self.put("/sys/class/power_supply/BAT0/charge_control_start_threshold", "0")
        self.put(CPU0 + "scaling_driver", "intel_pstate")
        self.put(CPU0 + "energy_performance_available_preferences", "performance balance_power power")
        for name, kind in (("1-1", "03"), ("1-2", "0e")):
            self.put(f"/sys/bus/usb/devices/{name}/power/control", "on")
            self.put(f"/sys/bus/usb/devices/{name}/{name}:1.0/bInterfaceClass", kind)

    def test_battery_and_speed_tweaks_replace_each_other(self):
        self.laptop()
        self.assertEqual(horn.change(["cpu-performance", "swap"]), {})
        self.assertEqual(horn.change(["bat-cpu"]), {})
        self.assertEqual(horn.load()["wanted"], ["swap", "bat-cpu"])
        self.assertEqual(self.get(CPU0 + "energy_performance_preference"), "power")
        self.assertEqual(self.get(CPU0 + "scaling_governor"), "powersave")
        self.assertEqual(horn.change(["cpu-performance", "bat-cpu"], None), {})  # both at once
        self.assertEqual(horn.load()["wanted"], ["bat-cpu"])
        self.assertEqual(horn.change(["cpu-performance"]), {})
        self.assertEqual(horn.load()["wanted"], ["cpu-performance"])
        self.assertEqual(horn.change([], None), {})
        self.assertEqual(self.get(CPU0 + "energy_performance_preference"), "balance_power")

    def test_battery_profile(self):
        ids = [t.id for t in horn.TWEAKS if horn.in_profile(t, "battery")]
        self.assertEqual(horn.BATTERY, set(ids))
        self.assertFalse(horn.rivals(ids) & set(ids))
        for t in horn.TWEAKS:
            if t.group == "Battery":
                self.assertFalse(any(horn.in_profile(t, p) for p in ("safe", "gaming", "extreme", "server")))
                self.assertEqual(horn.targets(t), [])  # this PC has no battery

    def test_mouse_never_sleeps(self):
        self.laptop()
        self.assertEqual(horn.targets(horn.BY_ID["bat-usb"]), [("/sys/bus/usb/devices/1-2/power/control", "auto")])

    def test_charge_limit_goes_back_after_a_restart(self):
        self.laptop()
        end = "/sys/class/power_supply/BAT0/charge_control_end_threshold"
        self.assertEqual(horn.change(["bat-charge"]), {})
        self.put("/proc/sys/kernel/random/boot_id", "boot-2")  # the battery still says 80
        self.assertEqual(horn.change(["bat-charge"]), {})
        self.assertEqual(horn.change([], None), {})
        self.assertEqual(self.get(end), "100")

    SWAP, GOVERNOR = "/proc/sys/vm/swappiness", CPU0 + "scaling_governor"

    def test_automatic_tweaks_leave_the_users_choice_alone(self):
        horn.change(["swap"])
        horn.change(auto=[["cpu-performance"], []])
        self.assertEqual(self.get(self.GOVERNOR), "performance")
        self.assertEqual(horn.load()["wanted"], ["swap"])
        horn.change(auto=[[], []])
        self.assertEqual(self.get(self.GOVERNOR), "powersave")
        self.assertEqual(self.get(self.SWAP), "150")

    def test_automatic_tweaks_pause_their_rivals(self):
        self.put("/sys/class/power_supply/BAT0/type", "Battery")
        self.put(CPU0 + "scaling_driver", "intel_pstate")
        horn.change(["cpu-performance"])
        horn.change(auto=[["bat-cpu"], []])
        self.assertEqual(self.get(self.GOVERNOR), "powersave")
        self.assertEqual(set(horn.load()["saved"]), {"bat-cpu"})
        self.assertEqual(horn.status_of(horn.BY_ID["cpu-performance"], {"system": horn.load()}), "paused")
        # A game wins over the battery, and brings the user's own switch back.
        horn.change(auto=[["bat-cpu"], ["cpu-performance"]])
        self.assertEqual(self.get(self.GOVERNOR), "performance")
        horn.change(auto=[])
        self.assertEqual(self.get(self.GOVERNOR), "performance")
        horn.change([], None)
        self.assertEqual(self.get(self.GOVERNOR), "powersave")

    def test_reset_and_off_while_automatic_tweaks_are_on(self):
        horn.change(["swap"], auto=[["swap"], []])
        horn.change(off=["swap"])
        self.assertEqual(self.get(self.SWAP), "150")  # still wanted by the profile
        horn.change([], None)
        horn.change(auto=[])
        self.assertEqual((self.get(self.SWAP), horn.load()["saved"]), ("60", {}))

    def test_automatic_tweaks_end_at_a_restart(self):
        horn.change(["swap"], auto=[["cpu-performance"], []])
        self.put("/proc/sys/kernel/random/boot_id", "boot-2")
        self.assertEqual(horn.effective(horn.load()), {"swap"})

    def test_only_quick_tweaks_switch_by_themselves(self):
        self.put("/sys/class/power_supply/BAT0/charge_control_end_threshold", "100")
        ids = {i for p in horn.PROFILES for i in horn.layer(p)}
        self.assertIn("swap", ids)
        self.assertEqual(ids & {"debounce", "bat-charge", "srv-awake", "srv-memlock"}, set())
        self.assertEqual(horn.layer(None), [])

    def test_power_source(self):
        base = "/sys/class/power_supply/"
        self.assertTrue(horn.plugged_in())  # a desktop PC
        self.put(base + "BAT0/type", "Battery")
        self.put(base + "BAT0/status", "Discharging")
        self.put(base + "mouse/type", "Battery")
        self.put(base + "mouse/status", "Discharging")
        self.put(base + "mouse/scope", "Device")
        self.assertFalse(horn.plugged_in())
        self.put(base + "AC/type", "Mains")
        self.put(base + "AC/online", "0")
        self.assertFalse(horn.plugged_in())
        self.put(base + "AC/online", "1")
        self.assertTrue(horn.plugged_in())

    def supply(self, name, **files):
        for file, text in files.items():
            self.put(f"/sys/class/power_supply/{name}/{file}", text)

    def test_desktop_with_a_usb_c_port_is_plugged_in(self):
        self.supply("ucsi1", type="USB", online="0")
        self.assertTrue(horn.plugged_in())

    def test_charging_over_usb_c(self):
        self.supply("BAT0", type="Battery", status="Charging")
        self.supply("AC", type="Mains", online="0")
        self.supply("ucsi1", type="USB", online="1")
        self.assertTrue(horn.plugged_in())

    def test_automatic_tweaks_after_a_restart_without_keep(self):
        self.supply("BAT0", type="Battery")
        self.put(CPU0 + "scaling_driver", "intel_pstate")
        horn.change(["swap", "cpu-performance"])
        self.put("/proc/sys/kernel/random/boot_id", "boot-2")
        self.put(self.GOVERNOR, "powersave")
        self.put(self.SWAP, "60")
        horn.change(auto=[["bat-cpu"], []])
        horn.change(auto=[[], []])
        self.assertEqual(self.get(self.GOVERNOR), "powersave")  # it was off, so it does not come back by itself
        horn.change(auto=[[], ["swap"]])
        self.assertEqual(self.get(self.SWAP), "150")  # chosen by the user too, but the game needs it on now

    def test_turning_on_a_paused_tweak(self):
        self.supply("BAT0", type="Battery")
        self.put(CPU0 + "scaling_driver", "intel_pstate")
        horn.change(auto=[["bat-cpu"], []])
        horn.change(["cpu-performance"])
        self.assertEqual((self.get(self.GOVERNOR), horn.load()["paused"]), ("powersave", ["cpu-performance"]))
        horn.change(auto=[[], []])
        self.assertEqual((self.get(self.GOVERNOR), horn.load()["paused"]), ("performance", []))

    def test_problems_stay_in_the_report_after_a_switch(self):
        with mock.patch.object(horn, "write", lambda *a: None):
            horn.change(["swap"])
        horn.change(auto=[[], []])
        self.assertIn("swap", horn.load()["problems"])
        horn.change(["swap"])
        self.assertEqual(horn.load()["problems"], {})

    def test_other_programs_values_stay_after_a_game(self):
        energy = CPU0 + "energy_performance_preference"
        horn.change(auto=[[], ["cpu-performance", "swap"]])
        self.put(energy, "power")  # unplugged during the game, and TLP wrote its battery value
        horn.change(auto=[[], ["cpu-performance", "swap"]])  # the service notices the charger
        horn.change(auto=[[], []])
        self.assertEqual((self.get(energy), self.get(self.GOVERNOR), self.get(self.SWAP)), ("power", "powersave", "60"))

    def test_power_layer_makes_room_for_other_programs(self):
        with mock.patch.object(horn, "has_tool", lambda name: name == "tlp"):
            self.assertEqual(horn.power_layer("gaming"), [])
            self.put("/etc/tlp.conf", "#TLP_ENABLE=1\nTLP_ENABLE=0\n")
            self.assertIn("cpu-performance", horn.power_layer("gaming"))
        with mock.patch.object(horn, "is_active", lambda unit: unit.startswith("power-profiles")), \
             mock.patch.object(horn, "has_tool", lambda name: False):
            self.assertNotIn("cpu-performance", horn.power_layer("gaming"))
            self.assertIn("swap", horn.power_layer("gaming"))

    def test_exported_settings_come_back(self):
        horn.change(["swap", "cpu-performance"])
        ids, auto, unknown = horn.import_settings(horn.export_settings())
        self.assertEqual((set(ids), any(auto.values()), unknown), ({"swap", "cpu-performance"}, False, []))
        ids, auto, unknown = horn.import_settings(
            '{"tweaks": ["swap", "rm -rf /"], "auto": {"game": "gaming", "battery": "evil"}}')
        self.assertEqual((ids, auto["game"], auto["battery"], unknown), (["swap"], "gaming", None, ["rm -rf /", "evil"]))
        for bad in ("", "[]", "{}", "5", '{"tweaks": 1}', '{"tweaks": "swap"}', '{"tweaks": [{}]}',
                    '{"tweaks": [], "auto": 3}', '{"tweaks": [], "auto": {"game": []}}', '{"tweaks": [], "auto": {"game": [1]}}'):
            with self.assertRaises(ValueError, msg=bad):
                horn.import_settings(bad)

    def log(self, name, fps, head="os,cpu\nArch,Ryzen\n"):
        self.put("/" + name, head + "fps,frametime,cpu_load\n" + "".join(f"{f},{1000 / f},5\n" for f in fps) + "60,1")
        return horn.ROOT + "/" + name

    def test_fps_logs(self):
        # 99 fast frames and 1 slow one, over and over. A plain mean of the FPS values would hide the slow ones.
        off = self.log("game_2026-12-27_10-00-00.csv", ([100] * 98 + [20] * 2) * 40)
        on = self.log("game_2026-12-27_10-05-00.csv", ([100] * 98 + [50] * 2) * 40, "v1\n0.8\n---\nos\nArch\n---\n")
        average, low = horn.compare_fps([off], [on])
        self.assertAlmostEqual(average[1], 100 / 1.08, 1)
        self.assertAlmostEqual(low[1], 20, 1)
        self.assertAlmostEqual(low[3], 150, 0)
        self.assertEqual(len(horn.fps_warnings([off], [on])), 1)  # one recording of each
        self.assertEqual(horn.fps_warnings([off, off], [on, on]), [])
        self.assertEqual(len(horn.fps_warnings([off, on], [off, on])), 1)
        other = self.log("other_2026-12-27_10-05-00.csv", [60] * 200)
        self.assertEqual(len(horn.fps_warnings([off], [other])), 3)
        self.put("/x.csv", "hello\n")
        for bad in (horn.ROOT + "/x.csv", self.log("short.csv", [60] * 5), self.log("zero.csv", [60] * 5)):
            with self.assertRaises(ValueError):
                horn.read_fps([bad])

    def test_report_has_no_personal_data(self):
        state = horn.load("user")
        state["problems"] = {"swap": [f"{Path.home()}/x: aa:bb:cc:dd:ee:ff enx001122334455 on my-pc"]}
        horn.store(state)
        names = mock.Mock(release="7.1", machine="x86_64", nodename="my-pc")
        with mock.patch.object(horn.os, "uname", lambda: names), mock.patch.object(horn, "is_active", lambda u: False):
            text = horn.report()
        self.assertIn("swap: ~/x: [address] [address] on [name]", text)
        self.assertNotIn(str(Path.home()), text)


if __name__ == "__main__":
    unittest.main()
