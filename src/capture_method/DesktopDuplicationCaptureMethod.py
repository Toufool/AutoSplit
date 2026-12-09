from __future__ import annotations

import sys

if sys.platform != "win32":
    raise OSError

from _ctypes import COMError  # noqa: PLC2701 # comtypes is untyped
from functools import cache
from typing import TYPE_CHECKING, override

import cv2
import d3dshot
import win32api
import win32con
import win32gui

from capture_method.BitBltCaptureMethod import BitBltCaptureMethod
from utils import GITHUB_REPOSITORY, get_window_bounds

if TYPE_CHECKING:
    from AutoSplit import AutoSplit


@cache
def is_desktop_duplication_supported():
    """
    Test for laptop cross-GPU Desktop Duplication issue (ModuleNotFoundError or COMError).

    Only call once Qt has set the process' DPI awareness (after the `QApplication` is created).
    Using Desktop Duplication from a DPI unaware process makes Windows permanently flag the
    executable as HIGHDPIAWARE in AppCompatFlags, which prevents Qt from setting its own.
    """
    try:
        d3dshot.create(capture_output="numpy")
    except ModuleNotFoundError, COMError:
        return False
    return True


class DesktopDuplicationCaptureMethod(BitBltCaptureMethod):
    name = "Direct3D Desktop Duplication"
    short_description = "slower, bound to display"
    description = f"""
Duplicates the desktop using Direct3D.
It can record OpenGL and Hardware Accelerated windows.
Up to 15x slower than BitBlt for tiny regions. Not affected by window size.
Limited by the target window and monitor's refresh rate.
Overlapping windows will show up and can't record across displays.
This option may not be available for hybrid GPU laptops,
see D3DDD-Note-Laptops.md for a solution.
https://www.github.com/{GITHUB_REPOSITORY}/blob/main/docs/D3DDD-Note-Laptops.md"""

    def __init__(self, autosplit: AutoSplit):
        super().__init__(autosplit)
        # Must not set statically as some laptops will throw an error
        self._desktop_duplication = d3dshot.create(capture_output="numpy")

    @override
    def get_frame(self):
        selection = self._autosplit_ref.settings_dict["capture_region"]
        hwnd = self._autosplit_ref.hwnd
        hmonitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
        if not hmonitor or not self.check_selected_region_exists():
            return None

        left_bounds, top_bounds, *_ = get_window_bounds(hwnd)
        self._desktop_duplication.display = next(
            display
            for display in self._desktop_duplication.displays
            if display.hmonitor == hmonitor  # fmt: skip
        )
        offset_x, offset_y, *_ = win32gui.GetWindowRect(hwnd)
        offset_x -= self._desktop_duplication.display.position["left"]
        offset_y -= self._desktop_duplication.display.position["top"]
        left = selection["x"] + offset_x + left_bounds
        top = selection["y"] + offset_y + top_bounds
        right = selection["width"] + left
        bottom = selection["height"] + top
        screenshot = self._desktop_duplication.screenshot((left, top, right, bottom))
        if screenshot is None:
            return None
        return cv2.cvtColor(screenshot, cv2.COLOR_RGB2BGR)
