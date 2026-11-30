"""Render real before/after day canvases beside this script, using synthetic data.

Run from the checkout with ``.venv/bin/python design/overlap-layout/render.py``.
The baseline defaults to the published v0.1.10 layout and can be changed with
``--baseline-ref``. Rendering never opens a profile or accesses calendars.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import html
import os
from pathlib import Path
import subprocess
import sys
import types
from unittest.mock import patch
from zoneinfo import ZoneInfo

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
OUTPUT = Path(__file__).resolve().parent
ROOT = OUTPUT.parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication

from debacal import calendar_widgets
from debacal.calendar_widgets import CalendarCanvas
from debacal.models import Calendar, Event
from debacal.preferences import Preferences


ZONE = ZoneInfo('Europe/Berlin')
START = datetime(2026, 11, 2, tzinfo=ZONE)
CALENDARS = [Calendar('busy', 'Synthetic meetings', '#6b8297'),
             Calendar('anchor', 'Synthetic anchor', '#a68254'),
             Calendar('later', 'Synthetic later events', '#528f74')]
CASES = [
    ('dense-to-pair', 'A busy morning, followed by two overlapping events',
     'The later events share half the column each, rather than staying at one quarter.',
     [(8, 10, 'Planning', 'busy'), (8, 10, 'Review', 'busy'), (8, 10, 'Research', 'busy'),
      (8, 11, 'Long meeting', 'anchor'), (10, 12, 'Later A', 'later'), (11, 13, 'Later B', 'later')]),
    ('long-anchor', 'A short event beside a long event',
     'The short event uses the spare two thirds; the three-way overlap still has equal thirds.',
     [(8, 10, 'Short event', 'later'), (9, 12, 'Long event', 'anchor'),
      (10, 11.5, 'Middle event', 'busy'), (11, 13, 'Last event', 'busy')]),
    ('five-to-three', 'Five early events, followed by three',
     'The later three share the space left beside the long event equally.',
     [(8, 9, 'Meeting A', 'busy'), (8, 9, 'Meeting B', 'busy'), (8, 9, 'Meeting C', 'busy'),
      (8, 9, 'Meeting D', 'busy'), (8, 12, 'Long event', 'anchor'),
      (9, 11, 'Later A', 'later'), (9, 11, 'Later B', 'later'), (9, 11, 'Later C', 'later')]),
]


def baseline_layout(ref):
    command = ['git'] + (['--git-dir=.git-local'] if (ROOT / '.git-local').is_dir() else [])
    source = subprocess.check_output(command + ['show', f'{ref}:debacal/layout.py'], cwd=ROOT, text=True)
    module = types.ModuleType('_debacal_preview_baseline')
    sys.modules[module.__name__] = module
    exec(compile(source, f'<{ref}:debacal/layout.py>', 'exec'), module.__dict__)

    def adapted(*args, **kwargs):
        return [types.SimpleNamespace(event_id=value.event_id, left=value.column / value.columns,
                                      width=1 / value.columns) for value in module.layout_events(*args, **kwargs)]

    return adapted


def canvas_image(app, events, layout):
    widget = CalendarCanvas()
    widget.fixed_all_day = True
    widget.set_preferences(Preferences(locale_name='en_GB', time_format='24h'))
    widget.start_hour, widget.end_hour, widget.hour_height = 8, 14, 54
    widget.setMinimumHeight(0)
    widget.resize(568, 350)
    with patch.object(calendar_widgets, 'layout_events', layout), \
            patch.object(calendar_widgets, 'local_zone', return_value=ZONE), \
            patch.object(calendar_widgets, 'now', return_value=START.replace(hour=7)):
        widget.set_data([START.date()], events, CALENDARS)
        widget.show()
        app.processEvents()
        image = widget.grab().toImage()
    widget.close()
    widget.deleteLater()
    app.processEvents()
    return image


def render(app, case, baseline):
    slug, title, detail, ranges = case
    events = [Event(str(index), source, name, START + timedelta(hours=start), START + timedelta(hours=end))
              for index, (start, end, name, source) in enumerate(ranges)]
    current = calendar_widgets.layout_events
    before, after = canvas_image(app, events, baseline), canvas_image(app, events, current)
    result = QImage(1200, 458, QImage.Format.Format_ARGB32)
    result.fill(QColor('#f0f3f6'))
    painter = QPainter(result)
    painter.setPen(QColor('#27313a'))
    painter.setFont(QFont('DejaVu Sans', 13, QFont.Weight.Bold))
    painter.drawText(QRectF(24, 12, 1152, 28), title)
    painter.setFont(QFont('DejaVu Sans', 10))
    painter.setPen(QColor('#596570'))
    painter.drawText(QRectF(24, 44, 1152, 24), detail)
    painter.setFont(QFont('DejaVu Sans', 11, QFont.Weight.Bold))
    for x, label, image in ((24, 'Before', before), (608, 'After', after)):
        painter.setPen(QColor('#27313a'))
        painter.drawText(QRectF(x, 76, 568, 24), Qt.AlignmentFlag.AlignLeft, label)
        painter.drawImage(x, 104, image)
    painter.end()
    target = OUTPUT / f'{slug}.png'
    assert result.save(str(target))
    print(target.relative_to(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-ref', default='v0.1.10')
    args = parser.parse_args()
    app = QApplication.instance() or QApplication([])
    app.setFont(QFont('DejaVu Sans', 10))
    baseline = baseline_layout(args.baseline_ref)
    for case in CASES:
        render(app, case, baseline)
    figures = '\n'.join(f'<figure><img src="{slug}.png" alt="{html.escape(title)}"></figure>'
                        for slug, title, _detail, _ranges in CASES)
    (OUTPUT / 'index.html').write_text('<!doctype html><html lang="en"><meta charset="utf-8">'
        '<title>Debacal overlap layout</title><style>body{max-width:1200px;margin:24px auto;'
        'font:16px system-ui;background:#e7ecef;color:#27313a}h1,p{margin:16px 24px}'
        'figure{margin:24px 0}img{display:block;width:100%;height:auto}</style>'
        '<h1>Timed-event widths: before and after</h1><p>Actual day canvases with synthetic events. '
        f'Baseline: {html.escape(args.baseline_ref)}.</p>{figures}</html>', encoding='utf-8')


if __name__ == '__main__':
    main()
