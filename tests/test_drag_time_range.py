"""Dragging fits the complete time axis and leaves no unused expanded range."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QScrollArea

from debacal.calendar_widgets import CalendarCanvas
from debacal.models import Calendar, Event
from debacal.preferences import Preferences
from debacal.store import Store
from debacal.ui import MainWindow


ZONE = ZoneInfo('Europe/Berlin')
DAY = date(2026, 11, 2)
CALENDARS = [Calendar('local', 'Calendar', '#4f7865')]


@pytest.fixture
def desktop():
    app = QApplication.instance() or QApplication([])
    windows, errors = [], []
    clock = [0.0]
    with patch('debacal.calendar_widgets.local_zone', return_value=ZONE), \
            patch('debacal.drag_edges.monotonic', side_effect=lambda: clock[0]), \
            patch('sys.excepthook', side_effect=lambda _, error, __: errors.append(error)):
        def create(days=1, *, full_day=False, height=500, events=()):
            area = QScrollArea()
            windows.append(area)
            area.setWidgetResizable(True)
            area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            canvas = CalendarCanvas()
            canvas.fixed_all_day = True
            canvas.set_preferences(Preferences(visible_start_hour=8, visible_end_hour=18))
            canvas.set_data([DAY + timedelta(days=index) for index in range(days)], list(events), CALENDARS)
            area.setWidget(canvas)
            area.resize(1000, height)
            area.show()
            app.processEvents()
            canvas.fit_to_viewport(area.viewport().height() - 1, full_day=full_day)
            app.processEvents()
            return area, canvas
        yield app, create, clock
        for area in reversed(windows):
            canvas = area.widget()
            canvas.cancel_drag()
            QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=canvas.rect().center())
            area.close()
            area.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        assert not errors


def point(canvas, hour):
    return QPoint(round(canvas.gutter + (canvas.width() - canvas.gutter) / len(canvas.days) / 2),
                  round(canvas.time_top + (hour - canvas.start_hour) * canvas.hour_height))


def axis(canvas):
    return canvas.start_hour, canvas.end_hour, canvas.hour_height


def assert_fitted(area, canvas):
    assert area.verticalScrollBar().maximum() == 0
    assert area.verticalScrollBar().value() == 0
    assert canvas.minimumHeight() <= area.viewport().height()
    axis_bottom = canvas.time_top + (canvas.end_hour - canvas.start_hour) * canvas.hour_height
    assert axis_bottom <= area.viewport().height()


def drag_to_edge(canvas, direction, *, start_hour=9, resize=False):
    if resize:
        rect, _ = canvas.rects()[0]
        press = QPoint(round(rect.center().x()), round(rect.bottom() - 2))
    else:
        press = point(canvas, start_hour)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=press)
    bounds = canvas._drag_edges.bounds()
    destination = QPoint(press.x(), round(bounds.top() + 1 if direction < 0 else bounds.bottom() + 12))
    QTest.mouseMove(canvas, destination)
    return canvas._drag_global.toPoint()


@pytest.mark.parametrize('days', [1, 7], ids=['day', 'week'])
@pytest.mark.parametrize('direction', [-1, 1], ids=['earlier', 'later'])
def test_creation_drag_scales_the_full_axis_and_follows_a_stationary_pointer(desktop, days, direction):
    app, create, clock = desktop
    area, canvas = create(days)
    original = axis(canvas)
    original_preferences = canvas.preferences
    created = QSignalSpy(canvas.create_requested)
    global_pointer = drag_to_edge(canvas, direction)
    clock[0] = 1
    canvas._drag_edges.tick()
    app.processEvents()
    assert (canvas.start_hour, canvas.end_hour) == ((7, 18) if direction < 0 else (8, 19))
    assert canvas.hour_height < original[2]
    assert canvas.drag[3][1] == 9 * 60
    assert created.count() == 0
    assert canvas.preferences == original_preferences
    assert_fitted(area, canvas)
    # Holding the same physical pointer continues expanding without a scroll.
    clock[0] = 2
    canvas._drag_edges.tick()
    app.processEvents()
    assert canvas._drag_global.toPoint() == global_pointer
    assert_fitted(area, canvas)
    expected = canvas.gesture_range('create', None, canvas.ghost)
    assert expected[0].hour < 8 if direction < 0 else expected[1].hour >= 18
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=canvas.mapFromGlobal(global_pointer))
    assert created.count() == 1 and created.at(0) == list(expected)
    assert not canvas._drag_edges.timer.isActive()
    assert canvas.drag is None
    # No event was saved by this standalone surface; there is no reason to
    # leave its hours extended while the caller reviews/cancels creation.
    assert axis(canvas) == original
    assert_fitted(area, canvas)
    app.processEvents()
    assert axis(canvas) == original


@pytest.mark.parametrize('days', [1, 7], ids=['day', 'week'])
@pytest.mark.parametrize('direction', [-1, 1], ids=['earlier', 'later'])
def test_cancelled_creation_restores_normal_axis_immediately(desktop, days, direction):
    app, create, clock = desktop
    area, canvas = create(days)
    original = axis(canvas)
    created = QSignalSpy(canvas.create_requested)
    global_pointer = drag_to_edge(canvas, direction)
    for value in (1, 2, 3):
        clock[0] = value
        canvas._drag_edges.tick()
        app.processEvents()
    assert axis(canvas) != original
    canvas.cancel_drag()
    assert axis(canvas) == original
    assert_fitted(area, canvas)
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=canvas.mapFromGlobal(global_pointer))
    assert created.count() == 0
    for _ in range(3):
        app.processEvents()
        canvas.repaint()
        assert axis(canvas) == original
        assert_fitted(area, canvas)
    canvas.set_data(canvas.days, list(canvas.events), CALENDARS)
    canvas.fit_to_viewport(area.viewport().height() - 1)
    assert axis(canvas) == original


def test_full_day_axis_fits_a_small_viewport_and_stops_at_midnight(desktop):
    app, create, clock = desktop
    area, canvas = create(full_day=True, height=300)
    original = axis(canvas)
    assert original[:2] == (0, 24)
    assert_fitted(area, canvas)
    created = QSignalSpy(canvas.create_requested)
    global_pointer = drag_to_edge(canvas, 1, start_hour=1)
    clock[0] = 1
    canvas._drag_edges.tick()
    app.processEvents()
    assert axis(canvas) == original
    assert_fitted(area, canvas)
    assert not canvas._drag_edges.timer.isActive()
    expected = canvas.gesture_range('create', None, canvas.ghost)
    assert expected[1].date() == DAY + timedelta(days=1)
    assert expected[1].hour == expected[1].minute == 0
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=canvas.mapFromGlobal(global_pointer))
    assert created.count() == 1 and created.at(0) == list(expected)
    assert axis(canvas) == original


def sample(hour=9, *, minute=0, duration=60):
    start = datetime.combine(DAY, datetime.min.time(), ZONE) + timedelta(hours=hour, minutes=minute)
    return Event('source', 'local', 'Event', start, start + timedelta(minutes=duration))


@pytest.mark.parametrize('kind', ['move', 'resize'])
def test_scaling_preserves_move_duration_and_resize_start(desktop, kind):
    app, create, clock = desktop
    source = sample()
    area, canvas = create(events=[source])
    original = axis(canvas)
    moved = QSignalSpy(canvas.move_requested)
    global_pointer = drag_to_edge(canvas, 1, start_hour=9.25, resize=kind == 'resize')
    assert canvas.drag_kind() == kind
    for value in (1, 2):
        clock[0] = value
        canvas._drag_edges.tick()
        app.processEvents()
        assert_fitted(area, canvas)
        start, end = canvas.gesture_range(kind, source, canvas.ghost)
        if kind == 'move':
            assert end - start == source.end - source.start
            pointer_minute = canvas.position(canvas.mapFromGlobal(global_pointer), endpoint=True)[1]
            assert start.hour * 60 + start.minute == pointer_minute - 15
        else:
            assert start == source.start
            assert end > source.end
        assert canvas.events == [source]
        assert moved.count() == 0
    expected = canvas.gesture_range(kind, source, canvas.ghost)
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=canvas.mapFromGlobal(global_pointer))
    assert moved.count() == 1 and moved.at(0) == [source.id, *expected]
    assert axis(canvas) == original
    assert_fitted(area, canvas)


def test_cancel_keeps_real_event_bounds_but_discards_the_unused_drag_extension(desktop):
    app, create, clock = desktop
    source = sample(6, minute=30)
    area, canvas = create(events=[source])
    original = axis(canvas)
    assert original[:2] == (6, 18)
    drag_to_edge(canvas, 1, start_hour=9)
    clock[0] = 1
    canvas._drag_edges.tick()
    app.processEvents()
    assert canvas.end_hour > original[1]
    canvas.cancel_drag()
    assert axis(canvas) == original
    assert_fitted(area, canvas)
    app.processEvents()
    assert axis(canvas) == original


def test_saved_event_reexpands_only_the_hours_it_actually_uses(desktop):
    app, create, clock = desktop
    area, canvas = create()
    saved = []
    def save(start, end):
        saved.append(Event('saved', 'local', 'Created', start, end))
        canvas.set_data(canvas.days, saved, CALENDARS)
    canvas.create_requested.connect(save)
    drag_to_edge(canvas, 1)
    for value in (1, 2, 3):
        clock[0] = value
        canvas._drag_edges.tick()
        app.processEvents()
    # Return to 19:00 before dropping: hours visited farther out should not
    # survive just because the gesture once needed them.
    QTest.mouseMove(canvas, point(canvas, 19))
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=point(canvas, 19))
    assert len(saved) == 1 and saved[0].end.hour == 19
    assert (canvas.start_hour, canvas.end_hour) == (8, 19)
    assert_fitted(area, canvas)
    app.processEvents()
    assert (canvas.start_hour, canvas.end_hour) == (8, 19)


def test_time_extension_does_not_refresh_the_workspace_or_requery_events(desktop):
    app, _, clock = desktop
    with Store(':memory:') as store, patch('debacal.ui.local_zone', return_value=ZONE):
        window = MainWindow(store, enable_sync=False)
        try:
            window.resize(1300, 900)
            window.go_date(DAY)
            window.show()
            window.activateWindow()
            app.processEvents()
            canvas = window.canvas
            original = axis(canvas)
            drag_to_edge(canvas, 1)
            with patch.object(window, 'query_view_events', wraps=window.query_view_events) as queries, \
                    patch.object(window, 'refresh', wraps=window.refresh) as refresh:
                for value in (1, 2, 3):
                    clock[0] = value
                    canvas._drag_edges.tick()
                    app.processEvents()
                assert canvas.end_hour > original[1]
                assert queries.call_count == refresh.call_count == 0
            canvas.cancel_drag()
            assert axis(canvas) == original
        finally:
            window.canvas.cancel_drag()
            QTest.mouseRelease(window.canvas, Qt.MouseButton.LeftButton, pos=window.canvas.rect().center())
            window.close()
            window.executor.shutdown(wait=True)
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()
