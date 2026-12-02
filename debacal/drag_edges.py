"""Bounded edge navigation for an active day/week calendar mouse gesture."""
from time import monotonic
import weakref

from PySide6.QtCore import QObject, QPointF, QRectF, QTimer
from PySide6.QtWidgets import QScrollArea


class CalendarDragEdges(QObject):
    INTERVAL_MS = 80
    PAGE_DWELL = .5
    PAGE_REPEAT = .7
    RANGE_REPEAT = .25

    def __init__(self, canvas, *, vertical=True):
        super().__init__(canvas)
        self._canvas = weakref.ref(canvas)
        self.vertical = vertical
        self.timer = QTimer(self)
        self.timer.setInterval(self.INTERVAL_MS)
        self.timer.timeout.connect(self.tick)
        self._direction = 0
        self._page_at = None
        self._range_at = None
        self._blocked_page = None
        self._press_x = None
        self._horizontal_armed = False
        self._scrolling_horizontal = False

    @staticmethod
    def scroll_areas(canvas):
        result = []
        parent = canvas.parentWidget()
        while parent is not None:
            if isinstance(parent, QScrollArea):
                result.append(parent)
            parent = parent.parentWidget()
        return result

    def bounds(self):
        canvas = self._canvas()
        if canvas is None:
            return QRectF()
        visible = canvas.visibleRegion().boundingRect()
        bounds = QRectF(visible if not visible.isEmpty() else canvas.rect())
        bounds.setLeft(max(bounds.left(), canvas.gutter))
        if self.vertical:
            bounds.setTop(max(bounds.top(), canvas.time_top))
            bottom = canvas.time_top + (canvas.end_hour - canvas.start_hour) * canvas.hour_height
            bounds.setBottom(min(bounds.bottom(), bottom))
        return bounds

    def stop(self):
        self.timer.stop()
        self._direction = 0
        self._page_at = self._range_at = None
        self._blocked_page = None
        self._press_x = None
        self._horizontal_armed = False
        self._scrolling_horizontal = False

    def _can_scroll(self, direction, *, horizontal=False):
        for area in self.scroll_areas(self._canvas()):
            bar = area.horizontalScrollBar() if horizontal else area.verticalScrollBar()
            if (bar.value() > bar.minimum() if direction < 0 else bar.value() < bar.maximum()):
                return True
        return False

    def _directions(self, point):
        canvas = self._canvas()
        bounds = self.bounds()
        if canvas is None or bounds.isEmpty():
            return 0, 0
        scale = canvas.preferences.font_scale / 100
        if self._press_x is None:
            press = canvas._drag_press_global
            self._press_x = press.x()
            origin_x = self._press_x - canvas.mapToGlobal(canvas.rect().topLeft()).x()
            self._horizontal_armed = bounds.left() + 14 * scale <= origin_x <= bounds.right() - 14 * scale
        if bounds.left() + 14 * scale <= point.x() <= bounds.right() - 14 * scale:
            self._horizontal_armed = True
        horizontal = 0
        if (canvas.drag_kind() == 'move'
                and bounds.top() - 24 * scale <= point.y() <= bounds.bottom() + 24 * scale):
            if point.x() < bounds.left() + 14 * scale:
                horizontal = -1
            elif bounds.right() - 14 * scale < point.x():
                horizontal = 1
        if horizontal and not self._horizontal_armed:
            moved = (canvas._drag_global.x() - self._press_x) * horizontal
            if moved >= 5:
                self._horizontal_armed = True
            else:
                horizontal = 0
        vertical = 0
        if self.vertical and bounds.left() - 24 * scale <= point.x() <= bounds.right() + 24 * scale:
            if point.y() < bounds.top() + 8 * scale:
                vertical = -1
            elif point.y() > bounds.bottom() - 8 * scale:
                vertical = 1
        if vertical:
            can_extend = canvas.start_hour > 0 if vertical < 0 else canvas.end_hour < 24
            can_scroll = self._can_scroll(vertical)
            if not can_extend and not can_scroll:
                vertical = 0
        return horizontal, vertical

    def update(self):
        canvas = self._canvas()
        if (canvas is None or not canvas.drag or not canvas._drag_moved
                or not canvas.isVisible() or canvas._drag_global is None):
            self.stop()
            return
        point = QPointF(canvas.mapFromGlobal(canvas._drag_global.toPoint()))
        horizontal, vertical = self._directions(point)
        current = monotonic()
        if not horizontal:
            self._blocked_page = None
        if self._blocked_page == (horizontal, tuple(canvas.days)):
            horizontal = 0
        if horizontal != self._direction:
            self._direction = horizontal
            delay = self.INTERVAL_MS / 1000 if horizontal and self._can_scroll(horizontal, horizontal=True) else self.PAGE_DWELL
            self._page_at = current + delay if horizontal else None
            self._scrolling_horizontal = False
        if vertical:
            if self._range_at is None:
                # Crossing the actual edge acts immediately; a narrow inside
                # zone also works when the window touches a screen boundary.
                bounds = self.bounds()
                outside = point.y() < bounds.top() or point.y() > bounds.bottom()
                self._range_at = current if outside else current + .15
        else:
            self._range_at = None
        if horizontal or vertical:
            if not self.timer.isActive():
                self.timer.start()
        else:
            self.timer.stop()

    def _scroll(self, direction, *, horizontal=False):
        canvas = self._canvas()
        for area in self.scroll_areas(canvas):
            bar = area.horizontalScrollBar() if horizontal else area.verticalScrollBar()
            old = bar.value()
            step = (max(8, round(16 * canvas.preferences.font_scale / 100)) if horizontal
                    else max(8, round(canvas.hour_height / 4)))
            bar.setValue(old + direction * step)
            if bar.value() != old:
                return True
        return False

    def _vertical(self, direction):
        canvas = self._canvas()
        if self._scroll(direction):
            return True, False
        areas = self.scroll_areas(canvas)
        area = areas[0] if areas and areas[0].widget() is canvas else None
        old = area.verticalScrollBar().value() if area is not None else 0
        if not canvas.extend_drag_hours(direction):
            return False, False
        if area is not None:
            # Prepending an hour must not shift the existing grid under the
            # pointer. Compensate first, then scroll into the new hour.
            offset = round(canvas.hour_height) if direction < 0 else 0
            area.verticalScrollBar().setValue(old + offset)
            self._scroll(direction)
        return True, True

    def tick(self):
        canvas = self._canvas()
        if (canvas is None or not canvas.drag or not canvas._drag_moved
                or not canvas.isVisible() or canvas._drag_global is None):
            self.stop()
            return
        point = QPointF(canvas.mapFromGlobal(canvas._drag_global.toPoint()))
        horizontal, vertical = self._directions(point)
        current = monotonic()
        changed = False
        if vertical and self._range_at is not None and current >= self._range_at:
            changed, expanded = self._vertical(vertical)
            self._range_at = current + (self.RANGE_REPEAT if expanded else self.INTERVAL_MS / 1000)
            if not changed:
                self._range_at = None
        if horizontal and horizontal == self._direction and self._page_at is not None and current >= self._page_at:
            if self._scroll(horizontal, horizontal=True):
                changed = True
                self._scrolling_horizontal = self._can_scroll(horizontal, horizontal=True)
                delay = self.INTERVAL_MS / 1000 if self._scrolling_horizontal else self.PAGE_DWELL
                self._page_at = current + delay
            elif self._scrolling_horizontal:
                self._scrolling_horizontal = False
                self._page_at = current + self.PAGE_DWELL
            else:
                before = tuple(canvas.days)
                canvas.drag_period_requested.emit(horizontal)
                if tuple(canvas.days) == before:
                    self._blocked_page = horizontal, before
                else:
                    # The navigation handler refreshes the preview after its
                    # layout settles, including any scroll in this tick.
                    changed = False
                self._page_at = current + self.PAGE_REPEAT
        if changed and canvas.drag:
            canvas.update_drag_preview()
        self.update()
