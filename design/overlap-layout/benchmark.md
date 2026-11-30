# Timed-event layout benchmark

Python 3.14.10; linux (x86_64).

All values are milliseconds, measured in fresh uncached calls. Input generation is excluded.
The baseline is the specified committed implementation; working is the source at measurement time.

These measure a single layout batch, without database queries or painting. Large inputs stress
the algorithm; sparse patterns may span more than one civil day because only their overlap
relationships matter here.

The staggered peak exercises thousands of active lanes and distinct residual width limits;
the dense case also checks the uniform-width fast path.

```sh
.venv/bin/python scripts/benchmark_overlap_layout.py --baseline-ref v0.1.10 --counts 7 70 700 7000 20000 --repeats 11 --seed 20261130
```

Baseline: v0.1.10 `ac3d209b823b6e8eff710a6ec2d572bdbd9d9967`; layout SHA-256
`4bb746eb63236ab7ce3a8e261b1f35902a4e6c0b5b3a2c9e2506c269ac9ef671`.

Working: working tree based on `ac3d209b823b6e8eff710a6ec2d572bdbd9d9967`; layout SHA-256
`2ca24f5b16e3c0cf7ec5a6bbe3f6e7fc7ab683a6ba8eae3cbb8bb05f0b70cd62`.

Benchmark script SHA-256: `301b938713bb6389f2ca6eb463bc9505b60099ec227a3943f55eb46050ad25f0`.

| Pattern | Events | Baseline mean / p95 / max | Working mean / p95 / max |
| --- | ---: | ---: | ---: |
| disjoint | 7 | 0.018 / 0.038 / 0.038 | 0.020 / 0.028 / 0.028 |
| disjoint | 70 | 0.133 / 0.139 / 0.139 | 0.138 / 0.146 / 0.146 |
| disjoint | 700 | 1.394 / 2.083 / 2.083 | 1.389 / 1.635 / 1.635 |
| disjoint | 7000 | 16.394 / 20.223 / 20.223 | 16.076 / 17.903 / 17.903 |
| disjoint | 20000 | 53.809 / 59.757 / 59.757 | 55.222 / 61.957 / 61.957 |
| dense | 7 | 0.015 / 0.032 / 0.032 | 0.015 / 0.019 / 0.019 |
| dense | 70 | 0.114 / 0.202 / 0.202 | 0.107 / 0.111 / 0.111 |
| dense | 700 | 1.187 / 1.915 / 1.915 | 1.129 / 1.173 / 1.173 |
| dense | 7000 | 14.965 / 17.466 / 17.466 | 15.948 / 20.511 / 20.511 |
| dense | 20000 | 53.917 / 67.035 / 67.035 | 53.233 / 61.355 / 61.355 |
| chain | 7 | 0.016 / 0.036 / 0.036 | 0.015 / 0.018 / 0.018 |
| chain | 70 | 0.125 / 0.243 / 0.243 | 0.112 / 0.116 / 0.116 |
| chain | 700 | 1.152 / 1.257 / 1.257 | 1.160 / 1.174 / 1.174 |
| chain | 7000 | 13.945 / 16.569 / 16.569 | 14.603 / 17.070 / 17.070 |
| chain | 20000 | 48.517 / 51.866 / 51.866 | 47.820 / 52.534 / 52.534 |
| peak_and_tail | 7 | 0.019 / 0.036 / 0.036 | 0.113 / 0.179 / 0.179 |
| peak_and_tail | 70 | 0.154 / 0.278 / 0.278 | 0.947 / 1.911 / 1.911 |
| peak_and_tail | 700 | 1.371 / 3.037 / 3.037 | 7.645 / 9.081 / 9.081 |
| peak_and_tail | 7000 | 14.980 / 18.544 / 18.544 | 78.907 / 82.100 / 82.100 |
| peak_and_tail | 20000 | 48.740 / 53.658 / 53.658 | 240.619 / 251.344 / 251.344 |
| random | 7 | 0.018 / 0.033 / 0.033 | 0.086 / 0.109 / 0.109 |
| random | 70 | 0.132 / 0.202 / 0.202 | 1.031 / 1.196 / 1.196 |
| random | 700 | 1.311 / 1.357 / 1.357 | 11.915 / 12.864 / 12.864 |
| random | 7000 | 16.325 / 19.035 / 19.035 | 133.949 / 140.235 / 140.235 |
| random | 20000 | 54.315 / 65.556 / 65.556 | 438.072 / 460.747 / 460.747 |
| staggered_peak | 7 | 0.022 / 0.042 / 0.042 | 0.083 / 0.114 / 0.114 |
| staggered_peak | 70 | 0.144 / 0.279 / 0.279 | 0.682 / 0.708 / 0.708 |
| staggered_peak | 700 | 1.454 / 1.645 / 1.645 | 10.193 / 10.934 / 10.934 |
| staggered_peak | 7000 | 19.558 / 24.092 / 24.092 | 136.402 / 143.792 / 143.792 |
| staggered_peak | 20000 | 64.157 / 70.200 / 70.200 | 428.488 / 445.876 / 445.876 |

## Validation

Focused layout/geometry checks and all 7 native X11 checks passed. The full suite recorded 5,623 passing tests, 169 passing subtests, 16 deselected tests and one unrelated failure: `tests/test_import_requests.py::test_chosen_dates_survive_month_navigation_and_import_as_finite_recurrence`. That import month-navigation failure also reproduces in isolation with the original v0.1.10 layout injected.

Release follow-up: the import test assumed the preview always began in the anchor month. It now explicitly chooses November and tests both November 4 and November 30 clocks; all 33 import-request/dialog tests pass. Application import behavior is unchanged.
