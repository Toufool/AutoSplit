#!/usr/bin/env python3

import os
import sys
import warnings

# Enable all warnings, which Python hides by default outside __main__
warnings.simplefilter("default")

if sys.version_info >= (3, 15):
    # Packages whose *internal* imports must stay eager
    # (importing them from elsewhere is still lazy):
    # - stdlib: gains nothing (loads at startup anyway),
    #   and its lazy proxies fail to reify under shiboken6's patched __import__
    #   (e.g. typing.Union: "'lazy_import' object is not subscriptable").
    # - shiboken6/shibokensupport: patch __import__ (feature_import) and exec
    #   embedded modules behind aliased spec names
    #   (PySide6.support.signature.* vs shibokensupport.*).
    # - numpy: its self-check raises a bogus version conflict when imported
    #   through shiboken6's patched __import__.
    # - Levenshtein: its lazy "import rapidfuzz.distance.X as _X" statements recurse
    #   infinitely (RecursionError) when reified through shiboken6's patched __import__.
    _EAGER_INTERNALS = (
        frozenset({
            "PySide6",
            "shiboken6",
            "shibokensupport",
            "numpy",
            "Levenshtein",
        })
        | sys.stdlib_module_names
    )

    def _lazy_imports_filter(
        importing: str | None,
        imported: str,
        fromlist: tuple[str, ...] | None = None,  # noqa: ARG001
        /,
    ) -> bool:
        # No importer means exec'd/embedded code (e.g. shiboken6's signature
        # bootstrap), which can't be trusted to resolve lazy proxies.
        if not importing:
            return False
        # Imports within the same top-level package must stay eager:
        # - A package importing its own submodule rebinds the submodule name on
        #   the parent package, clobbering any same-named lazy proxy in the
        #   package's namespace
        #   (e.g. "from capture_method.ScrotCaptureMethod import ScrotCaptureMethod").
        #   https://github.com/python/cpython/issues/151208
        # - A relative "from . import x" binds a lazy proxy that fails to reify
        #   on attribute access (e.g. PIL/__init__.py's
        #   "__version__ = _version.__version__" sees the raw proxy).
        #   TODO: Report upstream, possibly same root cause as the issue above.
        if importing.partition(".")[0] == imported.partition(".")[0]:
            return False
        return importing.partition(".")[0] not in _EAGER_INTERNALS

    sys.set_lazy_imports_filter(_lazy_imports_filter)
    sys.set_lazy_imports("all")

# Prevent PyAutoGUI and pywinctl from setting Process DPI Awareness,
# which Qt tries to do then throws warnings about it.
# The unittest workaround significantly increases
# build time, boot time and build size with PyInstaller.
# https://github.com/asweigart/pyautogui/issues/663#issuecomment-1296719464
# QT doesn't call those from Python/ctypes, meaning we can stop other programs from setting it.
if sys.platform == "win32":
    import ctypes

    def do_nothing(*_): ...

    # pyautogui._pyautogui_win.py
    ctypes.windll.user32.SetProcessDPIAware = do_nothing  # pyright: ignore[reportAttributeAccessIssue]
    # pymonctl._pymonctl_win.py
    # pywinbox._pywinbox_win.py
    ctypes.windll.shcore.SetProcessDpiAwareness = do_nothing  # pyright: ignore[reportAttributeAccessIssue]
if sys.platform == "linux":
    # Fixes "undefined symbol: wl_proxy_marshal_flags" on some older Wayland based distros
    # https://bugreports.qt.io/browse/QTBUG-114635
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
    # Useful for debugging missing system packages
    # os.environ.setdefault("QT_DEBUG_PLUGINS", "1")

# ruff: disable[E402] # https://github.com/astral-sh/ruff/issues/21423

# Tee stdout/stderr as soon as possible, so import-time warnings and errors are also caught.
# This must run after the platform-specific setup above (which has to happen before any Qt import).
import log_capture

log_capture.install()

import re
import signal
from collections.abc import Callable
from time import time
from types import FunctionType
from typing import TYPE_CHECKING, NoReturn, cast, override

import cv2
import numpy as np
from PySide6 import QtCore, QtGui
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFileDialog,
    QMainWindow,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

import error_messages
import user_profile
from AutoControlledThread import AutoControlledThread
from AutoSplitImage import AutoSplitImage, ImageType
from capture_method import CaptureMethodEnum
from capture_method.CaptureMethodBase import CaptureMethodBase
from gen import about, design, settings, update_checker
from hotkeys import (
    HOTKEYS,
    KEYBOARD_GROUPS_ISSUE,
    KEYBOARD_UINPUT_ISSUE,
    after_setting_hotkey,
    send_command,
)
from menu_bar import (
    about_qt,
    about_qt_for_python,
    check_for_updates,
    get_default_settings_from_ui,
    open_about,
    open_settings,
    open_update_checker,
    view_help,
)
from preview_label import PREVIEW_ASPECT_RATIO, PreviewLabel
from region_selection import align_region, select_region, select_window
from split_parser import BELOW_FLAG, DUMMY_FLAG, PAUSE_FLAG, parse_and_validate_images
from user_profile import get_default_profile
from utils import (
    ALPHA_CHANNEL_COUNT,
    AUTOSPLIT_VERSION,
    FROZEN,
    ONE_SECOND,
    auto_split_directory,
    decimal,
    flatten,
    imwrite,
    is_valid_image,
    list_processes,
    open_file,
)
from window_aspect_ratio import (
    NativeEventType,
    constrain_windows_sizing,
    set_x11_aspect_ratio_hints,
)

# ruff: enable[E402]

if TYPE_CHECKING:
    from cv2.typing import MatLike

CHECK_FPS_ITERATIONS = 10
SNAP_WINDOW_SIZE_DELAY = 300
"""Milliseconds without resizing before the window snaps to its previews' aspect ratio."""
SNAP_WINDOW_SIZE_TOLERANCE = 1
"""Pixels"""

LOG_STDERR_COLOR = QtGui.QColor("#c0392b")
"""Color for log lines that came from stderr (warnings, errors, tracebacks).
Source: Pomegranate from https://flatuicolors.com/palette/defo"""
LOG_LOCATION_PREFIX_RE = re.compile(r"^\S+:\d+:\s+")
"""Matches a leading `path:lineno:` (e.g. from a warning) to drop it from the footer preview."""


class AutoSplit(QMainWindow, design.Ui_MainWindow):
    # Parse command line args
    is_auto_controlled = "--auto-controlled" in sys.argv
    keyed_handshake = "--keyed-handshake" in sys.argv
    start_minimized = "--minimized" in sys.argv

    # Signals
    start_auto_splitter_signal = QtCore.Signal()
    reset_signal = QtCore.Signal()
    skip_split_signal = QtCore.Signal()
    undo_split_signal = QtCore.Signal()
    pause_signal = QtCore.Signal()
    screenshot_signal = QtCore.Signal()
    after_setting_hotkey_signal = QtCore.Signal()
    update_checker_widget_signal = QtCore.Signal(str, bool)
    reload_images_signal = QtCore.Signal()
    # Use this signal when trying to show an error from outside the main thread
    show_error_signal = QtCore.Signal(FunctionType)

    # Timers
    timer_live_image = QtCore.QTimer()
    timer_live_image.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
    timer_start_image = QtCore.QTimer()
    timer_start_image.setTimerType(QtCore.Qt.TimerType.PreciseTimer)

    # Widgets
    AboutWidget: about.Ui_AboutAutoSplitWidget | None = None
    UpdateCheckerWidget: update_checker.Ui_UpdateChecker | None = None
    CheckForUpdatesThread: QtCore.QThread | None = None
    SettingsWidget: settings.Ui_SettingsWidget | None = None

    def __init__(self):  # noqa: PLR0915
        super().__init__()

        # Initialize a few attributes
        self.hwnd = 0
        """Window Handle used for Capture Region"""
        self.last_saved_settings = get_default_profile()
        self.similarity = 0.0
        self.split_image_number = 0
        self.split_images_and_loop_number: list[tuple[AutoSplitImage, int]] = []
        self.split_groups: list[list[int]] = []
        self.capture_method = CaptureMethodBase(self)
        self.is_running = False

        self.last_successfully_loaded_settings_file_path = ""
        """Path of the settings file to default to. `None` until we try to load once."""

        # Automatic timer start
        self.highest_similarity = 0.0
        self.reset_highest_similarity = 0.0

        # Ensure all other attributes are defined
        self.waiting_for_split_delay = False
        self.split_below_threshold = False
        self.pause_after_manual_split = False
        """Set by a manual split/skip/undo, so comparison waits for the default pause time."""
        self.run_start_time = 0.0
        self.start_image: AutoSplitImage | None = None
        self.reset_images: list[AutoSplitImage] = []
        self.split_images: list[AutoSplitImage] = []
        self.split_image: AutoSplitImage | None = None
        self.update_auto_control: AutoControlledThread | None = None

        # Setup global error handling
        def _show_error_signal_slot(error_message_box: Callable[..., object]):
            return error_message_box()

        self.show_error_signal.connect(_show_error_signal_slot)
        sys.excepthook = error_messages.make_excepthook(self)

        self.setupUi(self)
        self.setWindowTitle(
            f"AutoSplit v{AUTOSPLIT_VERSION}"
            + (" (externally controlled)" if self.is_auto_controlled else "")
        )
        # Created before anything resizes the window. Snaps the window to its previews' aspect
        # ratio once resizing settled: snapping during an interactive resize fights the window
        # manager.
        self._snap_window_size_timer = QtCore.QTimer(self)
        self._snap_window_size_timer.setSingleShot(True)
        self._snap_window_size_timer.setInterval(SNAP_WINDOW_SIZE_DELAY)
        self._snap_window_size_timer.timeout.connect(self._snap_window_size)
        self._setup_log_footer()

        # Hotkeys need to be initialized to be passed as thread arguments in hotkeys.py
        for hotkey in HOTKEYS:
            setattr(self, f"{hotkey}_hotkey", None)

        # Get default values defined in SettingsDialog
        self.settings_dict = get_default_settings_from_ui(self)
        self.action_check_for_updates_on_open.setChecked(
            cast(
                "bool", user_profile.QT_SETTINGS.value("check_for_updates_on_open", True, type=bool)
            )
        )
        if self.is_auto_controlled:
            self.start_auto_splitter_button.setEnabled(False)

            # Send version and process ID to stdout
            if self.keyed_handshake:
                # Each line names its value, so order and other output don't matter
                print(f"version|{AUTOSPLIT_VERSION}\npid|{os.getpid()}", flush=True)
            else:
                # Legacy handshake, for integrations that don't pass --keyed-handshake
                # (LiveSplit.AutoSplitIntegration v1.8.3 and older).
                # THIS HAS TO BE THE FIRST TWO LINES SENT
                print(f"{AUTOSPLIT_VERSION}\n{os.getpid()}", flush=True)

            # Use and Start the thread that checks for updates from LiveSplit
            self.update_auto_control = AutoControlledThread(self)
            self.update_auto_control.start()

        # Connecting menu actions
        self.action_toggle_logs.triggered.connect(self._toggle_log_panel)
        self.action_view_help.triggered.connect(view_help)
        self.action_about.triggered.connect(lambda: open_about(self))
        self.action_about_qt.triggered.connect(about_qt)
        self.action_about_qt_for_python.triggered.connect(about_qt_for_python)
        self.action_check_for_updates.triggered.connect(lambda: check_for_updates(self))
        self.action_settings.triggered.connect(lambda: open_settings(self))
        self.action_save_profile.triggered.connect(lambda: user_profile.save_settings(self))
        self.action_save_profile_as.triggered.connect(lambda: user_profile.save_settings_as(self))
        self.action_load_profile.triggered.connect(lambda: user_profile.load_settings(self))

        # Connecting button clicks to functions
        self.split_image_folder_button.clicked.connect(self.__browse)
        self.select_region_button.clicked.connect(lambda: select_region(self))
        self.take_screenshot_button.clicked.connect(self.__take_screenshot)
        self.start_auto_splitter_button.clicked.connect(self.__auto_splitter)
        self.check_fps_button.clicked.connect(self.__check_fps)
        self.reset_button.clicked.connect(self.reset)
        self.skip_split_button.clicked.connect(self.skip_split)
        self.undo_split_button.clicked.connect(self.undo_split)
        self.next_image_button.clicked.connect(lambda: self.skip_split(navigate_image_only=True))
        self.previous_image_button.clicked.connect(
            lambda: self.undo_split(navigate_image_only=True)
        )
        self.align_region_button.clicked.connect(lambda: align_region(self))
        self.select_window_button.clicked.connect(lambda: select_window(self))
        self.reload_images_button.clicked.connect(self.__reload_images)
        self.action_check_for_updates_on_open.changed.connect(
            lambda: user_profile.QT_SETTINGS.setValue(
                "check_for_updates_on_open", self.action_check_for_updates_on_open.isChecked()
            )
        )
        self.action_toggle_layout.triggered.connect(self.toggle_layout)

        # left panel stays at sizeHint; center and right expand
        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 1)
        self.main_splitter.setStretchFactor(2, 1)
        # The splitter sizes a non-stretching panel by its size hint, even past its maximum width,
        # leaving a gap next to the left panel once the window grows. Start it at its maximum.
        self.main_splitter.setSizes([self.left_panel.maximumWidth(), 1, 1])
        if user_profile.QT_SETTINGS.value("layout_is_portrait", False, type=bool):
            self.toggle_layout()
        else:
            self._apply_split_controls_layout()

        # update x, y, width, and height when changing the value of these spinbox's are changed
        self.x_spinbox.valueChanged.connect(self.__update_x)
        self.y_spinbox.valueChanged.connect(self.__update_y)
        self.width_spinbox.valueChanged.connect(self.__update_width)
        self.height_spinbox.valueChanged.connect(self.__update_height)

        # connect signals to functions
        self.after_setting_hotkey_signal.connect(lambda: after_setting_hotkey(self))
        self.start_auto_splitter_signal.connect(self.__auto_splitter)

        def _update_checker_widget_signal_slot(latest_version: str, check_on_open: bool):  # noqa: FBT001
            return open_update_checker(self, latest_version, check_on_open=check_on_open)

        self.update_checker_widget_signal.connect(_update_checker_widget_signal_slot)
        self.reload_images_signal.connect(self.__reload_images)
        self.reset_signal.connect(self.reset)
        self.skip_split_signal.connect(self.skip_split)
        self.undo_split_signal.connect(self.undo_split)
        self.pause_signal.connect(self.pause)
        self.screenshot_signal.connect(self.__take_screenshot)

        # live image checkbox
        self.timer_live_image.timeout.connect(
            lambda: self.__update_live_image_details(None, called_from_timer=True)
        )
        self.timer_live_image.start(int(ONE_SECOND / self.settings_dict["fps_limit"]))

        # Automatic timer start
        self.timer_start_image.timeout.connect(self.__compare_capture_for_auto_start)

        if self.start_minimized:
            self.showMinimized()
        else:
            self.show()
        # Start at this orientation's saved size, or the smallest size that fits the content.
        QtCore.QTimer.singleShot(0, lambda: self._fit_window_to_content(self._saved_window_size()))

        # https://pyinstaller.org/en/stable/advanced-topics.html#module-pyi_splash
        # doc implies calling `pyi_splash.is_alive()` should return false should be enough, but in
        # reality benign error logs are still printed if _PYI_SPLASH_IPC env is missing on import.
        # Which is acceptable in dev and improves missing Splash visibility in prod build.
        try:
            import pyi_splash  # pyright: ignore[reportMissingModuleSource]  # noqa: PLC0415
        except ModuleNotFoundError:
            pass  # App is not frozen
        else:
            pyi_splash.close()

        # Needs to be after Ui_MainWindow.show() to be shown on top
        if not self.is_auto_controlled:
            # Must also be done later to help load the saved capture window
            user_profile.load_settings_on_open(self)
        if self.action_check_for_updates_on_open.isChecked():
            check_for_updates(self, check_on_open=True)

    # FUNCTIONS

    # region Log footer panel
    _last_log_footer_entry: log_capture.LogLine | None = None
    """Last (timestamp, text, is_stderr) shown in the footer, kept so it can be re-rendered."""

    def _setup_log_footer(self):
        """Wire up the clickable log footer and the expandable log history panel."""
        # The status bar doesn't add() its .ui child, and stretch isn't expressible there.
        self.status_bar.addWidget(self.log_footer_label, 1)
        self.status_bar.setContentsMargins(0, 0, 0, 0)  # Let the label's padding define the insets.
        # An empty title bar (collapses to no height) makes the dock read as an inline panel.
        self.log_dock.setTitleBarWidget(QWidget())
        self.log_history_view.setFont(  # Use the system's monospace font.
            QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
        )
        # Drop the .ui's Designer-only placeholders (kept there as layout/line-count notes).
        self.log_history_view.clear()
        self.log_dock.setWindowTitle("")
        self.log_footer_label.clicked.connect(self._toggle_log_panel)

        # Include logs already emitted before connecting live.
        history = log_capture.LOG_EMITTER.history()
        for log_line in history:
            self._append_log_line(log_line)
        if history:
            self._update_log_footer(history[-1])
        # Each live line goes into the panel and updates the footer
        # (append first, so the footer's single-line preview reflects the line that was just added).
        log_capture.LOG_EMITTER.line_logged.connect(self._append_log_line)
        log_capture.LOG_EMITTER.line_logged.connect(self._update_log_footer)

        # Restore the panel's last expanded/collapsed state.
        self._set_log_panel_visible(
            show=cast("bool", user_profile.QT_SETTINGS.value("log_panel_visible", False, type=bool))
        )

    def _set_log_panel_visible(self, show: bool):  # noqa: FBT001 # boolean value setter, not an arbitrary flag
        if show != self.log_dock.isVisibleTo(self):
            dock_height = self.log_dock.sizeHint().height()
            self.log_dock.setVisible(show)
            # The dock lives outside the central widget (a bottom dock area). Grow or shrink the
            # window by the dock's height, so the rest of the content keeps its current size.
            self._fit_window_to_content(
                self.size() + QtCore.QSize(0, dock_height if show else -dock_height)
            )
        self._refresh_log_footer()  # Flip the chevron to match the new state.

    def _toggle_log_panel(self):
        self._set_log_panel_visible(not self.log_dock.isVisible())
        user_profile.QT_SETTINGS.setValue("log_panel_visible", self.log_dock.isVisible())

    def _append_log_line(self, log_line: log_capture.LogLine):
        timestamp, text, is_stderr = log_line
        cursor = self.log_history_view.textCursor()
        cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
        char_format = QtGui.QTextCharFormat()
        if is_stderr:
            char_format.setForeground(LOG_STDERR_COLOR)
        # Newline before each entry (not after) so there is no trailing blank line.
        prefix = "" if self.log_history_view.document().isEmpty() else "\n"
        # Align a multi-line entry's continuation lines under the text (past the timestamp).
        body = text.replace("\n", "\n" + " " * (len(timestamp) + 1))
        cursor.insertText(f"{prefix}{timestamp} {body}", char_format)
        scrollbar = self.log_history_view.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _update_log_footer(self, log_line: log_capture.LogLine):
        self._last_log_footer_entry = log_line
        self._refresh_log_footer()

    def _refresh_log_footer(self):
        # Not using isVisible()) as it's incorrect during startup restore, before window is shown
        chevron = "▶" if self.log_dock.isHidden() else "▲"
        if self._last_log_footer_entry is None:
            self.log_footer_label.set_elided_text(f"{chevron}  Log messages will appear here")
            return
        timestamp, text, is_stderr = self._last_log_footer_entry
        # Footer is single-line and shows the message directly (no path prefix).
        # First line of an (already-relativized) entry; drops a leading `path:lineno:` prefix.
        first_line = LOG_LOCATION_PREFIX_RE.sub("", text.split("\n", 1)[0])
        stderr_color = f"color: {LOG_STDERR_COLOR.name()};" if is_stderr else ""
        self.log_footer_label.setStyleSheet(stderr_color)
        self.log_footer_label.set_elided_text(f"{chevron}  {timestamp} {first_line}")

    # endregion

    def __browse(self):
        # User selects the file with the split images in it.
        new_split_image_directory = QFileDialog.getExistingDirectory(
            self,
            "Select Split Image Directory",
            os.path.join(self.settings_dict["split_image_directory"] or auto_split_directory, ".."),
        )

        # If the user doesn't select a folder, it defaults to "".
        if new_split_image_directory:
            # set the split image folder line to the directory text
            self.settings_dict["split_image_directory"] = new_split_image_directory
            self.split_image_folder_input.setText(f"{new_split_image_directory}/")
            self.reload_images_signal.emit()

    def __update_live_image_details(
        self,
        capture: MatLike | None,
        *,
        called_from_timer: bool = False,
    ):
        # HACK: Since this is also called in __get_capture_for_comparison,
        # we don't need to update anything if the app is running
        # TODO: Toufool/AutoSplit#219: With capture on its own thread notifying observers,
        # this becomes the single "new frame / capture status" handler: drop `called_from_timer`.
        if called_from_timer:
            if self.is_running or self.start_image:
                return
            capture = self.capture_method.get_frame()

        is_video_capture_device = (
            self.settings_dict["capture_method"] == CaptureMethodEnum.VIDEO_CAPTURE_DEVICE
        )

        # Update title from target window or Capture Device name
        capture_region_window_label = (
            self.settings_dict["capture_device_name"]
            if is_video_capture_device
            else self.settings_dict["captured_window_title"]
        )
        self.capture_region_window_label.setText(capture_region_window_label)

        # The Capture Region should never be empty, always explain why there's no image.
        if not capture_region_window_label:
            self.live_image.setText(
                "No capture device selected" if is_video_capture_device else "No window selected"
            )
        elif not self.settings_dict["live_capture_region"]:
            self.live_image.setText("Live Capture Region preview disabled")
        elif is_valid_image(capture):
            set_preview_image(self.live_image, capture)
        # Idle: no recovery is attempted outside comparisons.
        # TODO: Toufool/AutoSplit#219: Capture will recover regardless of comparisons,
        # so idle can show the same recovery status as __get_capture_for_comparison:
        # remove this branch.
        elif called_from_timer:
            self.live_image.setText(
                "Waiting for capture device..."
                if is_video_capture_device
                else "Reload settings after opening"
                + f"\n{capture_region_window_label!r}"
                + "\nto automatically load Capture Region"
            )
        # Else running: keep the recovery status set by __get_capture_for_comparison

    def __reload_images(self):
        """
        Not thread safe (if triggered by LiveSplit for example).
        Use `reload_images_signal.emit` instead.

        1. Stops the automated start check and clear the current Split Image.
        2. Reloads all images from disk and validate.
        3. If validation passed:
        -
          - Updates the shown Split Image and Start Image text
          - Reinitialise values
          - Restart the automated start check
        """
        if self.is_running:
            raise RuntimeError("Images should never be reloaded whilst running!")

        self.timer_start_image.stop()
        self.current_image_file_label.setText("-")
        self.start_image_status_value_label.setText("not found")
        set_preview_image(self.current_split_image, None)

        if not parse_and_validate_images(self):
            QApplication.processEvents()
            return

        if self.start_image:
            self.__update_split_image(self.start_image)
            # If there is no start hotkey set but a Start Image is present,
            # and is not auto controlled, throw an error.
            if not (self.settings_dict["split_hotkey"] or self.is_auto_controlled):
                self.start_image_status_value_label.setText("not ready")
                error_messages.load_start_image()
            else:
                self.start_image_status_value_label.setText("ready")
            self.timer_start_image.start(int(ONE_SECOND / self.start_image.get_fps_limit(self)))

        self.split_image_number = 0
        self.highest_similarity = 0.0
        self.reset_highest_similarity = 0.0
        self.split_below_threshold = False

        QApplication.processEvents()

    def __compare_capture_for_auto_start(self):
        if not self.start_image:
            raise ValueError("There are no Start Image. How did we even get here?")

        # Keep comparing without a Start hotkey, so it starts working as soon as one is set
        can_start = bool(self.settings_dict["split_hotkey"] or self.is_auto_controlled)
        self.start_image_status_value_label.setText("ready" if can_start else "not ready")
        self.__update_split_image(self.start_image)

        capture = self.__get_capture_for_comparison()
        start_image_threshold = self.start_image.get_similarity_threshold(self)
        start_image_similarity = self.start_image.compare_with_capture(self, capture)

        # If the similarity becomes higher than highest similarity, set it as such.
        self.highest_similarity = max(start_image_similarity, self.highest_similarity)

        self.table_current_image_live_label.setText(decimal(start_image_similarity))
        self.table_current_image_highest_label.setText(decimal(self.highest_similarity))
        self.table_current_image_threshold_label.setText(decimal(start_image_threshold))

        # If the {b} flag is set, let similarity go above threshold first,
        # then split on similarity below threshold
        # Otherwise just split when similarity goes above threshold
        # TODO: Abstract with similar check in split image
        below_flag = self.start_image.check_flag(BELOW_FLAG)

        # Negative means below threshold, positive means above
        similarity_diff = start_image_similarity - start_image_threshold
        if below_flag and not self.split_below_threshold and similarity_diff >= 0:
            self.split_below_threshold = True
            return
        if (  # noqa: PLR0916 # See above TODO
            below_flag
            and self.split_below_threshold
            and similarity_diff < 0
            and is_valid_image(capture)
        ) or (not below_flag and similarity_diff >= 0):
            if not can_start:
                return
            self.timer_start_image.stop()
            self.split_below_threshold = False

            if not self.start_image.check_flag(DUMMY_FLAG):
                # Delay Start Image if needed
                if self.start_image.get_delay_time(self) > 0:
                    self.start_image_status_value_label.setText("delaying start...")
                    delay_start_time = time()
                    start_delay = self.start_image.get_delay_time(self) / ONE_SECOND
                    time_delta = 0.0
                    while time_delta < start_delay:
                        delay_time_left = start_delay - time_delta
                        self.current_split_image.setText(
                            f"Delayed Before Starting:\n {seconds_remaining_text(delay_time_left)}"
                        )
                        # Wait 0.1s. Doesn't need to be shorter as we only show 1 decimal
                        QTest.qWait(100)
                        time_delta = time() - delay_start_time
                send_command(self, "start")

            self.start_image_status_value_label.setText("started")
            self.start_auto_splitter()

    # update x, y, width, height when spinbox values are changed
    def __update_x(self):
        self.settings_dict["capture_region"]["x"] = self.x_spinbox.value()

    def __update_y(self):
        self.settings_dict["capture_region"]["y"] = self.y_spinbox.value()

    def __update_width(self):
        self.settings_dict["capture_region"]["width"] = self.width_spinbox.value()

    def __update_height(self):
        self.settings_dict["capture_region"]["height"] = self.height_spinbox.value()

    def __take_screenshot(self):
        if not self.capture_method.check_selected_region_exists():
            error_messages.region()
            return

        screenshot_directory = (
            self.settings_dict["screenshot_directory"]
            or self.settings_dict["split_image_directory"]
        )
        if not screenshot_directory:
            error_messages.split_image_directory()
            return
        if not os.path.exists(screenshot_directory):
            error_messages.invalid_directory(screenshot_directory)
            return

        # Check if file exists and rename it if it does.
        # Below starts the file_name_number at #001 up to #999. After that it will go to 1000,
        # which is a problem, but I doubt anyone will get to 1000 split images...
        screenshot_index = 1
        while True:
            screenshot_path = os.path.join(
                screenshot_directory,
                f"{screenshot_index:03}_SplitImage.png",
            )
            if not os.path.exists(screenshot_path):
                break
            screenshot_index += 1

        # Grab screenshot of capture region
        capture = self.capture_method.get_frame()
        if not is_valid_image(capture):
            error_messages.region()
            return

        # Save and open image
        imwrite(screenshot_path, capture)
        if self.settings_dict["open_screenshot"]:
            open_file(screenshot_path)

    def __check_fps(self):
        self.fps_value_label.setText("...")
        QApplication.processEvents()
        if not self.capture_method.check_selected_region_exists():
            self.fps_value_label.clear()
            error_messages.region()
            return
        # Use the images loaded by __reload_images rather than re-parsing them from disk
        if not self.split_images:
            self.fps_value_label.clear()
            error_messages.no_split_image()
            return

        images = [
            *self.split_images,
            *self.reset_images,
            *([self.start_image] if self.start_image is not None else []),
        ]

        # run X iterations of screenshotting capture region + comparison + displaying.
        t0 = time()
        last_capture: MatLike | None = None
        for image in images:
            count = 0
            while count < CHECK_FPS_ITERATIONS:
                new_capture = self.__get_capture_for_comparison()
                _ = image.compare_with_capture(self, new_capture)
                # TODO: If an old image is always returned, this becomes an infinite loop
                if new_capture is not last_capture:
                    count += 1
                last_capture = new_capture

        # calculate FPS
        t1 = time()
        fps = int((CHECK_FPS_ITERATIONS * len(images)) / (t1 - t0))
        self.fps_value_label.setText(str(fps))

    def __is_current_split_out_of_range(self):
        return (
            self.split_image_number < 0
            or self.split_image_number > len(self.split_images_and_loop_number) - 1
        )

    def undo_split(self, *, navigate_image_only: bool = False, pause_comparison: bool = False):
        """
        "Undo Split" and "Prev. Img." buttons connect to here.

        `pause_comparison` pauses comparison even when only navigating images.
        For an undo that the timer already received (ie: from the hotkey).
        """
        # Can't undo until timer is started
        # or Undoing past the first image
        if (
            not self.is_running
            or "Delayed Split" in self.current_split_image.text()
            or (not self.undo_split_button.isEnabled() and not self.is_auto_controlled)
            or self.__is_current_split_out_of_range()
        ):
            return

        if not navigate_image_only:
            for i, group in enumerate(self.split_groups):
                if i > 0 and self.split_image_number in group:
                    self.split_image_number = self.split_groups[i - 1][-1]
                    break
        else:
            self.split_image_number -= 1

        self.__update_split_image()
        if pause_comparison or not navigate_image_only:
            # A split is most likely undone because of a false positive, which is likely still
            # on screen. Pause comparison so it doesn't immediately trigger the same split again,
            # and so that more than one split can be undone. (Toufool/AutoSplit#68)
            self.pause_after_manual_split = True
        if not navigate_image_only:
            send_command(self, "undo")

    def skip_split(self, *, navigate_image_only: bool = False, pause_comparison: bool = False):
        """
        "Skip Split" and "Next Img." buttons connect to here.

        `pause_comparison` pauses comparison even when only navigating images.
        For a split/skip that the timer already received (ie: from the hotkey).
        """
        # Can't skip or split until timer is started
        # or Splitting/skipping when there are no images left
        if (
            not self.is_running
            or "Delayed Split" in self.current_split_image.text()
            or not (
                self.skip_split_button.isEnabled()  # fmt: skip
                or self.is_auto_controlled
                or navigate_image_only
            )
            or self.__is_current_split_out_of_range()
        ):
            return

        if not navigate_image_only:
            for group in self.split_groups:
                if self.split_image_number in group:
                    self.split_image_number = group[-1] + 1
                    break
        else:
            self.split_image_number += 1

        self.__update_split_image()
        if pause_comparison or not navigate_image_only:
            # Like an automatic split, give the next image a pause before comparing,
            # so it can't immediately match and double split.
            # There is no image the split can be attributed to, so use the default pause time.
            self.pause_after_manual_split = True
        if not navigate_image_only:
            send_command(self, "skip")

    def pause(self):
        # TODO: add what to do when you hit pause hotkey, if this even needs to be done
        pass

    def reset(self):
        """
        When the reset button or hotkey is pressed, it will set `is_running` to False,
        which will trigger in the __auto_splitter function, if running, to abort and change GUI.
        """
        self.is_running = False

    # Functions for the hotkeys to return to the main thread from signals
    # and start their corresponding functions
    def start_auto_splitter(self):
        # If the auto splitter is already running or the button is disabled,
        # don't emit the signal to start it.
        if (  # fmt: skip
            self.is_running
            or (not self.start_auto_splitter_button.isEnabled() and not self.is_auto_controlled)
        ):
            return

        start_label = self.start_image_status_value_label.text()
        if start_label == "ready":
            self.start_image_status_value_label.setText("not ready")

        self.start_auto_splitter_signal.emit()

    def __check_for_reset_state_update_ui(self):
        """Check if AutoSplit is started, if not then update the GUI."""
        if not self.is_running:
            self.gui_changes_on_reset(safe_to_reload_images=True)
            return True
        return False

    def __auto_splitter(self):  # noqa: C901, PLR0911, PLR0912, PLR0915
        # Set start time as early as possible to avoid any delay caused by additional validation
        self.run_start_time = time()

        if not self.settings_dict["split_hotkey"] and not self.is_auto_controlled:
            self.gui_changes_on_reset(safe_to_reload_images=True)
            error_messages.split_hotkey()
            return

        if not self.capture_method.check_selected_region_exists():
            self.gui_changes_on_reset(safe_to_reload_images=True)
            error_messages.region()
            return

        # Images failed to load (or were never loaded).
        # Reloading (done automatically on reset after failed start) will show the reason.
        if not self.split_images:
            self.gui_changes_on_reset(safe_to_reload_images=True)
            return

        # Construct a list of images + loop count tuples.
        self.split_images_and_loop_number = list(
            flatten(
                ((split_image, i + 1) for i in range(split_image.loops))
                for split_image in self.split_images
            )
        )

        # Construct groups of splits
        self.split_groups = []
        dummy_splits_array: list[bool] = []
        number_of_split_images = len(self.split_images_and_loop_number)
        current_group: list[int] = []
        self.split_groups.append(current_group)
        for i, image in enumerate(self.split_images_and_loop_number):
            current_group.append(i)
            dummy = image[0].check_flag(DUMMY_FLAG)
            dummy_splits_array.append(dummy)
            if not dummy and i < number_of_split_images - 1:
                current_group = []
                self.split_groups.append(current_group)

        self.is_running = True
        self.gui_changes_on_start()

        # Start pause time
        if self.start_image:
            self.__pause_loop(self.start_image.get_pause_time(self), "None (Paused).")

        # Initialize a few attributes
        self.split_image_number = 0
        self.waiting_for_split_delay = False
        self.split_below_threshold = False
        self.pause_after_manual_split = False
        split_time = 0

        # First loop: stays in this loop until all of the split images have been split
        while self.split_image_number < number_of_split_images:
            # Check if we are not waiting for the split delay to send the key press
            if self.waiting_for_split_delay:
                time_millis = round(time() * ONE_SECOND)
                if time_millis < split_time:
                    QApplication.processEvents()
                    continue

            self.__update_split_image()

            # Type checking
            if not self.split_image:
                return

            # Second loop: stays in this loop until similarity threshold is met
            if self.__similarity_threshold_loop(number_of_split_images, dummy_splits_array):
                return

            # We need to make sure that this isn't a dummy split before sending the key press.
            if not self.split_image.check_flag(DUMMY_FLAG):
                # If it's a delayed split, check if the delay has passed
                # Otherwise calculate the split time for the key press
                split_delay = self.split_image.get_delay_time(self) / ONE_SECOND
                if split_delay > 0 and not self.waiting_for_split_delay:
                    split_time = round(time() + split_delay * ONE_SECOND)
                    self.waiting_for_split_delay = True
                    buttons_to_disable = [
                        self.next_image_button,
                        self.previous_image_button,
                        self.undo_split_button,
                        self.skip_split_button,
                    ]
                    for button in buttons_to_disable:
                        button.setEnabled(False)
                    self.current_image_file_label.clear()

                    # check for reset while delayed and
                    # display a counter of the remaining split delay time
                    if self.__pause_loop(split_delay, "Delayed Split:"):
                        return

                    for button in buttons_to_disable:
                        button.setEnabled(True)

                self.waiting_for_split_delay = False

                # if {p} flag hit pause key, otherwise hit split hotkey
                send_command(self, "pause" if self.split_image.check_flag(PAUSE_FLAG) else "split")

            # if loop check box is checked and its the last split, go to first split.
            # else go to the next split image.
            if (
                self.settings_dict["loop_splits"]
                and self.split_image_number == number_of_split_images - 1
            ):
                self.split_image_number = 0
            else:
                self.split_image_number += 1

            # If its not the last split image, pause for the amount set by the user
            # A pause loop to check if the user presses skip split, undo split, or reset here.
            # Also updates the current split image text,
            # counting down the time until the next split image
            if self.__pause_loop(self.split_image.get_pause_time(self), "None (Paused)."):
                return

        # loop breaks to here when the last image splits
        self.is_running = False
        self.gui_changes_on_reset(safe_to_reload_images=True)

    def __similarity_threshold_loop(
        self,
        number_of_split_images: int,
        dummy_splits_array: list[bool],
    ):
        """
        Wait until the similarity threshold is met.

        Returns True if the loop was interrupted by a reset.
        """
        # Type checking
        if not self.split_image:
            return False

        start = time()
        while True:
            # Refresh button states before the manual split pause below: they guard
            # undo/skip pressed during that pause, so they must match the current image.
            # If its the last split image and last loop number, disable the next image button
            # If its the first split image, disable the undo split and previous image buttons
            self.next_image_button.setEnabled(self.split_image_number != number_of_split_images - 1)
            self.previous_image_button.setEnabled(self.split_image_number != 0)
            if not self.is_auto_controlled:
                # If its the last non-dummy split image and last loop number,
                # disable the skip split button
                self.skip_split_button.setEnabled(
                    dummy_splits_array[self.split_image_number :].count(False) > 1
                )
                self.undo_split_button.setEnabled(self.split_image_number != 0)

            if self.pause_after_manual_split:
                self.pause_after_manual_split = False
                if self.__pause_loop(self.settings_dict["default_pause_time"], "None (Paused)."):
                    return True
                # Restore the split image preview that the pause message replaced
                self.__update_split_image()

            capture = self.__get_capture_for_comparison()

            if self.__reset_if_should(capture):
                return True

            similarity = self.split_image.compare_with_capture(self, capture)

            # Show live similarity
            self.table_current_image_live_label.setText(decimal(similarity))

            # if the similarity becomes higher than highest similarity, set it as such.
            self.highest_similarity = max(similarity, self.highest_similarity)

            # show live highest similarity if the checkbox is checked
            self.table_current_image_highest_label.setText(decimal(self.highest_similarity))
            QApplication.processEvents()

            # Limit the number of time the comparison runs to reduce cpu usage
            frame_interval = 1 / self.split_image.get_fps_limit(self)
            # Use a time delta to have a consistant check interval
            wait_delta_ms = int((frame_interval - (time() - start) % frame_interval) * ONE_SECOND)

            below_flag = self.split_image.check_flag(BELOW_FLAG)
            # if the b flag is set, let similarity go above threshold first,
            # then split on similarity below threshold.
            # if no b flag, just split when similarity goes above threshold.
            # TODO: Abstract with similar check in Start Image
            if not self.waiting_for_split_delay:
                if similarity >= self.split_image.get_similarity_threshold(self):
                    if not below_flag:
                        break
                    if not self.split_below_threshold:
                        self.split_below_threshold = True
                        QTest.qWait(wait_delta_ms)
                        continue

                elif below_flag and self.split_below_threshold and is_valid_image(capture):
                    self.split_below_threshold = False
                    break

            QTest.qWait(wait_delta_ms)

        return False

    def __pause_loop(self, stop_time: float, message: str):
        """
        Wait for a certain time and show the timer to the user.
        Can be stopped early if the current split goes past the one when the loop started.

        Returns True if the loop was interrupted by a reset.
        """
        if stop_time <= 0:
            return False
        start_time = time()
        # Set a "pause" split image number.
        # This is done so that it can detect if user hit split/undo split while paused/delayed.
        pause_split_image_number = self.split_image_number
        while True:
            # Calculate similarity for Reset Images
            if self.__reset_if_should(self.__get_capture_for_comparison()):
                return True

            time_delta = time() - start_time
            if (
                # Check for end of the pause/delay
                time_delta >= stop_time
                # Check for skip split / next image:
                or self.split_image_number > pause_split_image_number
                # Check for undo split / previous image:
                or self.split_image_number < pause_split_image_number
            ):
                break

            self.current_split_image.setText(
                f"{message} {seconds_remaining_text(stop_time - time_delta)}"
                if self.settings_dict["display_pause_timer"]
                else message
            )

            QTest.qWait(1)
        return False

    def gui_changes_on_start(self):
        self.timer_start_image.stop()
        self.start_auto_splitter_button.setText("Running...")
        self.split_image_folder_button.setEnabled(False)
        self.reload_images_button.setEnabled(False)
        self.action_load_profile.setEnabled(False)
        self.previous_image_button.setEnabled(True)
        self.next_image_button.setEnabled(True)

        # TODO: Do we actually need to disable setting new hotkeys once started?
        # What does this achieve? (See below TODO)
        if self.SettingsWidget:
            for hotkey in HOTKEYS:
                getattr(self.SettingsWidget, f"set_{hotkey}_hotkey_button").setEnabled(False)

        if not self.is_auto_controlled:
            self.start_auto_splitter_button.setEnabled(False)
            self.reset_button.setEnabled(True)
            self.undo_split_button.setEnabled(True)
            self.skip_split_button.setEnabled(True)

        QApplication.processEvents()

    def gui_changes_on_reset(self, *, safe_to_reload_images: bool = False):
        self.start_auto_splitter_button.setText("Start Auto Splitter")
        self.image_loop_value_label.setText("N/A")
        self.current_split_image.clear()
        self.current_image_file_label.clear()
        self.table_current_image_live_label.setText("-")
        self.table_current_image_highest_label.setText("-")
        self.table_current_image_threshold_label.setText("-")
        self.table_reset_image_live_label.setText("-")
        self.table_reset_image_highest_label.setText("-")
        self.table_reset_image_threshold_label.setText("-")
        self.split_image_folder_button.setEnabled(True)
        self.reload_images_button.setEnabled(True)
        self.action_load_profile.setEnabled(True)
        self.previous_image_button.setEnabled(False)
        self.next_image_button.setEnabled(False)

        # TODO: Do we actually need to disable setting new hotkeys once started?
        # What does this achieve? (see above TODO)
        if self.SettingsWidget and not self.is_auto_controlled:
            for hotkey in HOTKEYS:
                getattr(self.SettingsWidget, f"set_{hotkey}_hotkey_button").setEnabled(True)

        if not self.is_auto_controlled:
            self.start_auto_splitter_button.setEnabled(True)
            self.reset_button.setEnabled(False)
            self.undo_split_button.setEnabled(False)
            self.skip_split_button.setEnabled(False)

        QApplication.processEvents()
        if safe_to_reload_images:
            self.reload_images_signal.emit()

    def __get_capture_for_comparison(self):
        """Grab capture region and resize for comparison."""
        capture = self.capture_method.get_frame()

        # This most likely means we lost capture
        # (ie the captured window was closed, crashed, lost capture device, etc.)
        if not is_valid_image(capture):
            # Try to recover by using the window name
            if self.settings_dict["capture_method"] == CaptureMethodEnum.VIDEO_CAPTURE_DEVICE:
                self.live_image.setText("Waiting for capture device...")
            else:
                message = "Trying to recover window..."
                if self.settings_dict["capture_method"] == CaptureMethodEnum.BITBLT:
                    message += "\n(captured window may be incompatible with BitBlt)"
                self.live_image.setText(message)
                recovered = self.capture_method.recover_window(
                    self.settings_dict["captured_window_title"]
                )
                if recovered:
                    capture = self.capture_method.get_frame()

        self.__update_live_image_details(capture)
        return capture

    def __reset_if_should(self, capture: MatLike | None):
        """Checks if we should reset, resets if it's the case, and returns the result."""
        if self.reset_images:
            if self.settings_dict["enable_auto_reset"]:
                elapsed_time = time() - self.run_start_time
                start_pause_time = self.start_image.get_pause_time(self) if self.start_image else 0
                active_reset_images = [
                    reset_image
                    for reset_image in self.reset_images
                    if elapsed_time > max(reset_image.get_pause_time(self), start_pause_time)
                ]
                if active_reset_images:
                    # Display the Reset Image that is the closest to its threshold
                    similarity, threshold = max(
                        (
                            (
                                reset_image.compare_with_capture(self, capture),
                                reset_image.get_similarity_threshold(self),
                            )
                            for reset_image in active_reset_images
                        ),
                        key=lambda similarity_and_threshold: (
                            similarity_and_threshold[0] - similarity_and_threshold[1]
                        ),
                    )
                    self.reset_highest_similarity = max(similarity, self.reset_highest_similarity)
                    self.table_reset_image_highest_label.setText(
                        decimal(self.reset_highest_similarity)
                    )
                    self.table_reset_image_live_label.setText(decimal(similarity))
                    self.table_reset_image_threshold_label.setText(decimal(threshold))
                    if similarity >= threshold:
                        send_command(self, "reset")
                        self.reset()
                else:
                    self.table_reset_image_live_label.setText("paused")
                    self.table_reset_image_threshold_label.setText(
                        decimal(
                            min(image.get_similarity_threshold(self) for image in self.reset_images)
                        )
                    )
            else:
                self.table_reset_image_live_label.setText("disabled")
        else:
            self.table_reset_image_live_label.setText("N/A")
            self.table_reset_image_threshold_label.setText("N/A")
            self.table_reset_image_highest_label.setText("N/A")

        return self.__check_for_reset_state_update_ui()

    def __update_split_image(self, specific_image: AutoSplitImage | None = None):
        # Start image is expected to be out of range (index 0 of 0-length array)
        if not specific_image or specific_image.image_type != ImageType.START:
            # need to reset highest_similarity and split_below_threshold each time an image updates.
            self.highest_similarity = 0.0
            self.split_below_threshold = False
            # Splitting/skipping when there are no images left or Undoing past the first image
            if self.__is_current_split_out_of_range():
                self.reset()
                return

        # Get split image
        self.split_image = (
            specific_image  # fmt: skip
            or self.split_images_and_loop_number[0 + self.split_image_number][0]
        )
        if self.split_image.is_ocr:
            # TODO: test if setText clears a set image
            text = "\nor\n".join(self.split_image.texts)
            self.current_split_image.setText(f"Looking for OCR text:\n{text}")
        elif is_valid_image(self.split_image.byte_array):
            set_preview_image(self.current_split_image, self.split_image.get_preview_image())

        self.current_image_file_label.setText(self.split_image.filename)
        self.table_current_image_threshold_label.setText(
            decimal(self.split_image.get_similarity_threshold(self))
        )

        # Set Image Loop number
        if specific_image and specific_image.image_type == ImageType.START:
            self.image_loop_value_label.setText("N/A")
        else:
            loop_tuple = self.split_images_and_loop_number[self.split_image_number]
            self.image_loop_value_label.setText(f"{loop_tuple[1]}/{loop_tuple[0].loops}")

    def toggle_layout(self) -> None:
        self._save_window_size()
        self._layout_is_portrait = not self._layout_is_portrait

        if self._layout_is_portrait:  # Landscape --> portrait
            right_layout = cast("QVBoxLayout", self.right_panel.layout())
            right_layout.insertWidget(0, self.capture_region_label)
            right_layout.insertWidget(1, self.capture_region_window_label)
            right_layout.insertWidget(2, self.live_image)
            right_layout.insertWidget(
                3, self.similarity_viewer_groupbox, alignment=QtCore.Qt.AlignmentFlag.AlignHCenter
            )
            cast("QVBoxLayout", self.left_panel.layout()).addWidget(self.split_controls_panel)
        else:  # Portrait --> landscape
            center_layout = cast("QVBoxLayout", self.center_panel.layout())
            center_layout.insertWidget(0, self.capture_region_label)
            center_layout.insertWidget(1, self.capture_region_window_label)
            center_layout.insertWidget(2, self.live_image)
            center_layout.insertWidget(
                3, self.similarity_viewer_groupbox, alignment=QtCore.Qt.AlignmentFlag.AlignHCenter
            )
            # Before the bottom spacer
            right_layout = cast("QVBoxLayout", self.right_panel.layout())
            right_layout.insertWidget(right_layout.count() - 1, self.split_controls_panel)
        self.center_panel.setVisible(not self._layout_is_portrait)
        self._apply_split_controls_layout()
        self.action_toggle_layout.setText(
            "Toggle Layout to Landscape"
            if self._layout_is_portrait
            else "Toggle Layout to Portrait"
        )
        user_profile.QT_SETTINGS.setValue("layout_is_portrait", self._layout_is_portrait)
        # The window keeps its old geometry after re-layout, which doesn't suit the new orientation.
        # Restore this orientation's saved size; deferred because the panel/splitter size hints
        # only settle over the next couple of layout passes.
        QtCore.QTimer.singleShot(0, lambda: self._fit_window_to_content(self._saved_window_size()))

    def _is_maximized_or_fullscreen(self):
        return bool(
            self.windowState()
            & (QtCore.Qt.WindowState.WindowMaximized | QtCore.Qt.WindowState.WindowFullScreen)
        )

    def _window_size_setting_key(self):
        return "window_size_portrait" if self._layout_is_portrait else "window_size_landscape"

    def _save_window_size(self):
        """
        Save the window size for the current orientation, without the log panel's height,
        since the panel's visibility is restored on its own.
        """
        # Not yet shown (ie: restoring the orientation on startup): the size isn't the user's.
        # Maximized or fullscreen: keep the size to restore to.
        if not self.isVisible() or self._is_maximized_or_fullscreen():
            return
        size = self.size()
        if self.log_dock.isVisibleTo(self):
            size -= QtCore.QSize(0, self.log_dock.height())
        user_profile.QT_SETTINGS.setValue(self._window_size_setting_key(), size)

    def _saved_window_size(self):
        """The saved window size for the current orientation, with the log panel's height."""
        size = user_profile.QT_SETTINGS.value(self._window_size_setting_key())
        if not isinstance(size, QtCore.QSize):
            return None
        if self.log_dock.isVisibleTo(self):
            size += QtCore.QSize(0, self.log_dock.sizeHint().height())
        return size

    _layout_is_portrait = False
    _snapped_window_size: QtCore.QSize | None = None
    """Last size the window was snapped to, to tell which edge the user resized since."""

    def _preview_grid(self):
        """Previews (columns, rows): side by side in landscape, stacked in portrait."""
        return (1, 2) if self._layout_is_portrait else (2, 1)

    def _window_size_for_previews(
        self, size: QtCore.QSize, follow: QtCore.Qt.Orientation | None = None
    ):
        """
        The window size closest to `size` where the previews fill their space, keeping their
        aspect ratio, without empty space around them.
        Following the width (`Horizontal`), the height (`Vertical`), or fitting within `size`.

        The window's minimum size fits previews at their minimum size. Past that, the window only
        grows by the previews growing.
        """
        minimum = self.minimumSizeHint()
        columns, rows = self._preview_grid()
        aspect_ratio = PREVIEW_ASPECT_RATIO.height() / PREVIEW_ASPECT_RATIO.width()
        # How much wider each preview would be, following either side of `size`
        width_growth = max(0, size.width() - minimum.width()) / columns
        height_growth = max(0, size.height() - minimum.height()) / rows / aspect_ratio
        if follow == QtCore.Qt.Orientation.Horizontal:
            growth = width_growth
        elif follow == QtCore.Qt.Orientation.Vertical:
            growth = height_growth
        else:
            growth = min(width_growth, height_growth)
        # Following one side can push the other off screen
        screen = self.screen().availableGeometry().size() - (
            self.frameGeometry().size() - self.size()
        )
        max_growth = min(
            (screen.width() - minimum.width()) / columns,
            (screen.height() - minimum.height()) / rows / aspect_ratio,
        )
        growth = round(max(0, min(growth, max_growth)))
        return QtCore.QSize(
            minimum.width() + growth * columns,
            minimum.height() + round(growth * aspect_ratio) * rows,
        )

    @override
    def resizeEvent(self, event: QtGui.QResizeEvent):
        super().resizeEvent(event)
        if self.isVisible():
            self._snap_window_size_timer.start()

    def _snap_window_size(self):
        """
        Once resizing settled: fallback for window managers that don't keep the aspect ratio
        during the resize (see `_set_aspect_ratio_hints`), following the side the user resized
        the most. Then lets the window manager keep the aspect ratio during the next resize.
        """
        if self._is_maximized_or_fullscreen():
            # KWin would shrink the window back to the aspect ratio, out of the screen.
            set_x11_aspect_ratio_hints(self, None)
            return
        follow = None
        previous = self._snapped_window_size
        if previous is not None:
            columns, rows = self._preview_grid()
            width_change = abs(self.width() - previous.width()) / columns
            height_change = (
                abs(self.height() - previous.height())
                / rows
                * PREVIEW_ASPECT_RATIO.width()
                / PREVIEW_ASPECT_RATIO.height()
            )
            follow = (
                QtCore.Qt.Orientation.Horizontal
                if width_change >= height_change
                else QtCore.Qt.Orientation.Vertical
            )
        size = self._window_size_for_previews(self.size(), follow)
        self._snapped_window_size = size
        if _differs_by_more_than_tolerance(size, self.size()):
            self._resize_window(size)
        else:
            self._set_aspect_ratio_hints()

    def _resize_window(self, size: QtCore.QSize):
        """
        Resize the window exactly to `size`. The aspect ratio hints are only set again once the
        resize settled, so the window manager doesn't apply its own rounding, or stale hints.
        """
        set_x11_aspect_ratio_hints(self, None)
        self.resize(size)
        # Not just on resizeEvent: there's none if the size didn't change
        self._snap_window_size_timer.start()

    def _set_aspect_ratio_hints(self):
        """Ask the window manager to keep the previews' aspect ratio during interactive resizes."""
        columns, rows = self._preview_grid()
        minimum_preview = self.live_image.minimumSize()
        set_x11_aspect_ratio_hints(
            self,
            (
                # What isn't previews
                self.minimumSize()
                - QtCore.QSize(minimum_preview.width() * columns, minimum_preview.height() * rows),
                QtCore.QSize(
                    PREVIEW_ASPECT_RATIO.width() * columns, PREVIEW_ASPECT_RATIO.height() * rows
                ),
            ),
        )

    @override
    def nativeEvent(self, eventType: NativeEventType, message: int):
        if constrain_windows_sizing(self, eventType, message, self._window_size_for_previews):
            return True, 1
        return super().nativeEvent(eventType, message)

    def _fit_window_to_content(self, size: QtCore.QSize | None = None):
        """
        The content's minimum size hint is the smallest the window can be.
        Resize to the largest size within `size` that keeps the previews' aspect ratio
        (grown to that minimum if needed), or snap to the content when omitted.
        """

        def fit():
            # Not sizeHint: QSplitter sums its children's size hints, even past their maximum size.
            minimum = self.minimumSizeHint()
            self.setMinimumSize(minimum)
            # A maximized or fullscreen window keeps its geometry, only its minimum changes.
            if self._is_maximized_or_fullscreen():
                self._snap_window_size_timer.start()
            else:
                self._snapped_window_size = (
                    minimum if size is None else self._window_size_for_previews(size)
                )
                self._resize_window(self._snapped_window_size)

        # Two passes: the panel/splitter size hints only settle over consecutive layout passes.
        fit()
        QtCore.QTimer.singleShot(0, fit)

    def _apply_split_controls_layout(self) -> None:
        """Two columns in landscape; single stacked column in portrait (narrow panel)."""
        self.start_image_status_layout.setDirection(
            QBoxLayout.Direction.TopToBottom
            if self._layout_is_portrait
            else QBoxLayout.Direction.LeftToRight
        )
        # Left-align the "Image Loop" and "Start Image Status" values when side by side
        status_labels = (self.image_loop_label, self.start_image_status_label)
        status_label_width = (
            0
            if self._layout_is_portrait
            else max(label.sizeHint().width() for label in status_labels)
        )
        for label in status_labels:
            label.setMinimumWidth(status_label_width)

        layout = self.split_controls_layout
        layout.removeItem(self.split_controls_spacer)
        widgets = (
            self.image_loop_row,
            self.start_image_status_row,
            self.reload_images_button,
            self.action_row,
            self.reset_button,
            self.start_auto_splitter_button,
        )
        for widget in widgets:
            layout.removeWidget(widget)
        if self._layout_is_portrait:
            for row, widget in enumerate(widgets):
                layout.addWidget(widget, row, 0)
            layout.addItem(self.split_controls_spacer, len(widgets), 0, 1, 1)
        else:
            layout.addWidget(self.image_loop_row, 0, 0)
            layout.addWidget(self.start_image_status_row, 1, 0)
            layout.addWidget(self.reload_images_button, 2, 0)
            layout.addWidget(self.action_row, 0, 1)
            layout.addWidget(self.reset_button, 1, 1)
            layout.addWidget(self.start_auto_splitter_button, 2, 1)
            layout.addItem(self.split_controls_spacer, 3, 0, 1, 2)

    @override
    def closeEvent(self, event: QtGui.QCloseEvent | None = None):
        """Exit safely when closing the window."""

        def exit_program() -> NoReturn:
            self._save_window_size()
            # Exiting doesn't leave QSettings a chance to write on its own.
            user_profile.QT_SETTINGS.sync()
            if self.update_auto_control:
                # self.update_auto_control.terminate() hangs in PySide6
                self.update_auto_control.quit()
            self.capture_method.close()
            if event is not None:
                event.accept()
            if self.is_auto_controlled:
                # stop main thread (which is probably blocked reading input) via an interrupt signal
                os.kill(os.getpid(), signal.SIGINT)
            sys.exit()

        # `event is None` simulates LiveSplit quitting without asking.
        # This also more gracefully exits LiveSplit
        # Users can still manually save their settings
        if event is None or not user_profile.have_settings_changed(self):
            exit_program()

        # Give a different warning if there was never a settings file that was loaded successfully,
        # and "save as" instead of "save".
        settings_file_name = (
            "Untitled"
            if not self.last_successfully_loaded_settings_file_path
            else os.path.basename(self.last_successfully_loaded_settings_file_path)
        )

        warning = QMessageBox.warning(
            self,
            "AutoSplit",
            f"Do you want to save changes made to settings file {settings_file_name}?",
            (
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel
            ),
        )

        if warning is QMessageBox.StandardButton.Yes:
            if user_profile.save_settings(self):
                exit_program()
        elif warning is QMessageBox.StandardButton.No:
            exit_program()

        # Fallthrough case: Prevent program from closing.
        event.ignore()


def _differs_by_more_than_tolerance(size: QtCore.QSize, other: QtCore.QSize):
    """The window manager may round the aspect ratio differently, don't fight it over a pixel."""
    return (
        abs(size.width() - other.width()) > SNAP_WINDOW_SIZE_TOLERANCE
        or abs(size.height() - other.height()) > SNAP_WINDOW_SIZE_TOLERANCE
    )


def set_preview_image(qlabel: PreviewLabel, image: MatLike | None):
    if not is_valid_image(image):
        # Clear current pixmap if no image. But don't clear text
        if not qlabel.text():
            qlabel.clear()
    else:
        height, width, channels = image.shape

        if channels == ALPHA_CHANNEL_COUNT:
            image_format = QtGui.QImage.Format.Format_RGBA8888
            capture = cv2.cvtColor(image, cv2.COLOR_BGRA2RGBA)
        else:
            image_format = QtGui.QImage.Format.Format_BGR888
            # Cropped frames (ie: Video Capture Device) can be non-contiguous views,
            # but QImage needs a C-contiguous buffer. No-op if already contiguous.
            capture = np.ascontiguousarray(image)

        qimage = QtGui.QImage(capture.data, width, height, width * channels, image_format)
        qlabel.set_source_pixmap(QtGui.QPixmap(qimage))


def seconds_remaining_text(seconds: float):
    return f"{seconds:.1f} second{'' if 0 < seconds <= 1 else 's'} remaining"


def is_already_open():
    # When running directly in Python, any AutoSplit process means it's already open
    # When bundled, we must ignore itself and the splash screen
    max_processes = 3 if FROZEN else 1
    process_name = "AutoSplit.exe" if sys.platform == "win32" else "AutoSplit.elf"
    return list_processes().count(process_name) >= max_processes


def main():
    # Best to call setStyle before the QApplication constructor
    # https://doc.qt.io/qt-6/qapplication.html#setStyle-1
    QApplication.setStyle("fusion")
    # Call to QApplication outside the try-except so we can show error messages
    app = QApplication(sys.argv)
    try:  # noqa: PLW0717 # We really want to catch everything here
        # Decouple from the executable basename (which varies per build)
        app.setApplicationName("AutoSplit")
        app.setApplicationVersion(AUTOSPLIT_VERSION)
        app.setWindowIcon(QtGui.QIcon(":/resources/icon.ico"))

        if sys.platform == "win32":
            # Technically not needed since we version the filename now,
            # but kept in case users strips down the executable filename
            set_aumid = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
            set_aumid.restype = ctypes.HRESULT  # auto-raises OSError on failure
            set_aumid(f"Toufool.AutoSplit.v{AUTOSPLIT_VERSION}")

        if is_already_open():
            error_messages.already_open()
        if KEYBOARD_GROUPS_ISSUE:
            error_messages.linux_groups()
        if KEYBOARD_UINPUT_ISSUE:
            error_messages.linux_uinput()

        AutoSplit()

        if not FROZEN:
            # Kickoff the event loop every so often so we can handle KeyboardInterrupt (^C)
            timer = QtCore.QTimer()
            timer.timeout.connect(lambda: None)
            timer.start(500)

        exit_code = app.exec()
    except Exception as exception:  # noqa: BLE001 # We really want to catch everything here
        error_messages.handle_top_level_exceptions(exception)

    # Catch Keyboard Interrupts for a clean close
    signal.signal(signal.SIGINT, lambda code, _: sys.exit(code))

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
