<p align="center"><img src="logo.png" width="140" alt="Horn logo: an H made of two horns with a lightning bolt"></p>

# Horn

A free performance tuner for Linux: kernel, CPU, memory, storage, GPU, network and input.
Every change can be undone. No account, no ads, no telemetry, no paid tier.

<a href="https://github.com/a5alaf/horn/issues/new"><img src="bug.png" width="20" alt="Green bug"> <b>Report Bugs</b></a>: found a bug? Tell us here.

![Horn's Battery page](docs/screenshot.png)

## Install

Download a package from [Releases](https://github.com/a5alaf/horn/releases).

| System | Command |
|---|---|
| Arch, CachyOS, Manjaro | `sudo pacman -U horn-1.0.6-1-x86_64.pkg.tar.zst` |
| Debian, Ubuntu, Mint | `sudo apt install ./horn_1.0.6_amd64.deb` |
| Fedora | `sudo dnf install ./horn-1.0.6-1.x86_64.rpm` |
| openSUSE | `sudo zypper install --allow-unsigned-rpm ./horn-1.0.6-1.x86_64.rpm` |
| Any, no install | `chmod +x Horn-1.0.6-x86_64.AppImage`, then run it |
| Any, with install | unpack `horn-1.0.6-x86_64.tar.gz`, then `./install.sh` |
| Any, from source | unpack `horn-1.0.6.tar.gz`, then `./install.sh` |

Horn is compiled to native code and brings its own Python, GTK, fonts and C library. Nothing has to be installed first,
and old systems work too. These things still come from your system:

- **polkit** shows the password prompt for Apply. The packages install it if it is missing. Without it, use
  `sudo horn on safe` in a terminal.
- **systemd** is needed for "Keep after reboot" and for tweaks that switch services. The AppImage cannot use "Keep after
  reboot"; install a package for that.
- **FUSE** lets the AppImage start. Without it, add `--appimage-extract-and-run`.

The compiled version is for 64-bit Intel and AMD PCs. On ARM, use the source version, which needs Python 3.9+, GTK 4.12+
and PyGObject.

Optional tools: `scxctl` (LAVD scheduler), `iw` (Wi-Fi), `ethtool` (wired network), `nvidia-smi` (NVIDIA).

## Use

Open Horn, pick a profile or single tweaks, and press Apply. **Revert all** turns off every tweak and puts
your original settings back.

- **Safe**: no real downside.
- **Gaming**: Safe plus tweaks that cost battery, heat or a small feature.
- **Extreme**: everything except the Server and Battery pages. Hot, and it can make a laptop slower through throttling. Also turns off printing.
- **Server**: for AI models, game servers and other programs that run around the clock.
- **Battery**: for the longest time on one charge. The laptop gets slower.

The same from a terminal:

```
horn list                    every tweak and its state
horn plan gaming             show what would be written, change nothing
sudo horn on gaming          system tweaks
horn on gaming               desktop tweaks (mouse, animations, indexing), no sudo
sudo horn off usb-poll       revert one tweak
sudo horn reset; horn reset  revert everything
sudo horn persist on         apply again at every boot
horn measure                 measure wake-up latency
sudo horn compare            measure the speed with your tweaks off and on
```

Horn saves each original value before it changes anything: `/var/lib/horn/state.json` for the system,
`~/.local/state/horn/state.json` for the desktop. Without "Keep after reboot", kernel settings go back by
themselves at the next boot. Services, policy files, desktop settings and the debounce rule stay until you revert them.

### Games

The Games page starts games with CPU and disk priority, exact timers and a large shader cache.
It finds the installed games of Steam, Heroic (Epic, GOG, Amazon), Lutris, Bottles and Prism Launcher. **Use Horn**
changes the run command of a game in its launcher, so you start the game there as always. **Remove** puts the old command
back. Close the launcher first, or it overwrites the change. Horn keeps a copy of each launcher file it changes, ending in
`.horn-backup`.

- A launcher from Flatpak or Snap runs in a sandbox and cannot start Horn. There, Horn only sets its graphics settings.
- Uninstalling the package takes Horn out of your games again, if the launchers are closed. With the tar.gz or the
  AppImage, run `horn reset` without sudo first (the AppImage file with `reset`), or the games do not start.
- "Non-Steam games" added to Steam by hand are not listed. For these, and for other launchers, use this command:

```
horn run -- %command%
```

Options go before the `--`: `--no-vsync`, `--pin` (fastest cores only), `--any-card` and `--pause NAME`, which freezes one of
your programs until the game ends.

### Install apps

Tick apps such as VLC, OBS Studio, Steam, ArtCraft, paru or yay, or type any package name. A terminal opens, shows each
command and asks before it installs anything.

Horn uses your distribution's own package manager (pacman, apt, dnf or zypper), then the AUR through paru or yay on Arch,
then Flathub. It never mixes in another distribution's package manager, because that can break a system. AUR packages
are made by the community: read what paru or yay shows you before you agree. Horn makes none of these apps.

### Battery life

The **Battery** page is for laptops. The **Battery** profile turns on most of it: a processor, graphics, Wi-Fi, sound chip and
idle devices that save energy, and fewer disk writes. Three tweaks stay off, because they have a clear downside: no turbo
boost, sleeping PCIe links, and **Stop charging at 80%**, which protects the battery over the years but shortens each charge.

Many battery tweaks are the opposite of a speed tweak. Turning one on turns the other off. They also stay on while the
laptop is plugged in: Horn does not switch by itself. TLP and power-profiles-daemon do, and may overwrite some of these.

### Servers: AI models and game hosting

The **Server** profile is for a PC that runs programs around the clock: LLMs (Ollama, llama.cpp, vLLM), other AI tools,
game servers (Minecraft, Palworld, CS2), databases and containers. It picks steady speed and leaves out everything that
runs hot, risks a crash or only helps games.

- **AI:** models may stay locked in memory, large memory pages, faster model loading from disk, NVIDIA driver stays
  loaded.
- **Game servers:** larger UDP buffers, longer connection queues, no network card or Wi-Fi sleep.
- **All servers:** higher file limits, processor in performance mode, no suspend. On a laptop the profile leaves
  "Never sleep" off, because a closed laptop that stays on can overheat in a bag. You can turn it on yourself.
- **AMD integrated graphics:** Boot flags shows a flag, calculated for your PC, that lets graphics use 75% of memory for
  larger models.

To give one server priority over other programs, and keep it on the fastest cores, start it through Horn:

```
horn run --pin -- llama-server -m model.gguf --mlock
```

Tick "Keep after reboot", or run `sudo horn persist on`. Otherwise the kernel settings are gone after a restart.

Pressing a profile replaces the current choice. To use two together: `sudo horn on gaming server`.

Horn does not open ports or make a server safe to expose. Keep a private server on `127.0.0.1`.

### Which graphics card runs the game

Games started through Horn move to the better card by themselves:

| Machine | Card used |
|---|---|
| AMD card plus anything else | AMD |
| Intel integrated + NVIDIA (most gaming laptops) | NVIDIA |
| Intel integrated + Intel Arc | Arc |
| AMD integrated + NVIDIA | **AMD integrated**, which is usually slower. See below |

Horn favours AMD over NVIDIA. If your AMD graphics are the small ones built into the processor, turn off "Use the AMD
graphics card" on the Games page, or use `horn run --any-card -- COMMAND`. The game then runs on the NVIDIA card.
The profiles also skip the NVIDIA tweaks when an AMD card is present. You can still turn them on one by one.

Horn leaves your choice alone if you already picked a card, for example with `prime-run`. To save battery on a laptop,
use `DRI_PRIME=0 horn run -- COMMAND`.

### Graphics tweaks

| | Desktop cards | Laptops and integrated graphics |
|---|---|---|
| **AMD** | Full power limit, high clocks | High clocks, no screen power saving, full chip power (ASUS gaming laptops) |
| **Intel** | Arc: full speed range, rated power, maximum clock | Full speed range, maximum clock, full rated chip power |
| **NVIDIA** | Full power limit, maximum clock, short frame queue | Maximum clock, Dynamic Boost, full graphics power (ASUS gaming laptops) |

- "No graphics card sleep" works for all three brands.
- The Boot flags page adds driver flags for the graphics drivers your PC uses.
- AMD processors also get the amd-pstate driver in active mode and 3D V-Cache cores first on X3D chips.
- Power limits only go up to what the maker allows, and a higher limit is never lowered.
- NVIDIA clock and power settings need NVIDIA's own driver. Many laptops lock the power limit in firmware.
- If a PC has only integrated graphics, Extreme skips "Hold maximum clock". It would take power that the graphics need.
- How much memory AMD integrated graphics may use is set in the BIOS, not in Horn.

### Before and after

This page lists every setting Horn changed, with the old and new value. **Compare now** also measures the speed: it
switches your tweaks off and on 7 times and shows the difference in percent for

- how fast a waiting program wakes up, with a quiet and with a busy processor,
- a short job right after a pause, and
- getting memory.

It uses the best run of each side. Differences under 10% can be chance. Services, files and
desktop settings stay on during the test. It does not measure FPS or the network. In a terminal: `sudo horn compare`.

### Mouse debounce

libinput filters button events that arrive within 25 ms of the last one. That can swallow very fast clicks even
when the mouse's own debounce is 0 ms. "Mouse debounce off" adds a `ModelBouncingKeys=1` rule for all mice to
`/etc/libinput/local-overrides.quirks`. Log out and back in, then check with the Click test page.

It cannot bypass filtering inside the mouse. If one slow click starts to count as two, the switch is worn: turn it off.

## What Horn covers

| Purpose | In Horn |
|---|---|
| Maximum power mode | Performance governor, Turbo boost on, Hold maximum clock, No deep idle states |
| Timer resolution | Exact timers for games started through Horn |
| Message-signalled interrupts | Nothing to do: Linux uses them by default |
| Raw mouse input | Raw mouse movement, Mouse debounce off, Fastest USB polling |
| Network and Nagle's algorithm | BBR, Faster TCP, Larger network buffers, three network card tweaks, No Wi-Fi sleep |
| NVIDIA | The NVIDIA tweaks above, shorter frame queue in `horn run` |
| Presentation delay | `horn run --no-vsync` |
| Storage and memory | the Storage and Memory pages |
| Background activity | the Background page and Startup apps |
| Ads and tracking | the Privacy page |
| Game priority | the Games page, LAVD gaming scheduler |
| CPU mitigations | shown under Boot flags, never applied for you |
| Per-game settings presets, DNS switching | not included |

## Good to know

- Other tools such as TLP, TuneD and power-profiles-daemon can overwrite Horn's CPU settings. Horn then marks the
  tweak as overridden, and Apply sets it again.
- `mitigations=off` and `init_on_alloc=0` remove real security protections.
- Many distributions already set some of these values. Horn says so on each tweak, and then turning it on gains nothing.
- The AMD, NVIDIA, Intel Arc and ASUS laptop features have only been tested on simulated hardware, not on real chips and cards yet.

## Remove

Run `horn reset` as your user first, for the desktop tweaks. Then remove the package, or run
`./install.sh --uninstall`. Both revert the system tweaks.

## Disclaimer

Use Horn at your own risk. It changes low-level system settings, and some tweaks raise heat, power use or the chance
of instability. Horn and its contributors are not responsible for any damage, data loss or other problems that come
from using it. It is provided as is, without warranty; see the [license](LICENSE). Back up important data first.

## Found a bug?

<a href="https://github.com/a5alaf/horn/issues/new"><img src="bug.png" width="32" alt="Green bug"></a>
**[Report Bugs](https://github.com/a5alaf/horn/issues/new)**: if something is broken, crashes or acts strangely, report it here. Include:

- your distribution, kernel version (`uname -r`) and desktop
- how you installed Horn, and its version (`horn --version`)
- the tweak or page involved, what you expected and what happened
- the output of `horn list` and any error message

## Suggestions

Have an idea for Horn? Please [raise an issue](https://github.com/a5alaf/horn/issues/new). For suggestions and bugs, an
issue is better than an email: everyone can see it, add to it and follow the progress.

If you cannot use GitHub, email [ska.likhalaf@proton.me](mailto:ska.likhalaf@proton.me).

## Donate

Horn is free and stays free. If you want to support it, Binance or Visa gift cards work. Email them to
[ska.likhalaf@proton.me](mailto:ska.likhalaf@proton.me).

## Build and test

```
python3 -m unittest      tests on a fake system tree, no root needed
packaging/build.sh       all packages, into dist/ (needs Docker)
```

The build runs in a container, where [Nuitka](https://nuitka.net) turns Horn into C code and GCC compiles it.

## License

[MIT](LICENSE). The compiled version also contains GTK, Python and other libraries under their own licenses, which are in
the `licenses` folder next to the program. They are the unmodified Ubuntu 26.04 packages, listed in `licenses/VERSIONS`,
and you can replace any of them with your own build.
