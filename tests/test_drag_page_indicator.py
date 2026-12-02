"""Pending paging stays visible without stealing input or changing geometry."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from dataclasses import replace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtWidgets import QApplication, QLineEdit, QVBoxLayout, QWidget
from shiboken6 import isValid

from debacal.drag_indicator import DragPageIndicator
from debacal.preferences import Preferences


@pytest.fixture
def workspace():
    app = QApplication.instance() or QApplication([])
    window = QWidget()
    layout = QVBoxLayout(window)
    field = QLineEdit()
    canvas = QWidget()
    canvas.preferences = Preferences()
    layout.addWidget(field)
    layout.addWidget(canvas, 1)
    window.resize(600, 400)
    window.show()
    window.activateWindow()
    field.setFocus()
    app.processEvents()
    indicator = DragPageIndicator(canvas)
    yield app, window, canvas, field, indicator
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def test_pending_hint_has_no_layout_window_or_focus_side_effects(workspace):
    app, window, canvas, field, indicator = workspace
    geometry = window.geometry(), canvas.geometry(), field.geometry()
    top_levels = set(QApplication.topLevelWidgets())
    layout_count = window.layout().count()
    assert not indicator.isVisible()
    assert field.hasFocus()
    pointer = canvas.mapToGlobal(QPoint(canvas.width() - 2, canvas.height() // 2))

    indicator.show_pending(1, pointer, .4)
    app.processEvents()

    assert indicator.isVisible() and not indicator.isWindow()
    assert indicator.parentWidget() is window
    assert set(QApplication.topLevelWidgets()) == top_levels
    assert window.layout().count() == layout_count
    assert (window.geometry(), canvas.geometry(), field.geometry()) == geometry
    assert indicator.focusPolicy() == Qt.FocusPolicy.NoFocus and field.hasFocus()
    assert indicator.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert QApplication.widgetAt(indicator.mapToGlobal(indicator.rect().center())) is not indicator
    indicator.hide()
    app.processEvents()
    assert not indicator.isVisible()
    assert (window.geometry(), canvas.geometry(), field.geometry()) == geometry


@pytest.mark.parametrize('point', [QPoint(-30, -30), QPoint(300, 180), QPoint(650, 430)])
def test_pointer_hint_stays_inside_window_even_when_pointer_is_outside(workspace, point):
    _app, window, _canvas, _field, indicator = workspace
    indicator.show_pending(-1, window.mapToGlobal(point), .7)
    assert window.rect().contains(indicator.geometry())
    if window.rect().contains(point):
        assert indicator.geometry().top() > point.y()
    else:
        # The hint is clamped, rather than producing a native popup beyond
        # the workspace or expanding its layout to accommodate the pointer.
        assert not indicator.isWindow()


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_arrow_direction_progress_and_preferences_are_painted(workspace, mode):
    app, window, canvas, _field, indicator = workspace
    canvas.preferences = replace(canvas.preferences, appearance_mode=mode, font_scale=125)
    point = canvas.mapToGlobal(canvas.rect().center())
    indicator.show_pending(1, point, 0)
    app.processEvents()
    right = indicator.grab().toImage()
    indicator.show_pending(-1, point, 0)
    left = indicator.grab().toImage()
    assert right != left
    indicator.show_pending(-1, point, 1)
    full = indicator.grab().toImage()
    assert full != left
    assert indicator.width() == round(30 * 1.25)
    assert indicator.height() == round(29 * 1.25)
    assert window.rect().contains(indicator.geometry())


def test_indicator_resolves_final_window_after_canvas_is_reparented():
    app = QApplication.instance() or QApplication([])
    canvas = QWidget()
    canvas.preferences = Preferences()
    indicator = DragPageIndicator(canvas)
    window = QWidget()
    window.resize(400, 250)
    canvas.setParent(window)
    canvas.setGeometry(10, 10, 380, 230)
    window.show()
    canvas.show()
    app.processEvents()
    indicator.show_pending(1, canvas.mapToGlobal(QPoint(370, 100)), .5)
    assert indicator.parentWidget() is window
    assert indicator.isVisible() and not indicator.isWindow()
    # The source can disappear before its workspace, even though the hint is
    # now parented to that workspace rather than to the source itself.
    canvas.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    assert not isValid(indicator)
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_invalid_direction_hides_a_previously_pending_hint(workspace):
    _app, _window, canvas, _field, indicator = workspace
    point = canvas.mapToGlobal(canvas.rect().center())
    indicator.show_pending(1, point)
    assert indicator.isVisible()
    indicator.show_pending(0, point)
    assert not indicator.isVisible()
