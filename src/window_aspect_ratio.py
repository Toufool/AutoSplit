"""
Keep a window's aspect ratio during interactive resizes. Qt has no API for it,
so this goes through the platform's window manager.
"""

import sys
from collections.abc import Callable

from PySide6 import QtCore, QtGui, QtWidgets

if sys.platform == "win32":
    import ctypes
    import ctypes.wintypes

    import win32con
    import win32gui

if sys.platform == "linux":
    import ctypes

    from Xlib import Xutil
    from Xlib.display import Display

    class _XcbCookie(ctypes.Structure):
        _fields_ = (("sequence", ctypes.c_uint),)

    # Already loaded by Qt's xcb platform plugin
    _libxcb = ctypes.CDLL("libxcb.so.1")
    _libxcb.xcb_flush.argtypes = (ctypes.c_void_p,)
    _libxcb.xcb_get_input_focus.argtypes = (ctypes.c_void_p,)
    _libxcb.xcb_get_input_focus.restype = _XcbCookie
    _libxcb.xcb_get_input_focus_reply.argtypes = (ctypes.c_void_p, _XcbCookie, ctypes.c_void_p)
    _libxcb.xcb_get_input_focus_reply.restype = ctypes.c_void_p
    _libc = ctypes.CDLL(None)
    _libc.free.argtypes = (ctypes.c_void_p,)

    _x_display: Display | None = None
    _QT_NORMAL_HINTS_FIELDS = (
        "min_width",
        "min_height",
        "max_width",
        "max_height",
        "width_inc",
        "height_inc",
        "win_gravity",
    )

type NativeEventType = QtCore.QByteArray | bytes | bytearray | memoryview[int]

type SizeForEdge = Callable[[QtCore.QSize, QtCore.Qt.Orientation | None], QtCore.QSize]
"""
Given a window size, returns the closest size with the right aspect ratio.
Following the width (`Horizontal`), the height (`Vertical`), or fitting within it (`None`).
"""


def set_x11_aspect_ratio_hints(
    window: QtWidgets.QWidget, base_and_aspect: tuple[QtCore.QSize, QtCore.QSize] | None
):
    """
    Set the ICCCM size hints so the window manager keeps `window.size() - base`
    at the `aspect` ratio, live during interactive resizes. `None` removes them.

    The window manager also applies them to the window's own resize requests, with its own
    rounding: remove them before resizing the window, and set them again after.
    Qt rewrites `WM_NORMAL_HINTS` (without an aspect ratio) whenever the window's minimum or
    maximum size changes. No-op if Qt isn't on X11 (xcb).
    """
    if sys.platform != "linux":
        return
    application = QtGui.QGuiApplication.instance()
    # Checked first: nativeInterface crashes on other platforms (ie: offscreen)
    if (
        not isinstance(application, QtGui.QGuiApplication)
        or QtGui.QGuiApplication.platformName() != "xcb"
    ):
        return
    x11_application = application.nativeInterface()
    if not isinstance(x11_application, QtGui.QNativeInterface.QX11Application):
        return
    window_id = int(window.winId())
    # Qt may still hold its own requests on its connection. Round-trip it, so the X server has
    # applied those (WM_NORMAL_HINTS, resizes) before ours, and Qt's don't overwrite ours after.
    connection = x11_application.connection()
    _libxcb.xcb_flush(connection)
    _libc.free(
        _libxcb.xcb_get_input_focus_reply(connection, _libxcb.xcb_get_input_focus(connection), None)
    )

    global _x_display  # noqa: PLW0603 # lazily opened, shared connection
    if _x_display is None:
        _x_display = Display()
    x_window = _x_display.create_resource_object("window", window_id)
    hints = x_window.get_wm_normal_hints()
    flags = (hints.flags if hints else 0) & ~(Xutil.PAspect | Xutil.PBaseSize)
    base, aspect = base_and_aspect or (QtCore.QSize(0, 0), QtCore.QSize(0, 0))
    aspect_ratio = {"num": aspect.width(), "denum": aspect.height()}
    # Keep what Qt set. Passed as one dict: python-xlib lets a `hints` argument override `**keys`.
    x_window.set_wm_normal_hints({
        **({field: getattr(hints, field) for field in _QT_NORMAL_HINTS_FIELDS} if hints else {}),
        "flags": flags | (Xutil.PAspect | Xutil.PBaseSize if base_and_aspect else 0),
        "min_aspect": aspect_ratio,
        "max_aspect": aspect_ratio,
        "base_width": base.width(),
        "base_height": base.height(),
    })
    _x_display.flush()


def _windows_frame_size(hwnd: int):
    """The size the window's frame adds around its client area, in physical pixels."""
    if sys.platform != "win32":
        raise OSError

    window_left, window_top, window_right, window_bottom = win32gui.GetWindowRect(hwnd)
    _, _, client_width, client_height = win32gui.GetClientRect(hwnd)
    return QtCore.QSize(
        window_right - window_left - client_width, window_bottom - window_top - client_height
    )


def constrain_windows_sizing(
    window: QtWidgets.QWidget, event_type: NativeEventType, message: int, size_for: SizeForEdge
):
    """
    Handle `WM_SIZING`, sent continuously during an interactive resize, by adjusting the dragged
    rectangle to `size_for` the edge being dragged. Returns whether `message` was handled.
    """
    if sys.platform != "win32" or event_type != b"windows_generic_MSG":
        return False
    msg = ctypes.wintypes.MSG.from_address(int(message))
    if msg.message != win32con.WM_SIZING:
        return False
    # The dragged rectangle includes the window's frame, in physical pixels
    rect = ctypes.wintypes.RECT.from_address(msg.lParam)
    edge = msg.wParam
    frame = _windows_frame_size(int(window.winId()))
    device_pixel_ratio = window.devicePixelRatioF()

    follow = None
    if edge in {win32con.WMSZ_LEFT, win32con.WMSZ_RIGHT}:
        follow = QtCore.Qt.Orientation.Horizontal
    elif edge in {win32con.WMSZ_TOP, win32con.WMSZ_BOTTOM}:
        follow = QtCore.Qt.Orientation.Vertical
    size = (
        size_for(
            QtCore.QSize(
                round((rect.right - rect.left - frame.width()) / device_pixel_ratio),
                round((rect.bottom - rect.top - frame.height()) / device_pixel_ratio),
            ),
            follow,
        )
        * device_pixel_ratio
        + frame
    )

    # Keep the opposite edges in place
    if edge in {win32con.WMSZ_LEFT, win32con.WMSZ_TOPLEFT, win32con.WMSZ_BOTTOMLEFT}:
        rect.left = rect.right - size.width()
    else:
        rect.right = rect.left + size.width()
    if edge in {win32con.WMSZ_TOP, win32con.WMSZ_TOPLEFT, win32con.WMSZ_TOPRIGHT}:
        rect.top = rect.bottom - size.height()
    else:
        rect.bottom = rect.top + size.height()
    return True
