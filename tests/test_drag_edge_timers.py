"""Edge paging responds to a held gesture, and stops when that gesture ends."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QScrollArea

from debacal.calendar_widgets import CalendarCanvas
from debacal.models import Calendar, Event


ZONE = ZoneInfo('UTC')
MONDAY = date(2026, 11, 2)


class Clock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


@pytest.fixture
def canvas_factory():
    app = QApplication.instance() or QApplication([])
    widgets, errors = [], []
    clock = Clock()
    calendars = [Calendar('local', 'Calendar', '#408090')]
    with patch('debacal.calendar_widgets.local_zone', return_value=ZONE), \
         patch('debacal.drag_edges.monotonic', clock), \
         patch('sys.excepthook', side_effect=lambda _type, value, _tb: errors.append(value)):
        def make(count=7, first=MONDAY, *, viewport_width=None):
            canvas = CalendarCanvas()
            start = datetime.combine(first, time(12), ZONE)
            item = Event('event', 'local', 'Dragged event', start, start + timedelta(hours=1))
            days = [first + timedelta(days=index) for index in range(count)]
            canvas.set_data(days, [item], calendars)
            canvas.resize(1042, 1640)
            if viewport_width is None:
                widgets.append(canvas)
                canvas.show()
            else:
                area = QScrollArea()
                widgets.append(area)
                area.setWidget(canvas)
                area.resize(viewport_width, 1700)
                area.show()
            app.processEvents()
            return canvas

        yield make, clock, calendars
        for widget in reversed(widgets):
            canvas = widget.widget() if isinstance(widget, QScrollArea) else widget
            canvas.cancel_drag()
            QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=canvas.rect().center())
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        assert not errors


def event_point(canvas, *, resize=False):
    rect, _ = canvas.hits[0]
    return QPoint(round(rect.center().x()), round(rect.bottom() - 2 if resize else rect.center().y()))


def edge_point(canvas, direction, y):
    bounds = canvas._drag_edges.bounds()
    return QPoint(round(bounds.left() + 2 if direction < 0 else bounds.right() - 2), y)


def begin_move(canvas, direction=1):
    origin = event_point(canvas)
    point = edge_point(canvas, direction, origin.y())
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=origin)
    QTest.mouseMove(canvas, point)
    assert canvas.drag[0] == 'move'
    assert canvas.ghost is not None
    return point


def install_paging(canvas, calendars):
    def page(direction):
        try:
            days = [day + timedelta(days=direction * len(canvas.days)) for day in canvas.days]
            # The last visible day also needs a representable exclusive end.
            days[-1] + timedelta(days=1)
        except OverflowError:
            return
        with canvas.preserve_drag():
            canvas.set_data(days, [], calendars)
        canvas.update_drag_preview()
    canvas.drag_period_requested.connect(page)


@pytest.mark.parametrize('count', [1, 7], ids=['day', 'week'])
@pytest.mark.parametrize('direction', [-1, 1], ids=['previous', 'next'])
def test_held_move_waits_before_paging_then_repeats_without_mouse_motion(canvas_factory, count, direction):
    make, clock, calendars = canvas_factory
    canvas = make(count)
    install_paging(canvas, calendars)
    requests = QSignalSpy(canvas.drag_period_requested)
    committed = QSignalSpy(canvas.move_requested)
    geometry = canvas.geometry()
    point = begin_move(canvas, direction)
    original = list(canvas.days)
    edges = canvas._drag_edges
    assert edges.timer.isActive()
    indicator = edges._indicator
    assert indicator is not None and indicator.isVisible()
    assert indicator._direction == direction and indicator._progress == 0
    assert canvas.geometry() == geometry and canvas._drag_pointer.toPoint() == point

    clock.advance(edges.PAGE_DWELL - .01)
    edges.tick()
    assert requests.count() == 0
    assert indicator.isVisible() and .95 < indicator._progress < 1
    clock.advance(.02)
    edges.tick()
    assert requests.count() == 1
    assert canvas.days == [day + timedelta(days=direction * count) for day in original]
    assert edges._indicator is indicator and indicator.isVisible()
    assert indicator._direction == direction and indicator._progress == 0

    clock.advance(edges.PAGE_REPEAT - .01)
    edges.tick()
    assert requests.count() == 1
    clock.advance(.02)
    edges.tick()
    assert requests.count() == 2
    assert canvas.days == [day + timedelta(days=direction * 2 * count) for day in original]
    assert canvas.ghost[0] == (0 if direction < 0 else count - 1)
    assert canvas.ghost[2] - canvas.ghost[1] == 60
    assert committed.count() == 0

    target_day = canvas.days[canvas.ghost[0]]
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=point)
    assert committed.count() == 1
    assert committed.at(0)[1].date() == target_day
    assert committed.at(0)[2] - committed.at(0)[1] == timedelta(hours=1)
    assert not edges.timer.isActive()
    assert not indicator.isVisible()


def test_leaving_an_edge_cancels_the_pending_page_and_reentry_waits_again(canvas_factory):
    make, clock, calendars = canvas_factory
    canvas = make()
    install_paging(canvas, calendars)
    requests = QSignalSpy(canvas.drag_period_requested)
    point = begin_move(canvas)
    edges = canvas._drag_edges
    clock.advance(edges.PAGE_DWELL - .01)
    QTest.mouseMove(canvas, QPoint(canvas.width() // 2, point.y()))
    assert not edges.timer.isActive()
    assert not edges._indicator.isVisible()
    clock.advance(10)
    edges.tick()
    assert requests.count() == 0

    QTest.mouseMove(canvas, point)
    assert edges._indicator.isVisible() and edges._indicator._progress == 0
    clock.advance(edges.PAGE_DWELL - .01)
    edges.tick()
    assert requests.count() == 0
    clock.advance(.02)
    edges.tick()
    assert requests.count() == 1


def test_switching_edges_starts_a_new_dwell_for_the_new_direction(canvas_factory):
    make, clock, calendars = canvas_factory
    canvas = make()
    install_paging(canvas, calendars)
    requests = QSignalSpy(canvas.drag_period_requested)
    point = begin_move(canvas)
    original = list(canvas.days)
    edges = canvas._drag_edges
    clock.advance(edges.PAGE_DWELL - .01)
    QTest.mouseMove(canvas, edge_point(canvas, -1, point.y()))
    assert edges._indicator.isVisible() and edges._indicator._direction == -1
    assert edges._indicator._progress == 0
    clock.advance(.02)
    edges.tick()
    assert requests.count() == 0
    clock.advance(edges.PAGE_DWELL)
    edges.tick()
    assert requests.count() == 1 and requests.at(0) == [-1]
    assert canvas.days == [day - timedelta(days=7) for day in original]


@pytest.mark.parametrize('arm', ['leave_and_return', 'outward_motion'])
def test_vertical_move_of_a_narrow_event_already_at_edge_does_not_page(canvas_factory, arm):
    make, clock, calendars = canvas_factory
    canvas = make()
    start = datetime.combine(canvas.days[-1], time(12), ZONE)
    events = [replace(canvas.events[0], id=f'overlap-{index}', start=start,
                      end=start + timedelta(hours=1)) for index in range(8)]
    canvas.set_data(canvas.days, events, calendars)
    QApplication.processEvents()
    rect, _ = max(canvas.hits, key=lambda hit: hit[0].right())
    assert rect.width() < 30
    origin = QPoint(round(rect.right() - 2), round(rect.center().y()))
    assert origin.x() > canvas._drag_edges.bounds().right() - 14
    requests = QSignalSpy(canvas.drag_period_requested)
    install_paging(canvas, calendars)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=origin)
    point = origin + QPoint(0, 20)
    QTest.mouseMove(canvas, point)
    assert canvas.drag[0] == 'move' and canvas.ghost is not None
    edges = canvas._drag_edges
    clock.advance(edges.PAGE_DWELL + 1)
    edges.tick()
    assert requests.count() == 0
    assert not edges.timer.isActive()
    assert edges._indicator is None or not edges._indicator.isVisible()

    if arm == 'leave_and_return':
        QTest.mouseMove(canvas, QPoint(canvas.width() // 2, point.y()))
        QTest.mouseMove(canvas, point)
    else:
        QTest.mouseMove(canvas, point + QPoint(6, 0))
    assert edges.timer.isActive()
    assert edges._indicator.isVisible()
    clock.advance(edges.PAGE_DWELL - .01)
    edges.tick()
    assert requests.count() == 0
    clock.advance(.02)
    edges.tick()
    assert requests.count() == 1 and requests.at(0) == [1]


def test_outer_horizontal_scroll_is_smooth_then_waits_before_period_paging(canvas_factory):
    make, clock, calendars = canvas_factory
    canvas = make(viewport_width=800)
    area = canvas._drag_edges.scroll_areas(canvas)[0]
    bar = area.horizontalScrollBar()
    assert bar.maximum() > 0 and bar.value() == 0
    install_paging(canvas, calendars)
    requests = QSignalSpy(canvas.drag_period_requested)
    begin_move(canvas)
    edges = canvas._drag_edges
    assert edges._indicator is None or not edges._indicator.isVisible()
    old = bar.value()
    clock.advance(edges.INTERVAL_MS / 1000 + .001)
    edges.tick()
    assert bar.value() > old and requests.count() == 0
    assert edges._indicator is None or not edges._indicator.isVisible()
    old = bar.value()
    clock.advance(edges.INTERVAL_MS / 1000 + .001)
    edges.tick()
    assert bar.value() > old and requests.count() == 0

    for _ in range(100):
        if bar.value() == bar.maximum():
            break
        clock.advance(edges.INTERVAL_MS / 1000 + .001)
        edges.tick()
        assert requests.count() == 0
        if bar.value() < bar.maximum():
            assert edges._indicator is None or not edges._indicator.isVisible()
    assert bar.value() == bar.maximum()
    assert edges._indicator.isVisible() and edges._indicator._progress == 0
    # Reaching the scrollbar's limit starts a separate period-paging dwell.
    clock.advance(edges.PAGE_DWELL - .01)
    edges.tick()
    assert requests.count() == 0
    assert .95 < edges._indicator._progress < 1
    clock.advance(.02)
    edges.tick()
    assert requests.count() == 1


def test_hover_and_a_press_below_drag_threshold_never_start_edge_paging(canvas_factory):
    make, clock, _ = canvas_factory
    canvas = make(1)
    requests = QSignalSpy(canvas.drag_period_requested)
    edges = canvas._drag_edges
    point = edge_point(canvas, -1, event_point(canvas).y())
    QTest.mouseMove(canvas, point)
    clock.advance(10)
    edges.tick()
    assert canvas.drag is None
    assert not edges.timer.isActive()
    assert edges._indicator is None or not edges._indicator.isVisible()

    point.setX(point.x() + 3)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=point)
    QTest.mouseMove(canvas, point + QPoint(1, 0))
    assert canvas.drag[0] == 'move'
    clock.advance(10)
    edges.tick()
    assert requests.count() == 0
    assert not edges.timer.isActive()
    assert edges._indicator is None or not edges._indicator.isVisible()


@pytest.mark.parametrize('kind', ['create', 'resize'])
def test_horizontal_edge_does_not_change_period_while_creating_or_resizing(canvas_factory, kind):
    make, clock, _ = canvas_factory
    canvas = make()
    requests = QSignalSpy(canvas.drag_period_requested)
    origin = event_point(canvas, resize=kind == 'resize')
    if kind == 'create':
        origin.setY(origin.y() + round(3 * canvas.hour_height))
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=origin)
    QTest.mouseMove(canvas, edge_point(canvas, 1, origin.y()))
    assert canvas.drag[0] == kind and canvas.ghost is not None
    clock.advance(10)
    canvas._drag_edges.tick()
    assert requests.count() == 0
    assert not canvas._drag_edges.timer.isActive()
    assert canvas._drag_edges._indicator is None or not canvas._drag_edges._indicator.isVisible()


@pytest.mark.parametrize('finish', ['cancel', 'release', 'hide', 'ungrab', 'deactivate', 'replace_dates'])
def test_ending_or_interrupting_a_drag_stops_future_edge_actions(canvas_factory, finish):
    make, clock, calendars = canvas_factory
    canvas = make()
    requests = QSignalSpy(canvas.drag_period_requested)
    cancelled = QSignalSpy(canvas.drag_cancelled)
    committed = QSignalSpy(canvas.move_requested)
    point = begin_move(canvas)
    assert canvas._drag_edges.timer.isActive()
    indicator = canvas._drag_edges._indicator
    assert indicator.isVisible()
    if finish == 'cancel':
        canvas.cancel_drag()
    elif finish == 'release':
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=point)
    elif finish == 'hide':
        canvas.hide()
    elif finish == 'replace_dates':
        canvas.set_data([day + timedelta(days=7) for day in canvas.days], [], calendars)
    else:
        kind = QEvent.Type.UngrabMouse if finish == 'ungrab' else QEvent.Type.WindowDeactivate
        QApplication.sendEvent(canvas, QEvent(kind))
    assert canvas.drag is None and canvas.ghost is None
    assert not canvas._drag_edges.timer.isActive()
    assert not indicator.isVisible()
    assert cancelled.count() == (0 if finish == 'release' else 1)
    assert committed.count() == (1 if finish == 'release' else 0)
    clock.advance(100)
    canvas._drag_edges.tick()
    assert requests.count() == 0
    assert not canvas._drag_edges.timer.isActive()


@pytest.mark.parametrize('count', [1, 7], ids=['day', 'week'])
@pytest.mark.parametrize('direction', [-1, 1], ids=['minimum_date', 'maximum_date'])
def test_rejected_navigation_at_date_bounds_stops_until_pointer_leaves_edge(canvas_factory, count, direction):
    make, clock, calendars = canvas_factory
    first = date.min if direction < 0 else date.max - timedelta(days=count)
    canvas = make(count, first)
    install_paging(canvas, calendars)
    requests = QSignalSpy(canvas.drag_period_requested)
    point = begin_move(canvas, direction)
    days = list(canvas.days)
    edges = canvas._drag_edges
    assert edges._indicator.isVisible()
    clock.advance(edges.PAGE_DWELL + .01)
    edges.tick()
    assert requests.count() == 1 and canvas.days == days
    assert canvas.drag is not None
    assert not edges.timer.isActive()
    assert not edges._indicator.isVisible()
    for _ in range(3):
        clock.advance(10)
        edges.tick()
    assert requests.count() == 1

    QTest.mouseMove(canvas, QPoint(canvas.width() // 2, point.y()))
    QTest.mouseMove(canvas, point)
    assert edges._indicator.isVisible()
    clock.advance(edges.PAGE_DWELL + .01)
    edges.tick()
    assert requests.count() == 2
    assert not edges.timer.isActive()
    assert not edges._indicator.isVisible()
