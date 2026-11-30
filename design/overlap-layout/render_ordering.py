"""Render the ordering refinement beside its source, against release v0.1.11.

Run ``.venv/bin/python design/overlap-layout/render_ordering.py``. The earlier
three examples are preserved; only dense-middle.png and the gallery are updated.
"""

import argparse

import render as gallery


CASE = (
    'dense-middle', 'A dense middle with room at both ends',
    'The first event uses three quarters; the two late events keep equal halves.',
    [(13, 14.5, 'First event', 'later'), (14, 15.5, 'Meeting B', 'busy'),
     (14.75, 15.75, 'Meeting C', 'busy'), (15, 16, 'Meeting D', 'busy'),
     (15, 16, 'Meeting E', 'busy'), (15.75, 17.25, 'Later A', 'later'),
     (16.5, 18.5, 'Later B', 'later')],
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-ref', default='v0.1.11')
    args = parser.parse_args()
    app = gallery.QApplication.instance() or gallery.QApplication([])
    app.setFont(gallery.QFont('DejaVu Sans', 10))
    gallery.render(app, CASE, gallery.baseline_layout(args.baseline_ref), hours=(13, 19))
    gallery.write_gallery(ordering_baseline=args.baseline_ref)


if __name__ == '__main__':
    main()
