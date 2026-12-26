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
            return "0, 2100\n1, [N/A]\n"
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

    def test_no_two_tweaks_write_the_same_knob(self):
        seen = {}
        with mock.patch.object(horn, "ROOT", ""):  # read-only look at the real machine
            for t in horn.TWEAKS:
                for path, _ in horn.targets(t):
                    self.assertNotIn(path, seen, f"{t.id} and {seen.get(path)}")
                    seen[path] = t.id


if __name__ == "__main__":
    unittest.main()
