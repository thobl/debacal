"""Locally compare uncached timed-event layouts against a Git revision.

Run with the same Python used for Debacal, for example::

    .venv/bin/python scripts/benchmark_overlap_layout.py --baseline-ref v0.1.10

This standalone benchmark is intentionally outside release CI. Data generation
is untimed; each sample uses fresh event IDs and timestamps. Baseline and working
implementations receive identical data, and their execution order alternates.
Reports contain synthetic events and public source fingerprints only.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import platform
import random
import shlex
import statistics
import subprocess
import sys
from time import perf_counter_ns
import types


ROOT = Path(__file__).resolve().parents[1]
CASES = ('disjoint', 'dense', 'chain', 'peak_and_tail', 'random', 'staggered_peak', 'crowded_boundaries')


@dataclass(frozen=True, slots=True)
class Interval:
    id: str
    start: datetime
    end: datetime


def git(*args: str, strip: bool = True) -> str:
    command = ['git']
    if (ROOT / '.git-local').is_dir():
        command.append('--git-dir=.git-local')
    output = subprocess.check_output(command + list(args), cwd=ROOT, text=True)
    return output.strip() if strip else output


def load_layout(name: str, source: str):
    """Load independent source modules without changing the checkout or imports."""
    module = types.ModuleType(name)
    module.__file__ = f'<{name}>'
    sys.modules[name] = module
    exec(compile(source, module.__file__, 'exec'), module.__dict__)
    return module.layout_events


def workload(case: str, count: int, sample: int, seed: int) -> list[Interval]:
    """Vary both input order and actual values without changing overlap shape."""
    generator = random.Random(seed + sample * 100003 + count * 101 + CASES.index(case))
    anchor = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=sample)
    values = []
    peak = max(4, min(32, count // 3))
    for index in range(count):
        if case == 'disjoint':
            start, end = index * 20, index * 20 + 10
        elif case == 'dense':
            start, end = generator.random(), 10 + generator.random()
        elif case == 'chain':
            start, end = index * 10, index * 10 + 15
        elif case == 'peak_and_tail':
            # A large early clique connects to a long, two-wide tail. Keeping
            # the entire connected component at the peak width wastes space.
            if index < peak:
                start, end = 0, 10 + index
            else:
                start = 8 + peak + (index - peak) * 10
                end = start + 15
        elif case == 'random':
            start = generator.random() * max(60, count * 2)
            end = start + 1 + generator.random() * 60
        elif case == 'staggered_peak':
            # A growing peak plus many different residual width limits tests
            # ordered-lane lookup above the small-lane fast-path threshold.
            staggered = max(3, count // 2)
            if index < staggered:
                start, end = 0, 10 + index
            else:
                offset = index - staggered
                start, end = 10.25 + offset, 10.75 + offset
        elif case == 'crowded_boundaries':
            # Repeat the seven-event ordering regression with a small overlap
            # between blocks, so the whole input remains one connected group.
            ranges = ((0, 90), (60, 150), (105, 165), (120, 180),
                      (120, 180), (165, 255), (210, 330))
            start, end = ranges[index % len(ranges)]
            offset = index // len(ranges) * 300
            start, end = start + offset, end + offset
        else:
            raise ValueError(case)
        values.append(Interval(f'{case}-{sample}-{index}', anchor + timedelta(minutes=start),
                               anchor + timedelta(minutes=end)))
    generator.shuffle(values)
    return values


def summary(samples: list[float]) -> dict:
    ordered = sorted(samples)
    return {'samples': len(samples), 'mean_ms': statistics.fmean(samples),
            'p95_ms': ordered[math.ceil(.95 * len(samples)) - 1], 'max_ms': max(samples),
            'individual_ms': samples}


def markdown(report: dict) -> str:
    environment = report['environment']
    configuration = report['configuration']
    command = ['.venv/bin/python', 'scripts/benchmark_overlap_layout.py',
               '--baseline-ref', configuration['baseline_ref'], '--counts',
               *(str(count) for count in configuration['counts']),
               '--repeats', str(configuration['repeats']), '--seed', str(configuration['seed'])]
    if configuration['version'] != 'both':
        command += ['--version', configuration['version']]
    if configuration.get('output'):
        command += ['--output', configuration['output']]
    lines = ['# Timed-event layout benchmark', '',
             f'Python {environment["python"]}; {environment["platform"]} ({environment["architecture"]}).', '',
             'All values are milliseconds, measured in fresh uncached calls. Input generation is excluded.',
             'The baseline is the specified committed implementation; working is the source at measurement time.', '',
             'These measure a single layout batch, without database queries or painting. Large inputs stress',
             'the algorithm; sparse patterns may span more than one civil day because only their overlap',
             'relationships matter here.', '',
             'The staggered peak exercises thousands of active lanes and distinct residual width limits;',
             'the dense case also checks the uniform-width fast path. Crowded boundaries repeat the',
             'seven-event ordering example in one connected overlap group.', '',
             '```sh', shlex.join(command), '```', '']
    for name, source in report['sources'].items():
        label = configuration['baseline_ref'] if name == 'baseline' else 'working tree based on'
        lines += [f'{name.capitalize()}: {label} `{source["revision"]}`; layout SHA-256',
                  f'`{source["layout_sha256"]}`.', '']
    lines += ['Benchmark script SHA-256: `' + report['harness_sha256'] + '`.', '',
             '| Pattern | Events | Baseline mean / p95 / max | Working mean / p95 / max |',
             '| --- | ---: | ---: | ---: |']
    for row in report['results']:
        cells = [row['case'], str(row['events'])]
        for label in ('baseline', 'working'):
            stats = row.get(label)
            cells.append(' / '.join(f'{stats[key]:.3f}' for key in ('mean_ms', 'p95_ms', 'max_ms'))
                         if stats else '—')
        lines.append('| ' + ' | '.join(cells) + ' |')
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-ref', default='v0.1.10')
    parser.add_argument('--counts', type=int, nargs='+', default=[7, 70, 700, 7000, 20000])
    parser.add_argument('--repeats', type=int, default=11)
    parser.add_argument('--seed', type=int, default=20261130)
    parser.add_argument('--version', choices=('both', 'baseline', 'working'), default='both')
    parser.add_argument('--output', type=Path, default=ROOT / 'design/overlap-layout/benchmark.json')
    args = parser.parse_args(argv)
    if args.repeats < 1 or any(count < 1 for count in args.counts):
        parser.error('Counts and repetitions must be positive.')
    sources = {}
    if args.version in ('both', 'baseline'):
        sources['baseline'] = git('show', f'{args.baseline_ref}:debacal/layout.py', strip=False)
    if args.version in ('both', 'working'):
        sources['working'] = (ROOT / 'debacal/layout.py').read_text()
    implementations = {name: load_layout('_overlap_benchmark_' + name, source)
                       for name, source in sources.items()}
    report = {
        'schema_version': 1,
        'environment': {'python': platform.python_version(), 'system': platform.system(),
                        'platform': sys.platform, 'architecture': platform.machine()},
        'configuration': {'counts': args.counts, 'repeats': args.repeats, 'seed': args.seed,
                          'fresh_inputs': True, 'generation_timed': False,
                          'baseline_ref': args.baseline_ref, 'version': args.version,
                          'output': str(args.output.relative_to(ROOT)) if args.output.is_relative_to(ROOT)
                          else str(args.output)},
        'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'sources': {name: {'revision': git('rev-parse', (args.baseline_ref if name == 'baseline' else 'HEAD') + '^{commit}'),
                           'working_tree': name == 'working',
                           'layout_sha256': hashlib.sha256(source.encode()).hexdigest()}
                    for name, source in sources.items()},
        'results': [],
    }
    for case in CASES:
        for count in args.counts:
            times = {name: [] for name in implementations}
            for sample in range(args.repeats):
                values = workload(case, count, sample, args.seed)
                names = list(implementations)
                if sample % 2:
                    names.reverse()
                for name in names:
                    before = perf_counter_ns()
                    placements = implementations[name](values)
                    elapsed = (perf_counter_ns() - before) / 1_000_000
                    assert len(placements) == count, (name, case, count)
                    times[name].append(elapsed)
                    # Destroy the previous result outside the next sample.
                    del placements
            row = {'case': case, 'events': count,
                   **{name: summary(samples) for name, samples in times.items()}}
            report['results'].append(row)
            print(f'{case:14} {count:6} ' + ' '.join(
                f'{name}: {row[name]["mean_ms"]:.3f}ms mean / {row[name]["max_ms"]:.3f}ms max'
                for name in implementations), flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + '\n')
    args.output.with_suffix('.md').write_text(markdown(report))


if __name__ == '__main__':
    main()
