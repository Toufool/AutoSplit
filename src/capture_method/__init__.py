from __future__ import annotations

import sys
from collections import OrderedDict
from dataclasses import dataclass
from enum import EnumMeta, StrEnum, auto, unique
from functools import cache
from itertools import starmap
from pathlib import Path
from typing import TYPE_CHECKING, Never, TypedDict, cast, override

from capture_method.CaptureMethodBase import CaptureMethodBase
from capture_method.VideoCaptureDeviceCaptureMethod import VideoCaptureDeviceCaptureMethod
from utils import HAS_X_DISPLAY, first, get_input_device_resolution

if sys.platform == "win32":
    import winerror
    from pygrabber.dshow_ids import DeviceCategories

    from capture_method.BitBltCaptureMethod import BitBltCaptureMethod
    from capture_method.DesktopDuplicationCaptureMethod import (
        DesktopDuplicationCaptureMethod,
        is_desktop_duplication_supported,
    )
    from capture_method.ForceFullContentRenderingCaptureMethod import (
        ForceFullContentRenderingCaptureMethod,
    )
    from capture_method.WindowsGraphicsCaptureMethod import (
        IS_WGC_SUPPORTED,
        WindowsGraphicsCaptureMethod,
    )

if sys.platform == "linux":
    import fcntl

    from capture_method.ScrotCaptureMethod import IS_SCROT_SUPPORTED, ScrotCaptureMethod
    from capture_method.X11CaptureMethod import X11CaptureMethod
    from vidioc_querycap import V4L2_CAP_VIDEO_CAPTURE, VIDIOC_QUERYCAP, v4l2_capability


if TYPE_CHECKING:
    from collections.abc import Iterable

    from AutoSplit import AutoSplit


class Region(TypedDict):
    x: int
    y: int
    width: int
    height: int


class ContainerEnumMeta(EnumMeta):
    # Allow checking if simple string is enum
    @override
    def __contains__(cls, value: object):
        try:
            cls(value)
        except ValueError:
            return False
        return True


@unique
class CaptureMethodEnum(StrEnum, metaclass=ContainerEnumMeta):
    # Capitalize the string value from auto()
    @override
    @staticmethod
    def _generate_next_value_(
        name: str,
        start: int,
        count: int,
        last_values: list[str],
    ) -> str:
        return name

    NONE = ""
    BITBLT = auto()
    WINDOWS_GRAPHICS_CAPTURE = auto()
    PRINTWINDOW_RENDERFULLCONTENT = auto()
    DESKTOP_DUPLICATION = auto()
    SCROT = auto()
    X11 = auto()
    VIDEO_CAPTURE_DEVICE = auto()


class CaptureMethodDict(OrderedDict[CaptureMethodEnum, type[CaptureMethodBase]]):
    def get_index(self, capture_method: str | CaptureMethodEnum):
        """Returns 0 if the capture_method is invalid or unsupported."""
        try:
            return list(self.keys()).index(cast("CaptureMethodEnum", capture_method))
        except ValueError:
            return 0

    def get_method_by_index(self, index: int):
        """
        Returns the `CaptureMethodEnum` at index.
        If index is invalid, returns the first (default) `CaptureMethodEnum`.
        Returns `CaptureMethodEnum.NONE` if there are no capture methods available.
        """
        if len(self) <= 0:
            return CaptureMethodEnum.NONE
        if index <= 0:
            return first(self)
        return list(self.keys())[index]

    # Disallow unsafe get w/o breaking it at runtime
    @override
    def __getitem__(  # type: ignore[override] # pyright: ignore[reportIncompatibleMethodOverride]
        self, key: Never, /
    ) -> type[CaptureMethodBase]:
        return super().__getitem__(key)

    @override
    def get(self, key: CaptureMethodEnum, default: object = None, /):
        """
        Returns the `CaptureMethodBase` subclass for `CaptureMethodEnum`
        if `CaptureMethodEnum` is available,
        else defaults to the first available `CaptureMethodEnum`.
        Returns `CaptureMethodBase` directly if there's no capture methods.
        """
        if key == CaptureMethodEnum.NONE or len(self) <= 0:
            return CaptureMethodBase
        return super().get(key, first(self.values()))


@cache
def get_available_capture_methods():
    """
    The capture methods available on this system, in display order.

    Not built at import, as some support checks have side effects that must wait for the
    `QApplication` (see `is_desktop_duplication_supported`).
    """
    capture_methods = CaptureMethodDict()
    if sys.platform == "win32":
        # Windows Graphics Capture requires a minimum Windows Build
        if IS_WGC_SUPPORTED:
            capture_methods[CaptureMethodEnum.WINDOWS_GRAPHICS_CAPTURE] = (
                WindowsGraphicsCaptureMethod
            )
        capture_methods[CaptureMethodEnum.BITBLT] = BitBltCaptureMethod
        if is_desktop_duplication_supported():
            capture_methods[CaptureMethodEnum.DESKTOP_DUPLICATION] = DesktopDuplicationCaptureMethod
        capture_methods[CaptureMethodEnum.PRINTWINDOW_RENDERFULLCONTENT] = (
            ForceFullContentRenderingCaptureMethod
        )
    elif sys.platform == "linux":
        if HAS_X_DISPLAY:
            capture_methods[CaptureMethodEnum.X11] = X11CaptureMethod
        if IS_SCROT_SUPPORTED:
            capture_methods[CaptureMethodEnum.SCROT] = ScrotCaptureMethod
    capture_methods[CaptureMethodEnum.VIDEO_CAPTURE_DEVICE] = VideoCaptureDeviceCaptureMethod
    return capture_methods


def change_capture_method(selected_capture_method: CaptureMethodEnum, autosplit: AutoSplit):
    """
    Seamlessly change the current capture method,
    initialize the new one with transferred subscriptions
    and update UI as needed.
    """
    autosplit.capture_method.close()
    autosplit.capture_method = get_available_capture_methods().get(selected_capture_method)(
        autosplit
    )

    disable_selection_buttons = selected_capture_method == CaptureMethodEnum.VIDEO_CAPTURE_DEVICE
    autosplit.select_region_button.setDisabled(disable_selection_buttons)
    autosplit.select_window_button.setDisabled(disable_selection_buttons)


@dataclass
class CameraInfo:
    device_id: int
    name: str
    occupied: bool
    backend: str
    resolution: tuple[int, int] | None


def _get_input_devices() -> Iterable[tuple[int, str]]:
    if sys.platform == "win32":
        try:
            from pygrabber.dshow_graph import SystemDeviceEnum  # noqa: PLC0415
        except OSError as exception:
            # wine can choke on D3D Device Enumeration if missing directshow
            if exception.winerror != winerror.TYPE_E_CANTLOADLIBRARY:
                raise
            return ()
        # Not using FilterGraph().get_input_devices(), which does the same thing,
        # but also eagerly builds a graph and a WMV profile manager we don't need.
        # Some wine versions raise E_NOTIMPL on the latter.
        return enumerate(
            SystemDeviceEnum().get_available_filters(DeviceCategories.VideoInputDevice)
        )

    cameras: list[tuple[int, str]] = []
    if sys.platform == "linux":
        # Iterating over /sys/class/video4linux will lead to duplicates, see
        # https://askubuntu.com/questions/1123601/four-dev-video-entries-but-just-one-camera/1191209#1191209
        # To properly filter and, we need to get every video devices,
        # ask for capabilities using VIDIOC_QUERYCAP ioctl and check for V4L2_CAP_VIDEO_CAPTURE
        for video_device in Path("/dev").glob("video*"):
            # TOCTOU: Device may have been unplugged since globbing
            try:
                file = video_device.open("rb")
            except FileNotFoundError:
                continue
            with file:
                cap = v4l2_capability()
                fcntl.ioctl(file, VIDIOC_QUERYCAP, cap)
                if cap.device_caps & V4L2_CAP_VIDEO_CAPTURE:
                    cameras.append((
                        int(video_device.name.removeprefix("video")),
                        cap.card.decode("utf-8"),
                    ))
    return cameras


def _get_camera_info(index: int, device_name: str):
    backend = ""
    # Probing freezes some devices (like GV-USB2 and AverMedia) if already in use.
    # See Toufool/AutoSplit#169
    # So don't try to grab a frame to test a device! Code below would break
    #        # FIXME: Maybe offer the option to the user to obtain more info about their devices?
    #        Off by default. With a tooltip to explain the risk.
    # video_capture = cv2.VideoCapture(index)
    # video_capture.setExceptionMode(True)
    # try:
    #     # Possible backend values: https://docs.opencv.org/5.0/main_modules/videoio_flags_base.html#videocaptureapis
    #     backend = video_capture.getBackendName()  # STS_ASSERT
    #     video_capture.grab()  # STS_ERROR
    # except cv2.error as error:
    #     return (
    #         CameraInfo(index, device_name, True, backend)
    #         if error.code in (cv2.Error.STS_ERROR, cv2.Error.STS_ASSERT)
    #         else None
    #     )
    # finally:
    #     video_capture.release()

    return CameraInfo(index, device_name, False, backend, get_input_device_resolution(index))


def get_all_video_capture_devices():
    return list(starmap(_get_camera_info, _get_input_devices()))
