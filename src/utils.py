from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess  # noqa: S404
import sys
import tomllib
from collections.abc import Callable, Iterable, Sequence
from enum import IntEnum
from functools import partial
from itertools import chain
from pathlib import Path
from threading import Thread
from typing import TYPE_CHECKING, Any, TypedDict, TypeGuard, TypeVar

import cv2
import numpy as np

from gen.build_vars import AUTOSPLIT_BUILD_NUMBER, AUTOSPLIT_GITHUB_REPOSITORY

if sys.platform == "win32":
    import ctypes
    import ctypes.wintypes
    import platform
    from _ctypes import COMError  # noqa: PLC2701 # comtypes is untyped

    import win32gui
    import win32ui
    import winerror

    type STARTUPINFO = subprocess.STARTUPINFO
else:
    type STARTUPINFO = None

if sys.platform == "linux":
    import fcntl

    from Xlib.error import BadWindow

    # An X server (real or XWayland) to connect to, regardless of the session type
    HAS_X_DISPLAY = bool(os.environ.get("DISPLAY"))
else:
    HAS_X_DISPLAY = False


if TYPE_CHECKING:
    from _typeshed import StrPath

    # Source does not exist, keep this under TYPE_CHECKING
    from _win32typing import PyCDC  # pyright: ignore[reportMissingModuleSource]
    from cv2.typing import MatLike

T = TypeVar("T")


def resource_path(relative_path: StrPath):
    """
    Get absolute path to resource, from the root of the repository.
    Works both frozen and unfrozen.
    """
    base_path = getattr(sys, "_MEIPASS", Path(__file__).parent.parent)
    return os.path.join(base_path, relative_path)


def find_tesseract_path():
    search_path = os.environ.get("PATH", os.defpath)
    if sys.platform == "win32":
        search_path += r";C:\Program Files\Tesseract-OCR;C:\Program Files (x86)\Tesseract-OCR"
    return shutil.which(TESSERACT_EXE, path=search_path)


TESSERACT_EXE = "tesseract"
TESSERACT_PATH = find_tesseract_path()
"""The path to execute tesseract. `None` if it can't be found."""
TESSERACT_CMD = (TESSERACT_PATH or TESSERACT_EXE, "-", "-", "--oem", "1", "--psm", "6")

DWMWA_EXTENDED_FRAME_BOUNDS = 9
MAXBYTE = 255
ONE_SECOND = 1000
"""1000 milliseconds in 1 second"""
NO_ALPHA_CHANNEL_COUNT = 3
"""How many channels in a BGR/RGB image"""
ALPHA_CHANNEL_COUNT = 4
"""How many channels in a BGRA/RGBA image"""
SUPPORTED_IMREAD_FORMATS = (
    ("Windows bitmaps", "*.bmp *.dib", rb"BM"),
    ("GIF files", "*.gif", rb"GIF8[79]a"),
    ("JPEG files", "*.jpeg *.jpg *.jpe", rb"\xFF\xD8\xFF"),
    ("JPEG 2000 files", "*.jp2", rb"\x00\x00\x00\x0CjP  \r\n\x87\n"),
    ("Portable Network Graphics", "*.png", rb"\x89PNG\r\n\x1A\n"),
    ("WebP", "*.webp", rb"RIFF.{4}WEBP"),
    # ISO BMFF "ftyp" box with an AVIF brand. The box size must not collide with other signatures.
    ("AVIF", "*.avif", rb"\x00\x00.{2}ftyp(?:.{4})*?avi[fs]"),
    ("Portable image format", "*.pbm *.pgm *.ppm *.pxm *.pnm", rb"P[1-6]\s"),
    ("PFM files", "*.pfm", rb"P[Ff]\s"),
    ("Sun rasters", "*.sr *.ras", rb"\x59\xA6\x6A\x95"),
    ("TIFF files", "*.tiff *.tif", rb"II[*+]\x00|MM\x00[*+]"),
    ("OpenEXR Image files", "*.exr", rb"\x76\x2F\x31\x01"),
    ("Radiance HDR", "*.hdr *.pic", rb"#\?(?:RADIANCE|RGBE)"),
    # GDAL is intentionally excluded: its formats don't share a signature we could validate.
)
"""
Name, extensions and file signature (regex of the first bytes) of each supported image format.
https://docs.opencv.org/5.0/main_modules/imgcodecs.html#imread
"""
IMREAD_SIGNATURES = {
    extension: re.compile(signature, re.DOTALL)
    for _, extensions, signature in SUPPORTED_IMREAD_FORMATS
    for extension in extensions.split()
}
"""Compiled `SUPPORTED_IMREAD_FORMATS` signatures by extension (ie: `"*.png"`)"""
IMAGE_SIGNATURE_MAX_SIZE = 64
"""How many bytes to read from the start of a file to match its format signature"""

LOCAL_DRIVE_DEVICE_PATH = re.compile(r"\\\\[?.]\\[A-Za-z]:")
r"""Device path to a local drive letter (ie: `\\?\C:` or `\\.\C:`)"""


class ImageShape(IntEnum):
    Y = 0
    X = 1
    Channels = 2


class ColorChannel(IntEnum):
    Blue = 0
    Green = 1
    Red = 2
    Alpha = 3


class SubprocessKWArgs(TypedDict):
    stdin: int
    stdout: int
    stderr: int
    startupinfo: STARTUPINFO | None
    env: os._Environ[str] | None  # pyright: ignore[reportPrivateUsage]


def decimal(value: float):
    # Using ljust instead of :2f because of python float rounding errors
    return f"{int(value * 100) / 100}".ljust(4, "0")


def is_digit(value: str | int | None):
    """Checks if `value` is a single-digit string from 0-9."""
    if value is None:
        return False
    try:
        return 0 <= int(value) <= 9
    except ValueError, TypeError:
        return False


def is_valid_image(image: MatLike | None) -> TypeGuard[MatLike]:
    return image is not None and bool(image.size)


def is_network_path(path: str):
    r"""
    Whether the path is a UNC path (`\\host\share`), including device paths (`\\?\UNC\...`).
    Only device paths to a local drive letter (`\\?\C:\`) are excluded.

    On Windows, simply accessing a network path can automatically send
    the user's NTLM credentials to that host.
    """
    normalized_path = path.replace("/", "\\")
    return normalized_path.startswith("\\\\") and not LOCAL_DRIVE_DEVICE_PATH.match(normalized_path)


def is_valid_hwnd(hwnd: int):
    """
    Validate the hwnd points to a valid window
    and not the desktop or whatever window obtained with `""`.
    """
    if not hwnd:
        return False
    if sys.platform == "win32":
        return bool(
            win32gui.IsWindow(hwnd)
            and win32gui.GetWindowText(hwnd)
            # The Desktop ("Program Manager") has a title, but isn't a program's window.
            # Windows Graphics Capture can't capture it either.
            # TODO: mhammond/pywin32#1446: Use win32gui.GetShellWindow once available
            and hwnd != ctypes.windll.user32.GetShellWindow()
        )
    return True


# TODO: Kalmat/PyWinCtl#118: Once released, bump the PyWinCtl minimum and delete this block.
# Use `pywinctl.getAllWindows` and `pywinctl.getWindowsWithTitle` instead
# (its default `condition=Re.IS` is the same exact title match).
if sys.platform == "linux":

    def get_all_windows():
        """
        Like `pywinctl.getAllWindows`, but always asks the X server.

        pywinctl asks GNOME Shell instead when `XDG_SESSION_TYPE` is "wayland",
        which fails outside of GNOME, and requires unsafe_mode on GNOME.
        AutoSplit is itself an X11 client (`QT_QPA_PLATFORM=xcb`),
        so XWayland windows are listed by the X server like any other.
        """
        # Connects to the X server on import
        from ewmhlib import defaultEwmhRoot  # noqa: PLC0415
        from pywinctl import Window  # noqa: PLC0415

        windows: list[Window] = []
        for hwnd in defaultEwmhRoot.getClientListStacking() or ():
            try:
                windows.append(Window(hwnd))
            except BadWindow:
                # Window was closed in the meantime
                continue
        return windows

    def get_windows_with_title(title: str):
        return [window for window in get_all_windows() if window.title == title]


def first(iterable: Iterable[T]) -> T:
    """@return: The first element of a collection. Dictionaries will return the first key."""
    return next(iter(iterable))


def try_delete_dc(dc: PyCDC):
    if sys.platform != "win32":
        raise OSError
    try:
        dc.DeleteDC()
    except win32ui.error:
        pass


def get_window_bounds(hwnd: int) -> tuple[int, int, int, int]:
    if sys.platform != "win32":
        raise OSError

    extended_frame_bounds = ctypes.wintypes.RECT()
    ctypes.windll.dwmapi.DwmGetWindowAttribute(
        hwnd,
        DWMWA_EXTENDED_FRAME_BOUNDS,
        ctypes.byref(extended_frame_bounds),
        ctypes.sizeof(extended_frame_bounds),
    )

    window_rect = win32gui.GetWindowRect(hwnd)
    window_left_bounds = extended_frame_bounds.left - window_rect[0]
    window_top_bounds = extended_frame_bounds.top - window_rect[1]
    window_width = extended_frame_bounds.right - extended_frame_bounds.left
    window_height = extended_frame_bounds.bottom - extended_frame_bounds.top
    return window_left_bounds, window_top_bounds, window_width, window_height


# Note: maybe reorganize capture_method module to have
# different helper modules and a methods submodule
def get_input_device_resolution(index: int) -> tuple[int, int] | None:
    if sys.platform != "win32":
        return None
    try:
        from pygrabber import dshow_graph  # noqa: PLC0415
    except OSError as exception:
        # wine can choke on D3D Device Enumeration if missing directshow
        if exception.winerror != winerror.TYPE_E_CANTLOADLIBRARY:
            raise
        return None
    # FilterGraph eagerly builds a WMV profile manager, only used for recording, which we never do.
    # Some wine versions raise E_NOTIMPL on it (IWMProfileManager2.SetSystemProfileVersion)
    dshow_graph.WmProfileManager = lambda: None
    filter_graph = dshow_graph.FilterGraph()
    try:
        filter_graph.add_video_input_device(index)
    # This can happen with virtual cameras throwing errors.
    # For example since OBS 29.1 updated FFMPEG breaking VirtualCam 3.0
    # https://github.com/Toufool/AutoSplit/issues/238
    except COMError:
        return None

    try:
        resolution = filter_graph.get_input_device().get_current_format()
    # For unknown reasons, some devices can raise "ValueError: NULL pointer access".
    # For instance, Oh_DeeR's AVerMedia HD Capture C985 Bus 12
    except ValueError:
        return None
    finally:
        filter_graph.remove_filters()
    return resolution


def open_file(file_path: str | bytes | os.PathLike[str] | os.PathLike[bytes]):
    # Absolute, so the opener can't mistake a relative path starting with "-" for an option
    file_path = os.path.abspath(file_path)
    if sys.platform == "win32":
        os.startfile(file_path)  # noqa: S606
    else:
        opener = "xdg-open" if sys.platform == "linux" else "open"
        subprocess.check_call([opener, file_path])  # noqa: S603


def get_or_create_eventloop():
    try:
        return asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        return asyncio.get_event_loop()


def try_input_device_access():
    """Same as `make_uinput` in `keyboard/_nixcommon.py`."""
    if sys.platform != "linux":
        return False
    try:
        UI_SET_EVBIT = 0x40045564  # noqa: N806
        with open("/dev/uinput", "wb") as uinput:
            fcntl.ioctl(uinput, UI_SET_EVBIT)
    except OSError:
        return False
    return True


def fire_and_forget(func: Callable[..., Any]):
    """
    Runs synchronous function asynchronously without waiting for a response.

    Uses threads on Windows because
    ~~`RuntimeError: There is no current event loop in thread 'MainThread'`~~
    maybe asyncio has issues. Unsure. See alpha.5 and https://github.com/Avasam/AutoSplit/issues/36

    Uses asyncio on Linux because of a `Segmentation fault (core dumped)`
    """

    def wrapped(*args: Any, **kwargs: Any):
        if sys.platform == "win32":
            thread = Thread(target=func, args=args, kwargs=kwargs)
            thread.start()
            return thread
        return get_or_create_eventloop().run_in_executor(None, partial(func, *args, **kwargs))

    return wrapped


def flatten(nested_iterable: Iterable[Iterable[T]]) -> chain[T]:
    return chain.from_iterable(nested_iterable)


def is_supported_image_file(path: str):
    """
    Whether the file's extension is in `SUPPORTED_IMREAD_FORMATS`
    and its content starts with the signature of that format.

    `cv2.imdecode` picks a decoder based on the file's content, not its extension.
    This ensures untrusted files can only ever reach the decoder of the format they claim to be.
    """
    signature = IMREAD_SIGNATURES.get("*" + os.path.splitext(path)[1].lower())
    if signature is None:
        return False
    with open(path, mode="rb") as file:
        header = file.read(IMAGE_SIGNATURE_MAX_SIZE)
    return signature.match(header) is not None


def imread(filename: str, flags: int = cv2.IMREAD_COLOR):
    decoded_image = cv2.imdecode(np.fromfile(filename, dtype=np.uint8), flags)
    if decoded_image is None:
        raise ValueError(f"Could not decode '{filename}'. Make sure it is an image")
    return decoded_image


def imwrite(filename: str, img: MatLike, params: Sequence[int] = ()):
    success, encoded_img = cv2.imencode(os.path.splitext(filename)[1], img, params)
    if not success:
        raise OSError(f"cv2 could not write to path {filename}")
    encoded_img.tofile(filename)


def subprocess_kwargs():
    """
    Create a set of arguments which make a ``subprocess.Popen`` (and
    variants) call work with or without Pyinstaller, ``--noconsole`` or
    not, on Windows and Linux.

    Typical use:
    ```python
    subprocess.call(["program_to_run", "arg_1"], **subprocess_args())
    ```
    ---
    Originally found in https://github.com/madmaze/pytesseract/blob/master/pytesseract/pytesseract.py
    Recipe from https://github.com/pyinstaller/pyinstaller/wiki/Recipe-subprocess
    which itself is taken from https://github.com/bjones1/enki/blob/master/enki/lib/get_console_output.py
    """
    # The following is true only on Windows.
    if sys.platform == "win32":
        # On Windows, subprocess calls will pop up a command window by default when run from
        # Pyinstaller with the ``--noconsole`` option. Avoid this distraction.
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        # https://github.com/madmaze/pytesseract/blob/88839f03590578a10e806a5244704437c9d477da/pytesseract/pytesseract.py#L236
        startupinfo.wShowWindow = subprocess.SW_HIDE
        # Windows doesn't search the path by default. Pass it an environment so it will.
        env = os.environ
    else:
        startupinfo = None
        env = None
    # On Windows, running this from the binary produced by Pyinstaller
    # with the ``--noconsole`` option requires redirecting everything
    # (stdin, stdout, stderr) to avoid an OSError exception
    # "[Error 6] the handle is invalid."
    return SubprocessKWArgs(
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        startupinfo=startupinfo,
        env=env,
    )


def run_tesseract(png: bytes):
    """
    Executes the tesseract CLI and pipes a PNG encoded image to it.

    @param png: PNG encoded image as byte array
    @return: The recognized output string from tesseract.
    """
    return (
        subprocess  # noqa: S603 # Only using known literal strings or shutil.which result
        .Popen(TESSERACT_CMD, **subprocess_kwargs())
        .communicate(input=png)[0]
        .decode()
    )


def list_processes():
    if sys.platform == "win32":
        return [
            # The first row is the process name
            line.split()[0]
            for line in subprocess.check_output(
                "C:/Windows/System32/tasklist.exe", text=True
            ).splitlines()[3:]  # Skip the table header lines
            if line
        ]

    return subprocess.check_output(
        ("/usr/bin/ps", "-eo", "comm"),
        text=True,
    ).splitlines()[1:]  # Skip the header line


# Environment specifics
WINDOWS_BUILD_NUMBER = int(platform.version().split(".")[-1]) if sys.platform == "win32" else -1
FIRST_WIN_11_BUILD = 22000
WGC_MIN_BUILD = 17134
"""https://docs.microsoft.com/en-us/uwp/api/windows.graphics.capture.graphicscapturepicker#applies-to"""
FROZEN = hasattr(sys, "frozen")
"""Running from build made by PyInstaller"""
auto_split_directory = os.path.dirname(
    os.environ["APPIMAGE"]
    if sys.platform != "win32" and "APPIMAGE" in os.environ
    else sys.executable
    if FROZEN
    else os.path.abspath(__file__)
)
"""The directory of the AutoSplit executable or AutoSplit.py"""

# Shared strings
with open(resource_path("pyproject.toml"), mode="rb") as pyproject:
    # Check `excludeBuildNumber` during workflow dispatch build generate a clean version number
    AUTOSPLIT_VERSION: str = tomllib.load(pyproject)["project"]["version"] + (
        f"-{AUTOSPLIT_BUILD_NUMBER}" if AUTOSPLIT_BUILD_NUMBER else ""
    )
GITHUB_REPOSITORY = AUTOSPLIT_GITHUB_REPOSITORY
