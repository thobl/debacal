"""Balanced, full-width interval rectangles, independent of Qt.

Widths and offsets are fractions of the day column. Rectangles keep a constant
width throughout their duration; touching vertical endpoints do not collide.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import heapq
import math
from typing import Iterable, Mapping, Protocol


class CalendarInterval(Protocol):
    id: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Placement:
    event_id: str
    left: float
    width: float


class _ActiveLanes:
    """Ordered occupied lanes, with O(log k) insertion/removal and neighbors."""

    def __init__(self, size: int):
        self.mask = 0 if size <= 64 else None
        self.tree = [0] * (size + 1)
        self.owners = [-1] * size
        self.count = 0
        self.top_bit = 1 << (size.bit_length() - 1)

    def neighbors(self, lane: int) -> tuple[int, int]:
        if self.mask is not None:
            bit = 1 << lane
            before = self.mask & (bit - 1)
            after = self.mask & -(bit << 1)
            return (self.owners[before.bit_length() - 1] if before else -1,
                    self.owners[(after & -after).bit_length() - 1] if after else -1)
        tree = self.tree
        index, before = lane, 0
        while index:
            before += tree[index]
            index &= index - 1
        after = before + (self.owners[lane] != -1)
        return (self._owner(before) if before else -1,
                self._owner(after + 1) if after < self.count else -1)

    def _owner(self, rank: int) -> int:
        index, bit = 0, self.top_bit
        tree = self.tree
        while bit:
            following = index + bit
            if following < len(tree) and tree[following] < rank:
                index = following
                rank -= tree[following]
            bit >>= 1
        return self.owners[index]

    def set(self, lane: int, owner: int) -> None:
        if self.mask is not None:
            self.owners[lane] = owner
            if owner == -1:
                self.mask &= ~(1 << lane)
            else:
                self.mask |= 1 << lane
            return
        change = 1 if owner != -1 else -1
        self.owners[lane] = owner
        self.count += change
        index = lane + 1
        while index < len(self.tree):
            self.tree[index] += change
            index += index & -index


def _paths(widths, following):
    """Longest weighted paths ending/starting at each topologically sorted node."""
    prefix = widths.copy()
    for node, neighbors in enumerate(following):
        right = prefix[node]
        for neighbor in neighbors:
            candidate = right + widths[neighbor]
            if candidate > prefix[neighbor]:
                prefix[neighbor] = candidate
    suffix = widths.copy()
    for node in range(len(widths) - 1, -1, -1):
        longest = 0
        for neighbor in following[node]:
            if suffix[neighbor] > longest:
                longest = suffix[neighbor]
        suffix[node] += longest
    return prefix, suffix


def _next_level(widths, fixed, following, previous):
    """Find the next equal width with a bounded longest-path ratio search."""
    level = 1.0
    for _ in range(8):
        prefix = [0.0] * len(widths)
        counts = [0] * len(widths)
        peak, peak_count = 0.0, 0
        for node, neighbors in enumerate(following):
            right = prefix[node] + (widths[node] if fixed[node] else level)
            count = counts[node] + (not fixed[node])
            if right > peak or (right == peak and count > peak_count):
                peak, peak_count = right, count
            for neighbor in neighbors:
                if right > prefix[neighbor] or (right == prefix[neighbor] and count > counts[neighbor]):
                    prefix[neighbor], counts[neighbor] = right, count
        if peak <= 1 + 1e-12:
            return level
        if not peak_count:
            break
        level = max(previous, level - (peak - 1) / peak_count)
    return previous


def _balanced_widths(following, preceding, columns):
    size = len(following)
    level = 1 / columns
    widths = [level] * size
    fixed = [False] * size
    # Raise widths equally, freezing the events on full paths before sharing
    # further space. This gives halves to a sparse pair rather than letting the
    # event visited first claim most of their shared space.
    for _ in range(2):
        prefix, suffix = _paths(widths, following)
        fixed = [frozen or left + right - width >= 1 - 1e-12
                 for frozen, left, right, width in zip(fixed, prefix, suffix, widths)]
        isolated = [node for node in range(size) if not fixed[node]
                    and all(fixed[other] for other in preceding[node])
                    and all(fixed[other] for other in following[node])]
        for node in isolated:
            lower = max((prefix[other] for other in preceding[node]), default=0)
            upper = min((1 - suffix[other] for other in following[node]), default=1)
            widths[node] = max(widths[node], upper - lower)
            fixed[node] = True
        if all(fixed):
            break
        next_level = _next_level(widths, fixed, following, level)
        if next_level <= level + 1e-12:
            break
        level = next_level
        widths = [width if frozen else level for width, frozen in zip(widths, fixed)]

    # Bound the number of filling stages regardless of how many distinct width
    # limits there are. Refine residual widths safely instead of solving an
    # unbounded number of separate bottlenecks.
    if not all(fixed):
        for _ in range(2):
            prefix, suffix = _paths(widths, following)
            slack = [max(0, 1 - left - right + width)
                     for left, right, width in zip(prefix, suffix, widths)]
            free = [gap > 1e-12 for gap in slack]
            if not any(free):
                break
            before, after = _paths([int(value) for value in free], following)
            # For any path P with r free vertices, each increment is at most
            # slack(P)/r. Adding all increments cannot overfill any path. This
            # shares space with interior events as well as outer rectangles.
            widths = [width + gap / (left + right - 1) if adjustable else width
                      for width, gap, left, right, adjustable
                      in zip(widths, slack, before, after, free)]

    prefix, suffix = _paths(widths, following)
    left = [(prefix[node] - widths[node] + 1 - suffix[node]) / 2 for node in range(size)]
    right = [left[node] + widths[node] for node in range(size)]
    # Consume any remaining gaps, giving narrower events first choice. Moving
    # boundaries only outwards preserves every ordering constraint. One pass
    # suffices for maximal rectangles: later expansions cannot create new gaps.
    for node in sorted(range(size), key=lambda node: (widths[node], node)):
        left[node] = max((right[other] for other in preceding[node]), default=0)
        right[node] = min((left[other] for other in following[node]), default=1)
    return left, [end - start for start, end in zip(left, right)]


def _component_layout(component, columns):
    if columns <= 2 or len(component) == columns:
        return [Placement(identifier, column / columns, 1 / columns)
                for _start, _end, identifier, column in component]

    lanes = [[] for _ in range(columns)]
    for index, (_start, _end, _identifier, column) in enumerate(component):
        lanes[column].append(index)
    endpoints = sorted((coordinate, kind, index) for index, (start, end, _id, _column) in enumerate(component)
                       for coordinate, kind in ((start, 1), (end, 0)))
    anchor_order = sorted(range(columns), key=lambda column: (
        -max(component[index][1] - component[index][0] for index in lanes[column]), column))
    best = None
    orders = [list(range(columns))]
    if anchor_order != orders[0]:
        orders.append(anchor_order)
    # Compare chronological lane order with long spanning events at an edge.
    # Either can release more space, depending on which side of a busy section
    # the sparse events occur. Two candidates still give bounded linear work.
    for order in orders:
        nodes = [index for column in order for index in lanes[column]]
        ranks = [0] * len(component)
        lane_for = [0] * len(component)
        for lane, original in enumerate(order):
            for index in lanes[original]:
                lane_for[index] = lane
        for node, index in enumerate(nodes):
            ranks[index] = node
        following = [[] for _ in component]
        preceding = [[] for _ in component]
        active = _ActiveLanes(columns)

        def connect(first, second):
            if first != -1 and second != -1:
                following[first].append(second)
                preceding[second].append(first)

        # Only adjacent active lanes need an edge: all other simultaneously
        # overlapping pairs are ordered by paths through those neighbors.
        # Each endpoint adds at most two edges, even in a fully dense calendar.
        for _coordinate, kind, index in endpoints:
            lane, node = lane_for[index], ranks[index]
            before, after = active.neighbors(lane)
            if kind:
                connect(before, node)
                connect(node, after)
                active.set(lane, node)
            else:
                connect(before, after)
                active.set(lane, -1)
        left, widths = _balanced_widths(following, preceding, columns)
        # More width improves the score; for the same total width, equal shares
        # score above an unnecessarily narrow/wide pair (log is concave).
        score = sum(math.log(width) for width in widths)
        if best is None or score > best[0] + 1e-10:
            best = score, nodes, left, widths
    _score, nodes, left, widths = best
    positions = [None] * len(component)
    for node, index in enumerate(nodes):
        positions[index] = Placement(component[index][2], left[node], widths[node])
    return positions


def layout_events(events: Iterable[CalendarInterval], *, window_start: datetime | None = None,
                  window_end: datetime | None = None,
                  visual_ranges: Mapping[str, tuple[float, float]] | None = None) -> list[Placement]:
    """Place intervals in balanced, horizontally maximal rectangles.

    Touching endpoints do not overlap. Zero-duration events occupy fifteen
    minutes for visual placement only; their stored instants remain unchanged.
    Events must have distinct IDs and nonnegative duration. Output follows
    chronological order, with an ID tie-break for deterministic keyboard hints.

    Optional window bounds clip intervals for a day view without constructing
    full event objects. Input validation still applies to the original events.
    A wall-clock surface may supply its actual painted vertical ranges instead;
    their positive spans include minimum marker heights. Column allocation then
    prevents visible overlaps even when repeated-hour instants are disjoint.

    Sorting and ordered lane operations take O(n log n) time and O(n) memory.
    The overlap graph uses only adjacent-lane constraints (at most 4n edges),
    not every overlapping pair. Two candidate lane orders and bounded filling
    passes improve balance without an unbounded optimization loop. The final
    rectangles are maximal for their chosen order, rather than an unrestricted
    global optimum over every possible rearrangement.
    """
    values = [(event.start.timestamp(), event.end.timestamp(), event.id) for event in events]
    if len({value[2] for value in values}) != len(values):
        raise ValueError("Event IDs must be unique.")
    if any(end < start for start, end, _identifier in values):
        raise ValueError("Events must not end before they start.")
    lower = window_start.timestamp() if window_start is not None else float('-inf')
    upper = window_end.timestamp() if window_end is not None else float('inf')
    clipped = ((max(start, lower), min(end, upper), identifier) for start, end, identifier in values
               if (lower <= start < upper if start == end else start < upper and end > lower))
    if visual_ranges is not None:
        ordered = sorted((*visual_ranges[identifier], identifier) for _start, _end, identifier in clipped)
        if any(end <= start for start, end, _identifier in ordered):
            raise ValueError('Visual event ranges must have positive height.')
    else:
        ordered = sorted(clipped)
    result: list[Placement] = []
    component: list[tuple[float, float, str, int]] = []
    active: list[tuple[float, int]] = []
    available: list[int] = []
    column_count = 0

    def flush() -> None:
        result.extend(_component_layout(component, column_count))

    for start, end, identifier in ordered:
        while active and active[0][0] <= start:
            _, column = heapq.heappop(active)
            heapq.heappush(available, column)
        if not active and component:
            flush()
            component = []
            available = []
            column_count = 0
        if available:
            column = heapq.heappop(available)
        else:
            column = column_count
            column_count += 1
        visual_end = end
        if visual_end == start:
            visual_end += 15 * 60
        heapq.heappush(active, (visual_end, column))
        component.append((start, visual_end, identifier, column))
    if component:
        flush()
    return result
