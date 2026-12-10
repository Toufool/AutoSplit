from typing import override

from PySide6 import QtCore, QtGui, QtWidgets

from AutoSplitImage import COMPARISON_RESIZE_HEIGHT, COMPARISON_RESIZE_WIDTH

PREVIEW_ASPECT_RATIO = QtCore.QSize(COMPARISON_RESIZE_WIDTH, COMPARISON_RESIZE_HEIGHT)


class PreviewLabel(QtWidgets.QLabel):
    """
    A `QLabel` whose frame keeps the comparison aspect ratio (what's compared),
    as large as fits, centered horizontally and aligned to the top.
    The image is stretched to fill the frame, and rescaled whenever the label is resized.
    Used for the Capture Region and Split Image previews; promoted from `QLabel` in `design.ui`.
    """

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self._source_pixmap = QtGui.QPixmap()

    def set_source_pixmap(self, pixmap: QtGui.QPixmap):
        """Keep the full resolution `pixmap`, to scale it again whenever the label resizes."""
        self._source_pixmap = pixmap
        self._update_scaled_pixmap()

    def _update_frame_rect(self):
        # The layout can give the label any shape. Only draw the frame (and the content within it)
        # over the largest part of it that has the preview's aspect ratio.
        frame_size = PREVIEW_ASPECT_RATIO.scaled(
            self.size(), QtCore.Qt.AspectRatioMode.KeepAspectRatio
        )
        self.setFrameRect(
            QtCore.QRect(QtCore.QPoint((self.width() - frame_size.width()) // 2, 0), frame_size)
        )

    def _update_scaled_pixmap(self):
        if self._source_pixmap.isNull():
            return
        super().setPixmap(
            self._source_pixmap.scaled(
                self.contentsRect().size(),
                QtCore.Qt.AspectRatioMode.IgnoreAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
        )

    @override
    def setText(self, text: str):
        # Showing text replaces the pixmap, don't bring it back on the next resize.
        self._source_pixmap = QtGui.QPixmap()
        super().setText(text)

    @override
    def clear(self):
        self._source_pixmap = QtGui.QPixmap()
        super().clear()

    # A `QLabel`'s size hints are its pixmap's size. That would keep the window from shrinking
    # back down after growing the preview, and inflate the window size fitted to the content.
    @override
    def sizeHint(self):
        return self.minimumSize()

    @override
    def minimumSizeHint(self):
        return self.minimumSize()

    @override
    def resizeEvent(self, event: QtGui.QResizeEvent):
        super().resizeEvent(event)
        # Don't grow taller than the frame can use at this width,
        # so the content under the preview stays right under it.
        self.setMaximumHeight(
            max(
                self.minimumHeight(),
                self.width() * PREVIEW_ASPECT_RATIO.height() // PREVIEW_ASPECT_RATIO.width(),
            )
        )
        self._update_frame_rect()
        self._update_scaled_pixmap()
