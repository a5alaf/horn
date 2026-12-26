"""Runs the engine on a fake system tree. Needs no root and never touches the real system."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import horn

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
        for path, text in FILES.items():
            self.put(path, text)

    def put(self, path, text):
        file = Path(horn.ROOT + path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def get(self, path):
        return Path(horn.ROOT + path).read_text()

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

    def test_verdict_needs_a_clear_difference(self):
        self.assertEqual(horn.verdict([100, 110, 90], [50, 55, 45]), "50% lower delay")
        self.assertEqual(horn.verdict([50, 55, 45], [100, 110, 90]), "100% higher delay")
        self.assertEqual(horn.verdict([100, 110, 90], [95, 80, 85]), "Too close to call")

    def test_measurements_are_kept(self):
        with mock.patch.object(horn, "measure", lambda n: (60.0, 200.0, 300.0)):
            horn.save_measurement("before", 0)
            horn.save_measurement("after", 21)
        data = horn.load_measurements()
        self.assertEqual((data["before"]["tweaks"], data["after"]["tweaks"]), (0, 21))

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

    def test_no_two_tweaks_write_the_same_knob(self):
        seen = {}
        with mock.patch.object(horn, "ROOT", ""):  # read-only look at the real machine
            for t in horn.TWEAKS:
                for path, _ in horn.targets(t):
                    self.assertNotIn(path, seen, f"{t.id} and {seen.get(path)}")
                    seen[path] = t.id


if __name__ == "__main__":
    unittest.main()
