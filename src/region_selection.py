from __future__ import annotations

import sys
from math import ceil
from typing import TYPE_CHECKING, override

import cv2
import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtTest import QTest
from pywinctl import getTopWindowAt

import error_messages
from capture_method import Region
from utils import (
    ALPHA_CHANNEL_COUNT,
    MAXBYTE,
    SUPPORTED_IMREAD_FORMATS,
    ImageShape,
    auto_split_directory,
    get_window_bounds,
    imread,
    is_supported_image_file,
    is_valid_hwnd,
    is_valid_image,
)

if sys.platform == "win32":
    import win32gui

# TODO: Kalmat/PyWinCtl#118: Remove with the Linux workaround in _get_top_window_at
if sys.platform == "linux":
    from pywinbox import pointInBox

    from utils import get_all_windows

if TYPE_CHECKING:
    from cv2.typing import MatLike, Point

    from AutoSplit import AutoSplit

    if sys.platform == "linux":
        from Xlib.xobject.drawable import Window

GNOME_DESKTOP_ICONS_EXTENSION = "@!0,0;BDHF"
ALIGN_REGION_THRESHOLD = 0.9
BORDER_WIDTH = 2
IMREAD_EXT_FILTER = (
    "All Files ("
    + " ".join(f"{extensions}" for _, extensions, _ in SUPPORTED_IMREAD_FORMATS)
    + ");;"
    + ";;".join(
        f"{imread_format} ({extensions})"
        for imread_format, extensions, _ in SUPPORTED_IMREAD_FORMATS
    )
)


def _get_top_window_at(x: int, y: int):
    """Give QWidget time to disappear to avoid Xlib.error.BadDrawable on Linux."""
    if sys.platform == "linux":
        # 80ms was the minimum needed when tested in increments of 10ms on my Pop!_OS 22.04 VM
        QTest.qWait(80)
        # TODO: Kalmat/PyWinCtl#118: Remove this return entirely
        # pywinctl.getTopWindowAt is the same loop but over pywinctl.getAllWindows
        return next(
            (window for window in reversed(get_all_windows()) if pointInBox(x, y, window.box)),
            None,
        )
    return getTopWindowAt(x, y)


# TODO: For later as a different picker option
# def __select_graphics_item(autosplit: "AutoSplit"):
#     """Uses the built-in GraphicsCapturePicker to select the Window."""
#     if sys.platform != "win32":
#         raise OSError
#     from winrt._winrt import initialize_with_window
#     from winrt.windows.foundation import AsyncStatus, IAsyncOperation
#     from winrt.windows.graphics.capture import GraphicsCaptureItem, GraphicsCapturePicker
#
#     def callback(
#         async_operation: IAsyncOperation[GraphicsCaptureItem],
#         async_status: AsyncStatus,
#     ):
#         try:
#             if async_status != AsyncStatus.COMPLETED:
#                 return
#         except SystemError as exception:
#             # HACK: can happen when closing the GraphicsCapturePicker
#             if str(exception).endswith("returned a result with an error set"):
#                 return
#             raise
#         item = async_operation.get_results()
#         if not item:
#             return
#         autosplit.settings_dict["captured_window_title"] = item.display_name
#         autosplit.capture_method.reinitialize()
#
#     picker = GraphicsCapturePicker()
#     initialize_with_window(picker, autosplit.effectiveWinId())
#     async_operation = picker.pick_single_item_async()
#     # None if the selection is canceled
#     if async_operation:
#         async_operation.completed = callback


def select_region(autosplit: AutoSplit):
    selection = SelectRegionWidget.wait_for_selection()
    if selection is None:
        return  # No selection done

    window = _get_top_window_at(selection["x"], selection["y"])
    if not window:
        error_messages.region()
        return
    hwnd = window.getHandle()
    window_text = window.title
    if not is_valid_hwnd(hwnd) or not window_text:
        error_messages.region()
        return

    autosplit.hwnd = hwnd
    autosplit.settings_dict["captured_window_title"] = window_text
    autosplit.capture_method.reinitialize()

    if sys.platform == "win32":
        left_bounds, top_bounds, *_ = get_window_bounds(hwnd)
        window_x, window_y, *_ = win32gui.GetWindowRect(hwnd)
        offset_x = window_x + left_bounds
        offset_y = window_y + top_bounds
    else:
        root: Window = window._xWin.query_tree().root  # pyright:ignore[reportPrivateUsage] # noqa: SLF001
        data = root.translate_coords(window._xWin.id, 0, 0)._data  # pyright:ignore[reportPrivateUsage] # noqa: SLF001
        offset_x = data["x"]
        offset_y = data["y"]

    __set_region_values(
        autosplit,
        x=selection["x"] - offset_x,
        y=selection["y"] - offset_y,
        width=selection["width"],
        height=selection["height"],
    )


def select_window(autosplit: AutoSplit):
    selection = SelectWindowWidget.wait_for_selection()
    if selection is None:
        return  # No selection done

    window = _get_top_window_at(selection["x"], selection["y"])
    if not window:
        error_messages.region()
        return
    hwnd = window.getHandle()
    window_text = window.title
    if not is_valid_hwnd(hwnd) or not window_text:
        error_messages.region()
        return

    autosplit.hwnd = hwnd
    autosplit.settings_dict["captured_window_title"] = window_text
    autosplit.capture_method.reinitialize()

    if sys.platform == "win32":
        # Exclude the borders and titlebar from the window selection. To only get the client area.
        _, __, window_width, window_height = get_window_bounds(hwnd)
        _, __, client_width, client_height = win32gui.GetClientRect(hwnd)
        border_width = ceil((window_width - client_width) / 2)
        titlebar_with_border_height = window_height - client_height - border_width
    else:
        data = window._xWin.get_geometry()._data  # pyright:ignore[reportPrivateUsage] # noqa: SLF001
        client_height = data["height"]
        client_width = data["width"]
        border_width = data["border_width"]
        titlebar_with_border_height = border_width

    __set_region_values(
        autosplit,
        x=border_width,
        y=titlebar_with_border_height,
        width=client_width,
        height=client_height - border_width * 2,
    )


def align_region(autosplit: AutoSplit):
    # Check to see if a region has been set
    if not autosplit.capture_method.check_selected_region_exists():
        error_messages.region()
        return
    # This is the image used for aligning the capture region to the best fit for the user.
    template_filename = QtWidgets.QFileDialog.getOpenFileName(
        autosplit,
        "Select Reference Image",
        autosplit.settings_dict["split_image_directory"] or auto_split_directory,
        IMREAD_EXT_FILTER,
    )[0]

    # Return if the user presses cancel
    if not template_filename:
        return

    if not is_supported_image_file(template_filename):
        error_messages.image_validity()
        return
    template = imread(template_filename, cv2.IMREAD_UNCHANGED)
    # Captures are standardized to BGR, so drop the template's alpha channel if present
    if template.shape[ImageShape.Channels] == ALPHA_CHANNEL_COUNT:
        template = cv2.cvtColor(template, cv2.COLOR_BGRA2BGR)

    # Validate template is a valid image file
    if not is_valid_image(template):
        error_messages.image_validity()
        return

    # Obtaining the capture of a region which contains the
    # subregion being searched for to align the image.
    capture = autosplit.capture_method.get_frame()

    if not is_valid_image(capture):
        error_messages.region()
        return

    best_match, best_height, best_width, best_loc = __test_alignment(capture, template)

    # Go ahead and check if this satisfies our requirement before setting the region
    # We don't want a low similarity image to be aligned.
    if best_match < ALIGN_REGION_THRESHOLD:
        error_messages.alignment_not_matched()
        return

    # The new region can be defined by using the min_loc point
    # and the best_height and best_width of the template.
    __set_region_values(
        autosplit,
        x=autosplit.settings_dict["capture_region"]["x"] + best_loc[0],
        y=autosplit.settings_dict["capture_region"]["y"] + best_loc[1],
        width=best_width,
        height=best_height,
    )


def __set_region_values(autosplit: AutoSplit, x: int, y: int, width: int, height: int):
    autosplit.x_spinbox.setValue(x)
    autosplit.y_spinbox.setValue(y)
    autosplit.width_spinbox.setValue(width)
    autosplit.height_spinbox.setValue(height)

    # Read back from the spin boxes, as they clamp to their range,
    # and won't emit valueChanged if the clamped value didn't change.
    autosplit.settings_dict["capture_region"]["x"] = autosplit.x_spinbox.value()
    autosplit.settings_dict["capture_region"]["y"] = autosplit.y_spinbox.value()
    autosplit.settings_dict["capture_region"]["width"] = autosplit.width_spinbox.value()
    autosplit.settings_dict["capture_region"]["height"] = autosplit.height_spinbox.value()


def __test_alignment(capture: MatLike, template: MatLike):
    """
    Obtain the best matching point for the template within the
    capture. This assumes that the template is actually smaller
    than the dimensions of the capture. Since we are using SQDIFF
    the best match will be the min_val which is located at min_loc.
    The best match found in the image, set everything to 0 by default
    so that way the first match will overwrite these values.
    """
    best_match = 0.0
    best_height = 0
    best_width = 0
    best_loc: Point = (0, 0)

    # This tests 50 images scaled from 20% to 300% of the original template size
    for scale in np.linspace(0.2, 3, num=56):
        width = int(template.shape[ImageShape.X] * scale)
        height = int(template.shape[ImageShape.Y] * scale)

        # The template can not be larger than the capture
        if width > capture.shape[ImageShape.X] or height > capture.shape[ImageShape.Y]:
            continue

        resized = cv2.resize(template, (width, height), interpolation=cv2.INTER_NEAREST)

        result = cv2.matchTemplate(capture, resized, cv2.TM_SQDIFF)
        min_val, _, min_loc, *_ = cv2.minMaxLoc(result)

        # The maximum value for SQ_DIFF is dependent on the size of the template
        # we need this value to normalize it from 0.0 to 1.0
        max_error = resized.size * MAXBYTE * MAXBYTE
        similarity = 1 - (min_val / max_error)

        # Check if the similarity was good enough to get alignment
        if similarity > best_match:
            best_match = similarity
            best_width = width
            best_height = height
            best_loc = min_loc
    return best_match, best_height, best_width, best_loc


class BaseSelectWidget(QtWidgets.QWidget):
    selection: Region | None = None

    @classmethod
    def wait_for_selection(cls):
        """
        Cover each screen with its own selection overlay, and wait for a selection on any of them.

        A single overlay spanning the whole virtual desktop breaks with mixed DPI scaling:
        Qt scales an entire window by a single screen's scale factor, so that overlay would
        neither cover every screen, nor map back to the native coordinates used to find and
        capture windows. https://github.com/Toufool/AutoSplit/issues/258
        """
        # Mirrored displays on X11 and XWayland can be reported as separate screens
        # with the same geometry. Only cover them once, to not stack overlays.
        screens = {
            screen.geometry().getRect(): screen for screen in QtWidgets.QApplication.screens()
        }
        selectors = [cls(screen) for screen in screens.values()]
        # Need to wait until the user has made a selection (or cancelled) on any of the screens
        # before moving on with selecting the window settings
        while not any(selector.isHidden() for selector in selectors):
            QTest.qWait(1)
        for selector in selectors:
            selector.close()
        return next(
            (selector.selection for selector in selectors if selector.selection is not None),
            None,
        )

    def __init__(self, screen: QtGui.QScreen):
        super().__init__()
        # Cover a single screen, so the whole widget shares that screen's scale factor.
        bounding_rect = screen.geometry()
        self.setScreen(screen)
        self.setGeometry(bounding_rect)
        self.setFixedSize(bounding_rect.size())  # Prevent move/resizing on Linux
        self.setWindowFlags(
            QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
            # BypassWindowManagerHint (X11 override-redirect) prevents the WM from clamping
            # the window position, which is needed for monitors at negative coordinates.
            | QtCore.Qt.WindowType.BypassWindowManagerHint
        )
        self.show()
        self.setWindowTitle(type(self).__name__)
        self.setWindowOpacity(0.5)
        self.activateWindow()  # BypassWindowManagerHint skips WM focus; request it explicitly

    @override
    def keyPressEvent(self, event: QtGui.QKeyEvent):
        if event.key() == QtCore.Qt.Key.Key_Escape:
            self.close()

    def _to_native(self, position: QtCore.QPointF):
        """
        Convert a position relative to this widget, in device-independent pixels,
        to native screen coordinates, as used by the OS's window and capture APIs.

        Qt keeps a screen's top-left at its native coordinates
        and only scales its size, which is what this widget covers.
        """
        origin = self.geometry().topLeft()
        device_pixel_ratio = self.devicePixelRatio()
        return (
            origin.x() + round(position.x() * device_pixel_ratio),
            origin.y() + round(position.y() * device_pixel_ratio),
        )


class SelectWindowWidget(BaseSelectWidget):
    """Widget to select a window and obtain its bounds."""

    @override
    def mouseReleaseEvent(self, event: QtGui.QMouseEvent):
        x, y = self._to_native(event.position())
        self.selection = Region(x=x, y=y, width=0, height=0)
        self.close()


class SelectRegionWidget(BaseSelectWidget):
    """
    Widget for dragging screen region
    Originated from https://github.com/harupy/snipping-tool .
    """

    __begin = QtCore.QPointF()
    __end = QtCore.QPointF()

    def __init__(self, screen: QtGui.QScreen):
        super().__init__(screen)
        self.setCursor(QtCore.Qt.CursorShape.CrossCursor)

    @override
    def paintEvent(self, event: QtGui.QPaintEvent):
        if self.__begin != self.__end:
            qpainter = QtGui.QPainter(self)
            qpainter.setPen(QtGui.QPen(QtGui.QColor("red"), BORDER_WIDTH))
            qpainter.setBrush(QtGui.QColor("opaque"))
            qpainter.drawRect(QtCore.QRectF(self.__begin, self.__end))

    def __clamp_to_screen(self, position: QtCore.QPointF):
        """
        Keep the selection on this widget's screen.
        The mouse stays grabbed by this widget when dragging over to another screen,
        but positions outside of it can't be mapped back with this screen's scale factor.
        """
        return QtCore.QPointF(
            min(max(position.x(), 0), self.width()),
            min(max(position.y(), 0), self.height()),
        )

    @override
    def mousePressEvent(self, event: QtGui.QMouseEvent):
        self.__begin = event.position()
        self.__end = self.__begin
        self.update()

    @override
    def mouseMoveEvent(self, event: QtGui.QMouseEvent):
        self.__end = self.__clamp_to_screen(event.position())
        self.update()

    @override
    def mouseReleaseEvent(self, event: QtGui.QMouseEvent):
        self.__end = self.__clamp_to_screen(event.position())
        if self.__begin != self.__end:
            left, top = self._to_native(
                QtCore.QPointF(
                    min(self.__begin.x(), self.__end.x()),
                    min(self.__begin.y(), self.__end.y()),
                )
            )
            right, bottom = self._to_native(
                QtCore.QPointF(
                    max(self.__begin.x(), self.__end.x()),
                    max(self.__begin.y(), self.__end.y()),
                )
            )
            self.selection = Region(x=left, y=top, width=right - left, height=bottom - top)
            self.close()
