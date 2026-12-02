"""A pointer-adjacent hint for a pending calendar page change."""
import weakref

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid

from .theme import corner_radius, scheme_for


class DragPageIndicator(QWidget):
    """Paint above the workspace without adding a window or a layout item.

    The drag controller owns the timing and calls ``show_pending`` while a
    horizontal edge is waiting to page. Hiding stops the hint immediately.
    """

    def __init__(self, canvas):
        super().__init__(canvas.window())
        self._canvas = weakref.ref(canvas)
        self._direction = 1
        self._progress = 0.0
        self.setObjectName('calendarDragPageIndicator')
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setAutoFillBackground(False)
        canvas.destroyed.connect(self.deleteLater)
        self.hide()

    def show_pending(self, direction, global_point, progress=0.0):
        canvas = self._canvas()
        if canvas is None or not isValid(canvas) or direction not in (-1, 1):
            self.hide()
            return
        window = canvas.window()
        # Surfaces are constructed before the workspace reparents them into
        # its scroll areas. Resolve the final window only when showing.
        if self.parentWidget() is not window:
            self.setParent(window)
        scale = canvas.preferences.font_scale / 100
        self.resize(min(window.width(), round(30 * scale)),
                    min(window.height(), round(29 * scale)))
        point = window.mapFromGlobal(QPointF(global_point).toPoint())
        # Prefer below the pointer. Flip above near the lower window edge,
        # then clamp so an outside pointer still has a visible edge hint.
        x = point.x() - self.width() / 2
        y = point.y() + 16 * scale
        if y + self.height() > window.height() - 3:
            y = point.y() - 10 * scale - self.height()
        self.move(round(max(0, min(x, window.width() - self.width()))),
                  round(max(0, min(y, window.height() - self.height()))))
        self._direction = direction
        self._progress = max(0.0, min(1.0, progress))
        self.raise_()
        self.show()
        self.update()

    def paintEvent(self, _event):
        canvas = self._canvas()
        if canvas is None or not isValid(canvas):
            return
        colors = scheme_for(canvas)
        scale = canvas.preferences.font_scale / 100
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(self.rect()).adjusted(.75, .75, -.75, -.75)
        painter.setPen(QPen(QColor(colors.control_edge), 1))
        painter.setBrush(QColor(colors.panel))
        radius = corner_radius(canvas, 4) * scale
        painter.drawRoundedRect(box, radius, radius)

        # Mirror only the arrow so the progress bar keeps its normal reading
        # direction for either calendar edge.
        painter.save()
        painter.scale(scale, scale)
        if self._direction < 0:
            painter.translate(30, 0)
            painter.scale(-1, 1)
        pen = QPen(QColor(colors.accent), 1.8,
                   Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawLine(QPointF(8, 11), QPointF(22, 11))
        painter.drawLine(QPointF(17.5, 6.5), QPointF(22, 11))
        painter.drawLine(QPointF(17.5, 15.5), QPointF(22, 11))
        painter.restore()

        track = QRectF(5 * scale, 22 * scale, 20 * scale, 2 * scale)
        painter.fillRect(track, QColor(colors.line))
        track.setWidth(track.width() * self._progress)
        painter.fillRect(track, QColor(colors.accent))
        painter.end()
