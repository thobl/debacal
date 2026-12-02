"""Paging an event move keeps one draft and commits only on release."""

import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QCursor, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from debacal.event_dialog import EventDialog
from debacal.models import Event
from debacal.occurrence_picker import CalendarOccurrencePicker
from debacal.store import Store
from debacal.ui import MainWindow


ZONE = ZoneInfo('Europe/Berlin')
START = datetime(2026, 11, 4, 9, 17, 31, 123456, tzinfo=ZONE)
CTRL = Qt.KeyboardModifier.ControlModifier
NONE = Qt.KeyboardModifier.NoModifier


@pytest.fixture
def workspace():
    app = QApplication.instance() or QApplication([])
    errors = []
    with Store(':memory:') as store, \
            patch('debacal.ui.local_zone', return_value=ZONE), \
            patch('debacal.calendar_widgets.local_zone', return_value=ZONE), \
            patch('debacal.placement.local_zone', return_value=ZONE), \
            patch('debacal.event_dialog.local_zone', return_value=ZONE), \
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

        yield app, window, store, insert
        for surface in (window.canvas, window.all_day_canvas):
            surface.cancel_drag()
            QTest.mouseRelease(surface, Qt.MouseButton.LeftButton, NONE, QPoint(3, 3))
        window.close()
        window.executor.shutdown(wait=True)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        assert not errors


def sample(identity='event', start=START, **options):
    return Event(identity, 'local', identity, start, start + timedelta(hours=1), **options)


def move_pointer(canvas, point, modifiers=NONE):
    QCoreApplication.sendEvent(canvas, QMouseEvent(
        QEvent.Type.MouseMove, QPointF(point), QPointF(canvas.mapToGlobal(point)),
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, modifiers))


def begin_move(window, identity, modifiers=NONE, *, all_day=False):
    canvas = window.all_day_canvas if all_day else window.canvas
    rect = next(rect for rect, event in canvas.rects() if event.id == identity)
    begin = QPoint(round(rect.center().x()), round(rect.top() + min(8, rect.height() / 3)))
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, modifiers, begin)
    finish = begin + QPoint(8, 0)
    move_pointer(canvas, finish, modifiers)
    assert canvas.drag_kind() == 'move' and canvas.ghost
    return finish


@pytest.mark.parametrize('view,period', [('day', 1), ('week', 7)])
@pytest.mark.parametrize('direction', [-1, 1])
def test_paging_keeps_source_selection_preview_and_exact_times_until_one_drop(workspace, view, period, direction):
    app, window, store, insert = workspace
    original = sample()
    insert(original)
    window.set_view(view)
    window.select_event(original.id)
    point = begin_move(window, original.id)
    canvas = window.canvas
    before = len(store.history())
    selected = window.selection.refs
    axis = canvas.start_hour, canvas.end_hour, canvas.hour_height

    canvas.drag_period_requested.emit(direction)
    app.processEvents()

    shift = timedelta(days=direction * period)
    assert window.canvas is canvas and window.anchor == START.date() + shift
    assert window.selection.refs == selected and window.selected_id == original.id
    assert canvas.drag[1] == original
    assert (canvas.start_hour, canvas.end_hour, canvas.hour_height) == axis
    assert store.list_events() == [original] and len(store.history()) == before
    assert canvas.preview_events and canvas.preview_events[0].start == original.start + shift

    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, NONE, point)
    app.processEvents()
    assert store.get_event(original.id).start == original.start + shift
    assert store.get_event(original.id).end == original.end + shift
    assert len(store.history()) == before + 1
    window.undo()
    assert store.list_events() == [original]


@pytest.mark.parametrize('view,period', [('day', 1), ('week', 7)])
def test_ctrl_drag_copies_complete_selection_across_more_than_one_page(workspace, view, period):
    app, window, store, insert = workspace
    first, second = sample('first'), sample('second', START.replace(hour=13))
    insert(first, second)
    window.set_view(view)
    window.select_event(first.id)
    window.select_event(second.id, additive=True)
    point = begin_move(window, first.id, CTRL)
    before = len(store.history())
    for direction in (1, 1, -1):
        window.canvas.drag_period_requested.emit(direction)
        app.processEvents()
        assert window.selection.ids == {first.id, second.id}
        assert {event.id for event in store.list_events()} == {first.id, second.id}
        assert len(store.history()) == before
    QTest.mouseRelease(window.canvas, Qt.MouseButton.LeftButton, CTRL, point)
    app.processEvents()
    events = store.list_events()
    originals = {event.id: event for event in events if event.id in {first.id, second.id}}
    copies = [event for event in events if event.id not in originals]
    assert originals == {first.id: first, second.id: second}
    assert sorted(event.start for event in copies) == [first.start + timedelta(days=period),
                                                     second.start + timedelta(days=period)]
    assert len(store.history()) == before + 1
    window.undo()
    assert {event.id: event for event in store.list_events()} == originals


@pytest.mark.parametrize('scope', ['group', 'future'])
@pytest.mark.parametrize('all_day', [False, True])
def test_series_scope_survives_drag_paging_and_moves_in_one_undo_action(workspace, scope, all_day):
    app, window, store, insert = workspace
    start = START.replace(hour=0, minute=0, second=0, microsecond=0) if all_day else START.replace(microsecond=0)
    master = Event('series', 'local', 'Series', start,
                   start + (timedelta(days=3) if all_day else timedelta(hours=1)),
                   all_day=all_day, recurrence_rule='FREQ=WEEKLY;COUNT=4')
    insert(master)
    source = store.query_occurrences(start + timedelta(days=7), start + timedelta(days=8))[0]
    window.go_date(source.start.date())
    window.set_view('week')
    window.select_event(source.id)
    window.set_selection_mode(scope)
    before_values = store.query_occurrences(start - timedelta(days=1), start + timedelta(days=50))
    before = len(store.history())
    canvas = window.all_day_canvas if all_day else window.canvas
    point = begin_move(window, source.id, all_day=all_day)
    global_point = canvas.mapToGlobal(point)
    canvas.drag_period_requested.emit(1)
    app.processEvents()
    assert window.selection.scope == scope and window.selection.primary.id == source.id
    assert len(store.history()) == before
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, NONE, canvas.mapFromGlobal(global_point))
    app.processEvents()
    expected = [event.start + timedelta(days=7) if scope == 'group' or event.start >= source.start
                else event.start for event in before_values]
    values = store.query_occurrences(start - timedelta(days=1), start + timedelta(days=60))
    assert [event.start for event in values] == expected
    assert len(store.history()) == before + 1
    window.undo()
    assert store.list_events() == [master]


def test_paging_preserves_search_selection_and_escape_cancels_without_writing(workspace):
    app, window, store, insert = workspace
    original = sample()
    insert(original)
    window.select_event(original.id)
    window._search_selection_active = True
    window._search_row_ids = {original.id}
    begin_move(window, original.id, CTRL)
    before = len(store.history())
    window.canvas.drag_period_requested.emit(1)
    app.processEvents()
    assert window._search_selection_active and window._search_row_ids == {original.id}
    QTest.keyClick(window.canvas, Qt.Key.Key_Escape)
    assert window.canvas.drag is None and not window.canvas.preview_events
    assert window.selection.ids == {original.id}
    assert store.list_events() == [original] and len(store.history()) == before


def test_page_change_with_more_all_day_rows_preserves_pointer_clock(workspace):
    app, window, store, insert = workspace
    original = sample()
    other_day = (START + timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
    all_day = [Event(f'all-day-{index}', 'local', 'All day', other_day,
                     other_day + timedelta(days=1), all_day=True) for index in range(5)]
    insert(original, *all_day)
    window.set_view('week')
    point = begin_move(window, original.id)
    global_point = window.canvas.mapToGlobal(point)
    old_height = window.all_day_scroll.height()
    window.canvas.drag_period_requested.emit(1)
    app.processEvents()
    assert window.all_day_scroll.height() > old_height
    assert window.canvas.preview_events[0].start == original.start + timedelta(days=7)
    QTest.mouseRelease(window.canvas, Qt.MouseButton.LeftButton, NONE,
                       window.canvas.mapFromGlobal(global_point))
    app.processEvents()
    assert store.get_event(original.id).start == original.start + timedelta(days=7)


@pytest.mark.parametrize('view,anchor,direction', [
    ('day', date.min, -1), ('day', date(9999, 12, 30), 1),
    ('week', date.min, -1), ('week', date(9999, 12, 20), 1),
])
@pytest.mark.parametrize('all_day', [False, True])
def test_calendar_limits_refuse_paging_without_changing_the_gesture(workspace, view, anchor, direction, all_day):
    _, window, _, insert = workspace
    start = START.replace(hour=0, minute=0, second=0, microsecond=0) if all_day else START
    original = Event('event', 'local', 'Event', start,
                     start + (timedelta(days=1) if all_day else timedelta(hours=1)), all_day=all_day)
    insert(original)
    window.set_view(view)
    canvas = window.all_day_canvas if all_day else window.canvas
    begin_move(window, original.id, all_day=all_day)
    gesture = canvas.drag
    old_anchor, old_selected = window.anchor, window.selected_day
    window.anchor = window.selected_day = anchor
    try:
        with patch.object(window, 'refresh') as refresh:
            assert window.navigate_drag_period(direction, canvas) is False
        assert window.anchor == anchor and window.selected_day == anchor
        assert canvas.drag is gesture
        refresh.assert_not_called()
    finally:
        window.anchor, window.selected_day = old_anchor, old_selected
        canvas.cancel_drag()


def test_create_and_resize_gestures_do_not_page_horizontally(workspace):
    _, window, _, insert = workspace
    original = sample()
    insert(original)
    canvas = window.canvas
    anchor = window.anchor
    rect = next(rect for rect, event in canvas.rects() if event.id == original.id)
    bottom = QPoint(round(rect.center().x()), round(rect.bottom() - 2))
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, NONE, bottom)
    assert canvas.drag[0] == 'resize'
    assert window.navigate_drag_period(1) is False and window.anchor == anchor
    canvas.cancel_drag()
    empty = bottom + QPoint(round((canvas.width() - canvas.gutter) / len(canvas.days)), 0)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, NONE, empty)
    assert canvas.drag[0] == 'create'
    assert window.navigate_drag_period(-1) is False and window.anchor == anchor
    canvas.cancel_drag()


@pytest.mark.parametrize('all_day', [False, True])
@pytest.mark.parametrize('cancel', [False, True])
def test_unsaved_occurrence_can_leave_its_source_page_without_touching_store(workspace, cancel, all_day):
    app, window, store, _insert = workspace
    start = START.replace(hour=0 if all_day else 9, minute=0 if all_day else 17, second=0, microsecond=0)
    end = start + (timedelta(days=3) if all_day else timedelta(hours=1))
    dialog = EventDialog(store.list_calendars(), start, end, parent=window)
    dialog.all_day.setChecked(all_day)
    dialog.title.setText('Unsaved draft')
    picker = CalendarOccurrencePicker(window, dialog)
    window.occurrence_picker = picker
    dialog.draft_changed.connect(picker.changed)
    try:
        window._surface_data_key = None
        window.refresh(presentation_only=True)
        source = next(iter(picker.events.values()))
        canvas = window.all_day_canvas if all_day else window.canvas
        point = begin_move(window, source.id, all_day=all_day)
        global_point = canvas.mapToGlobal(point)
        canvas.drag_period_requested.emit(1)
        app.processEvents()
        assert source.id not in picker.events
        assert picker.event_by_id(source.id) == source
        assert picker.preview[0].start == start + timedelta(days=7)
        if cancel:
            with patch.object(window, 'finish_occurrence_picking') as finish:
                QTest.keyClick(canvas, Qt.Key.Key_Escape)
                finish.assert_not_called()
                QTest.keyClick(canvas, Qt.Key.Key_Escape)
                finish.assert_called_once()
            assert dialog.value(dialog.start) == start
        else:
            QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, NONE, canvas.mapFromGlobal(global_point))
            app.processEvents()
            assert dialog.value(dialog.start) == start + timedelta(days=7)
            assert dialog.value(dialog.end) == end + timedelta(days=7)
        assert picker._drag_event is None
        assert not store.list_events() and not store.history()
    finally:
        dialog.draft_changed.disconnect(picker.changed)
        window.occurrence_picker = None
        for surface in window.day_surfaces:
            surface.set_occurrence_picking(None)
        dialog.close()
        dialog.deleteLater()
        picker.deleteLater()


@pytest.mark.parametrize('view,period', [('day', 1), ('week', 7)])
@pytest.mark.parametrize('direction', [-1, 1])
@pytest.mark.parametrize('copy', [False, True])
def test_multi_day_all_day_moves_and_copies_page_without_committing_until_drop(
        workspace, view, period, direction, copy):
    app, window, store, insert = workspace
    start = START.replace(hour=0, minute=0, second=0, microsecond=0)
    original = Event('trip', 'local', 'Trip', start, start + timedelta(days=3), all_day=True)
    insert(original)
    window.set_view(view)
    window.select_event(original.id)
    canvas = window.all_day_canvas
    modifiers = CTRL if copy else NONE
    point = begin_move(window, original.id, modifiers, all_day=True)
    global_point = canvas.mapToGlobal(point)
    before, selected = len(store.history()), window.selection.refs
    for step in (direction, direction, -direction):
        canvas.drag_period_requested.emit(step)
        app.processEvents()
        assert canvas.drag_event() == original
        assert window.selection.refs == selected
        assert store.list_events() == [original] and len(store.history()) == before
    shift = timedelta(days=period * direction)
    preview = next(event for event in canvas.preview_events if event.title == original.title)
    assert preview.start == original.start + shift and preview.end == original.end + shift
    assert preview.start.hour == preview.end.hour == 0
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, modifiers, canvas.mapFromGlobal(global_point))
    app.processEvents()
    events = store.list_events()
    if copy:
        assert store.get_event(original.id) == original and len(events) == 2
        moved = next(event for event in events if event.id != original.id)
    else:
        assert len(events) == 1
        moved = events[0]
    assert moved.start == original.start + shift and moved.end == original.end + shift
    assert moved.all_day and (moved.end.date() - moved.start.date()).days == 3
    assert len(store.history()) == before + 1
    window.undo()
    assert store.list_events() == [original]


@pytest.mark.parametrize('all_day', [False, True])
@pytest.mark.parametrize('direction,key', [(-1, Qt.Key.Key_PageUp), (1, Qt.Key.Key_PageDown)])
def test_period_shortcuts_keep_an_active_move_and_its_selection(workspace, all_day, direction, key):
    app, window, store, insert = workspace
    start = START.replace(hour=0, minute=0, second=0, microsecond=0) if all_day else START
    original = Event('source', 'local', 'Source', start,
                     start + (timedelta(days=1) if all_day else timedelta(hours=1)), all_day=all_day)
    insert(original)
    window.select_event(original.id)
    canvas = window.all_day_canvas if all_day else window.canvas
    begin_move(window, original.id, all_day=all_day)
    old_anchor, selected = window.anchor, window.selection.refs
    QTest.keyClick(canvas, key)
    app.processEvents()
    assert window.anchor == old_anchor + timedelta(days=7 * direction)
    assert canvas.drag_kind() == 'move' and canvas.drag_event() == original
    assert window.selection.refs == selected and store.list_events() == [original]
    QTest.keyClick(canvas, Qt.Key.Key_Escape)
    assert canvas.drag_kind() is None and not canvas.preview_events


@pytest.mark.parametrize('view,period', [('day', 1), ('week', 7)])
@pytest.mark.parametrize('direction', [-1, 1])
def test_one_day_all_day_event_retains_midnight_and_one_date_across_dst(workspace, view, period, direction):
    app, window, store, insert = workspace
    start = datetime(2026, 10, 25 if direction == 1 else 26, tzinfo=ZONE)
    original = Event('date-only', 'local', 'Date only', start, start + timedelta(days=1), all_day=True)
    insert(original)
    window.go_date(start.date())
    window.set_view(view)
    window.select_event(original.id)
    canvas = window.all_day_canvas
    point = begin_move(window, original.id, all_day=True)
    global_point = canvas.mapToGlobal(point)
    canvas.drag_period_requested.emit(direction)
    app.processEvents()
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, NONE, canvas.mapFromGlobal(global_point))
    app.processEvents()
    moved = store.get_event(original.id)
    assert moved.start == start + timedelta(days=period * direction)
    assert moved.end.date() == moved.start.date() + timedelta(days=1)
    assert moved.start.time() == moved.end.time() == datetime.min.time()
    assert window.selection.primary.id == original.id and window.selected_day == moved.start.date()
