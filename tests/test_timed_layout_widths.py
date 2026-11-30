"""Timed-event packing reaches painting and hit targets in day/week surfaces."""

import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from dataclasses import replace
from datetime import datetime, timedelta
from itertools import combinations
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

from debacal import calendar_widgets
from debacal.calendar_widgets import CalendarCanvas
from debacal.models import Calendar, Event


ZONE = ZoneInfo('Europe/Berlin')
FIRST = datetime(2026, 11, 2, tzinfo=ZONE)
CALENDAR = Calendar('local', 'Synthetic', '#5f8a67')


def event(identity, start_hour, end_hour):
    return Event(identity, CALENDAR.id, identity,
                 FIRST + timedelta(hours=start_hour), FIRST + timedelta(hours=end_hour))


def busy_then_sparse():
    return [event(str(index), 8, 10) for index in range(3)] + [
        event('bridge', 8, 11), event('later-a', 10, 12), event('later-b', 11, 13)]


@pytest.fixture
def canvases():
    app = QApplication.instance() or QApplication([])
    widgets, errors = [], []
    with patch.object(calendar_widgets, 'local_zone', return_value=ZONE), \
            patch('sys.excepthook', side_effect=lambda _type, error, _tb: errors.append(error)):
        def create(events, days=None):
            widget = CalendarCanvas()
            widgets.append(widget)
            widget.fixed_all_day = True
            widget.resize(1250, 1600)
            widget.set_data(days or [FIRST.date()], events, [CALENDAR])
            widget.show()
            app.processEvents()
            return widget

        yield create
        for widget in reversed(widgets):
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        assert not errors


def assert_separate_and_hittable(widget):
    rectangles = widget.rects()
    assert all(rect.width() > 0 and rect.height() > 0 for rect, _event in rectangles)
    for (first, _), (second, _) in combinations(rectangles, 2):
        assert not first.intersects(second)
    for rect, item in rectangles:
        assert widget.hit(rect.center())[1].id == item.id
    assert not widget.grab().isNull()


@pytest.mark.parametrize('day_count', [1, 7], ids=['day', 'week'])
def test_sparse_pair_uses_balanced_halves_after_four_event_overlap(canvases, day_count):
    events = busy_then_sparse()
    days = [(FIRST + timedelta(days=index)).date() for index in range(day_count)]
    widget = canvases(events, days)
    column_width = (widget.width() - widget.gutter) / day_count
    rectangles = {item.id: rect for rect, item in widget.rects()}
    for identity in ('later-a', 'later-b'):
        assert rectangles[identity].width() == pytest.approx(column_width / 2 - 6)
    assert sorted(rectangles[identity].left() for identity in ('later-a', 'later-b')) == pytest.approx(
        [widget.gutter + 3, widget.gutter + column_width / 2 + 3])
    assert_separate_and_hittable(widget)


@pytest.mark.parametrize('day_count', [1, 7], ids=['day', 'week'])
def test_dense_middle_does_not_pin_first_event_to_a_quarter(canvases, day_count):
    ranges = [(13, 14.5), (14, 15.5), (14.75, 15.75),
              (15, 16), (15, 16), (15.75, 17.25), (16.5, 18.5)]
    events = [event(str(index), start, end) for index, (start, end) in enumerate(ranges)]
    days = [(FIRST + timedelta(days=index)).date() for index in range(day_count)]
    widget = canvases(events, days)
    column_width = (widget.width() - widget.gutter) / day_count
    rectangles = {item.id: rect for rect, item in widget.rects()}
    expected = [.75, .25, .25, .25, .25, .5, .5]
    assert [rectangles[str(index)].width() for index in range(7)] == pytest.approx(
        [column_width * share - 6 for share in expected])
    assert_separate_and_hittable(widget)


def test_short_events_use_their_painted_height_for_collisions(canvases):
    # Their stored intervals do not overlap, but the minimum-size boxes do.
    events = [event('point', 9, 9), event('short', 9 + 5 / 60, 9 + 10 / 60),
              event('separate', 9.5, 9.75)]
    widget = canvases(events)
    rectangles = {item.id: rect for rect, item in widget.rects()}
    full = widget.width() - widget.gutter
    assert rectangles['point'].width() == pytest.approx(full / 2 - 6)
    assert rectangles['short'].width() == pytest.approx(full / 2 - 6)
    assert rectangles['separate'].width() == pytest.approx(full - 6)
    assert events[0].start == events[0].end
    assert_separate_and_hittable(widget)


def test_repeated_daylight_saving_hour_shares_width_even_for_disjoint_instants(canvases):
    first = datetime(2026, 10, 25, 2, 15, tzinfo=ZONE)
    end = first.replace(minute=45)
    events = [Event('summer', CALENDAR.id, 'Summer time', first, end),
              Event('winter', CALENDAR.id, 'Winter time', first.replace(fold=1), end.replace(fold=1))]
    assert events[0].end.timestamp() < events[1].start.timestamp()
    widget = canvases(events, [first.date()])
    rectangles = [rect for rect, _event in widget.rects()]
    assert rectangles[0].top() == rectangles[1].top()
    assert rectangles[0].width() == pytest.approx(rectangles[1].width())
    assert rectangles[0].width() == pytest.approx((widget.width() - widget.gutter) / 2 - 6)
    assert_separate_and_hittable(widget)


def test_overnight_event_is_repacked_independently_for_each_visible_day(canvases):
    overnight = event('overnight', 23, 25)
    short = event('late', 23.5, 23.75)
    before = overnight.to_dict()
    widget = canvases([overnight, short], [FIRST.date(), (FIRST + timedelta(days=1)).date()])
    column_width = (widget.width() - widget.gutter) / 2
    pieces = [rect for rect, item in widget.rects() if item.id == overnight.id]
    assert len(pieces) == 2
    assert pieces[0].width() == pytest.approx(column_width / 2 - 6)
    assert pieces[1].width() == pytest.approx(column_width - 6)
    assert pieces[1].left() == pytest.approx(widget.gutter + column_width + 3)
    assert overnight.to_dict() == before
    assert_separate_and_hittable(widget)


def test_preview_and_saved_events_use_the_same_balanced_packing(canvases):
    events = busy_then_sparse()
    widget = canvases(events)
    saved = {item.id: rect.getRect() for rect, item in widget.rects()}
    widget.set_preview([replace(item, id='preview-' + item.id) for item in reversed(events)])
    preview = {item.id.removeprefix('preview-'): rect.getRect()
               for rect, item in widget.rects(widget.preview_events)}
    assert preview == saved
    assert not widget.grab().isNull()


def test_short_event_can_expand_across_two_old_column_slots(canvases):
    events = [event('short', 8, 10), event('long', 9, 12),
              event('middle', 10, 11.5), event('last', 11, 13)]
    widget = canvases(events)
    rectangles = {item.id: rect for rect, item in widget.rects()}
    column_width = widget.width() - widget.gutter
    assert rectangles['short'].width() == pytest.approx(2 * column_width / 3 - 6)
    assert rectangles['long'].width() == pytest.approx(column_width / 3 - 6)
    assert_separate_and_hittable(widget)
