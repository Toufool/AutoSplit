"""
Capture everything written to the console (`print`, `warnings`, `logging`'s last-resort
handler, uncaught tracebacks) without suppressing it, and re-broadcast each completed line as a Qt
signal so the GUI can surface it in the log footer.

The real `sys.stdout` / `sys.stderr` are *teed*, never replaced: writes still reach the original
streams as-is (keeping `--auto-controlled` stdout protocol intact), and a formatted
copy of each line is emitted on top.
"""

from __future__ import annotations

import atexit
import io
import locale
import os
import re
import sys
import threading
from collections import deque
from datetime import datetime
from typing import TextIO, cast, override

from PySide6 import QtCore, QtGui, QtWidgets

LOG_HISTORY_MAX_LINES = 256 * 2**4
"""Arbitrary scrollback cap. Memory-bounded, but more than enough for a log session."""
TIMESTAMP_FORMAT = "%H:%M:%S.%f"
"""Time-only (no date) timestamp prefixed to each displayed log line. `%f` is microseconds; the last
3 digits are trimmed off at format time to leave milliseconds."""

EXCLUDED_SUBSTRINGS = (
    # False-positive: `keyboard` prints this on first import even when the user IS in the `input`
    # group. A proper check is already done and shown through `error_messages.linux_groups()`.
    "You must be in the 'input' group to access global events",
    # Harmless: DirectWrite can't load bitmap fonts (ie: 8514oem at 120 DPI),
    # so Qt falls back to the next font.
    "DirectWrite: CreateFontFaceFromHDC() failed",
)
"""Substrings of entries to hide from the log history because they would mislead users.
These are still written to the real console: only the in-app log is filtered"""

NOTICES: dict[str, str | None] = {
    # The executable has the HIGHDPIAWARE compatibility flag, so Windows set its DPI awareness
    # before Qt could. See `is_desktop_duplication_supported` for how older versions set it.
    "SetProcessDpiAwarenessContext() failed": None,
    "Qt's default DPI awareness context is": (
        "AutoSplit: Windows forces legacy DPI scaling on this executable. To fix, right-click "
        + "AutoSplit.exe > Properties > Compatibility > Change high DPI settings, "
        + 'and uncheck "Override high DPI scaling behavior".'
    ),
}
"""Substrings of stderr entries that are only informative: shown in the log history without the
warning colour, and followed by a hint for the user, if any. Still written as-is to the console."""

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
"""SGR (color/style) escape sequences. Python 3.13+ colourizes tracebacks; the real console renders
them, but the Qt log widget shows the raw codes, so they're stripped from the in-app copy only."""

STDERR_FILENO = 2
"""The C runtime's stderr file descriptor, which native libraries write to directly."""
NATIVE_READ_SIZE = 2**12
"""Max bytes read from the native stderr pipe at once. Partial lines are buffered across reads."""
NATIVE_DRAIN_TIMEOUT = 1
"""Max seconds to wait at exit for the native stderr pipe to drain. Only reached when another
process (ie: a child that inherited the stderr descriptor) still holds the pipe open."""
NATIVE_FALLBACK_ENCODING = locale.getencoding()
"""For native stderr lines that aren't UTF-8. On Windows, the ANSI code page Qt writes in.
Unaffected by Python's UTF-8 mode (PEP 686), unlike `locale.getpreferredencoding`."""

LogLine = tuple[str, str, bool]
"""A logged line: `(timestamp, text, is_stderr)`. `is_stderr` marks warnings/errors."""


class LogEmitter(QtCore.QObject):
    """Thread-safe fan-out of logged lines to the GUI, with a bounded scrollback buffer."""

    line_logged = QtCore.Signal(tuple)
    """Emitted once per completed line, carrying a `LogLine`: `(timestamp, text, is_stderr)`."""

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._history: deque[LogLine] = deque(maxlen=LOG_HISTORY_MAX_LINES)

    def emit_line(self, text: str, *, is_stderr: bool):
        # The Qt log widget can't render ANSI colours; drop them so codes don't show as raw text.
        # Done before filtering so a line that's only escape codes is caught by the blank check.
        text = ANSI_ESCAPE_RE.sub("", text)
        # The console already received this (the tee writes before emitting); only the in-app log
        # filters out blank lines (e.g. a lone "\n" write) and known-benign noise.
        if not text or any(excluded in text for excluded in EXCLUDED_SUBSTRINGS):
            return
        for substring, hint in NOTICES.items():
            if substring in text:
                is_stderr = False
                if hint:
                    text = f"{text}\n{hint}"
                break
        # Store paths relative to the working dir by stripping the working dir path
        text = text.replace(f"{os.getcwd()}{os.sep}", "")
        # Stamp at capture time (on the writing thread) so the time reflects when it was logged.
        # Naive local wall-clock time is intentional for a log footer (DTZ005: no tz wanted).
        timestamp = datetime.now().strftime(TIMESTAMP_FORMAT)[:-3] + ":"  # noqa: DTZ005
        log_line: LogLine = (timestamp, text, is_stderr)
        with self._lock:
            self._history.append(log_line)
        self.line_logged.emit(log_line)

    def history(self):
        """Snapshot of the lines logged so far, oldest first."""
        with self._lock:
            return list(self._history)


LOG_EMITTER = LogEmitter()
"""Process-wide singleton. The GUI connects to this; the tee streams write to it."""


class _TeeStream:
    """
    A text stream that forwards to a real stream (if any) and mirrors completed output to the
    emitter. `real` may be `None` in frozen `--noconsole` builds, in which case there is no
    console to write to but the footer still receives the output.

    A single `write` is treated as one log entry, even when it spans several lines (e.g. a
    multi-line warning), so it gets a single timestamp and renders as one multi-line block.
    Separate `write` calls (e.g. successive `print` calls) stay separate entries.
    """

    def __init__(self, real: TextIO | None, emitter: LogEmitter, *, is_stderr: bool):
        self._real = real
        self._emitter = emitter
        self._is_stderr = is_stderr
        self._partial = ""

    def write(self, text: str):
        if self._real is not None:
            self._real.write(text)
        self._partial += text
        # Emit everything up to the last newline as one entry (keeping internal newlines), and hold
        # any trailing partial line until it's completed by a later write.
        newline_index = self._partial.rfind("\n")
        if newline_index != -1:
            self._emitter.emit_line(self._partial[:newline_index], is_stderr=self._is_stderr)
            self._partial = self._partial[newline_index + 1 :]
        return len(text)

    def flush(self):
        if self._real is not None:
            self._real.flush()

    def __getattr__(self, name: str):
        # Delegate everything else (encoding, fileno, isatty, errors, ...) to the real stream so the
        # tee is indistinguishable from it. `_real` is always set in __init__, so no recursion.
        real = self.__dict__["_real"]
        if real is None:
            raise AttributeError(name)
        return getattr(real, name)


def _decode_native_line(line: bytes):
    """
    Native libraries don't agree on an encoding: some write UTF-8, others write in the locale's
    (ie: Qt on Windows, or C library messages under a non-UTF-8 Linux locale).
    Legacy encodings are very unlikely to also be valid UTF-8, so try that first.
    """
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        return line.decode(NATIVE_FALLBACK_ENCODING, errors="replace")


def _forward_native_stderr(read_fd: int, original_fd: int | None):
    """
    Reader loop for `_capture_native_stderr`. Forwards raw bytes to the original stderr (if any)
    and emits each completed line. Native output has no notion of a single `write`, so unlike
    `_TeeStream`, every line is its own entry.
    """
    # Split into lines before decoding, since the encoding is guessed per line.
    # Safe for multibyte code pages too, as none of them use the newline byte in a character.
    partial = b""
    while chunk := os.read(read_fd, NATIVE_READ_SIZE):
        if original_fd is not None:
            try:
                os.write(original_fd, chunk)
            except OSError:
                original_fd = None
        *lines, partial = (partial + chunk).split(b"\n")
        for line in lines:
            LOG_EMITTER.emit_line(_decode_native_line(line).rstrip("\r"), is_stderr=True)


def _capture_native_stderr():
    """
    Native libraries (ie: OpenCV's `[ WARN:...]` messages) write straight to the stderr file
    descriptor, bypassing `sys.stderr`. Point that descriptor at a pipe drained by a reader thread.

    Python's own `sys.stderr` is re-opened on a duplicate of the original descriptor, so it keeps
    reaching the console directly and isn't captured twice (once by `_TeeStream`, once here).
    """
    try:
        original_fd = os.dup(STDERR_FILENO)
    except OSError:
        # Frozen `--noconsole` builds on Windows have no valid stderr descriptor to forward to
        original_fd = None

    if sys.stderr is not None:
        sys.stderr.flush()
    read_fd, write_fd = os.pipe()
    os.dup2(write_fd, STDERR_FILENO)
    os.close(write_fd)
    # TODO: On a hard crash (segfault, abort, Python fatal error), the last things native code and
    # the interpreter wrote to the stderr descriptor are stuck in the pipe and die with the process.
    # Add a crash hook that dumps a log file (ie: `faulthandler.enable(file=...)` on a real file,
    # not the stderr descriptor) so users still have something to report.

    if sys.stderr is not None and original_fd is not None:
        sys.stderr = io.TextIOWrapper(
            io.FileIO(original_fd, "w", closefd=False),
            encoding=sys.stderr.encoding,
            errors=sys.stderr.errors,
            line_buffering=True,
            write_through=True,
        )

    reader = threading.Thread(
        target=_forward_native_stderr,
        args=(read_fd, original_fd),
        name="NativeStderrCapture",
        daemon=True,
    )
    reader.start()
    atexit.register(_drain_native_stderr, original_fd, reader)


def _drain_native_stderr(original_fd: int | None, reader: threading.Thread):
    """
    `atexit` hook for `_capture_native_stderr`. The reader is a daemon thread, killed as soon as the
    interpreter exits, so whatever is still in the pipe would be lost (ie: the last native warnings,
    or unittest's final report, written through a `sys.stderr` grabbed before `install()`).

    Point the stderr descriptor back at the original stderr. That closes the pipe's last write end,
    so the reader forwards what's left, reaches EOF and stops.
    """
    # Nowhere to restore to without an original,
    # but the pipe must still be released for the reader to stop
    restore_fd = os.open(os.devnull, os.O_WRONLY) if original_fd is None else original_fd
    try:
        os.dup2(restore_fd, STDERR_FILENO)
    except OSError:
        return
    finally:
        if restore_fd != original_fd:
            os.close(restore_fd)
    reader.join(NATIVE_DRAIN_TIMEOUT)


def install():
    """
    Wrap `sys.stdout` and `sys.stderr` so console output is mirrored to `LOG_EMITTER`.
    Also captures native writes to the stderr file descriptor.

    Call once, as early as possible, so startup output is captured.
    """
    _capture_native_stderr()
    sys.stdout = cast("TextIO", _TeeStream(sys.stdout, LOG_EMITTER, is_stderr=False))
    sys.stderr = cast("TextIO", _TeeStream(sys.stderr, LOG_EMITTER, is_stderr=True))


class ClickableLabel(QtWidgets.QLabel):
    """
    A `QLabel` that emits `clicked` when pressed and right-elides its text to fit its current width.
    Used as the log footer; promoted from `QLabel` in `design.ui`.
    """

    clicked = QtCore.Signal()

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self._full_text = ""
        self.setCursor(QtGui.QCursor(QtCore.Qt.CursorShape.PointingHandCursor))

    def set_elided_text(self, text: str):
        self._full_text = text
        self._update_elision()

    def _update_elision(self):
        metrics = self.fontMetrics()
        # Elide to the content rect (excludes padding) so left and right padding are kept.
        width = self.contentsRect().width()
        super().setText(
            metrics.elidedText(self._full_text, QtCore.Qt.TextElideMode.ElideRight, width)
        )

    @override
    def resizeEvent(self, event: QtGui.QResizeEvent):
        # The label re-elides in its own resizeEvent, when its width is already up to date.
        super().resizeEvent(event)
        self._update_elision()

    @override
    def mousePressEvent(self, ev: QtGui.QMouseEvent):
        self.clicked.emit()
        super().mousePressEvent(ev)
