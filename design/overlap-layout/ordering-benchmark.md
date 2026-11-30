# Timed-event layout benchmark

Python 3.14.10; linux (x86_64).

All values are milliseconds, measured in fresh uncached calls. Input generation is excluded.
The baseline is the specified committed implementation; working is the source at measurement time.

These measure a single layout batch, without database queries or painting. Large inputs stress
the algorithm; sparse patterns may span more than one civil day because only their overlap
relationships matter here.

The staggered peak exercises thousands of active lanes and distinct residual width limits;
the dense case also checks the uniform-width fast path. Crowded boundaries repeat the
seven-event ordering example in one connected overlap group.

```sh
.venv/bin/python scripts/benchmark_overlap_layout.py --baseline-ref v0.1.11 --counts 7 70 700 7000 20000 --repeats 11 --seed 20261130 --output design/overlap-layout/ordering-benchmark.json
```

Baseline: v0.1.11 `d1dfe2abe90b0f9c88209f40dd1612daa65d825b`; layout SHA-256
`2ca24f5b16e3c0cf7ec5a6bbe3f6e7fc7ab683a6ba8eae3cbb8bb05f0b70cd62`.

Working: working tree based on `d1dfe2abe90b0f9c88209f40dd1612daa65d825b`; layout SHA-256
`6992dc9f64745d775074f0ceae51b14a25c023670aa9bd741a94ab0551c43a4d`.

Benchmark script SHA-256: `a5e2f719becfa3f94f956b589d5b4c4eb035567e5e3a707b4de1fd0d4cabd530`.

| Pattern | Events | Baseline mean / p95 / max | Working mean / p95 / max |
| --- | ---: | ---: | ---: |
| disjoint | 7 | 0.039 / 0.068 / 0.068 | 0.035 / 0.049 / 0.049 |
| disjoint | 70 | 0.277 / 0.376 / 0.376 | 0.264 / 0.282 / 0.282 |
| disjoint | 700 | 1.603 / 2.902 / 2.902 | 1.542 / 2.577 / 2.577 |
| disjoint | 7000 | 18.596 / 21.451 / 21.451 | 16.993 / 17.678 / 17.678 |
| disjoint | 20000 | 66.596 / 71.267 / 71.267 | 59.540 / 62.434 / 62.434 |
| dense | 7 | 0.018 / 0.048 / 0.048 | 0.015 / 0.019 / 0.019 |
| dense | 70 | 0.127 / 0.260 / 0.260 | 0.122 / 0.198 / 0.198 |
| dense | 700 | 1.331 / 1.996 / 1.996 | 1.241 / 1.315 / 1.315 |
| dense | 7000 | 17.189 / 18.826 / 18.826 | 18.129 / 22.036 / 22.036 |
| dense | 20000 | 64.880 / 93.039 / 93.039 | 64.561 / 69.268 / 69.268 |
| chain | 7 | 0.018 / 0.050 / 0.050 | 0.016 / 0.019 / 0.019 |
| chain | 70 | 0.128 / 0.215 / 0.215 | 0.119 / 0.126 / 0.126 |
| chain | 700 | 1.276 / 1.414 / 1.414 | 1.270 / 1.334 / 1.334 |
| chain | 7000 | 16.494 / 19.067 / 19.067 | 16.667 / 20.294 / 20.294 |
| chain | 20000 | 57.939 / 63.282 / 63.282 | 60.244 / 94.658 / 94.658 |
| peak_and_tail | 7 | 0.123 / 0.233 / 0.233 | 0.185 / 0.244 / 0.244 |
| peak_and_tail | 70 | 0.814 / 0.938 / 0.938 | 1.238 / 1.864 / 1.864 |
| peak_and_tail | 700 | 7.981 / 8.321 / 8.321 | 11.483 / 11.706 / 11.706 |
| peak_and_tail | 7000 | 91.461 / 98.737 / 98.737 | 127.673 / 136.475 / 136.475 |
| peak_and_tail | 20000 | 277.217 / 280.703 / 280.703 | 390.419 / 401.523 / 401.523 |
| random | 7 | 0.098 / 0.155 / 0.155 | 0.149 / 0.200 / 0.200 |
| random | 70 | 1.118 / 1.341 / 1.341 | 2.088 / 2.347 / 2.347 |
| random | 700 | 13.154 / 13.791 / 13.791 | 25.974 / 30.571 / 30.571 |
| random | 7000 | 161.731 / 166.418 / 166.418 | 313.846 / 323.527 / 323.527 |
| random | 20000 | 570.390 / 595.879 / 595.879 | 1090.196 / 1142.432 / 1142.432 |
| staggered_peak | 7 | 0.088 / 0.154 / 0.154 | 0.095 / 0.111 / 0.111 |
| staggered_peak | 70 | 0.789 / 1.500 / 1.500 | 1.088 / 1.131 / 1.131 |
| staggered_peak | 700 | 11.357 / 11.866 / 11.866 | 17.596 / 21.240 / 21.240 |
| staggered_peak | 7000 | 154.377 / 158.477 / 158.477 | 232.324 / 240.341 / 240.341 |
| staggered_peak | 20000 | 483.671 / 505.356 / 505.356 | 747.449 / 795.359 / 795.359 |
| crowded_boundaries | 7 | 0.113 / 0.168 / 0.168 | 0.209 / 0.225 / 0.225 |
| crowded_boundaries | 70 | 0.662 / 0.789 / 0.789 | 1.183 / 1.197 / 1.197 |
| crowded_boundaries | 700 | 6.695 / 7.248 / 7.248 | 12.172 / 14.894 / 14.894 |
| crowded_boundaries | 7000 | 86.597 / 101.063 / 101.063 | 155.724 / 196.135 / 196.135 |
| crowded_boundaries | 20000 | 265.327 / 292.117 / 292.117 | 453.335 / 495.819 / 495.819 |

## Interpretation

The seven-event example takes 0.209 ms on average and 0.225 ms at most, compared with 0.113 / 0.168 ms for v0.1.11.

Across all seven patterns at 70 events, working means range from 0.119 to 2.088 ms; the largest observed time is 2.347 ms.

Across all seven patterns at 700 events, working means range from 1.241 to 25.974 ms; the largest observed time is 30.571 ms.

The broader ordering search costs more work: random 700-event batches average 25.974 ms versus 13.154 ms. At 20,000 random events, the working mean / maximum is 1090.196 / 1142.432 ms versus 570.390 / 595.879 ms. These are intentionally large single-layout stress cases.

## Validation

Full correctness suite: **5,629 passed**, 169 subtests passed, 16 local-performance tests deselected. Native X11 geometry checks: **9 passed**. Source and benchmark fingerprints match the measured files.
