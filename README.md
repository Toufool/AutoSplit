<!-- dprint-ignore --><!-- markdownlint-disable-next-line MD033 -->
# <img src="res/icon.ico" alt="LiveSplit" height="42" width="42" align="top"/> AutoSplit [![CodeQL](/../../actions/workflows/codeql-analysis.yml/badge.svg)](/../../actions/workflows/codeql-analysis.yml) [![Lint and build](/../../actions/workflows/lint-and-build.yml/badge.svg)](/../../actions/workflows/lint-and-build.yml)

[![SemVer](https://badgen.net/badge/_/SemVer%20compliant/grey?label)](https://semver.org/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://docs.astral.sh/ruff/linter/)
[![Ruff format](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/format.json)](https://docs.astral.sh/ruff/formatter/)
[![Checked with pyright](https://microsoft.github.io/pyright/img/pyright_badge.svg)](https://microsoft.github.io/pyright/)
[![Checked with mypy](https://www.mypy-lang.org/static/mypy_badge.svg)](https://mypy-lang.org/)<!-- markdownlint-disable-next-line MD033 -->
<sup>&nbsp;&nbsp;(tip: table of content button here ↗️)</sup>

Easy to use image comparison based auto splitter for speedrunning on console or PC.

This program can be used to automatically start, split, and reset your preferred speedrun timer by comparing images to a capture region. This allows you to focus more on your speedrun and less on managing your timer. It also improves the accuracy of your splits. It can be used in tandem with any speedrun timer that accepts hotkeys (LiveSplit, WSplit, etc.), and can be integrated with LiveSplit.

<!-- markdownlint-disable-next-line MD033 -->
<p align="center"><img src="./docs/example.gif" alt="Example" /></p>

## Tutorial

To understand how to use AutoSplit and how it works in-depth, please read the [tutorial](/docs/tutorial.md).

## Download and open

- Download the [latest version](/../../releases/latest#:~:text=Which%20Asset%20should%20I%20download?)
- You can also check out the [latest dev builds](/../../actions/workflows/lint-and-build.yml?query=event%3Apush+is%3Asuccess) (requires a GitHub account)\
  (If you don't have a GitHub account, you can try [nightly.link](https://nightly.link/Toufool/AutoSplit/workflows/lint-and-build/main))
- Linux users must ensure they are in the `tty` and `input` groups and have write access to `/dev/uinput`. You can run the following commands to do so:

  <!-- https://github.com/boppreh/keyboard/issues/312#issuecomment-1189734564 -->
  <!-- Keep in sync with scripts/install.ps1 and src/error_messages.py -->
  ```shell
  sudo usermod -a -G tty,input $USER
  sudo touch /dev/uinput
  sudo chmod +0666 /dev/uinput
  echo 'KERNEL=="uinput", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/50-uinput.rules
  echo 'SUBSYSTEM=="input", MODE="0666" GROUP="plugdev"' | sudo tee /etc/udev/rules.d/12-input.rules
  echo 'SUBSYSTEM=="misc", MODE="0666" GROUP="plugdev"' | sudo tee -a /etc/udev/rules.d/12-input.rules
  echo 'SUBSYSTEM=="tty", MODE="0666" GROUP="plugdev"' | sudo tee -a /etc/udev/rules.d/12-input.rules
  loginctl terminate-user $USER
  ```

### Compatibility

- Windows 10 and 11.
- Wine 10.1+ or 11.3+ ([limited w/ extra setup](#wine-limitations))
  - Useful if you want to use Desktop version of LiveSplit on Linux
- Linux
  - Should work on Ubuntu 24.04+ (glibc 2.39) (tested on Kubuntu 26.04)
  - Wayland is [limited](#wayland-limitations)
  - WSL2/WSLg requires an additional Desktop Environment, external X11 server, and/or systemd
- x64 and ARM64 architectures
  - Native ARM64 builds go completely untested. There may be unforeseen issues.
- If you'd like to run the project directly in Python from the source code, refer to the [build instructions](/docs/build%20instructions.md).

## Timer Integration

### Timer Global Hotkeys

Out of the box, AutoSplit works by listening for keyboard events and sending virtual keystrokes. This makes AutoSplit compatible with any timer by configuring your hotkeys to be the same. See the [Timer Global Hotkeys Tutorial](/docs/tutorial.md#timer-global-hotkeys).

### LiveSplit Integration

The AutoSplit LiveSplit Component will directly connect AutoSplit with LiveSplit. LiveSplit integration is only supported in AutoSplit v1.6.0 or higher. This integration will allow you to:

- Use hotkeys directly from LiveSplit to control AutoSplit and LiveSplit together
- Load AutoSplit and any AutoSplit profile automatically when opening a LiveSplit layout.

See the [installation instructions](https://github.com/Toufool/LiveSplit.AutoSplitIntegration#installation).

Linux users, note that LiveSplit Desktop, with additional components, is only available on Windows. Whilst it can work through Wine, support is [very limited](#wine-limitations). You may want to consider an [alternative timer](https://www.speedrun.com/forums/streaming_recording_equipment/7uyur#cnnqz).

## Known Limitations

- For many games, it will be difficult to find a split image for the last split of the run.
- The window of the capture region cannot be minimized.
- A region selection cannot span multiple monitors. Qt scales a window by a single monitor's display scaling, so a selection spanning monitors with different scaling can't be mapped back to the real screen coordinates.
- Linux support has feature-parity but is less performant. We're [looking for contributors](../../issues?q=is%3Aissue+is%3Aopen+label%3A"help+wanted"+label%3ALinux+).
  - Incompatible with LiveSplitOne on Linux (see <https://github.com/LiveSplit/LiveSplitOne/issues/1025>)
- Antivirus false positives. Please read <https://github.com/pyinstaller/pyinstaller/blob/develop/.github/ISSUE_TEMPLATE/antivirus.md>

### Wayland Limitations

- Only X11 apps running through XWayland can be captured, with the X11 capture method. Scrot is not available.
- To capture native Wayland windows, use a [Virtual Camera](./docs/tutorial.md#all-platforms), or log into an X11 session if your Desktop Environment still offers one. See guides for [GNOME](https://linuxconfig.org/how-to-enable-disable-wayland-on-ubuntu-22-04-desktop) and [KDE Plasma](https://www.itechguides.com/how-to-switch-kde-plasma-from-x11-to-wayland/#When_auto-login_hides_the_session_menu).

### Wine Limitations

- For Window targetting, only the BitBlt Capture method is supported. Wine [does not support `CreateDirect3D11DeviceFromDXGIDevice`](https://bugs.winehq.org/show_bug.cgi?id=52487)
- Video Capture Devices (ie Webcam, OBS Virtual Cam) require extra setup to list devices:
  - Install native `qedit` (ie: `winetricks qedit`, already part of Essentials in Bottles).
    - Wine's builtin `qedit.dll` [lacks the DirectShow type library](https://gitlab.winehq.org/wine/wine/-/tree/master/dlls/qedit) (unlike [`quartz.dll`'s `control_tlb.idl`](https://gitlab.winehq.org/wine/wine/-/blob/master/dlls/quartz/control_tlb.idl))
  - Keep `qcap` and `quartz` builtin. If any of those were installed as native, override them: `WINEDLLOVERRIDES="quartz,qcap=b"`
    - Only [Wine's implementation](https://gitlab.winehq.org/wine/wine/-/blob/master/dlls/qcap/v4l.c) of `qcap` can capture from Linux devices.
    - Native `quartz` crashes on recent Wine versions (tested 11.19 and 11.20).
- Requires Wine 10.1+ / Steam Proton 11+ (due to [added `crealf` implementation](https://gitlab.winehq.org/wine/wine/-/releases/wine-10.1#:~:text=crealf))
- Wine 10.1 to 11.2 must use the `WineCompat` version of the Windows build (same build but without UPX compression) as Wine hadn't [stubbed `PssQuerySnapshot`](https://gitlab.winehq.org/wine/wine/-/merge_requests/8779) yet.
- Wine 11.3+ can use the regular Windows build.
- Only applications running within the **same wineserver instance** can be recorded. Which means that if you want to record a Steam Game for example, you would need to run AutoSplit through the same Proton version as the target game, targetting the game's Wine prefix.
  - For steam games, this can be made a lot easier using [`protontricks`](https://protontricks.com/): `protontricks-launch --appid <YOUR_STEAM_GAME> </path/to/autosplit.exe>`
  - For regular Wine it would look something like this: `WINEPREFIX="</path/to/game/prefix>" wine </path/to/autosplit.exe>`

## Resources

Still need help?

<!-- open issues sorted by reactions -->

- [Check if your issue already exists](../../issues?q=is%3Aissue+is%3Aopen+sort%3Areactions-%2B1-desc)
  - If it does, upvote it 👍
  - If it doesn't, create a new one
- Join the [AutoSplit Discord\
  ![AutoSplit Discord](https://badgen.net/discord/members/Qcbxv9y)](https://discord.gg/Qcbxv9y)

## Contributing

See [CONTRIBUTING.md](/docs/CONTRIBUTING.md) for our contributing standards.\
Refer to the [build instructions](/docs/build%20instructions.md) if you're interested in building the application yourself or running it in Python.

Not a developer? You can still help through the following methods:

- Donating (see link below)
- [Upvoting 👍 feature requests](../../issues?q=is%3Aissue+is%3Aopen+sort%3Areactions-%2B1-desc+label%3Aenhancement) you are interested in <!-- open enhancements sorted by reactions -->
- Sharing AutoSplit with other speedrunners
- Starring the repository <img style="vertical-align: sub" src="./docs/repo_star.png" alt="Example" />
- Upvoting 👍 the following upstream issues in libraries and tools we use:
  - <https://github.com/python-xlib/python-xlib/pull/298>
  - <https://github.com/python-xlib/python-xlib/issues/286>
  - <https://bugs.winehq.org/show_bug.cgi?id=52487>
  - <https://qt-project.atlassian.net/browse/QTBUG-114436>
  - <https://qt-project.atlassian.net/browse/PYSIDE-2541>
  - <https://qt-project.atlassian.net/browse/PYSIDE-2542>
  - <https://github.com/opencv/opencv/issues?q=is%3Aissue+is%3Aopen+involves%3AAvasam+sort%3Areactions-%2B1-asc+>
  - <https://github.com/mypyc/mypyc/issues?q=sort%3Areactions-%2B1%20is%3Aissue%20is%3Aopen%20%20involves%3AAvasam%20>
  - <https://github.com/microsoft/vscode/issues/40239>
  - <https://github.com/microsoft/vscode/issues/168411>
  - <https://github.com/python/mypy/issues/4409>
  - <https://github.com/python/mypy/issues/10149>
  - <https://github.com/boppreh/keyboard/issues/171>
  - <https://github.com/boppreh/keyboard/issues/516>
  - <https://github.com/boppreh/keyboard/issues/216>
  - <https://github.com/boppreh/keyboard/issues/161>
  - <https://github.com/asweigart/pyautogui/issues/663>
  - <https://github.com/asweigart/pyautogui/pull/911>
  - <https://github.com/obsproject/obs-studio/issues/14054>
  - <https://github.com/astral-sh/ruff/issues?q=is%3Aissue+is%3Aopen+involves%3AAvasam+sort%3Areactions-%2B1-asc+>

## Credits

- Created by [Toufool](https://bsky.app/profile/toufool.bsky.social) and [Faschz](https://twitter.com/faschz).
- [Harutaka Kawamura](https://github.com/harupy/) for the snipping tool code that I used to integrate into the autosplitter.
- [amaringos](https://twitter.com/amaringos) for the icon.
- [Zana_G](https://www.twitch.tv/zana_g) for motivating me to start this project back up and for all of the time spent testing and suggesting improvements.
- [Avasam](https://twitter.com/Avasam06) for their continued work on making an incredible amount of improvements and changes to AutoSplit while I have not had the time/motivation to do so.
- [KaDiWa](https://github.com/KaDiWa4) for the LiveSplit integration.
- [Tyron18](https://twitter.com/Tyron18_) for assisting with Windows 11 testing.

## Donate

If you enjoy using the program, please consider donating. Thank you!

[![paypal](https://www.paypalobjects.com/en_US/i/btn/btn_donateCC_LG.gif)](https://www.paypal.com/cgi-bin/webscr?cmd=_donations&business=BYRHQG69YRHBA&item_name=AutoSplit+development&currency_code=USD&source=url)
