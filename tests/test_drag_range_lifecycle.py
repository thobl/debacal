"""Temporary drag hours end before modal editing or deferred persistence."""
import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QCursor, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from debacal.event_dialog import EventDialog
from debacal.models import Event
from debacal.occurrence_picker import CalendarOccurrencePicker
from debacal.store import Store
from debacal.ui import MainWindow


ZONE = ZoneInfo('Europe/Berlin')
START = datetime(2026, 11, 4, 9, tzinfo=ZONE)
NONE = Qt.KeyboardModifier.NoModifier


@pytest.fixture
def workspace():
    app = QApplication.instance() or QApplication([])
    errors, clock = [], [0.0]
    with Store(':memory:') as store, \
            patch('debacal.ui.local_zone', return_value=ZONE), \
            patch('debacal.calendar_widgets.local_zone', return_value=ZONE), \
            patch('debacal.placement.local_zone', return_value=ZONE), \
            patch('debacal.event_dialog.local_zone', return_value=ZONE), \
            patch('debacal.drag_edges.monotonic', side_effect=lambda: clock[0]), \
            patch('sys.excepthook', side_effect=lambda _kind, error, _trace: errors.append(error)):
        window = MainWindow(store, enable_sync=False)
        window.resize(1500, 1050)
        window.go_date(START.date())
        window.show()
        window.activateWindow()
        window.canvas.setFocus()
        QCursor.setPos(window.mapToGlobal(QPoint(3, 3)))
        app.processEvents()

        def insert(*events):
            store.apply('Synthetic events', events)
            window.refresh()
            app.processEvents()

        yield app, window, store, insert, clock
        for surface in (window.canvas, window.all_day_canvas):
            surface.cancel_drag()
            QTest.mouseRelease(surface, Qt.MouseButton.LeftButton, NONE, QPoint(3, 3))
        window.close()
        window.executor.shutdown(wait=True)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        assert not errors


def sample(identity='event', *, hour=9, minute=0):
    start = START.replace(hour=hour, minute=minute)
    return Event(identity, 'local', identity, start, start + timedelta(hours=1))


def axis(window):
    canvas = window.canvas
    return canvas.start_hour, canvas.end_hour, canvas.hour_height


def assert_fitted(window):
    canvas, area = window.canvas, window.scroll
    assert area.verticalScrollBar().maximum() == 0
    assert area.verticalScrollBar().value() == 0
    assert canvas.minimumHeight() <= area.viewport().height()
    assert canvas.time_top + (canvas.end_hour - canvas.start_hour) * canvas.hour_height <= area.viewport().height()


def point(canvas, hour):
    day = canvas.days.index(START.date())
    width = (canvas.width() - canvas.gutter) / len(canvas.days)
    return QPoint(round(canvas.gutter + (day + .5) * width),
                  round(canvas.time_top + (hour - canvas.start_hour) * canvas.hour_height))


def move_pointer(canvas, position):
    QCoreApplication.sendEvent(canvas, QMouseEvent(
        QEvent.Type.MouseMove, QPointF(position), QPointF(canvas.mapToGlobal(position)),
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, NONE))


def extend_drag(window, clock, direction=1, *, hour=9, move=None):
    canvas = window.canvas
    if move is None:
        origin = point(canvas, hour)
    else:
        rect = next(rect for rect, event in canvas.rects() if event.id == move)
        origin = QPoint(round(rect.center().x()), round(rect.top() + min(8, rect.height() / 3)))
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, NONE, origin)
    bounds = canvas._drag_edges.bounds()
    target = QPoint(origin.x(), round(bounds.top() + 1 if direction < 0 else bounds.bottom() + 12))
    move_pointer(canvas, target)
    global_pointer = canvas._drag_global.toPoint()
    for _ in range(3):
        clock[0] += 1
        canvas._drag_edges.tick()
        QApplication.processEvents()
    assert canvas.ghost
    assert_fitted(window)
    return global_pointer


@pytest.mark.parametrize('view', ['day', 'week'])
@pytest.mark.parametrize('direction', [-1, 1], ids=['earlier', 'later'])
def test_rejected_creation_has_normal_hours_before_editor_opens_and_after_it_closes(workspace, view, direction):
    app, window, store, insert, clock = workspace
    source = sample('Existing early event', hour=6, minute=30)
    insert(source)
    window.set_view(view)
    app.processEvents()
    normal = axis(window)
    assert normal[:2] == (6, 18)
    global_pointer = extend_drag(window, clock, direction)
    assert axis(window) != normal
    canvas = window.canvas
    expected = canvas.gesture_range('create', None, canvas.ghost)

    def reject(dialog):
        # This runs inside create_requested, before a modal nested event loop
        # can process a delayed resize and change the visible time scale.
        assert canvas.drag is canvas.ghost is None
        assert axis(window) == normal
        assert_fitted(window)
        assert (dialog.value(dialog.start), dialog.value(dialog.end)) == expected
        return QDialog.DialogCode.Rejected

    with patch.object(window, 'exec_event_dialog', side_effect=reject) as editor:
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, NONE, canvas.mapFromGlobal(global_pointer))
        editor.assert_called_once()
    assert store.list_events() == [source]
    for _ in range(3):
        app.processEvents()
        assert axis(window) == normal
        assert_fitted(window)
    window.refresh()
    app.processEvents()
    assert axis(window) == normal
    assert_fitted(window)


@pytest.mark.parametrize('view', ['day', 'week'])
def test_escape_clears_the_workspace_move_preview_before_restoring_real_event_hours(workspace, view):
    app, window, store, insert, clock = workspace
    source, early = sample(), sample('Early', hour=6, minute=30)
    insert(source, early)
    window.set_view(view)
    app.processEvents()
    normal, history = axis(window), len(store.history())
    extend_drag(window, clock, move=source.id)
    assert window.canvas.end_hour > normal[1]
    assert window.canvas.preview_events and window._drag_preview_events
    QTest.keyClick(window.canvas, Qt.Key.Key_Escape)
    assert window.canvas.drag is window.canvas.ghost is None
    assert not window.canvas.preview_events and not window._drag_preview_events
    assert axis(window) == normal
    assert_fitted(window)
    for _ in range(3):
        app.processEvents()
        assert axis(window) == normal
        assert_fitted(window)
    assert {event.id: event for event in store.list_events()} == {source.id: source, early.id: early}
    assert len(store.history()) == history


def test_deferred_move_failure_cannot_leave_its_unsaved_hours_visible(workspace):
    app, window, store, insert, clock = workspace
    source = sample()
    insert(source)
    normal, history = axis(window), len(store.history())
    global_pointer = extend_drag(window, clock, move=source.id)
    assert window.canvas.end_hour > normal[1]
    failures = []

    def enqueue(_operation, on_success=None, on_error=None, **_options):
        failures.append(on_error)
        return False

    with patch.object(window.database_commands, 'write', side_effect=enqueue):
        QTest.mouseRelease(window.canvas, Qt.MouseButton.LeftButton, NONE,
                           window.canvas.mapFromGlobal(global_pointer))
    assert len(failures) == 1
    assert axis(window) == normal
    assert not window.canvas.preview_events
    assert_fitted(window)
    failures[0](ValueError('Synthetic persistence failure'))
    app.processEvents()
    assert axis(window) == normal
    assert_fitted(window)
    assert store.list_events() == [source] and len(store.history()) == history


def test_accepted_unsaved_occurrence_fits_its_draft_hours_without_writing_the_calendar(workspace):
    app, window, store, _insert, clock = workspace
    dialog = EventDialog(store.list_calendars(), START, START + timedelta(hours=1), parent=window)
    dialog.title.setText('Unsaved draft')
    picker = CalendarOccurrencePicker(window, dialog)
    window.occurrence_picker = picker
    dialog.draft_changed.connect(picker.changed)
    try:
        window._surface_data_key = None
        window.refresh(presentation_only=True)
        global_pointer = extend_drag(window, clock, hour=14)
        canvas = window.canvas
        expected = canvas.gesture_range('create', None, canvas.ghost)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, NONE, canvas.mapFromGlobal(global_pointer))
        app.processEvents()
        assert canvas.drag is canvas.ghost is None
        drafts = list(picker.events.values())
        assert any((event.start, event.end) == expected for event in drafts)
        assert canvas.end_hour == expected[1].hour
        assert_fitted(window)
        window.refresh(presentation_only=True)
        app.processEvents()
        assert canvas.end_hour == expected[1].hour
        assert_fitted(window)
        assert not store.list_events() and not store.history()
    finally:
        dialog.draft_changed.disconnect(picker.changed)
        window.occurrence_picker = None
        for surface in window.day_surfaces:
            surface.set_occurrence_picking(None)
        dialog.close()
        dialog.deleteLater()
