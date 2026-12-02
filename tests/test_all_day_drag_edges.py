"""All-day bars retain their gesture when edge navigation changes the page."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication

from debacal.calendar_widgets import AllDayCanvas
from debacal.models import Calendar, Event


ZONE = ZoneInfo('Europe/Berlin')
MONDAY = date(2026, 11, 2)


@pytest.fixture
def surfaces():
    app = QApplication.instance() or QApplication([])
    widgets, errors = [], []
    now = [100.0]
    calendars = [Calendar('local', 'Calendar', '#408090')]
    with patch('debacal.calendar_widgets.local_zone', return_value=ZONE), \
         patch('debacal.drag_edges.monotonic', side_effect=lambda: now[0]), \
         patch('sys.excepthook', side_effect=lambda _type, value, _tb: errors.append(value)):
        def make(count=7, *, lanes=1, duration=1, first=MONDAY):
            canvas = AllDayCanvas()
            widgets.append(canvas)
            start = datetime.combine(first, time(), ZONE)
            events = [Event(f'event-{index}', 'local', f'Event {index}', start,
                            start + timedelta(days=duration), all_day=True)
                      for index in range(lanes)]
            canvas.set_data([first + timedelta(days=index) for index in range(count)], events, calendars)
            canvas.resize(1042, canvas.height())
            canvas.show()
            app.processEvents()
            return canvas

        yield make, now, calendars
        for canvas in reversed(widgets):
            canvas.cancel_drag()
            QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=canvas.rect().center())
            canvas.close()
            canvas.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        assert not errors


def begin_move(canvas, direction, *, modifiers=Qt.KeyboardModifier.NoModifier):
    point = canvas.rects()[-1][0].center().toPoint()
    bounds = canvas._drag_edges.bounds()
    edge = QPoint(round(bounds.left() + 2 if direction < 0 else bounds.right() - 2), point.y())
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, modifiers, point)
    QTest.mouseMove(canvas, edge)
    assert canvas.drag_kind() == 'move' and canvas.ghost is not None
    return edge


def install_paging(canvas, calendars):
    def page(direction):
        with canvas.preserve_drag():
            canvas.set_data([day + timedelta(days=direction * len(canvas.days))
                             for day in canvas.days], [], calendars)
        canvas.update_drag_preview()
    canvas.drag_period_requested.connect(page)


@pytest.mark.parametrize('count', [1, 7], ids=['day', 'week'])
@pytest.mark.parametrize('direction', [-1, 1], ids=['previous', 'next'])
def test_held_all_day_move_pages_repeatedly_then_commits_the_original_span(surfaces, count, direction):
    make, now, calendars = surfaces
    canvas = make(count, duration=3)
    source = canvas.events[0]
    install_paging(canvas, calendars)
    requests = QSignalSpy(canvas.drag_period_requested)
    committed = QSignalSpy(canvas.move_scoped_requested)
    point = begin_move(canvas, direction)
    original = list(canvas.days)
    now[0] += canvas._drag_edges.PAGE_DWELL - .01
    canvas._drag_edges.tick()
    assert requests.count() == committed.count() == 0
    now[0] += .02
    canvas._drag_edges.tick()
    assert requests.count() == 1
    assert canvas.events == [] and canvas.drag_event() == source

    now[0] += canvas._drag_edges.PAGE_REPEAT + .01
    canvas._drag_edges.tick()
    assert requests.count() == 2
    assert canvas.days == [day + timedelta(days=direction * 2 * count) for day in original]
    assert committed.count() == 0
    expected = canvas.ghost
    assert expected.end.date() - expected.start.date() == timedelta(days=3)
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=point)
    assert committed.count() == 1
    assert committed.at(0)[:3] == [source, expected.start, expected.end]
    assert canvas.drag is canvas.ghost is None and not canvas._drag_edges.timer.isActive()


def test_page_keeps_source_lane_under_pointer_until_release(surfaces):
    make, now, calendars = surfaces
    canvas = make(lanes=5)
    height = canvas.height()
    install_paging(canvas, calendars)
    point = begin_move(canvas, 1)
    assert point.y() > 35
    now[0] += canvas._drag_edges.PAGE_DWELL + .01
    canvas._drag_edges.tick()
    assert canvas.events == []
    assert canvas.height() == height
    assert canvas.drag_event().id == 'event-4'
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=point)
    assert canvas.height() == canvas.lane_height + 8


def test_control_drag_retains_copy_modifier_and_badge_after_page(surfaces):
    make, now, calendars = surfaces
    canvas = make()
    install_paging(canvas, calendars)
    committed = QSignalSpy(canvas.move_scoped_requested)
    point = begin_move(canvas, 1, modifiers=Qt.KeyboardModifier.ControlModifier)
    canvas.set_drag_modifiers(Qt.KeyboardModifier.ControlModifier)
    assert canvas.copy_badge_rect() is not None
    now[0] += canvas._drag_edges.PAGE_DWELL + .01
    canvas._drag_edges.tick()
    assert canvas.copy_badge_rect() is not None
    # QTest.mouseMove does not carry held modifiers; the release does, just
    # like the actual copy operation's final decision in the main window.
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, point)
    assert committed.count() == 1
    assert committed.at(0)[3] & Qt.KeyboardModifier.ControlModifier


@pytest.mark.parametrize('finish', ['cancel', 'hide', 'ungrab', 'deactivate', 'replace_dates'])
def test_interrupted_all_day_drag_stops_pending_pages_and_restores_lane_height(surfaces, finish):
    make, now, calendars = surfaces
    canvas = make(lanes=4)
    install_paging(canvas, calendars)
    requests = QSignalSpy(canvas.drag_period_requested)
    cancelled = QSignalSpy(canvas.drag_cancelled)
    committed = QSignalSpy(canvas.move_requested)
    begin_move(canvas, 1)
    now[0] += canvas._drag_edges.PAGE_DWELL + .01
    canvas._drag_edges.tick()
    assert requests.count() == 1 and canvas.height() > 35
    if finish == 'cancel':
        canvas.cancel_drag()
    elif finish == 'hide':
        canvas.hide()
    elif finish == 'replace_dates':
        canvas.set_data([day + timedelta(days=7) for day in canvas.days], [], calendars)
    else:
        kind = QEvent.Type.UngrabMouse if finish == 'ungrab' else QEvent.Type.WindowDeactivate
        QApplication.sendEvent(canvas, QEvent(kind))
    now[0] += 10
    canvas._drag_edges.tick()
    assert requests.count() == cancelled.count() == 1 and committed.count() == 0
    assert canvas.drag is canvas.ghost is None
    assert not canvas._drag_edges.timer.isActive()
    assert canvas.height() == canvas.lane_height + 8


def test_draft_resize_at_horizontal_edge_keeps_current_week(surfaces):
    make, now, _calendars = surfaces
    canvas = make(duration=2)
    canvas.set_occurrence_picking({'event-0'})
    rect, source = canvas.rects()[0]
    press = QPoint(round(rect.right() - 2), round(rect.center().y()))
    edge = QPoint(canvas.width() - 2, press.y())
    requests = QSignalSpy(canvas.drag_period_requested)
    committed = QSignalSpy(canvas.move_requested)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=press)
    QTest.mouseMove(canvas, edge)
    assert canvas.drag_kind() == 'resize'
    now[0] += 10
    canvas._drag_edges.tick()
    assert requests.count() == 0 and not canvas._drag_edges.timer.isActive()
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=edge)
    assert committed.count() == 1
    assert committed.at(0)[1] == source.start
    assert committed.at(0)[2].date() == canvas.days[-1] + timedelta(days=1)


def test_all_day_date_duration_survives_dst_when_edge_paging(surfaces):
    make, now, calendars = surfaces
    canvas = make(1, duration=2, first=date(2026, 10, 25))
    install_paging(canvas, calendars)
    point = begin_move(canvas, -1)
    now[0] += canvas._drag_edges.PAGE_DWELL + .01
    canvas._drag_edges.tick()
    assert canvas.ghost.start.date() == date(2026, 10, 24)
    assert canvas.ghost.end.date() == date(2026, 10, 26)
    assert canvas.ghost.start.utcoffset() != canvas.ghost.end.utcoffset()
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=point)


@pytest.mark.parametrize('first, start, direction', [
    (date(9999, 12, 29), date(9999, 12, 29), 1),
    # Grabbing the second day of a connected bar must preserve that offset;
    # paging to 1 January would put its actual start in the previous year.
    (date(1, 1, 2), date(1, 1, 1), -1),
], ids=['end-overflows-maximum', 'start-underflows-minimum'])
@pytest.mark.parametrize('recover', [False, True], ids=['release-invalid', 'page-back'])
def test_all_day_span_outside_calendar_bounds_never_commits_a_stale_preview(surfaces, first, start, direction, recover):
    make, now, calendars = surfaces
    with patch('debacal.calendar_widgets.local_zone', return_value=timezone.utc):
        canvas = make(1, first=first)
        begin = datetime.combine(start, time(), timezone.utc)
        source = Event('boundary', 'local', 'Boundary span', begin,
                       begin + timedelta(days=2), all_day=True)
        canvas.set_data([first], [source], calendars)
        install_paging(canvas, calendars)
        committed = QSignalSpy(canvas.move_requested)
        rejected = QSignalSpy(canvas.gesture_rejected)
        point = begin_move(canvas, direction)
        assert canvas.ghost.start == source.start

        now[0] += canvas._drag_edges.PAGE_DWELL + .01
        canvas._drag_edges.tick()
        assert canvas.days == [first + timedelta(days=direction)]
        assert canvas.drag_event() == source
        assert canvas.ghost is None and rejected.count() == 1
        # Further preview updates and the eventual release must neither repeat
        # the warning nor fall back to the last representable position.
        canvas.update_drag_preview()
        assert canvas.ghost is None and rejected.count() == 1
        assert committed.count() == 0

        if recover:
            bounds = canvas._drag_edges.bounds()
            point = QPoint(round(bounds.right() - 2 if direction < 0 else bounds.left() + 2), point.y())
            QTest.mouseMove(canvas, point)
            now[0] += canvas._drag_edges.PAGE_DWELL + .01
            canvas._drag_edges.tick()
            assert canvas.days == [first]
            assert canvas.ghost.start == source.start
            assert canvas.ghost.end == source.end

        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=point)
        assert committed.count() == int(recover)
        assert rejected.count() == 1
        if recover:
            assert committed.at(0) == [source.id, source.start, source.end]
        assert canvas.drag is canvas.ghost is None
        assert not canvas._drag_edges.timer.isActive()
