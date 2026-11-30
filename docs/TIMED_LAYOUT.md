# Timed-event layout

Day and week views pack the actual painted rectangles, including their minimum
heights. This also separates events in the repeated daylight-saving hour even
when their real instants do not overlap. Each day is packed independently;
stored event times and durations are unchanged.

The layout aims for wide, balanced rectangles with a fixed horizontal position
throughout each event. A busy period should not force all later events in the
same connected group to remain equally narrow.

## Constraints and widths

1. A sweep assigns the minimum number of reusable lanes in each connected
   overlap group. A pair of events touching at an endpoint can reuse a lane.
2. Keep the original lane order and the alternative placing long events at an
   edge. Add two colorings anchored at the first maximum-concurrency clique:
   order its events by start ascending or end descending, then color earlier
   events backward and later events forward independently. The full clique
   seeds all lanes in both sweeps; maximum concurrency guarantees that a lane
   is free whenever another event needs one. This can change which earlier and
   later events share a lane, releasing space that a whole-lane permutation
   could not recover. Duplicate candidates are discarded.
3. Sweep the vertical endpoints again, maintaining the occupied lanes in order.
   Add a left-to-right constraint between adjacent occupied lanes when an event
   starts or ends. Every overlapping pair is ordered by a path of these edges.
   There are at most four edges per event, even if every event overlaps.
4. Start with equal widths. Increase all unconstrained widths equally until a
   longest path fills the column; freeze events on full paths. Independent
   remaining events can occupy their entire available gap immediately.
5. Limit uniform filling to two stages and each stage's ratio search to eight
   passes. If further bottlenecks remain, perform two feasible local refinement
   passes. This bounds the work independently of the number of distinct width
   limits. It also shares space with interior events of a sparse chain.
6. Center each event between its earliest and latest feasible positions. Expand
   the remaining borders outward, processing narrower events first. This leaves
   no rectangle that could individually become wider without moving another
   rectangle. Later outward expansions cannot create fresh space for an event
   already processed.
7. Choose the candidate with the larger sum of logarithms of event widths.
   Increasing usable width improves this score. At a fixed total width, equal
   shares score better than an unnecessarily narrow/wide pair. Before filling
   an additional candidate, bound its best possible score using its constraint
   paths. Skip it if even that bound cannot improve the best completed layout.
   Both previous candidates remain available, preserving their aggregate width
   score when a new coloring is less suitable.

For example, a four-event overlap followed by a connected, less crowded pair
can now give that pair two half-width rectangles. If an event is constrained
to one fifth of the column by an earlier five-event overlap, three later
events alongside it can each use one third of the remaining four fifths.

A dense middle section can also require different lane reuse before and after
the peak. For 13:00–14:30, 14:00–15:30, 14:45–15:45, two events at
15:00–16:00, 15:45–17:15 and 16:30–18:30, the first event can use three quarters
of the column while the last two retain balanced halves.

## Safety and bounds

For a fixed lane order, rectangles fit exactly when the width sum along every
constraint path is at most one. Forward and reverse longest-path passes find
these sums without enumerating paths or overlapping pairs.

In a residual refinement, let `S(v)` be the largest current width sum along any
path through event `v`, and `R(v)` the largest number of adjustable events along
such a path. Increase its width by `(1 - S(v)) / R(v)`. On any particular path
with `r` adjustable events, every increase is at most that path's spare width
divided by `r`. Their sum therefore cannot overfill the path.

Earliest and latest positions both satisfy the ordering constraints, as does
their average. Final outward expansion preserves them. Rectangles are maximal
for the chosen order. The four-candidate search and bounded filling are a balanced
heuristic, not a global optimum over all possible horizontal rearrangements.

All event widths remain at least `1/K`, where `K` is the group's maximum
concurrency. If the longest unweighted path through an event has `d` vertices,
its width is therefore at most `1 - (d - 1)/K`. Summing the logarithms of these
individual bounds gives an optimistic candidate score for safe pruning.

Sorting and ordered lane operations take **O(n log n) time**. Each graph traversal
and filling pass takes **O(n) time**, and the number of passes is bounded. There are
at most four candidates; the two additional colorings each use two heap-based
interval sweeps and a sort, also **O(n log n)**. Memory is
**O(n)**. Up to 64 lanes use a fixed-size bit mask for neighboring occupied
lanes; larger groups use a Fenwick tree with logarithmic operations. Uniform
one/two-lane groups and complete cliques skip the graph calculation.

## Verification

Unit tests cover balanced sparse tails, shared residual widths, long spanning
events, staggered endings, deterministic ordering, randomized collision and
maximal-width checks, bidirectional coloring around a crowded middle, and the
linear bound on graph size. GUI tests check the
same rectangles reach day/week painting, hit targets and previews, including
minimum-height markers, overnight clipping and repeated daylight-saving hours.

Run the standalone local benchmark with:

```sh
.venv/bin/python scripts/benchmark_overlap_layout.py --baseline-ref v0.1.11 --output design/overlap-layout/ordering-benchmark.json
```

It compares fresh, uncached layout calls on identical synthetic inputs and
records mean, p95 and maximum times. Large synthetic cases stress the layout
algorithm independently of queries and painting. See the
[ordering benchmark report](../design/overlap-layout/ordering-benchmark.md) and
the before/after examples in the same directory. The
[earlier report](../design/overlap-layout/benchmark.md) retains the measurements
against v0.1.10. Render scripts write beside their source.
