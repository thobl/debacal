from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import random
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from debacal import layout
from debacal.layout import layout_events


@dataclass
class Interval:
    id: str
    start: datetime
    end: datetime


def event(key, start, end):
    midnight = datetime(2026, 11, 4, tzinfo=timezone.utc)
    return Interval(key, midnight + timedelta(hours=start), midnight + timedelta(hours=end))


class LayoutTests(unittest.TestCase):
    def test_touching_events_get_full_width(self):
        self.assertEqual([(p.left, p.width) for p in layout_events([event("a", 9, 10), event("b", 10, 11)])],
                         [(0, 1), (0, 1)])

    def test_transitive_overlap_shares_column_count_and_reuses_columns(self):
        placements = layout_events([event("a", 9, 11), event("b", 10, 12), event("c", 11, 13)])
        self.assertEqual([(p.event_id, p.left, p.width) for p in placements],
                         [("a", 0, .5), ("b", .5, .5), ("c", 0, .5)])

    def test_independent_components_get_different_widths(self):
        placements = layout_events([event("a", 9, 11), event("b", 9, 10), event("c", 12, 13)])
        self.assertEqual([p.width for p in placements], [.5, .5, 1])

    def test_three_simultaneous_events(self):
        placements = layout_events([event("a", 9, 11), event("b", 9, 12), event("c", 9, 10)])
        self.assertEqual({p.left for p in placements}, {0, 1 / 3, 2 / 3})
        self.assertTrue(all(p.width == 1 / 3 for p in placements))

    def test_output_is_input_order_independent(self):
        events = [event("a", 9, 11), event("b", 9, 12), event("c", 9, 10)]
        self.assertEqual(layout_events(events), layout_events(reversed(events)))

    def test_invalid_intervals_and_duplicate_ids(self):
        for events in [[event("a", 10, 9)], [event("a", 9, 10), event("a", 11, 12)]]:
            with self.assertRaises(ValueError):
                layout_events(events)

    def test_real_time_order_across_repeated_dst_hour(self):
        zone = ZoneInfo("Europe/Berlin")
        crossing = Interval("crossing", datetime(2026, 10, 25, 2, 45, tzinfo=zone, fold=0),
                            datetime(2026, 10, 25, 2, 15, tzinfo=zone, fold=1))
        overlapping = Interval("overlapping", datetime(2026, 10, 25, 2, 0, tzinfo=zone, fold=1),
                               datetime(2026, 10, 25, 2, 30, tzinfo=zone, fold=1))
        placements = layout_events([overlapping, crossing])
        self.assertEqual([p.event_id for p in placements], ["crossing", "overlapping"])
        self.assertTrue(all(p.width == .5 for p in placements))

    def test_visual_ranges_partition_disjoint_instants_that_share_wall_coordinates(self):
        zone = ZoneInfo('Europe/Berlin')
        first = Interval('first', datetime(2026, 10, 25, 2, 15, tzinfo=zone),
                         datetime(2026, 10, 25, 2, 45, tzinfo=zone))
        second = Interval('second', first.start.replace(fold=1), first.end.replace(fold=1))
        self.assertTrue(all(value.width == 1 for value in layout_events([first, second])))
        visual = layout_events([second, first], visual_ranges={'first': (20, 50), 'second': (20, 50)})
        self.assertEqual([(value.event_id, value.left, value.width) for value in visual],
                         [('first', 0, .5), ('second', .5, .5)])
        with self.assertRaisesRegex(ValueError, 'positive height'):
            layout_events([first], visual_ranges={'first': (20, 20)})


@pytest.mark.parametrize('ranges,expected', [
    ([(0, 2), (0, 2), (0, 2), (0, 3), (2, 4), (3, 5)],
     [.25, .25, .25, .25, .5, .5]),
    ([(0, 1)] * 4 + [(0, 4)] + [(1, 3)] * 3,
     [.2] * 5 + [.8 / 3] * 3),
    ([(0, 2), (1, 4), (2, 3.5), (3, 5)],
     [2 / 3, 1 / 3, 1 / 3, 1 / 3]),
    ([(0, 8), (1, 7), (3, 7), (3, 9), (8, 10), (9, 11)],
     [.25, .25, .25, .25, .5, .5]),
])
def test_sparse_sections_widen_without_an_unbalanced_pair(ranges, expected):
    placements = {value.event_id: value for value in layout_events(
        event(str(index), start, end) for index, (start, end) in enumerate(ranges))}
    assert [placements[str(index)].width for index in range(len(ranges))] == pytest.approx(expected)


def test_staggered_ends_release_increasing_width_without_extra_filling_rounds():
    events = [event(f'initial-{index}', 0, index + 1) for index in range(6)]
    events += [event(f'later-{index}', index + 1.1, index + 1.5) for index in range(5)]
    placements = {value.event_id: value for value in layout_events(events)}
    assert [placements[f'initial-{index}'].width for index in range(6)] == pytest.approx([1 / 6] * 6)
    assert [placements[f'later-{index}'].width for index in range(5)] == pytest.approx(
        [(index + 1) / 6 for index in range(5)])


@pytest.mark.parametrize('reverse_time', [False, True])
def test_horizontal_order_can_free_both_ends_of_a_crowded_group(reverse_time):
    ranges = [(13, 14.5), (14, 15.5), (14.75, 15.75),
              (15, 16), (15, 16), (15.75, 17.25), (16.5, 18.5)]
    if reverse_time:
        ranges = [(24 - end, 24 - start) for start, end in ranges]
    events = [event(str(index), start, end) for index, (start, end) in enumerate(ranges)]
    placements = layout_events(events)
    widths = {value.event_id: value.width for value in placements}
    assert [widths[str(index)] for index in range(7)] == pytest.approx(
        [.75, .25, .25, .25, .25, .5, .5])
    assert layout_events(reversed(events)) == placements


def test_random_interval_layouts_are_deterministic_collision_free_and_horizontally_maximal():
    rng = random.Random(51023)
    for _ in range(250):
        ranges = [(start := rng.randrange(50), start + rng.randrange(1, 30))
                  for _ in range(rng.randrange(3, 50))]
        events = [event(str(index), start / 10, end / 10) for index, (start, end) in enumerate(ranges)]
        placements = layout_events(events)
        rng.shuffle(events)
        assert layout_events(events) == placements
        lookup = {value.event_id: value for value in placements}
        concurrency = max(sum(other_start <= start < other_end for other_start, other_end in ranges)
                          for start, _end in ranges)
        for index, (start, end) in enumerate(ranges):
            placed = lookup[str(index)]
            assert placed.left >= -1e-10 and placed.width > 0
            assert placed.width >= 1 / concurrency - 1e-10
            right = placed.left + placed.width
            assert right <= 1 + 1e-10
            left_limit, right_limit = 0, 1
            for other, (other_start, other_end) in enumerate(ranges):
                if index == other or not (start < other_end and other_start < end):
                    continue
                neighbor = lookup[str(other)]
                neighbor_right = neighbor.left + neighbor.width
                assert neighbor_right <= placed.left + 1e-10 or right <= neighbor.left + 1e-10
                if neighbor_right <= placed.left + 1e-10:
                    left_limit = max(left_limit, neighbor_right)
                else:
                    right_limit = min(right_limit, neighbor.left)
            assert placed.left == pytest.approx(left_limit)
            assert right == pytest.approx(right_limit)


def test_dense_overlap_constraints_stay_linear_rather_than_enumerating_all_pairs():
    original = layout._balanced_widths
    sizes = []

    def record(following, preceding, columns, **kwargs):
        sizes.append((len(following), sum(map(len, following))))
        return original(following, preceding, columns, **kwargs)

    # A large clique plus continuing events avoids the uniform-clique shortcut.
    events = [event(str(index), 0, 2 + index / 1000) for index in range(1000)]
    events += [event('tail', 2.5, 4)]
    with patch.object(layout, '_balanced_widths', side_effect=record):
        placements = layout_events(events)
    assert len(placements) == len(events)
    assert 1 <= len(sizes) <= 4
    assert all(edges <= 4 * vertices for vertices, edges in sizes)


if __name__ == "__main__":
    unittest.main()
