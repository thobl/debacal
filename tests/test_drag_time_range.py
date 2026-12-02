"""Dragging exposes more hours without changing the anchored time or saving."""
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
from debacal.models import Calendar
from debacal.preferences import Preferences


ZONE = ZoneInfo('Europe/Berlin')
DAY = date(2026, 11, 2)


@pytest.fixture
def desktop():
    app = QApplication.instance() or QApplication([])
    windows, errors = [], []
    clock = [0.0]
    with patch('debacal.calendar_widgets.local_zone', return_value=ZONE), \
            patch('debacal.drag_edges.monotonic', side_effect=lambda: clock[0]), \
            patch('sys.excepthook', side_effect=lambda _, error, __: errors.append(error)):
        def create(days=1, *, full_day=False, height=500):
            area = QScrollArea()
            windows.append(area)
            area.setWidgetResizable(True)
            area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            canvas = CalendarCanvas()
            canvas.fixed_all_day = True
            canvas.set_preferences(Preferences(visible_start_hour=8, visible_end_hour=18))
            canvas.set_data([DAY + timedelta(days=index) for index in range(days)], [],
                            [Calendar('local', 'Calendar', '#4f7865')])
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


@pytest.mark.parametrize('days', [1, 7], ids=['day', 'week'])
@pytest.mark.parametrize('direction', [-1, 1], ids=['earlier', 'later'])
def test_creation_drag_grows_hours_and_follows_a_stationary_pointer(desktop, days, direction):
    app, create, clock = desktop
    area, canvas = create(days)
    original_scale = canvas.hour_height
    original_preferences = canvas.preferences
    created = QSignalSpy(canvas.create_requested)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=point(canvas, 9))
    bounds = canvas._drag_edges.bounds()
    destination = QPoint(point(canvas, 9).x(), round(bounds.top() + 1 if direction < 0 else bounds.bottom() + 12))
    QTest.mouseMove(canvas, destination)
    global_pointer = canvas._drag_global.toPoint()
    clock[0] = 1
    canvas._drag_edges.tick()
    app.processEvents()
    assert (canvas.start_hour, canvas.end_hour) == ((7, 18) if direction < 0 else (8, 19))
    assert canvas.hour_height == original_scale
    assert canvas.drag[3][1] == 9 * 60
    assert created.count() == 0
    assert canvas.preferences == original_preferences
    assert area.verticalScrollBar().maximum() > 0
    # No extra mouse move: the global pointer is remapped after scrolling.
    clock[0] = 2
    canvas._drag_edges.tick()
    app.processEvents()
    assert canvas._drag_global.toPoint() == global_pointer
    expected = canvas.gesture_range('create', None, canvas.ghost)
    assert expected[0].hour < 8 if direction < 0 else expected[1].hour >= 18
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=canvas.mapFromGlobal(global_pointer))
    assert created.count() == 1 and created.at(0) == list(expected)
    assert not canvas._drag_edges.timer.isActive()
    assert canvas.drag is None


def test_existing_full_day_content_scrolls_without_extending_past_midnight(desktop):
    app, create, clock = desktop
    area, canvas = create(full_day=True, height=300)
    bar = area.verticalScrollBar()
    original = canvas.start_hour, canvas.end_hour, canvas.hour_height
    assert bar.maximum() > 0
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=point(canvas, 1))
    bounds = canvas._drag_edges.bounds()
    QTest.mouseMove(canvas, QPoint(point(canvas, 1).x(), round(bounds.bottom() + 12)))
    clock[0] = 1
    canvas._drag_edges.tick()
    app.processEvents()
    assert bar.value() > 0
    assert (canvas.start_hour, canvas.end_hour, canvas.hour_height) == original
    bar.setValue(bar.maximum())
    app.processEvents()
    clock[0] = 2
    canvas._drag_edges.tick()
    assert (canvas.start_hour, canvas.end_hour) == (0, 24)
    assert not canvas._drag_edges.timer.isActive()
    canvas.cancel_drag()


def test_extended_hours_remain_in_current_view_and_reset_on_date_navigation(desktop):
    _, create, _ = desktop
    _, canvas = create()
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=point(canvas, 9))
    assert canvas.extend_drag_hours(-1)
    canvas.cancel_drag()
    canvas.fit_to_viewport(500)
    assert canvas.start_hour == 7
    canvas.set_data([DAY + timedelta(days=1)], [], [])
    assert (canvas.start_hour, canvas.end_hour) == (8, 18)
    assert (canvas.preferences.visible_start_hour, canvas.preferences.visible_end_hour) == (8, 18)
