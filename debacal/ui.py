"""Native desktop workspace. The local store is always the UI's source of truth."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from queue import SimpleQueue, Empty
from uuid import uuid4
from collections import deque, OrderedDict
import calendar as monthlib
import math
import sqlite3

from PySide6.QtCore import Qt, QDate, QEvent, QTimer, Signal, Slot, QMimeData, QItemSelectionModel
from PySide6.QtGui import QCursor, QShortcut
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QHBoxLayout,
    QLineEdit, QMenu, QDialog, QFileDialog, QScrollArea, QFrame, QAbstractButton, QAbstractItemView,
    QTextEdit, QAbstractSpinBox, QComboBox, QPlainTextEdit,
)

from shiboken6 import isValid

from .calendar_widgets import at
from .event_dialog import EditorFamilies
from .dialogs import EventDialog, CalendarDialog, HistoryDialog
from .store import Store, open_editor_reader, resolve_indexed_occurrence
from .reminder_preferences import load_reminder_preferences
from .timeutil import now, local_zone
from .preferences import Preferences
from .preferences_dialog import PreferencesDialog
from .import_dialog import ImportDialog
from .import_request import ImportRequest
from .tray import TrayController
from .import_preparation import AcceptedImportSource
from .import_sources import ImportSource, MAX_PENDING_IMPORT_BYTES, MAX_PENDING_IMPORT_REQUESTS
from .conflict_dialog import ConflictDialog
from .conflict_demo import DemoConflictEngine
from .event_scope import DEFAULT_MODE_BINDINGS
from .workspace_chrome import WorkspaceChrome
from .appearance import stylesheet, widget_palette
from .button_focus import install_button_focus
from .selection import EventSelection, affected_visible, capture_selection, selection_roots
from .placement import PastePlacement, initial_paste_target
from .search_panel import event_matches_query
from .status_dialog import IssueAction, ResourceSourceDialog, StatusDialog, StatusIssue
from .resource_diagnostics import resource_details, resource_when
from .calendar_choice_dialog import CalendarChoiceDialog
from .credentials import CredentialStore
from .shortcuts import (DEFAULT_DIALOG_BINDINGS, DIALOG_ACTIONS, migrate_workspace_bindings,
                        normalize_bindings, shortcut_label, shortcut_matches, shortcut_sequences)
from .event_navigation import adjacent_event_day, event_day
from .event_duration import add_elapsed
from .ui_database import DatabaseCommands
from .ui_history import HistoryAvailability

DEFAULT_BINDINGS = {
    'new_event': 'N', 'edit_event': ['E', 'Return'], 'delete_event': 'Del',
    'search': ['Ctrl+F', '/'], 'today': 'T', 'previous': 'PgUp', 'next': 'PgDown',
    'day_view': 'D', 'week_view': 'W', 'month_view': 'M', 'year_view': 'Y', 'full_day': 'F',
    'undo': 'Ctrl+Z', 'redo': 'Ctrl+Y',
    'history': 'Ctrl+H', 'sync': 'Ctrl+R',
    'preferences': 'Ctrl+,', 'export_selection': 'Ctrl+Shift+E',
    'copy_event': 'Ctrl+C', 'paste_event': 'Ctrl+V',
    'select_left': 'Left', 'select_right': 'Right',
    'select_up': 'Up', 'select_down': 'Down',
} | DEFAULT_MODE_BINDINGS | DEFAULT_DIALOG_BINDINGS
EVENT_MIME = 'application/x-debacal-events+json'


def _read_editor_families(reader, refs):
    with reader.read_snapshot():
        return selection_roots(reader, refs, 'group')


def _prepare_editor(families, event, refs, occurrence_refs):
    """Bind every selected occurrence to the exact canonical family that will be reviewed on Save."""
    from .alarm_ics import hydrate_alarms
    from .event_range_index import EventRangeIndex
    masters = {value.id: hydrate_alarms(value) for value in families}
    records = {}
    def resolve(reference):
        master = masters.get(reference.series_id or reference.id)
        value = master
        if master is not None and reference.series_id:
            if master.id not in records:
                records[master.id] = EventRangeIndex.prepare(master)
            value = resolve_indexed_occurrence(records[master.id], reference.id, reference.recurrence_id)
        if value is None:
            raise ValueError('The selected event changed. Open it again to edit it.')
        return value
    return (resolve(event), tuple(map(resolve, refs)), tuple(map(resolve, occurrence_refs)), tuple(masters.values()))


def _read_file_editor(path, event, refs, occurrence_refs):
    with open_editor_reader(path) as reader:
        families = _read_editor_families(reader, refs)
    return _prepare_editor(families, event, refs, occurrence_refs)


def _write_import(writer, *, report, calendar_id, accepted):
    if accepted is not None:
        target = writer.get_calendar(calendar_id)
        if target is None or not target.enabled or target.read_only or target.kind == 'ics':
            raise ValueError('The selected import calendar is no longer writable.')
        if writer.path != ':memory:':
            report = accepted.transform(report)
    return writer.import_report(report, calendar_id=calendar_id)


class MainWindow(WorkspaceChrome, QMainWindow):
    real_workspace_requested = Signal()
    workspaceClosed = Signal()
    _editorReadReady = Signal(object)

    def __init__(self, store: Store, enable_sync=True, demo_mode=False, *, profile_label='', credential_namespace='',
                 delivery_allowed=False, reminder_factory=None, imports_allowed=True):
        super().__init__()
        install_button_focus(QApplication.instance())
        self.store = store
        self._closed = False
        self._editor_request = 0
        self._editor_active = False
        self._editor_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='debacal-editor')
        self._editor_future = self._reminder_future = None
        self._reminder_request = 0
        self._editorReadReady.connect(self._finish_editor_read, Qt.ConnectionType.QueuedConnection)
        self.occurrence_picker = None
        self.demo_mode = demo_mode
        self.profile_label = profile_label
        self.reminder_preferences = load_reminder_preferences(store)
        self._delivery_allowed = bool(delivery_allowed and not demo_mode)
        self._reminder_main_file = None
        if store.path != ':memory:':
            stat = Path(store.path).stat()
            self._reminder_main_file = stat.st_dev, stat.st_ino
        self._reminder_factory = reminder_factory
        self.reminder_controller = self._reminder_dialog = self._reminder_issue = None
        self._reminder_preferences_dialog = None
        self._import_requests = deque()
        self._import_memory_bytes = 0
        self._import_dialog_active = False
        self._failed_review_issue = None
        self._import_jobs = set()
        self._failed_imports: dict[str, tuple[AcceptedImportSource, StatusIssue]] = {}
        self._imports_allowed = imports_allowed
        self._instance = None
        self._quit_attempt = None
        self._force_close = False
        self._open_replacement = None
        self._hidden_to_tray = False
        self._import_timer = QTimer(self)
        self._import_timer.setSingleShot(True)
        self._import_timer.timeout.connect(self._process_import_request)
        self._sync_running = False
        self._sync_errors = {}
        self._sync_issues = {}
        self._sync_issue_history = deque(maxlen=256)
        self._sync_messages = deque(maxlen=100)
        self._local_issues = OrderedDict()
        self._view_issues = ()
        self._issue_sequence = 0
        self._last_sync = None
        self._notified_conflicts = {}
        self.tray = TrayController(self, profile_label=profile_label,
                                   enabled=self.reminder_preferences.close_behavior == 'tray')
        self.tray.showRequested.connect(self.restore_workspace)
        self.tray.quitRequested.connect(lambda: self.request_quit(force=True))
        self.tray.availabilityChanged.connect(self._tray_availability_changed)
        self.tray.conflictRequested.connect(self._open_tray_conflict)
        self.preferences = Preferences.load(store)
        self.anchor = now().date()
        self._clock_day = self.anchor
        self.selected_day = self.anchor
        self.view = 'week'
        self.selected_id = None
        try:
            self.selection = EventSelection(scope=store.get_setting('selection_mode', 'single'))
        except ValueError:
            self.selection = EventSelection()
        self.selected_ids = set()
        self.pending_paste = None
        self._paste_mouse_origin = None
        self._drag_preview_events = []
        self._drag_preview_request = None
        self._drag_placement = None
        self._drag_selection = None
        self.full_day = bool(store.get_setting('show_full_day', False))
        self._search_index = None
        self._events_revision = None
        self._surface_data_key = None
        self._display_query_key = None
        self._filter_masters = {}
        self._navigation_sources = None
        self._navigation_sources_key = None
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(80)
        self.search_timer.timeout.connect(self.run_search)
        self._revealing_search_result = False
        self._search_selection_active = False
        self._search_row_ids = set()
        self._gesture_selection = None
        saved_bindings = dict(store.get_setting('keybindings', {}))
        version = store.get_setting('keybindings_version', 0)
        self.bindings = migrate_workspace_bindings(saved_bindings, DEFAULT_BINDINGS, version=version)
        if self.bindings != saved_bindings or version < 7:
            store.set_setting('keybindings', self.bindings)
            store.set_setting('keybindings_version', 7)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='debacal-files')
        self.tasks = SimpleQueue()
        self._source_credential_saves = set()
        self.engine = None
        self.credentials = CredentialStore(namespace=credential_namespace)
        if enable_sync and store.path != ':memory:':
            from .sync import SyncEngine
            self.engine = SyncEngine(store.path, credential_store=self.credentials,
                                     background_processing=True)
        self.setWindowTitle('Debacal' + (' — ' + profile_label if profile_label else ''))
        screen = self.screen() or QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else None
        self.setMinimumSize(min(1030, available.width()) if available is not None else 1030,
                            min(690, available.height()) if available is not None else 690)
        self.resize(min(1400, available.width()) if available is not None else 1400,
                    min(900, available.height()) if available is not None else 900)
        self.setLocale(self.preferences.qt_locale())
        self.setPalette(widget_palette(self.preferences))
        self.setStyleSheet(stylesheet(self.preferences.font_scale, self.preferences))
        central = QWidget()
        central.setMinimumSize(1030, 690)
        self.workspace_content = central
        self.workspace_scroll = QScrollArea()
        self.workspace_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.workspace_scroll.setWidgetResizable(True)
        self.workspace_scroll.setWidget(central)
        central.setAutoFillBackground(False)
        self.workspace_scroll.viewport().setAutoFillBackground(False)
        self.setCentralWidget(self.workspace_scroll)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.build_sidebar(root)
        self.build_workspace(root)
        self.scroll.verticalScrollBar().rangeChanged.connect(lambda *_: self.sync_week_columns())
        self.all_day_scroll.verticalScrollBar().rangeChanged.connect(lambda *_: self.sync_week_columns())
        for surface in (self.header, self.month, self.year):
            surface.week_requested.connect(self.open_week)
        self.install_mode_shortcuts()
        self.database_commands = DatabaseCommands(self.store, self, on_change=self.refresh,
                                                  on_error=self.report_error)
        self.database_commands.write_failed.connect(self._cancel_quit)
        self.history_availability = HistoryAvailability(self.store, self, self.update_history_buttons,
                                                        self.report_error)
        self.database_commands.pending_changed.connect(lambda _count: self.update_sync_status())
        self.refresh()
        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self.poll)
        self.poll_timer.start(250)
        self.sync_timer = QTimer(self)
        self.sync_timer.timeout.connect(self.sync_now)
        self.configure_auto_sync()
        self.clock_timer = QTimer(self)
        self.clock_timer.timeout.connect(self.refresh_clock)
        self.clock_timer.start(60_000)
        QApplication.instance().installEventFilter(self)
        QTimer.singleShot(0, self.fit_calendar)
        QTimer.singleShot(1500, self.startup_sync)
        if self._delivery_allowed or reminder_factory:
            self._start_reminders()

    @property
    def event_surfaces(self):
        return self.canvas, self.month, self.all_day_canvas, self.year

    @property
    def day_surfaces(self):
        return self.header, *self.event_surfaces

    def active_canvas(self):
        return self.year if self.view == 'year' else self.month if self.view == 'month' else self.canvas

    def _database_context(self):
        """User context that a delayed save must never replace after navigation."""
        calendars = self.store.list_calendars()
        destination = self.store.get_default_calendar()
        return (self.view, self.anchor, self.selected_day, self.selection.scope,
                tuple(reference.id for reference in self.selection.refs),
                self._search_selection_active, frozenset(self._search_row_ids), self.search.text(),
                id(self.pending_paste) if self.pending_paste is not None else None,
                self._drag_preview_request, tuple(calendar.id for calendar in calendars if calendar.visible),
                destination.id if destination else None)

    def write_database(self, operation, on_success=None, on_error=None, *, preserve_context=True, force_async=False):
        """Persist a captured action without waiting for the sync writer on Qt."""
        context = self._database_context()
        def completed(result):
            if self._closed:
                return
            if preserve_context and self._database_context() != context:
                self.refresh()
            elif on_success is None:
                self.refresh()
            else:
                on_success(result)
        def failed(error):
            if not self._closed:
                if on_error is not None:
                    on_error(error)
                else:
                    self.report_error(str(error))
        return self.database_commands.write(operation, on_success=completed, on_error=failed, force_async=force_async)

    def update_creation_target(self):
        calendar = (self.store.get_calendar(self.occurrence_picker.master.calendar_id)
                    if self.occurrence_picker and self.occurrence_picker.master else self.store.get_default_calendar())
        for widget in self.day_surfaces:
            widget.set_creation_calendar(calendar)

    def fit_year(self):
        if not self._closed and self.view == 'year':
            self.year.setMinimumHeight(self.year.heightForWidth(self.year_scroll.viewport().width()))

    def dates(self):
        if self.view == 'year':
            first = self.anchor.replace(month=1, day=1)
            return [first + timedelta(days=offset) for offset in range(366 if monthlib.isleap(first.year) else 365)]
        if self.view == 'day':
            return [self.anchor]
        if self.view == 'week':
            start = self.preferences.week_start(self.anchor)
            return [start + timedelta(days=i) for i in range(7)]
        start = self.anchor.replace(day=1)
        start = self.preferences.week_start(start)
        return [start + timedelta(days=i) for i in range(42)]

    def refresh(self, calendars=False, *, presentation_only=False):
        if self._closed:
            return
        revision = self.store.events_revision()
        if revision != self._events_revision:
            self._events_revision = revision
            self._filter_masters.clear()
            self._navigation_sources = None
            self._navigation_sources_key = None
            self._search_index = None
            self.results.invalidate()
        cals = self.store.list_calendars()
        self._refreshed_calendars = tuple(cals)
        days = self.dates()
        if self.selected_day not in days:
            self.selected_day = self.anchor
        query_key = self.view, tuple(days), tuple(cals), revision, local_zone()
        reuse_display = presentation_only and query_key == self._display_query_key
        from .recurrence import RecurrenceRangeError
        try:
            if not reuse_display:
                self.range_events = self.query_view_events(days, cals)
            self._display_query_key = query_key
        except RecurrenceRangeError as exc:
            self._display_query_key = None
            self.range_events = []
            self.selection.clear()
            self.selected_id = None
            self._search_selection_active = False
            self._search_row_ids.clear()
            self.report_error(str(exc))
        self.visible_events = self.filter_calendar_events(self.range_events)
        visible_calendar_ids = {calendar.id for calendar in cals if calendar.visible and calendar.enabled}
        refs = [value for reference in self.selection.refs
                if reference.calendar_id in visible_calendar_ids
                and (value := self.store.get_occurrence(reference.id)) is not None
                and value.calendar_id in visible_calendar_ids]
        if len(refs) != len(self.selection.refs):
            self._search_selection_active = False
            self._search_row_ids.clear()
        self.selection.replace(refs)
        if not refs and self.selected_id:
            previous = self.event_by_id(self.selected_id)
            if previous and previous.calendar_id in visible_calendar_ids:
                self.selection.select(previous)
        self.selected_id = self.selection.primary.id if self.selection.primary else None
        self.heading.setText(str(self.anchor.year) if self.view == 'year' else self.preferences.format_month(self.anchor))
        self.heading.setToolTip(self.heading.text())
        self.refresh_sidebar_title()
        self.range_label.setText(self.preferences.format_date(days[0], weekday=self.view == 'day')
                                + (' — ' + self.preferences.format_date(days[-1]) if self.view != 'day' else ''))
        self.mini.set_preferences(self.preferences)
        self.mini.setSelectedDate(QDate(self.selected_day.year, self.selected_day.month, self.selected_day.day))
        self.header.days = days[:7]
        for widget in self.day_surfaces:
            widget.set_preferences(self.preferences)
            widget.set_selected_day(self.selected_day)
        self.header.update()
        self.update_surface_data(days, cals, revision)
        if self.view != 'year':
            self.all_day_scroll.setFixedHeight(min(180, self.all_day_canvas.height()))
        self.results.update_context(cals, self.preferences)
        self.results.set_range(at(days[0]), at(days[-1] + timedelta(days=1)))
        self.stack.setCurrentIndex({'day': 0, 'week': 0, 'month': 1, 'year': 2}[self.view])
        self.sync_week_columns()
        for name, btn in self.view_buttons.items():
            btn.setChecked(name == self.view)
        self.full_day_button.setEnabled(self.view in ('day', 'week'))
        self.refresh_calendar_list(cals)
        self.update_creation_target()
        self.sync_selection()
        self.render_placement()
        self.fit_calendar()
        self.fit_year()
        self.update_hints()
        self.history_availability.update()
        if not self._revealing_search_result and not reuse_display:
            self.run_search()
        self.update_sync_status()

    def update_history_buttons(self, can_undo, can_redo):
        if self.occurrence_picker:
            can_undo = can_redo = False
        self.undo_button.setEnabled(can_undo)
        self.redo_button.setEnabled(can_redo)

    def update_surface_data(self, days, calendars, revision):
        """Reuse indexed occurrences when only presentation preferences change."""
        query = self.search.text().strip() if self.filter_search.isChecked() else ''
        key = (self.view, self.anchor.month if self.view == 'month' else None, tuple(days), tuple(calendars),
               revision, query, local_zone(), id(self.visible_events) if self.view == 'year' else None)
        if key == self._surface_data_key:
            return False
        events = self.visible_events
        if self.occurrence_picker:
            events, calendars = self.occurrence_picker.render_events(events, days, calendars)
        if self.view == 'year':
            self.year.set_data(self.anchor.year, events, calendars)
        elif self.view == 'month':
            self.month.set_data(days[0], self.anchor.month, events, calendars)
        else:
            self.canvas.set_data(days[:7], events, calendars)
            self.all_day_canvas.set_data(days[:7], events, calendars)
            self.all_day_scroll.setFixedHeight(min(180, self.all_day_canvas.height()))
        self._surface_data_key = key
        return True

    def query_view_events(self, days, calendars):
        identifiers = tuple(calendar.id for calendar in calendars if calendar.visible and calendar.enabled)
        if not identifiers:
            self._view_issues = ()
            return []
        begin, end = at(days[0]), at(days[-1] + timedelta(days=1))
        issues = []
        query = self.store.query_year_presence if self.view == 'year' else self.store.query_occurrences
        events = query(begin, end, identifiers, issues=issues)
        self._view_issues = tuple(issues)
        return events

    def update_hints(self):
        def key(action):
            return shortcut_label(self.bindings.get(action)) or '—'
        self.update_command_tooltips()
        self.search.setPlaceholderText('Search events   ' + key('search'))
        self.search.setToolTip('Search titles, places, and notes (' + key('search') + ')')
        self.search_header.update_preferences(self.preferences, self.bindings.get('search', ''))

    def _start_reminders(self):
        if self.reminder_controller is None:
            from .reminder_controller import create_reminder_controller
            factory = self._reminder_factory or create_reminder_controller
            controller = self.reminder_controller = factory(
                self.store.path, delivery_allowed=self._delivery_allowed, profile_label=self.profile_label)
            controller.preferencesChanged.connect(self._reminder_settings_changed)
            controller.inboxChanged.connect(self._reminder_badge)
            controller.unreadCountChanged.connect(self._reminder_badge)
            controller.issueChanged.connect(self._reminder_problem)
            controller.desktopAvailabilityChanged.connect(self._reminder_availability)
            controller.native_open_gate = self._admit_native_open
            controller.actionIssue.connect(lambda message: self.report_error(message, title='Reminders'))
            controller.activate.connect(self._activate_reminder)
            controller.start()
        return self.reminder_controller

    def _reminder_badge(self, *_):
        count = (self.reminder_controller.unread_count if self.reminder_preferences.enabled
                 and self.reminder_preferences.delivery != 'desktop' and self.reminder_controller else 0)
        self.tray.set_unread(count)
        title = f'Reminders · {count} unread' if count else 'Reminders'
        button = self.reminder_button
        button.setAccessibleName(title)
        button.setToolTip(title)
        button.setProperty('statusTitle', title)
        name = 'reminders_unread' if count else 'reminders'
        if name != button.property('iconName'):
            from .icons import icon
            button.setProperty('iconName', name)
            button.setIcon(icon(name, button.property('interfaceIconColor')))

    def _reminder_problem(self, message):
        previous = self._reminder_issue
        self._reminder_issue = self.report_error(message, title='Event notifications',
                                                action_label='Notification settings…',
                                                action=lambda: self.show_preferences('notifications')) if message else None
        if previous and previous != self._reminder_issue:
            self.dismiss_error(previous)

    def _reminder_availability(self, *_):
        if self._reminder_preferences_dialog:
            desktop = self.reminder_controller.desktop_available if self.reminder_controller else None
            self._reminder_preferences_dialog.set_reminder_availability(desktop, self.tray.available())

    def apply_reminder_preferences(self, value):
        self._reminder_settings_changed(value)
        if self.reminder_controller:
            self.reminder_controller.reload_settings()

    def _reminder_settings_changed(self, value):
        self.reminder_preferences = value
        if value.close_behavior != 'tray' and self._hidden_to_tray:
            self.restore_workspace()
        self.tray.set_enabled(value.close_behavior == 'tray')
        self._reminder_badge()

    def show_reminders(self):
        from .reminder_dialog import ReminderDialog
        if self._reminder_dialog is None:
            dialog = self._reminder_dialog = ReminderDialog(self._start_reminders(), self)
            def closed():
                self._reminder_dialog = None
                dialog.deleteLater()
            dialog.finished.connect(closed)
        self._reminder_dialog.show()
        self._reminder_dialog.raise_()
        self._reminder_dialog.activateWindow()

    def show_preferences(self, category=None, *, calendar_id=None):
        if self.occurrence_picker:
            return
        dialog = PreferencesDialog(self.preferences, self,
                                   bindings=self.bindings, default_bindings=DEFAULT_BINDINGS,
                                   store=self.store, credentials=self.credentials, executor=self.executor,
                                   allow_remote=not self.demo_mode,
                                   reminder_preferences=load_reminder_preferences(self.store),
                                   reminder_clock=self.reminder_controller.now if self.reminder_controller else now)
        self._reminder_preferences_dialog = dialog
        self._reminder_availability()
        dialog.remindersApplied.connect(self.apply_reminder_preferences)
        def test_reminder(draft):
            controller = self._start_reminders()
            if not self._delivery_allowed:
                page = dialog.notification_page
                page.test_result.setText('Test delivery is disabled in this workspace.')
                page.test_result.show()
                return
            controller.test_notification(draft)
        dialog.reminderTestRequested.connect(test_reminder)
        if self.reminder_controller:
            self.reminder_controller.testNotificationShown.connect(dialog.show_test_reminder)
        dialog.applied.connect(self.apply_preferences)
        dialog.calendars_changed.connect(self.preferences_sources_changed)
        dialog.credential_requested.connect(self.save_source_credentials)
        if category:
            dialog.set_category(category)
        if calendar_id is not None:
            dialog.source_editor.select_calendar(calendar_id)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.apply_preferences(dialog.result_preferences, dialog.result_bindings)
        finally:
            self._reminder_preferences_dialog = None
            dialog.finish_sources()
            dialog.deleteLater()

    def preferences_sources_changed(self):
        self.selection.replace([event for event in self.selection.refs
                                if (calendar := self.store.get_calendar(event.calendar_id)) and calendar.enabled])
        self.refresh(calendars=True)
        if self.engine and not self._source_credential_saves:
            self.engine.sync_now()

    def save_source_credentials(self, calendar_id, password, remember):
        if self.engine:
            engine = self.engine
            future = engine.set_password(calendar_id, password, remember=remember)
            self._source_credential_saves.add(future)
            future.add_done_callback(lambda result: self.tasks.put(('account_credentials', result)))
        else:
            calendar = self.store.get_calendar(calendar_id)
            if calendar is not None:
                future = self.executor.submit(self.credentials.save, calendar, password, remember=remember)
                future.add_done_callback(lambda result: self.tasks.put(('credentials', result)))

    def apply_preferences(self, preferences, bindings):
        """Apply dialog choices once, shared by live Apply and Save."""
        bindings = normalize_bindings(bindings)
        previous = self.preferences
        preferences_changed = preferences != previous
        bindings_changed = bindings != self.bindings
        if not preferences_changed and not bindings_changed:
            return False
        self.preferences = preferences
        if preferences_changed:
            self.preferences.save(self.store)
        if bindings_changed:
            self.bindings = bindings
            self.store.set_setting('keybindings', self.bindings)
            self.install_mode_shortcuts()
        locale = self.preferences.qt_locale()
        if locale != self.locale():
            self.setLocale(locale)
        palette = widget_palette(self.preferences)
        if palette != self.palette():
            self.setPalette(palette)
        style = stylesheet(self.preferences.font_scale, self.preferences)
        if style != self.styleSheet():
            self.setStyleSheet(style)
        if ((previous.auto_sync_enabled, previous.sync_interval_minutes)
                != (preferences.auto_sync_enabled, preferences.sync_interval_minutes)):
            self.configure_auto_sync()
        self.refresh(calendars=True, presentation_only=True)
        return True

    def set_creation_calendar(self, calendar_id):
        self.store.set_default_calendar(calendar_id)
        self.refresh_calendar_list(self.store.list_calendars())
        self.update_creation_target()

    def reorder_calendars(self, calendar_ids):
        self.store.set_calendar_order(calendar_ids)
        self.refresh_calendar_list(self.store.list_calendars())

    def reorder_calendar_groups(self, calendar_ids, main_ids):
        try:
            self.store.set_calendar_layout(calendar_ids, main_ids)
        except (ValueError, sqlite3.Error) as error:
            self.report_error(str(error), title='Calendar list could not be saved')
        self.refresh_calendar_list(self.store.list_calendars())

    def calendar_menu(self, calendar_id, point):
        if self.occurrence_picker:
            return
        calendar = self.store.get_calendar(calendar_id)
        if calendar is None:
            return
        row = self.calendar_rows.get(calendar_id)
        popup = self.calendar_list.popup
        # Keep overflow actions in the panel's Qt ownership chain, including
        # the menu's separate popup window and any submenus it may contain.
        parent = popup if popup.isVisible() and row is not None and popup.isAncestorOf(row) else self
        menu = QMenu(parent)
        if calendar.kind != 'ics' and not calendar.read_only:
            action = menu.addAction('Create events in this calendar', lambda: self.set_creation_calendar(calendar.id))
            action.setCheckable(True)
            default = self.store.get_default_calendar()
            action.setChecked(bool(default and default.id == calendar.id))
        menu.addAction('Edit calendar…', lambda: self.add_calendar(calendar))
        menu.addAction('Reminder settings…', lambda: self.show_preferences('sources', calendar_id=calendar.id))
        menu.addSeparator()
        if calendar.kind != 'ics' and not calendar.read_only:
            menu.addAction('Import .ics here…', lambda: self.import_ics(calendar.id))
        menu.addAction('Export .ics…', lambda: self.export_ics(calendar.id))
        try:
            menu.exec(point)
        finally:
            menu.deleteLater()

    def configure_auto_sync(self):
        if self.engine and not self.demo_mode and self.preferences.auto_sync_enabled:
            self.sync_timer.start(self.preferences.sync_interval_minutes * 60_000)
        else:
            self.sync_timer.stop()

    def startup_sync(self):
        if not self._closed and self.engine and not self.demo_mode and self.preferences.auto_sync_enabled:
            self.sync_now()

    def scroll_to_morning(self):
        self.fit_calendar()

    def fit_calendar(self):
        if not self._closed and self.view in ('day', 'week'):
            # Leave one pixel for integer rounding before Qt sees the minimum
            # size. Clamping afterward can repeatedly show/hide a scrollbar.
            height = max(1, self.scroll.viewport().height() - 1)
            self.canvas.fit_to_viewport(height, full_day=self.full_day)
            self.sync_week_columns()

    def sync_week_columns(self):
        """Reserve the same trailing scrollbar space in month and week views."""
        if self._closed:
            return
        trailing = max(self.scroll.verticalScrollBar().sizeHint().width(),
                       self.all_day_scroll.verticalScrollBar().sizeHint().width())
        width = self.stack.contentsRect().width() - trailing
        if width <= self.canvas.gutter:
            return
        for widget in (self.header, self.canvas, self.all_day_canvas, self.month):
            if widget.maximumWidth() != width:
                widget.setMaximumWidth(width)

    def toggle_full_day(self):
        if self.view not in ('day', 'week'):
            return
        self.full_day = not self.full_day
        self.full_day_button.setChecked(self.full_day)
        self.store.set_setting('show_full_day', self.full_day)
        self.fit_calendar()

    def toggle_calendar(self, cid, checked):
        self.store.set_calendar_visible(cid, checked)
        self.refresh()

    def set_view(self, view):
        self.anchor = self.selected_day
        self.view = view
        self.refresh()

    def go_date(self, day):
        self.select_day(day, reveal=True)

    def select_day(self, day, reveal=False, clear_event=True):
        self.selected_day = day
        if clear_event:
            self._search_selection_active = False
            self._search_row_ids.clear()
            self.selection.clear()
            self.selected_id = None
            for widget in self.event_surfaces:
                widget.selected_id = None
        if reveal:
            self.anchor = day
            self.refresh()
        else:
            self.mini.setSelectedDate(QDate(day.year, day.month, day.day))
            for widget in self.day_surfaces:
                widget.set_selected_day(day)
            self.sync_selection()
            self.update_hints()

    def open_day(self, day):
        self.select_day(day)
        self.set_view('day')

    def open_month(self, day):
        self.select_day(day)
        self.set_view('month')

    def open_week(self, day):
        self.select_day(day)
        self.set_view('week')

    def today(self):
        self.go_date(now().date())

    def navigate(self, direction):
        if self.view in ('day', 'week'):
            for source in (self.canvas, self.all_day_canvas):
                if source.drag_kind() == 'move':
                    return self.navigate_drag_period(direction, source)
        self._search_selection_active = False
        self._search_row_ids.clear()
        self.selection.clear()
        self.selected_id = None
        if self.view == 'year':
            year = min(9998, max(1, self.anchor.year + direction))
            day = min(self.selected_day.day, monthlib.monthrange(year, self.selected_day.month)[1])
            self.anchor = self.selected_day = self.selected_day.replace(year=year, day=day)
        elif self.view == 'month':
            value = self.anchor.year * 12 + self.anchor.month - 1 + direction
            year, month = divmod(value, 12)
            self.anchor = self.anchor.replace(year=year, month=month + 1, day=min(self.anchor.day, monthlib.monthrange(year, month + 1)[1]))
            self.selected_day = self.anchor.replace(day=min(self.selected_day.day, monthlib.monthrange(year, month + 1)[1]))
        else:
            shift = timedelta(days=direction * (7 if self.view == 'week' else 1))
            self.anchor += shift
            self.selected_day += shift
        self.refresh()

    def navigate_drag_period(self, direction, source=None):
        """Page an event move without replacing its source selection or grab."""
        source = self.canvas if source is None else source
        if (self._closed or self.view not in ('day', 'week') or direction not in (-1, 1)
                or source not in (self.canvas, self.all_day_canvas) or source.drag_kind() != 'move'):
            return False
        shift = timedelta(days=direction * (7 if self.view == 'week' else 1))
        try:
            anchor, selected = self.anchor + shift, self.selected_day + shift
            first = self.preferences.week_start(anchor) if self.view == 'week' else anchor
            last = first + timedelta(days=6 if self.view == 'week' else 0)
            # View queries have an exclusive midnight endpoint after the last
            # day. Check it before changing either the calendar or the gesture.
            last + timedelta(days=1)
        except (OverflowError, ValueError):
            return False
        with source.preserve_drag():
            if self.occurrence_picker:
                self.occurrence_picker.retain_drag_event(source.drag_event())
            self.anchor, self.selected_day = anchor, selected
            self.refresh()
        source.update_drag_preview()
        return True

    @property
    def local_issues(self):
        review = (self._failed_review_issue,) if self._failed_review_issue else ()
        return (*review, *self._local_issues.values(), *(issue for _, issue in self._failed_imports.values()))

    @property
    def _local_issue_count(self):
        return len(self._local_issues) + len(self._failed_imports) + bool(self._failed_review_issue)

    def report_error(self, message, *, title='Action failed', action_label='', action=None, close_on_action=True):
        if not message:
            return
        for issue in self._local_issues.values():
            if issue.title == title and issue.details == str(message):
                return issue.key
        self._issue_sequence += 1
        key = 'local:' + str(self._issue_sequence)
        self._local_issues[key] = StatusIssue(key, title, str(message), action_label, action,
                                             lambda: self.dismiss_error(key), close_on_action)
        while len(self._local_issues) > 50:
            self._local_issues.popitem(last=False)
        self.update_sync_status()
        return key

    def dismiss_error(self, key):
        self._local_issues.pop(key, None)
        self.update_sync_status()

    def create_event(self, start=None, end=None, all_day=False):
        if self.occurrence_picker:
            if start is not None:
                self.occurrence_picker.add(start, self.all_day_canvas if all_day else self.canvas, end=end)
            return
        if start is None:
            start = at(self.selected_day, 0 if all_day else min(now().hour + 1, 23))
        if all_day:
            end = end or start + timedelta(days=1)
        elif end is None:
            end = add_elapsed(start, timedelta(minutes=self.preferences.default_event_duration_minutes))
        self._editor_request += 1
        default = self.store.get_default_calendar()
        dialog = EventDialog(self.store.list_calendars(), start, end, parent=self, preferences=self.preferences,
                             default_calendar_id=default.id if default else None, scope_bindings=self.bindings,
                             reminder_preferences=load_reminder_preferences(self.store))
        try:
            dialog.all_day.setChecked(all_day)
            if self.exec_event_dialog(dialog) == QDialog.DialogCode.Accepted:
                events = tuple(dialog.result_events)
                def created(_result):
                    for event in events:
                        calendar = self.store.get_calendar(event.calendar_id)
                        if calendar and not calendar.visible:
                            self.store.set_calendar_visible(calendar.id, True)
                    self.refresh(calendars=True)
                self.apply_events('Create ' + str(len(events)) + ' event(s)', events, on_success=created)
        finally:
            dialog.deleteLater()

    def exec_event_dialog(self, dialog):
        """A picker returns to the same form without saving or cancelling it."""
        from .occurrence_picker import CalendarOccurrencePicker
        while not self._closed:
            result = dialog.exec()
            if result != getattr(dialog, 'PICK_OCCURRENCES', 3):
                return result
            picker = CalendarOccurrencePicker(self, dialog)
            if not picker.run():
                return QDialog.DialogCode.Rejected
        return QDialog.DialogCode.Rejected

    def finish_occurrence_picking(self):
        if self.occurrence_picker:
            self.occurrence_picker.finish()

    def confirm_placement(self, target=None, source=None):
        if self.occurrence_picker:
            self.occurrence_picker.add(target, source)
        else:
            self.confirm_paste()

    def create_all_day_event(self, start=None, end=None):
        self.create_event(start, end, all_day=True)

    def apply_events(self, label, events=(), delete_ids=(), *, on_success=None):
        if self.occurrence_picker:
            return
        events, delete_ids = tuple(events), tuple(delete_ids)
        return self.write_database(lambda writer: writer.apply(label, upserts=events, delete_ids=delete_ids),
                                   on_success=on_success)

    def event_by_id(self, event_id):
        if self.occurrence_picker and (event := self.occurrence_picker.event_by_id(event_id)) is not None:
            return event
        event = self.store.get_occurrence(event_id) if event_id else None
        if event and not event.series_id and event.recurring:
            cached = self.results.result_event(event_id)
            if cached is not None:
                current = self.store.get_occurrence(cached.id)
                if current is not None:
                    return current
            visible = self.visible_events_for_sources({event.id})
            if visible:
                return min(visible, key=lambda value: value.start.timestamp())
            from .recurrence import expand_event
            start = now()
            occurrences = expand_event(event, start, start + timedelta(days=732))
            if not occurrences:
                occurrences = expand_event(event, event.start, event.start + timedelta(days=1))
            return occurrences[0] if occurrences else None
        return event

    def visible_event_by_id(self, identity):
        if self.occurrence_picker and (event := self.occurrence_picker.event_by_id(identity)) is not None:
            return event
        resolver = getattr(self.visible_events, 'event_by_id', None)
        return (resolver(identity) if resolver is not None else
                next((event for event in self.visible_events if event.id == identity), None))

    def visible_events_for_sources(self, identifiers):
        resolver = getattr(self.visible_events, 'for_sources', None)
        return (resolver(identifiers) if resolver is not None else
                [event for event in self.visible_events if (event.series_id or event.id) in identifiers])

    def operation_scope(self, modifiers=None):
        return 'single' if self._search_selection_active else self.selection.scope

    def set_selection_mode(self, scope):
        if self.occurrence_picker:
            return
        if scope != 'group':
            converted = [self.search_result_event(value.id) if value.recurring and not value.series_id else value
                         for value in self.selection.refs]
            self.selection.replace(value for value in converted if value is not None)
        if self._search_selection_active:
            self._search_selection_active = False
            self._search_row_ids.clear()
        self.selection.set_scope(scope)
        self.store.set_setting('selection_mode', scope)
        self.sync_selection()
        self.update_scope_hint()

    def install_mode_shortcuts(self):
        for shortcut in getattr(self, 'mode_shortcuts', ()):
            shortcut.setEnabled(False)
            shortcut.deleteLater()
        self.mode_shortcuts = []
        for name, mode in (('scope_single', 'single'), ('scope_all', 'group'), ('scope_following', 'future')):
            sequences = shortcut_sequences(self.bindings.get(name, ''))
            if sequences:
                shortcut = QShortcut(self)
                shortcut.setKeys(sequences)
                shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
                shortcut.activated.connect(lambda value=mode: self.set_selection_mode(value))
                self.mode_shortcuts.append(shortcut)

    def sync_selection(self):
        if self.occurrence_picker:
            self.occurrence_picker.apply_selection()
            return
        try:
            self.selected_ids = affected_visible(self.store, self.selection.refs, self.operation_scope(), self.visible_events)
        except (ValueError, KeyError, OverflowError):
            self.selected_ids = set()
        self.selected_id = self.selection.primary.id if self.selection.primary else None
        for widget in self.event_surfaces:
            widget.selected_id = self.selected_id
            widget.set_selection(self.selected_ids)
            if hasattr(widget, 'set_primary_selection'):
                widget.set_primary_selection(self.selection.ids)
            widget.set_scope(self.operation_scope())
        self.sync_search_selection()
        self.update_scope_hint()
        self.export_selection_button.setEnabled(bool(self.selection.refs))

    def sync_search_selection(self):
        self.results.set_primary_selection(self._search_row_ids if self._search_selection_active else self.selection.ids)
        if self.results.agenda_mode:
            try:
                targets = [event for _, event in self.results.selection_targets()]
                identifiers = affected_visible(self.store, self.selection.refs, self.operation_scope(), targets)
            except (ValueError, KeyError, OverflowError):
                identifiers = set()
            self.results.set_row_selection(identifiers)
            return
        if self._search_selection_active:
            self.results.set_row_selection(self._search_row_ids)
            return
        identifiers = set()
        for reference in self.selection.refs:
            if reference.series_id and self.selection.scope == 'group':
                identifiers.add(reference.series_id)
            else:
                identifiers.add(reference.id)
        self.results.set_row_selection(identifiers)

    def update_scope_hint(self, modifiers=None):
        scope = self.selection.scope
        for mode, button in self.selection_buttons.items():
            button.setChecked(mode == scope)

    def remember_selection_for_gesture(self, event_id):
        self._gesture_selection = (self.selection.refs, self.selection.scope, self._search_selection_active,
                                   set(self._search_row_ids))

    def edit_from_double_click(self, event_id, modifiers=None):
        event = self.event_by_id(event_id)
        if event and self._gesture_selection:
            refs, scope, searching, rows = self._gesture_selection
            if event.id in affected_visible(self.store, refs, 'single' if searching else scope, [event]):
                self.selection.replace(refs)
                self.selection.set_scope(scope)
                self._search_selection_active, self._search_row_ids = searching, rows
                self.sync_selection()
        self._gesture_selection = None
        self.edit_event(event_id)



    def edit_event(self, event_id=None, group=None, scope=None):
        if self.occurrence_picker:
            return
        event = self.event_by_id(event_id or self.selected_id or '')
        if event is None:
            return
        refs = self.operation_references(event)
        scope = scope or (('group' if group else 'single') if group is not None else self.operation_scope())
        dialog_scope = ('group' if self._search_selection_active and self.selection.primary
                        and self.selection.primary.recurring and not self.selection.primary.series_id else scope)
        self._request_editor(event, refs, scope, dialog_scope)

    def _request_editor(self, event, refs, scope, dialog_scope, *, guard=None, occurrence_refs=None,
                        inspect_read_only=False):
        """Load an explicit event selection, also supporting a canonical All-scope root."""
        if self._closed or self.occurrence_picker or self._editor_active:
            return
        self._editor_request += 1
        if self._editor_future is not None:
            self._editor_future.cancel()
        request = self._editor_request
        context = self._database_context()
        refs = tuple(refs)
        occurrences = occurrence_refs if occurrence_refs is not None else tuple(value for ref in refs if (value := (
            self.search_result_event(ref.id) if ref.recurring and not ref.series_id else ref)) is not None)
        args = event, refs, occurrences
        def ready(read_snapshot):
            if inspect_read_only and guard is not None and self._reminder_busy() and not self._closed:
                self._after_reminder_interaction(lambda: ready(read_snapshot), self._reminder_request)
                return
            if (request != self._editor_request or self._closed or self.occurrence_picker or self._editor_active
                    or self._database_context() != context or QApplication.activeModalWidget() is not None
                    or guard is not None and not guard(self.store)):
                return
            self._editor_active = True
            try:
                self._open_editor(scope, dialog_scope, *read_snapshot(), inspect_read_only=inspect_read_only, guard=guard)
            finally:
                self._editor_active = False
        if self.store.path == ':memory:':
            families = _read_editor_families(self.store, refs)
            if all(v.alarms is not None and all(p.get('alarms') is not None for p in v.recurrence_overrides.values())
                   for v in families):
                try:
                    ready(lambda: _prepare_editor(families, *args))
                except (ValueError, KeyError, OverflowError) as error:
                    self.report_error(str(error))
                return
            future = self._editor_executor.submit(_prepare_editor, families, *args)
        else:
            future = self._editor_executor.submit(_read_file_editor, self.store.path, *args)
        self._watch_editor_read(future, ready, reminder=inspect_read_only and guard is not None)

    def _watch_editor_read(self, future, ready, *, reminder=False):
        if reminder:
            self._reminder_future = future
        else:
            self._editor_future = future
        future.editor_ready = ready
        future.add_done_callback(self._publish_editor_read)

    def _publish_editor_read(self, future):
        if not self._closed and isValid(self):
            try:
                self._editorReadReady.emit(future)
            except RuntimeError:
                if isValid(self):
                    raise

    @Slot(object)
    def _finish_editor_read(self, future):
        if self._closed:
            return
        if future is self._reminder_future:
            self._reminder_future = None
        elif future is self._editor_future:
            self._editor_future = None
        else:
            return
        try:
            # The GUI rechecks the request context before consuming either outcome.
            future.editor_ready(future.result)
        except (ValueError, KeyError, OverflowError, sqlite3.Error, OSError) as error:
            self.report_error(str(error))

    def _open_editor(self, scope, dialog_scope, event, refs, occurrences, expected, *, inspect_read_only=False, guard=None):
        families = EditorFamilies(expected)
        series = families.get_event(event.series_id)
        dialog = None
        try:
            members = selection_roots(families, refs, scope)
            read_only = any(not self.event_writable(member) for member in members)
            if read_only and not inspect_read_only:
                raise ValueError('This selection contains a read-only event. Copy it into a writable calendar to edit it.')
            dialog = EventDialog(self.store.list_calendars(), event.start, event.end, event, self,
                                 preferences=self.preferences, edit_scope=dialog_scope, series=series,
                                 scope_bindings=self.bindings, reminder_preferences=load_reminder_preferences(self.store),
                                 selected_refs=refs, selected_families=families, occurrence_refs=occurrences,
                                 common_fields_only=len({value.series_id or value.id for value in refs}) > 1)
            if read_only:
                from .dialogs import inspect_read_only_event
                inspect_read_only_event(dialog)
                return
            mode_changes = []
            def change_editor_mode(value):
                mode_changes.append(value)
                self.set_selection_mode(value)
            dialog.mode_changed.connect(change_editor_mode)
            if len(refs) > 1:
                dialog.setWindowTitle(f'Edit {len(refs)} selections')
            if self.exec_event_dialog(dialog) != QDialog.DialogCode.Accepted:
                return
            if guard is not None and not guard(self.store):
                return
            if mode_changes:
                scope = dialog.scope.currentData()
                if scope not in ('group', dialog_scope):
                    refs = occurrences
                self.set_selection_mode(scope)
            edited = dialog.result_events[0]
            reference = dialog.edit_reference
            expected_starts = (self.reanchored_selection_starts(refs, scope, reference, edited, families=families)
                               if not dialog.schedule_replacement else {})
            alarm_edit = dialog.alarm_edit()
            replacement = dialog.schedule_replacement
            calendar_changed = bool(getattr(dialog, 'calendar_change_requested', False))
            calendar_id = dialog.calendar.currentData() if calendar_changed else None
            refs, expected = tuple(refs), tuple(expected)
            zone = local_zone()
            edited_start = edited.start if edited.all_day else edited.start.astimezone(zone)
            reference_start = reference.start if reference.all_day else reference.start.astimezone(zone)
            event_start = event.start if event.all_day else event.start.astimezone(zone)
            shift = edited_start.replace(tzinfo=None) - reference_start.replace(tzinfo=None)
            target = (event_start.replace(tzinfo=None) + shift).replace(tzinfo=edited_start.tzinfo, fold=edited_start.fold)
            target = expected_starts.get(event.id, target)
            def save(writer):
                if guard is not None and not guard(writer):
                    raise ValueError('This reminder belongs to an earlier version of the event.')
                operation = writer.edit_selection(refs, scope, reference, edited, replace_schedule=replacement,
                                                  calendar_id=calendar_id, expected_masters=expected, alarm_edit=alarm_edit)
                return writer.created_event_ids(operation)
            def saved(created_ids):
                destination = self.store.get_calendar(edited.calendar_id)
                if destination and not destination.visible and (edited.calendar_id != reference.calendar_id or calendar_changed):
                    self.store.set_calendar_visible(destination.id, True)
                self.reselect_after_operation(refs, target, created_ids, shift,
                                             expected_starts=expected_starts, all_day=edited.all_day)
            self.write_database(save, on_success=saved, force_async=self.store.path != ':memory:')
        except (ValueError, KeyError, OverflowError) as exc:
            self.report_error(str(exc))
        finally:
            if dialog is not None:
                dialog.deleteLater()

    def event_writable(self, event):
        if self.occurrence_picker:
            return event.id in self.occurrence_picker.events
        calendar = self.store.get_calendar(event.calendar_id)
        return bool(calendar and calendar.enabled and calendar.kind != 'ics' and not calendar.read_only and not event.read_only)


    def select_event(self, event_id, day=None, additive=False):
        if self.occurrence_picker and self.occurrence_picker.event_by_id(event_id):
            self.occurrence_picker.select(event_id)
            return
        event = self.visible_event_by_id(event_id) or self.event_by_id(event_id)
        if event is None:
            return
        self._search_selection_active = False
        self._search_row_ids.clear()
        self.selection.select(event, additive=additive,
                              master=(self.store.get_event(event.series_id or event.id)
                                      if additive and self.selection.scope == 'future' else None))
        self.selected_day = day or (event.start.date() if event.all_day else event.start.astimezone(local_zone()).date())
        self.mini.setSelectedDate(QDate(self.selected_day.year, self.selected_day.month, self.selected_day.day))
        self.sync_selection()
        self.update_hints()

    def operation_references(self, event):
        if self.selection.refs and event.id in affected_visible(self.store, self.selection.refs, self.operation_scope(), [event]):
            return self.selection.refs
        return (event,)

    @staticmethod
    def reanchored_reference_start(master, reference, target):
        """Follow an instruction's identity when calendar clipping is nonlinear."""
        from .recurrence import event_zone, key_datetime, recurrence_key, relative_reanchor_map
        zone = event_zone(master)
        wall = lambda value: (value.replace(tzinfo=None) if master.all_day else
                              value.astimezone(zone).replace(tzinfo=None))
        shift = (timedelta(days=(target.date() - reference.start.date()).days) if master.all_day else
                 wall(target) - wall(reference.start))
        start = (wall(master.start) + shift).replace(tzinfo=zone, fold=master.start.fold)
        mapping = relative_reanchor_map(master, start)
        key = reference.recurrence_id or recurrence_key(reference.start, reference.all_day,
                                                       floating_time=reference.floating_time)
        return key_datetime(mapping[key], master) if mapping is not None and key in mapping else target

    def reanchored_selection_starts(self, refs, scope, reference, edited, *, families=None):
        """Resolve selected logical slots before their source resources change."""
        from .recurrence import event_zone
        from .event_clipboard import calendar_day_delta
        from .selection import is_whole_root
        from .series_operations import partition_series
        result = ({item.id: item.start + timedelta(days=calendar_day_delta(reference, edited.start))
                   for item in refs if item.all_day or reference.all_day}
                  if reference.all_day == edited.all_day else {})
        families = families or self.store
        for root in selection_roots(families, refs, scope):
            root_scope = 'group' if is_whole_root(root) else scope
            master = families.get_event(root.series_id or root.id)
            if root_scope == 'single' or master is None or reference.all_day != edited.all_day:
                continue
            if root_scope == 'future' and master.recurring:
                _, master = partition_series(master, root)
            if master is None:
                continue
            zone = event_zone(master)
            wall = lambda value: (value.replace(tzinfo=None) if master.all_day else
                                  value.astimezone(zone).replace(tzinfo=None))
            shift = (timedelta(days=calendar_day_delta(reference, edited.start)) if master.all_day or reference.all_day else
                     wall(edited.start) - wall(reference.start))
            for item in (*refs, reference):
                if (item.series_id or item.id) != (root.series_id or root.id):
                    continue
                target = (wall(item.start) + shift).replace(tzinfo=zone, fold=item.start.astimezone(zone).fold)
                result[item.id] = self.reanchored_reference_start(master, item, target)
        return result

    def reselect_after_operation(self, refs, target, created_ids, shift=None, *, expected_starts=None, all_day=None):
        self.selection.clear()
        self.selected_id = None
        all_day = refs[-1].all_day if all_day is None and refs else bool(all_day)
        self.anchor = self.selected_day = target.date() if all_day else target.astimezone(local_zone()).date()
        self.refresh()
        allowed = created_ids | {value.series_id or value.id for value in refs}
        choices = self.visible_events_for_sources(allowed)
        selected = []
        for reference in refs:
            expected = reference.start if reference.all_day else reference.start.astimezone(local_zone())
            if shift is not None:
                expected = (expected.replace(tzinfo=None) + shift).replace(tzinfo=local_zone(), fold=expected.fold)
            else:
                expected = target
            expected = (expected_starts or {}).get(reference.id, expected)
            available = [value for value in choices if value.id not in {item.id for item in selected}]
            if available:
                same_resource = [value for value in available if (value.series_id or value.id) == (reference.series_id or reference.id)]
                exact = [value for value in available if abs(value.start.timestamp() - expected.timestamp()) < .000001]
                identity_exact = [value for value in exact if value.id == reference.id]
                same_exact = [value for value in exact if value in same_resource]
                value = min(identity_exact or same_exact or exact or same_resource or available,
                            key=lambda item: abs(item.start.timestamp() - expected.timestamp()))
                if reference.recurring and not reference.series_id:
                    value = self.store.get_event(value.series_id or value.id) or value
                selected.append(value)
        self.selection.replace(selected)
        self.sync_selection()
        if self.selected_id:
            self.ensure_event_visible(self.selected_id)

    def ensure_event_visible(self, event_id):
        """Keep the current scroll unless the selected event is outside it."""
        if self.view == 'year':
            self.year_scroll.parentWidget().layout().activate()
            rect = self.year.ensure_event_visible(event_id)
            if rect is not None:
                self.year_scroll.ensureVisible(round(rect.center().x()), round(rect.center().y()), 12, 12)
            return
        if self.view == 'month':
            return
        self.scroll.parentWidget().layout().activate()
        rects = [rect for rect, event in self.canvas.rects() if event.id == event_id]
        if not rects:
            return
        bar = self.scroll.verticalScrollBar()
        top, height = bar.value(), self.scroll.viewport().height()
        rect = min(rects, key=lambda value: abs(value.top() - top))
        margin = 8
        if rect.top() < top + margin:
            bar.setValue(max(0, math.floor(rect.top() - margin)))
        elif rect.bottom() > top + height - margin:
            bar.setValue(math.ceil(rect.bottom() - height + margin))

    def move_event(self, event_id, start, end, scope=None, reference=None, copy=False):
        if self.occurrence_picker:
            self.occurrence_picker.move(reference or self.occurrence_picker.event_by_id(event_id), start, end)
            return
        event = reference or self.event_by_id(event_id)
        if event is None:
            return
        refs = tuple(self.operation_references(event))
        scope = scope or self.operation_scope()
        try:
            EventDialog.validate_time(start)
            EventDialog.validate_time(end)
            expected_starts = self.reanchored_selection_starts(refs, scope, event, replace(event, start=start, end=end))
            self.clear_drag_preview()
            if copy:
                # Copy preparation is a read-only snapshot; persistence goes
                # through the same command queue as a normal paste.
                result = self.store.move_selection(refs, scope, event, start, end, copy=True)
                self.persist_copies(result, expected_starts.get(event.id, start), 'Copy selected events', all_day=event.all_day)
            else:
                shift = start.astimezone(local_zone()).replace(tzinfo=None) - event.start.astimezone(local_zone()).replace(tzinfo=None)
                def move(writer):
                    operation = writer.move_selection(refs, scope, event, start, end)
                    return writer.created_event_ids(operation)
                def moved(created_ids):
                    self.reselect_after_operation(refs, expected_starts.get(event.id, start), created_ids, shift,
                                                 expected_starts=expected_starts, all_day=event.all_day)
                self.write_database(move, on_success=moved)
        except (ValueError, KeyError, OverflowError) as exc:
            self.clear_drag_preview()
            self.report_error(str(exc))

    def preview_drag(self, event_id, start, end, modifiers):
        if self.occurrence_picker:
            self.occurrence_picker.drag_preview(event_id, start, end)
            return
        scope = self.operation_scope()
        selection_state = self.selection.refs, self._events_revision
        try:
            if (self._drag_selection != selection_state or self._drag_preview_request is None or self._drag_preview_request[0] != event_id
                    or self._drag_placement is None or self._drag_placement.scope != scope):
                event = self.event_by_id(event_id)
                if event is None:
                    return
                selection = self.capture_events(event, scope)
                self._drag_placement = PastePlacement(selection, event.calendar_id, start, scope)
                self._drag_selection = selection_state
            placement = self._drag_placement
            self._drag_preview_request = event_id, start, end, modifiers
            copying = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
            if copying:
                calendar = self.store.get_default_calendar()
                if calendar is None or calendar.read_only or calendar.kind == 'ics':
                    raise ValueError('Choose a writable calendar for the copied events.')
                placement.calendar_id = calendar.id
            placement.update(start, preserve_calendars=not copying)
            if placement.error:
                raise ValueError(placement.error)
            days = self.dates()
            self._drag_preview_events = placement.visible(at(days[0]), at(days[-1] + timedelta(days=1)))
            self.render_placement()
        except (ValueError, KeyError, OverflowError) as exc:
            self.report_error(str(exc))

    def clear_drag_preview(self):
        if self.occurrence_picker:
            self.occurrence_picker.preview = []
            self.occurrence_picker.release_drag_event()
        self._drag_preview_events = []
        self._drag_preview_request = None
        self._drag_placement = None
        self._drag_selection = None
        self.render_placement()
        self.fit_calendar()

    def reject_drag(self, message):
        self.clear_drag_preview()
        self.report_error(message)

    def delete_event(self, event_id=None, group=None, scope=None):
        if self.occurrence_picker:
            return
        event = self.event_by_id(event_id or self.selected_id or '')
        if event is None:
            return
        scope = scope or (('group' if group else 'single') if group is not None else self.operation_scope())
        try:
            row = self.results.currentRow()
            refs = tuple(self.operation_references(event))
            def deleted(_result):
                self.selection.clear()
                self._search_selection_active = False
                self._search_row_ids.clear()
                self.selected_id = None
                self.refresh()
                if self.search.text() and self.results.count():
                    self.results.setCurrentRow(min(max(row, 0), self.results.count() - 1))
            self.write_database(lambda writer: writer.delete_selection(refs, scope), on_success=deleted)
        except (ValueError, KeyError, OverflowError) as exc:
            self.report_error(str(exc))

    def capture_events(self, event, scope):
        return capture_selection(self.store, self.operation_references(event), scope,
                                 view_origin=self.dates()[0], view_kind=self.view, reference=event)

    def copy_event(self, event_id=None, scope=None):
        if self.occurrence_picker:
            return
        event = self.event_by_id(event_id or self.selected_id or '')
        if event is None:
            return
        try:
            from .ics import export_ics
            selection = self.capture_events(event, scope or self.operation_scope())
            mime = QMimeData()
            mime.setData(EVENT_MIME, selection.to_bytes())
            portable = selection.instantiate('group', selection.reference.start, selection.masters[0].calendar_id)
            data = export_ics(portable)
            mime.setData('text/calendar', data)
            mime.setText(data.decode('utf-8'))
            QApplication.clipboard().setMimeData(mime)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            self.report_error(str(exc))

    def read_event_clipboard(self):
        from .event_clipboard import EventClipboard, MAX_CLIPBOARD_BYTES
        from .ics import parse_ics
        from .recurrence import recurrence_set, occurrence
        mime = QApplication.clipboard().mimeData()
        if mime is None:
            raise ValueError('Copy a calendar event before pasting.')
        if mime.hasFormat(EVENT_MIME):
            return EventClipboard.from_bytes(bytes(mime.data(EVENT_MIME)))
        data = bytes(mime.data('text/calendar')) if mime.hasFormat('text/calendar') else mime.text().encode('utf-8')
        if len(data) > MAX_CLIPBOARD_BYTES or b'BEGIN:VCALENDAR' not in data.upper():
            raise ValueError('The clipboard does not contain a calendar event.')
        masters = parse_ics(data, 'clipboard')
        if not masters:
            raise ValueError('The clipboard does not contain an event.')
        first = masters[0]
        if first.recurring:
            try:
                reference = occurrence(first, next(iter(recurrence_set(first))))
            except StopIteration as exc:
                raise ValueError('The copied series contains no occurrences.') from exc
        else:
            reference = first
        return EventClipboard.capture(masters, reference, 'group')

    def paste_target(self, selection):
        return initial_paste_target(selection, self.dates()[0], self.selected_day)

    def persist_copies(self, events, target, label, *, all_day=None):
        events = tuple(events)
        if not events:
            return
        all_day = events[0].all_day if all_day is None else all_day
        def copied(_result):
            self.selection.clear()
            self._search_selection_active = False
            self._search_row_ids.clear()
            self.selected_id = None
            for calendar_id in {event.calendar_id for event in events}:
                calendar = self.store.get_calendar(calendar_id)
                if calendar and not calendar.visible:
                    self.store.set_calendar_visible(calendar_id, True)
            self.anchor = self.selected_day = (target.date() if all_day else target.astimezone(local_zone()).date())
            self.refresh()
            ids = {event.id for event in events}
            choices = self.visible_events_for_sources(ids)
            if choices:
                same_kind = [event for event in choices if event.all_day == all_day]
                selected = min(same_kind or choices, key=lambda event: abs(event.start.timestamp() - target.timestamp()))
                by_resource = {}
                for value in choices:
                    resource = value.series_id or value.id
                    previous = by_resource.get(resource)
                    if previous is None or abs(value.start.timestamp() - target.timestamp()) < abs(previous.start.timestamp() - target.timestamp()):
                        by_resource[resource] = value
                self.selection.replace([value for value in by_resource.values() if value.id != selected.id] + [selected])
                self.sync_selection()
                self.ensure_event_visible(selected.id)
        self.apply_events(label, events, on_success=copied)

    def paste_events(self, scope=None, target=None):
        if self.occurrence_picker:
            return
        try:
            selection = self.read_event_clipboard()
            calendar = self.store.get_default_calendar()
            if calendar is None or calendar.read_only or calendar.kind == 'ics':
                raise ValueError('Select a writable calendar before pasting events.')
            self.cancel_paste()
            self.pending_paste = PastePlacement(selection, calendar.id, target or self.paste_target(selection), scope or 'group')
            self._paste_mouse_origin = QCursor.pos()
            for widget in self.day_surfaces:
                widget.placement_active = True
            self.render_placement()
            self.fit_calendar()
            self.active_canvas().setFocus()
            if self.pending_paste.error:
                self.report_error(self.pending_paste.error, title='Cannot place pasted events')
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            self.report_error(str(exc))

    def render_placement(self):
        events = self.occurrence_picker.preview if self.occurrence_picker else self._drag_preview_events
        if self.pending_paste is not None:
            days = self.dates()
            try:
                events = self.pending_paste.visible(at(days[0]), at(days[-1] + timedelta(days=1)))
            except (ValueError, OverflowError) as exc:
                events = []
                self.pending_paste.error = str(exc)
        for widget in self.event_surfaces:
            widget.set_preview(events)

    def move_paste_preview(self, target, source=None):
        if self.occurrence_picker:
            self.occurrence_picker.hover(target, source)
            return
        pending = self.pending_paste
        if pending is None or QCursor.pos() == self._paste_mouse_origin:
            return
        if source in (self.month, self.header, self.all_day_canvas, self.year):
            day = target.date()
            initial = pending.clipboard.reference.start
            if not pending.clipboard.reference.all_day:
                initial = initial.astimezone(local_zone())
            target = initial.replace(year=day.year, month=day.month, day=day.day)
        pending.moved = True
        pending.update(target)
        self.render_placement()
        if pending.error:
            self.report_error(pending.error, title='Cannot place pasted events')
        else:
            self.clear_paste_errors()

    def confirm_paste(self):
        pending = self.pending_paste
        if pending is None:
            return
        if pending.error:
            self.report_error(pending.error, title='Cannot place pasted events')
            return
        calendar = self.store.get_calendar(pending.calendar_id)
        if calendar is None or not calendar.enabled or calendar.read_only or calendar.kind == 'ics':
            self.report_error('The destination calendar is no longer writable.', title='Cannot paste events',
                              action_label='Edit calendar…', action=lambda: self.add_calendar(calendar) if calendar else self.add_calendar())
            return
        target = pending.target
        try:
            events = pending.clipboard.instantiate(pending.scope, target, pending.calendar_id)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            self.report_error(str(exc), title='Cannot paste events')
            return
        captured = pending.clipboard
        master = next((item for item in captured.masters
                       if item.id == (captured.reference.series_id or captured.reference.id)), None)
        if master is not None and (captured.exact_selection or pending.scope != 'single'):
            if not captured.exact_selection and pending.scope == 'future' and master.recurring:
                from .series_operations import partition_series
                _, master = partition_series(master, captured.reference)
            if master is not None:
                target = self.reanchored_reference_start(master, captured.reference, target)
        self.cancel_paste()
        self.persist_copies(events, target, 'Paste selected events', all_day=captured.reference.all_day)

    def cancel_paste(self):
        self.pending_paste = None
        self._paste_mouse_origin = None
        for widget in self.day_surfaces:
            widget.placement_active = False
        self.render_placement()
        self.clear_paste_errors()

    def clear_paste_errors(self):
        for key, issue in tuple(self._local_issues.items()):
            if issue.title == 'Cannot place pasted events':
                self._local_issues.pop(key)
        self.update_sync_status()

    def confirm_candidate(self, event_id=None):
        if self.occurrence_picker:
            return
        event = self.event_by_id(event_id or self.selected_id or '')
        if not event or not event.candidate:
            return
        def confirmed(_result):
            self.selection.clear()
            self.selected_id = event.series_id or event.id
            self.refresh()
            self.select_event(self.selected_id)
        self.write_database(lambda writer: writer.confirm_candidate(event), on_success=confirmed)

    def event_menu(self, event_id, point):
        if self.occurrence_picker:
            return
        event = self.event_by_id(event_id)
        if event is None:
            return
        if event.id not in affected_visible(self.store, self.selection.refs, self.selection.scope, [event]):
            self.select_event(event.id)
        menu = QMenu(self)
        menu.addAction('Edit selection', lambda: self.edit_event(event_id))
        menu.addAction('Delete selection', lambda: self.delete_event(event_id))
        menu.addAction('Copy selection', lambda: self.copy_event(event_id))
        menu.addAction('Export selection as .ics…', self.export_selection)
        modes = menu.addMenu('Selection mode')
        for label, mode in (('One event', 'single'), ('All in series', 'group'), ('This and following', 'future')):
            action = modes.addAction(label, lambda checked=False, value=mode: self.set_selection_mode(value))
            action.setCheckable(True)
            action.setChecked(mode == self.selection.scope)
        menu.addSeparator()
        menu.addAction('Paste here…', lambda: self.paste_events(target=event.start))
        if event.candidate:
            menu.addAction('Confirm this slot; remove alternatives', lambda: self.confirm_candidate(event_id))
        try:
            menu.exec(point)
        finally:
            menu.deleteLater()

    def undo(self):
        if self.occurrence_picker:
            return
        self.write_database(lambda writer: writer.undo())

    def redo(self):
        if self.occurrence_picker:
            return
        self.write_database(lambda writer: writer.redo())

    def show_history(self):
        if self.occurrence_picker:
            return
        dialog = HistoryDialog(self.store, self.refresh, self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def run_search(self, *_):
        if self._revealing_search_result:
            return
        self.search_timer.stop()
        self.results.setEnabled(True)
        previous_issues = self.results.agenda_issues if self.results.agenda_mode else ()
        query = self.search.text().strip()
        self.results_heading.setText('Search results' if query else 'Next events')
        self.results.setAccessibleName('Search results' if query else 'Next events')
        if query:
            self.results.populate(query)
        else:
            self.results.populate_upcoming(now())
        self._search_index = getattr(self.results, '_search_index', None)
        self.apply_search_filter()
        self.sync_search_selection()
        current_issues = self.results.agenda_issues if self.results.agenda_mode else ()
        if current_issues != previous_issues:
            self.update_sync_status()

    def refresh_clock(self):
        if self._closed:
            return
        current = now()
        self.canvas.update()
        self.year.update()
        if current.date() != self._clock_day:
            self._clock_day = current.date()
            self.header.update()
            self.month.update()
            self.mini.calendar.updateCells()
        self.refresh_agenda_clock(current)

    def refresh_agenda_clock(self, current=None):
        if not self._closed and self.results.agenda_mode:
            previous_issues = self.results.agenda_issues
            current = current if current is not None else now()
            self.results.populate_upcoming(current)
            self.results.refresh_agenda_presentation(current)
            self.sync_search_selection()
            if self.results.agenda_issues != previous_issues:
                self.update_sync_status()

    def search_changed(self, *_):
        # Programmatic queries and clearing stay immediate. Actual typing is
        # coalesced so a burst of keys does one result/tree update.
        if self.search.isModified() and self.search.text().strip():
            self.search_timer.start()
            self.results.setEnabled(False)
        else:
            self.run_search()

    def flush_search(self):
        if self.search_timer.isActive():
            self.run_search()

    def toggle_search_filter(self):
        self.store.set_setting('filter_calendar_by_search', self.filter_search.isChecked())
        self.apply_search_filter()

    def filter_calendar_events(self, events):
        query = self.search.text().strip()
        if not self.filter_search.isChecked() or not query:
            return events if hasattr(events, 'filtered') else list(events)
        if hasattr(events, 'filtered'):
            return events.filtered(query)
        for event in events:
            if event.series_id and event.series_id not in self._filter_masters:
                self._filter_masters[event.series_id] = self.store.get_event(event.series_id)
        return [event for event in events if event_matches_query(event, query, self._filter_masters.get(event.series_id))]

    def apply_search_filter(self):
        events = self.filter_calendar_events(getattr(self, 'range_events', ()))
        selection_changed = False
        if self.filter_search.isChecked() and self.search.text().strip():
            retained = [reference for reference in self.selection.refs
                        if affected_visible(self.store, (reference,), self.operation_scope(), events)]
            if tuple(retained) != self.selection.refs:
                self.selection.replace(retained)
                self._search_row_ids.intersection_update(reference.id for reference in retained)
                selection_changed = True
        if events == self.visible_events:
            if selection_changed:
                self.sync_selection()
            return
        self.visible_events = events
        cals, days = self.store.list_calendars(), self.dates()
        self.update_surface_data(days, cals, self.store.events_revision())
        self.sync_selection()
        self.render_placement()
        self.fit_calendar()

    def focus_search(self):
        self.search_header.reveal()
        self.search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search.selectAll()
        self.update_hints()

    def reveal_workspace_focus(self):
        """Keep keyboard-focused controls reachable in the compact viewport.

        Painted grids keep their current scroll position; clicking an event
        must not pan the whole workspace merely because its canvas has focus.
        """
        if self._closed:
            return
        target = QApplication.focusWidget()
        if target is None or not self.workspace_content.isAncestorOf(target):
            return
        area = target.parentWidget()
        while area is not None and area is not self:
            if isinstance(area, QScrollArea):
                area.ensureWidgetVisible(target, 8, 8)
            area = area.parentWidget()

    def cycle_search_result(self, direction):
        self.flush_search()
        self.results.cycle(direction)
        self.results.setFocus()

    def search_result_event(self, event_id):
        cached = self.results.result_event(event_id)
        if cached is not None:
            return cached
        master = self.store.get_occurrence(event_id)
        if master is None or master.series_id or not master.recurring:
            return master
        visible = self.visible_events_for_sources({master.id})
        if visible:
            return min(visible, key=lambda event: event.start.timestamp())
        event = self.event_by_id(event_id)
        if event is not None:
            return event
        # A finished series can have an excluded DTSTART. Its next retained
        # historical occurrence still needs to be reachable from search.
        from .recurrence import recurrence_set, occurrence
        rules = recurrence_set(master)
        start = rules.after(master.start, inc=True) or rules.before(master.start, inc=True)
        return occurrence(master, start) if start is not None else None

    def _reveal_event_day(self, event):
        calendar = self.store.get_calendar(event.calendar_id)
        if calendar is None or not calendar.enabled:
            return None
        day = event_day(event, local_zone())
        if not calendar.visible:
            self.store.set_calendar_visible(calendar.id, True)
        if not calendar.visible or self.visible_event_by_id(event.id) is None or day not in self.dates():
            self.anchor = day
            self.refresh(calendars=not calendar.visible)
        return day

    def _reminder_busy(self):
        return bool(self._editor_active or self.occurrence_picker or QApplication.activeModalWidget()
                    or self._editor_future is not None)

    def _admit_native_open(self):
        if self._closed:
            return False
        if self._reminder_busy():
            self.restore_workspace()
            return False
        return True

    def _after_reminder_interaction(self, callback, request):
        if self._closed or request != self._reminder_request:
            return
        if self._reminder_busy():
            QTimer.singleShot(100, self, lambda: self._after_reminder_interaction(callback, request))
        else:
            try:
                callback()
            except (ValueError, KeyError, OverflowError, sqlite3.Error, OSError) as error:
                self.report_error(str(error), title='Reminders')

    def _activate_reminder(self, due):
        from .reminder_reveal import reminder_target
        activation = self.reminder_controller.activation_context
        if self._closed or activation is None or activation.main_file != self._reminder_main_file:
            return
        self._reminder_request += 1
        request = self._reminder_request
        context = self._database_context()

        def current(reader):
            return (request == self._reminder_request and activation.current_partition(reader.path)
                    and activation.current_source(reader, due))

        def publish(read_target):
            if self._database_context() != context or not current(self.store):
                return
            result = read_target()
            if not result:
                return
            master, event, series_wide = result
            calendar = self.store.get_calendar(master.calendar_id)
            if calendar is None or not calendar.enabled:
                return
            self.restore_workspace()
            if event is not None:
                query = self.search.text().strip()
                if query and self.filter_search.isChecked() and not event_matches_query(event, query, master):
                    self.search.clear()
                day = self._reveal_event_day(event)
                if day is None:
                    return
                if self._events_revision != self.store.events_revision():
                    self.refresh()
                self.select_event(event.id, day=day)
                self.ensure_event_visible(event.id)
            if series_wide:
                target = event or master
                self._request_editor(target, (target,), 'group', 'group', guard=current,
                                     occurrence_refs=(event,) if event else (), inspect_read_only=True)

        def ready(read_target):
            self._after_reminder_interaction(lambda: publish(read_target), request)

        future = self._editor_executor.submit(reminder_target, self.store.path, due, activation)
        self._watch_editor_read(future, ready, reminder=True)

    def reveal_search_result(self, item, modifiers=Qt.KeyboardModifier.NoModifier):
        event_id = item if isinstance(item, str) else (item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None)
        if not event_id or self._revealing_search_result:
            return False
        try:
            event = self.search_result_event(event_id)
        except (ValueError, OverflowError) as exc:
            self.report_error(str(exc))
            return False
        if event is None:
            return False
        self._revealing_search_result = True
        try:
            day = self._reveal_event_day(event)
            if day is None:
                return False
            if self.results.agenda_mode:
                self.select_event(event.id, day=day, additive=bool(modifiers & Qt.KeyboardModifier.ControlModifier))
                self.ensure_event_visible(event.id)
                self.results.setFocus()
                return True
            root = self.results.is_series_root(event_id)
            selected = self.store.get_event(event_id) if root else event
            if selected is None:
                return False
            additive = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
            if not additive:
                refs, self._search_row_ids = [], set()
            else:
                if self._search_selection_active:
                    refs = list(self.selection.refs)
                else:
                    refs = selection_roots(self.store, self.selection.refs, self.selection.scope)
                    self._search_row_ids = {value.id for value in refs}
            if additive and event_id in self._search_row_ids:
                refs = [value for value in refs if value.id != selected.id]
                self._search_row_ids.discard(event_id)
            else:
                refs = [value for value in refs if value.id != selected.id] + [selected]
                self._search_row_ids.add(event_id)
            self.selection.replace(refs)
            self._search_selection_active = True
            self.selected_day = day
            self.mini.setSelectedDate(QDate(day.year, day.month, day.day))
            self.sync_selection()
            self.ensure_event_visible(event.id)
        finally:
            self._revealing_search_result = False
        row = self.results.row_item(event_id)
        if row is not None and row is not self.results.currentItem():
            blocked = self.results.blockSignals(True)
            try:
                self.results.setCurrentItem(row, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
            finally:
                self.results.blockSignals(blocked)
        self.results.setFocus()
        return True

    def select_search_result(self, event_id, modifiers):
        self.reveal_search_result(event_id, modifiers)

    def activate_search_result(self, event_id):
        if self.reveal_search_result(event_id):
            self.active_canvas().setFocus()

    def edit_search_result(self, event_id):
        if self.reveal_search_result(event_id):
            self.edit_event()

    def open_search_result(self, item):
        if self.reveal_search_result(item):
            self.active_canvas().setFocus()

    def exit_search(self):
        self.search.clear()
        self.flush_search()
        self.active_canvas().setFocus()
        self.search_header.sync_state()

    def add_calendar(self, calendar=None):
        if self.occurrence_picker:
            return
        dialog = CalendarDialog(calendar, self, allow_remote=not self.demo_mode,
            credentials=self.credentials)
        original_calendar = calendar
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                calendars = tuple(dialog.result_calendars)
                password = dialog.password.text()
                remember = dialog.remember_password.isChecked()
                remote = dialog.result_calendar.kind != 'local'
                def save(writer):
                    saved = []
                    for calendar in calendars:
                        # Discovery can finish while sync refreshes this account.
                        existing = next((c for c in writer.list_calendars(include_disabled=True)
                                         if c.kind == calendar.kind and c.url and c.url == calendar.url
                                         and c.username == calendar.username), None)
                        if existing and existing.id != calendar.id:
                            calendar = replace(calendar, id=existing.id, visible=existing.visible,
                                enabled=True, name_alias=existing.name_alias,
                                name=existing.name if existing.name_alias else calendar.name,
                                use_server_color=existing.use_server_color, color=existing.color,
                                in_main_list=existing.in_main_list)
                        writer.save_calendar(calendar)
                        if (original_calendar is not None and original_calendar.id == calendar.id
                                and original_calendar.in_main_list != calendar.in_main_list):
                            writer.set_calendar_in_main_list(calendar.id, calendar.in_main_list)
                        saved.append(writer.get_calendar(calendar.id))
                    return tuple(saved)
                def saved(calendars):
                    credential_save = None
                    if self.engine and password and calendars:
                        credential_save = self.engine.set_password(calendars[0].id, password, remember=remember)
                    self.refresh(calendars=True)
                    if remote:
                        if credential_save is not None:
                            engine = self.engine
                            credential_save.add_done_callback(lambda _: engine.sync_now())
                        self.sync_now()
                self.write_database(save, on_success=saved, preserve_context=False)
        except ValueError as exc:
            self.report_error(str(exc))
        finally:
            dialog.deleteLater()

    def choose_calendar(self, writable=False):
        calendars = [c for c in self.store.list_calendars() if not writable or (c.kind != 'ics' and not c.read_only)]
        if not calendars:
            self.report_error('Add a writable calendar first.', title='No writable calendar',
                              action_label='Add calendar…', action=self.add_calendar)
            return None
        target = self.store.get_default_calendar()
        dialog = CalendarChoiceDialog(calendars, self, preferences=self.preferences,
            selected_id=target.id if target else None, writable_only=writable,
            title='Choose calendar' if writable else 'Export calendar',
            accept_text='Continue' if writable else 'Export…')
        try:
            return dialog.selected_calendar if dialog.exec() == QDialog.DialogCode.Accepted else None
        finally:
            dialog.deleteLater()

    def import_ics(self, calendar_id=None):
        if self.occurrence_picker:
            return
        self.import_files((), calendar_id=calendar_id)

    def import_files(self, paths, *, calendar_id=None):
        if isinstance(paths, (str, Path)):
            paths = (paths,)
        return self.import_sources((ImportSource.from_path(path) for path in paths), calendar_id=calendar_id)

    def import_data(self, data, *, label='Standard input', calendar_id=None):
        return self.import_sources((ImportSource.from_data(data, label),), calendar_id=calendar_id)

    def bind_instance(self, coordinator):
        self._instance = coordinator
        coordinator.admission_check = self._fits_import_budget
        coordinator.shutting_down = lambda: self._quit_attempt is not None or self._closed
        coordinator.take_request = self._take_instance_request
        coordinator.request_received.connect(self.restore_workspace)
        self.workspaceClosed.connect(coordinator.close)

    def _take_instance_request(self, request):
        """Move a reserved request to the review queue without calling into the UI."""
        if self._closed:
            return False
        if request:
            if isinstance(request, ImportRequest):
                sources = tuple(ImportSource.from_path(path) for path in request.files)
                sources += (ImportSource.from_data(request.stdin_data),)
            else:
                sources = tuple(ImportSource.from_path(path) for path in request)
            self._enqueue_import(sources, None)
        return True

    def receive_file_open(self, path):
        if self._closed or not self._imports_allowed:
            return False
        self._cancel_quit(restore=False)
        try:
            accepted = self.import_files([path])
        except ValueError as error:
            self.report_error(str(error), title='Could not open calendar file')
            accepted = False
        self.restore_workspace()
        return accepted

    def _peer_reservations(self):
        return self._instance.pending_imports if self._instance is not None else (0, 0)

    def _fits_import_budget(self, requests, memory_bytes):
        waiting = len(self._import_requests) - int(self._import_dialog_active)
        return (waiting + requests <= MAX_PENDING_IMPORT_REQUESTS
                and self._import_memory_bytes + memory_bytes <= MAX_PENDING_IMPORT_BYTES)

    def can_accept_import(self, memory_bytes=0, *, requests=1):
        """Include undelivered peer reservations without probing any source."""
        peers, peer_bytes = self._peer_reservations()
        return (self._imports_allowed and not self._closed and self._quit_attempt is None
                and memory_bytes >= 0 and requests >= 1
                and self._fits_import_budget(peers + requests, peer_bytes + memory_bytes))

    def import_sources(self, sources, *, calendar_id=None):
        """Queue a reviewed import, including contents received during another dialog."""
        if self._closed:
            return False
        if not self._imports_allowed or self._quit_attempt is not None:
            self.report_error('This workspace is not accepting calendar imports.', title='Import unavailable')
            return False
        sources = tuple(sources)
        if any(not isinstance(source, ImportSource) for source in sources):
            raise ValueError('Choose calendar import sources.')
        memory_bytes = sum(len(source.data) for source in sources if source.data is not None)
        if not self.can_accept_import(memory_bytes):
            self.report_error('Too many calendar imports are waiting. Finish or cancel current imports before sending more.',
                              title='Import queue is full')
            return False
        self._enqueue_import(sources, calendar_id)
        return True

    def _enqueue_import(self, sources, calendar_id):
        self._import_memory_bytes += sum(len(source.data) for source in sources if source.data is not None)
        self._import_requests.append((sources, calendar_id))
        if not self._import_dialog_active and self._failed_review_issue is None:
            self._import_timer.start(0)

    def _recover_import_review(self, key, *, discard=False):
        issue = self._failed_review_issue
        if issue is None or issue.key != key:
            return
        if discard:
            sources, _calendar_id = self._import_requests.popleft()
            self._import_memory_bytes -= sum(len(source.data) for source in sources if source.data is not None)
        self._failed_review_issue = None
        if self._import_requests:
            self._import_timer.start(0)
        self.update_sync_status()

    def _process_import_request(self):
        if self._closed or self._import_dialog_active or self._failed_review_issue or not self._import_requests:
            return
        if self.occurrence_picker or QApplication.activeModalWidget() or QApplication.activePopupWidget():
            self._import_timer.start(100)
            return
        sources, calendar_id = self._import_requests[0]
        self._import_dialog_active = True
        memory_bytes = sum(len(source.data) for source in sources if source.data is not None)
        reserved_bytes = memory_bytes

        def reserve_import(prepared):
            nonlocal reserved_bytes
            wire_bytes = sum(item.wire_bytes for item in prepared.items)
            additional = wire_bytes - reserved_bytes
            _, peer_bytes = self._peer_reservations()
            if self._import_memory_bytes + peer_bytes + additional > MAX_PENDING_IMPORT_BYTES:
                return False
            self._import_memory_bytes += additional
            reserved_bytes = wire_bytes
            return True

        def finish_review(result):
            submitted_bytes = 0
            try:
                if result == QDialog.DialogCode.Accepted and not self._closed:
                    if dialog.selected_prepared is None:
                        self.report_error('Wait for the calendar preview before importing.', title='Import preview is not ready')
                    else:
                        prepared = dialog.selected_prepared
                        for item in prepared.items:
                            accepted = AcceptedImportSource('import:' + uuid4().hex, item, dialog.selected_calendar_id,
                                                            prepared.reminder_mode, prepared.reminder_alarms,
                                                            dialog.selected_sources[item.index].path)
                            self._submit_import(accepted)
                            submitted_bytes += item.wire_bytes
            finally:
                self._import_requests.popleft()
                self._import_memory_bytes -= reserved_bytes - submitted_bytes
                dialog.deleteLater()
                self._import_dialog_active = False
                if self._import_requests and not self._closed:
                    self._import_timer.start(0)

        dialog = None
        try:
            if self._hidden_to_tray:
                self.restore_workspace()
            calendar = self.store.get_default_calendar()
            dialog = ImportDialog(self.store.list_calendars(), sources=sources,
                                  calendar_id=calendar_id or (calendar.id if calendar else None), parent=self,
                                  preferences=self.preferences, executor=self.executor, reserve_import=reserve_import,
                                  reminder_preferences=load_reminder_preferences(self.store))
            result = dialog.exec()
        except Exception as error:
            # Until the user decides, the original request still owns its
            # place and its initial reservation, including on a failed open.
            self._import_memory_bytes -= reserved_bytes - memory_bytes
            self._import_dialog_active = False
            if dialog is not None:
                dialog.deleteLater()
            key = 'import-review:' + uuid4().hex
            self._failed_review_issue = StatusIssue(
                key, 'Could not open import review', str(error), 'Retry review…',
                partial(self._recover_import_review, key), subtitle=', '.join(source.label for source in sources),
                extra_actions=(IssueAction('Discard import', partial(self._recover_import_review, key, discard=True),
                                           close_on_action=True),))
            self.update_sync_status()
            return
        if result == ImportDialog.INTERRUPTED:
            # The outer Qt loop will resume. Keep the same review, draft,
            # original inputs and charge until its actual Import/Cancel.
            dialog.finished.connect(finish_review, Qt.ConnectionType.SingleShotConnection)
            dialog.open()
        else:
            finish_review(result)

    def _submit_import(self, accepted):
        future = self.executor.submit(accepted.prepare, self.store.path == ':memory:')
        future.accepted_import = accepted
        future.calendar_id = accepted.calendar_id
        future.import_memory_bytes = accepted.item.wire_bytes
        self._import_jobs.add(future)
        future.add_done_callback(lambda result: self.tasks.put(('import', result)))

    def export_ics(self, calendar_id=None):
        calendar = self.store.get_calendar(calendar_id) if calendar_id else self.choose_calendar()
        if not calendar:
            return
        path, _ = QFileDialog.getSaveFileName(self, 'Export calendar', calendar.name + '.ics', 'Calendar files (*.ics)')
        if not path:
            return
        try:
            from .ics import export_ics
            Path(path).write_bytes(export_ics(self.store.list_events(calendar_ids=[calendar.id])))
        except (OSError, ValueError, ImportError) as exc:
            self.report_error(str(exc))

    def export_selection(self):
        if not self.selection.refs:
            return
        try:
            from .selection_export import export_selection
            data = export_selection(self.store, self.selection.refs, self.operation_scope())
            path, _ = QFileDialog.getSaveFileName(self, 'Export selected events', 'selected-events.ics', 'Calendar files (*.ics)')
            if path:
                Path(path).write_bytes(data)
        except (OSError, ValueError, KeyError, OverflowError, ImportError) as exc:
            self.report_error(str(exc))

    def sync_now(self):
        if self._closed:
            return
        if not self.engine:
            self.report_error('Demo mode is offline. Open my calendars to connect and synchronize Nextcloud.' if self.demo_mode
                              else 'Synchronization is disabled for this workspace.', title='Synchronization unavailable',
                              action_label='Open my calendars' if self.demo_mode else 'Preferences…',
                              action=self.real_workspace_requested.emit if self.demo_mode else self.show_preferences)
            return
        if not any(calendar.kind != 'local' for calendar in self.store.list_calendars()):
            self.report_error('No remote calendars configured. Add a CalDAV account or ICS subscription first.',
                              title='No remote calendars', action_label='Add calendar…', action=self.add_calendar)
            return
        self._sync_running = True
        self.update_sync_status()
        self.engine.sync_now()

    def update_sync_status(self):
        pending = self.store.count_pending_changes()
        self.sync_btn.setEnabled(bool(self.engine) and not self._sync_running)
        self.sync_btn.setToolTip('Syncing in background…' if self._sync_running else
                                 ('Sync calendars (' + shortcut_label(self.bindings.get('sync', '')) + ')' if self.engine else
                                  ('Demo mode is offline. Open your calendars to connect a remote account.'
                                   if self.demo_mode else 'Synchronization is disabled for this workspace.')))
        issue_count, resource_count = self.status_issue_counts()
        self.warning_button.setVisible(bool(issue_count))
        self.warning_button.setToolTip(f'{issue_count} issue(s) · click for details and recovery actions' if issue_count else 'No outstanding issues')
        self.warning_button.setAccessibleName(f'{issue_count} calendar issue(s)' if issue_count else 'No calendar issues')
        if getattr(self, 'database_commands', None) is not None and self.database_commands.pending:
            value = 'Saving changes…'
        elif self.demo_mode:
            value = 'Demo · offline · changes are temporary'
        elif self._sync_running:
            value = 'Syncing in background…'
        elif self._sync_errors:
            value = 'Sync failed · open Sync status'
        elif self.engine and self.engine.conflicts:
            value = f'{len(self.engine.conflicts)} conflict(s) need review'
        elif self._sync_issues or resource_count:
            value = 'Calendar resources need review · open details'
        elif self._view_issues:
            value = f'{len(self._view_issues)} series unavailable in this view · open details'
        elif self.results.agenda_mode and self.results.agenda_issues:
            value = f'{len(self.results.agenda_issues)} series unavailable in upcoming events · open details'
        elif self._local_issue_count:
            value = f'{self._local_issue_count} issue(s) · open details'
        elif self._last_sync:
            value = 'Last synced ' + self.preferences.format_time(self._last_sync)
        else:
            value = 'Saved locally'
        if pending:
            value += f' · {pending} change(s) waiting'
        self.status.setText(value)
        details = (f'{issue_count} issue(s). Click to review affected events and recovery actions.'
                   if issue_count else 'Click for synchronization details.')
        previews = [issue.details for issue in self.local_issues[:2]]
        previews.extend(self._sync_errors.values())
        previews.extend(self._sync_issues.values())
        if previews:
            details += '\n' + '\n'.join(' '.join(value[:1000].split())[:220] for value in previews[:2])
        self.status.setToolTip(value + '\n' + details)

    def status_issue_counts(self):
        """Leave diagnostic formatting and recovery closures to the open dialog."""
        resources = self.store.quarantined_resource_keys()
        resource_ids = {}
        for calendar_id, resource_id in resources:
            resource_ids.setdefault(calendar_id, set()).add(resource_id)
        projections = {event.id for event, _error in self._view_issues}
        if self.results.agenda_mode:
            projections.update(event.id for event, _error in self.results.agenda_issues)
        warnings = dict.fromkeys((*self._sync_issue_history, *self._sync_issues.items()))
        warning_count = sum(not ('resource ' in message and any(
                                    'resource ' + resource_id + ':' in message
                                    for resource_id in resource_ids.get(calendar_id, ())))
                            for calendar_id, message in warnings)
        count = (self._local_issue_count + len(resources) + len(projections)
                 + len(self._sync_errors) + warning_count
                 + bool(self.engine and self.engine.conflicts))
        return count, len(resources)

    def status_issues(self):
        issues = list(self.local_issues)
        calendars = {calendar.id: calendar for calendar in self.store.list_calendars(include_disabled=True)}
        resources = self.store.quarantined_resource_summaries()
        resource_ids = {}
        for item in resources:
            calendar_id, resource_id = item['calendar_id'], item['resource_id']
            resource_ids.setdefault(calendar_id, set()).add(resource_id)
            calendar = calendars.get(calendar_id)
            name = calendar.name if calendar is not None else 'Calendar'
            metadata = item['diagnostics']
            title = metadata.get('title') or ('Event ' + resource_id)
            subtitle = name
            if when := resource_when(metadata, self.preferences):
                subtitle += ' · ' + when
            details = resource_details(item, name, self.preferences)
            actions = [IssueAction('Save original…', lambda cid=calendar_id, rid=resource_id:
                                   self.export_quarantined_resource(cid, rid))]
            if calendar is not None and (calendar.read_only or calendar.kind == 'ics'):
                details += '\n\nThis calendar is read-only. Any source corrections must be made by its provider or owner.'
            if calendar is not None and calendar.kind == 'local' and calendar.enabled and not calendar.read_only:
                details += '\n\nFor a file import, save the original, correct it in its source application, and import the corrected file with the same UID when available.'
                actions.append(IssueAction('Retry import…', lambda cid=calendar_id, rid=resource_id:
                                           self.retry_quarantined_import(cid, rid), close_on_action=True))
                actions.append(IssueAction('Import corrected file…', lambda cid=calendar_id: self.import_ics(cid),
                                           close_on_action=True))
            actions.insert(1, IssueAction('Copy details', lambda value=title + '\n\n' + details:
                                          QApplication.clipboard().setText(value)))
            issues.append(StatusIssue('resource:' + calendar_id + ':' + resource_id, title, details,
                                      'View original…', lambda cid=calendar_id, rid=resource_id:
                                      self.show_quarantined_resource(cid, rid), close_on_action=False,
                                      subtitle=subtitle, extra_actions=tuple(actions)))
        projections = {event.id: (event, error, ['the calendar']) for event, error in self._view_issues}
        if self.results.agenda_mode:
            for event, error in self.results.agenda_issues:
                if event.id in projections:
                    projections[event.id][2].append('upcoming events')
                else:
                    projections[event.id] = event, error, ['upcoming events']
        for event, error, contexts in projections.values():
            calendar = calendars.get(event.calendar_id)
            title = event.title + ' · dates unavailable'
            details = ((calendar.name + '\n') if calendar is not None else '') + str(error)
            details += '\n\nDates from this series are omitted from ' + ' and '.join(contexts) + '. Other events remain visible.'
            if self.view != 'day' and 'the calendar' in contexts:
                label, action = 'Show day view', lambda: self.set_view('day')
            else:
                label, action = 'Edit event…', lambda identity=event.id: self.edit_event(identity)
            issues.append(StatusIssue('view:' + event.id, title, details, label, action))
        warning_values = list(dict.fromkeys((*self._sync_issue_history, *self._sync_issues.items())))
        for kind, values in (('error', list(self._sync_errors.items())), ('issue', warning_values)):
            for index, (calendar_id, message) in enumerate(values):
                if kind == 'issue' and any('resource ' + resource_id + ':' in message
                                           for resource_id in resource_ids.get(calendar_id, ())):
                    continue
                calendar = calendars.get(calendar_id)
                title = (calendar.name + ' · ' if calendar else '') + ('Synchronization failed' if kind == 'error' else 'Calendar resources need review')
                if calendar is not None:
                    action = lambda value=calendar: self.add_calendar(value)
                    label = 'Edit calendar connection…'
                else:
                    action, label = (self.sync_now, 'Retry synchronization') if self.engine else (None, '')
                issues.append(StatusIssue(f'sync:{kind}:{calendar_id}:{index}', title, message, label, action))
        if self.engine and self.engine.conflicts:
            issues.append(StatusIssue('conflicts', 'Calendar conflicts',
                                      '\n\n'.join(conflict.reason for conflict in self.engine.conflicts),
                                      'Review conflicts…', self.show_conflicts))
        return issues

    def _retained_resource(self, calendar_id, resource_id):
        item = self.store.get_quarantined_resource(calendar_id, resource_id)
        if item is None:
            raise ValueError('This resource has been repaired or is no longer retained. Refresh the issue list.')
        return item['raw_ics']

    def show_quarantined_resource(self, calendar_id, resource_id):
        dialog = ResourceSourceDialog(self._retained_resource(calendar_id, resource_id), self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def retry_quarantined_import(self, calendar_id, resource_id):
        calendar = self.store.get_calendar(calendar_id)
        if calendar is None or calendar.kind != 'local' or not calendar.enabled or calendar.read_only:
            raise ValueError('Choose a writable local calendar to retry this import.')
        raw = self._retained_resource(calendar_id, resource_id)
        data = raw if isinstance(raw, bytes) else raw.encode('utf-8')
        return self.import_data(data, label='Retained calendar resource', calendar_id=calendar_id)

    def export_quarantined_resource(self, calendar_id, resource_id):
        path, _ = QFileDialog.getSaveFileName(self, 'Save original calendar resource',
                                             'calendar-resource.ics', 'Calendar files (*.ics)')
        if path:
            raw = self._retained_resource(calendar_id, resource_id)
            Path(path).write_bytes(raw if isinstance(raw, bytes) else raw.encode('utf-8'))

    def show_issues(self):
        self.show_sync_status(show_issues=True)

    def show_sync_status(self, show_issues=False):
        issues, details = self.status_issues, self.synchronization_details
        if self._failed_review_issue:
            # Both status tabs normally read the same store that failed to
            # open this review. Its in-memory recovery must stay reachable.
            def read_status(supplier, fallback):
                try:
                    return supplier()
                except (sqlite3.Error, OSError, ValueError) as error:
                    return fallback(error)
            issues = partial(read_status, issues, lambda _: self.local_issues)
            details = partial(read_status, details, lambda error: f'Could not read calendar status: {error}')
        dialog = StatusDialog(issues, details, self, show_issues=show_issues,
                              retry_sync=self.sync_now if self.engine else None,
                              preferences=self.show_preferences, action_error=self.report_error)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def synchronization_details(self):
        lines = [self.status.text(), '']
        if self.engine and not self.demo_mode:
            lines.append(f'Automatic syncing: every {self.preferences.sync_interval_minutes} minute(s) while open.' if self.preferences.auto_sync_enabled
                         else 'Automatic syncing is paused. The Sync button still works.')
        if not self.engine:
            lines.append('Demo mode is offline. Choose Open my calendars to use your persistent workspace.' if self.demo_mode else 'Sync is disabled in this workspace.')
        for calendar in self.store.list_calendars():
            pending = self.store.count_pending_changes(calendar.id)
            cached = self.store.count_events(calendar.id)
            lines.append(f'{calendar.name} · {calendar.kind} · {cached} cached event series · {pending} pending change(s)')
            if calendar.id in self._sync_errors:
                lines.append(self._sync_errors[calendar.id])
            if calendar.id in self._sync_issues:
                lines.append(self._sync_issues[calendar.id])
        quarantined = self.store.quarantined_resource_summaries()
        if quarantined:
            names = {calendar.id: calendar.name for calendar in self.store.list_calendars(include_disabled=True)}
            lines += ['', 'Skipped resources retained for retry:']
            lines.extend(f'{names.get(item["calendar_id"], "Calendar")} · '
                         f'{item["diagnostics"].get("title") or "Untitled event"} · '
                         f'{item["resource_id"]} · {item["reason"]}' for item in quarantined)
        lines += ['', 'Recent synchronization activity:'] + list(self._sync_messages)
        return '\n'.join(lines)

    def notify_conflict(self, message):
        conflict_id = message.conflict.id if message.conflict else message.message
        comparison = message.conflict or message.message
        if self._notified_conflicts.get(conflict_id) == comparison:
            return
        self._notified_conflicts[conflict_id] = comparison
        mode = self.preferences.conflict_notifications
        if not self.engine or not self.engine.conflicts:
            self.report_error(message.message, title='Calendar conflict')
        self.update_sync_status()
        if mode in ('desktop', 'both'):
            self.tray.notify_conflict(message.message)

    def _open_tray_conflict(self):
        self.restore_workspace()
        self.show_conflicts()

    def _finish_import_job(self, future, *, retained=False):
        self._import_jobs.discard(future)
        if not retained:
            self._import_memory_bytes -= getattr(future, 'import_memory_bytes', 0)
        if self._quit_attempt is not None and not self._import_jobs:
            QTimer.singleShot(0, self, partial(self._resume_quit, self._quit_attempt))

    def _import_succeeded(self, report, future):
        try:
            self.refresh()
            detail = f'Imported {len(report.events)} event resource(s).'
            if report.issues:
                detail += f' {len(report.issues)} import warning(s).'
                if report.rejected:
                    detail += f' {len(report.rejected)} unsupported event resource(s) were skipped.'
                self._sync_messages.extend(f'{issue.resource_id}: {issue.reason}' for issue in report.issues)
            self._sync_messages.append(detail)
            if report.rejected:
                self.report_error(detail + '\n\n' + '\n'.join(
                    f'{issue.resource_id}: {issue.reason}' for issue in report.issues), title='Some events could not be imported',
                    action_label='Review synchronization details…', action=self.show_sync_status)
        finally:
            self._finish_import_job(future)

    def _import_failed(self, error, future):
        self._cancel_quit()
        accepted = getattr(future, 'accepted_import', None)
        source = accepted.source_path if accepted else getattr(future, 'source_path', '')
        label = accepted.item.label if accepted else getattr(future, 'source_label', Path(source).name if source else '')
        detail = 'Import failed' + (' for ' + label if label else '') + ': ' + str(error)
        self._sync_messages.append(detail)
        retained = accepted is not None and accepted.item.report is not None
        try:
            if retained:
                key = accepted.key
                events = accepted.item.report.events
                subtitle = accepted.item.label + ' → ' + accepted.calendar_id
                if events:
                    subtitle += ' · ' + events[0].title
                issue = StatusIssue(key, 'Import failed', detail, 'Retry import', lambda: self._retry_import(key),
                                    subtitle=subtitle, extra_actions=(IssueAction('Discard import', lambda: self._discard_import(key)),))
                self._failed_imports[key] = accepted, issue
                self.update_sync_status()
            else:
                # No accepted components exist for an unreadable source. A file
                # can be opened again for a fresh review at its original target.
                calendar_id = getattr(future, 'calendar_id', None)
                self.report_error(detail, title='Import failed', action_label='Retry file import…' if source else '',
                                  action=(lambda: self.import_files((source,), calendar_id=calendar_id)) if source else None)
        finally:
            self._finish_import_job(future, retained=retained)

    def _retry_import(self, key):
        entry = self._failed_imports.get(key)
        if entry is not None:
            self._submit_import(entry[0])
            del self._failed_imports[key]
            self.update_sync_status()

    def _discard_import(self, key):
        entry = self._failed_imports.pop(key, None)
        if entry is not None:
            self._import_memory_bytes -= entry[0].item.wire_bytes
            self.update_sync_status()

    def poll(self):
        if self._closed:
            return
        while not self.tasks.empty():
            kind, future = self.tasks.get()
            if kind == 'account_credentials':
                self._source_credential_saves.discard(future)
                if self.engine and not self._source_credential_saves:
                    self.engine.sync_now()
                continue
            if kind == 'credentials':
                try:
                    future.result()
                except ValueError as exc:
                    self.report_error(str(exc), title='Account password could not be saved')
                continue
            try:
                prepared = future.result()
            except Exception as exc:
                self._import_failed(exc, future)
                continue
            calendar_id = getattr(future, 'calendar_id', None)
            accepted = getattr(future, 'accepted_import', None)
            file_import = accepted is not None and self.store.path != ':memory:'
            self.write_database(
                partial(_write_import, report=prepared, calendar_id=calendar_id, accepted=accepted),
                on_success=lambda report, future=future: self._import_succeeded(report, future),
                on_error=lambda error, future=future: self._import_failed(error, future),
                preserve_context=False, force_async=file_import)
        if not self.engine:
            return
        updated = False
        received = False
        timestamp = None
        # A broken source may report thousands of rejected resources at once.
        # Drain in bounded batches so input/paint events can run between them.
        for _ in range(128):
            try:
                message = self.engine.events.get_nowait()
            except Empty:
                break
            received = True
            if timestamp is None:
                timestamp = self.preferences.format_time(now())
            self._sync_messages.append(timestamp + ' · ' + message.message)
            if message.kind == 'error':
                self._sync_errors[message.calendar_id or 'sync'] = message.message
            elif message.kind == 'issue':
                self._sync_issues[message.calendar_id or 'sync'] = message.message
                # Failed resources have their own persistent rows. Retain
                # account/metadata warnings separately so a large rejected
                # calendar cannot push them out of the bounded warning list.
                if ': resource ' not in message.message:
                    self._sync_issue_history.append((message.calendar_id or 'sync', message.message))
            elif message.kind == 'conflict':
                self.notify_conflict(message)
            elif message.kind == 'started':
                self._sync_running = True
                self._sync_errors.clear()
                self._sync_issues.clear()
                self._sync_issue_history.clear()
            elif message.kind in ('updated', 'finished'):
                updated = True
                if message.kind == 'finished':
                    self._sync_running = False
                    if not self._sync_errors and not self.engine.conflicts:
                        self._last_sync = now()
        if received and not self.engine.events.empty():
            QTimer.singleShot(0, self, self.poll)
        if updated and (self.store.events_revision() != self._events_revision
                        or tuple(self.store.list_calendars()) != self._refreshed_calendars):
            self.refresh()
        elif received:
            self.update_sync_status()

    def show_conflicts(self):
        if not self.engine or not self.engine.conflicts:
            return
        conflict = self.engine.conflicts[0]
        dialog = ConflictDialog(conflict, self.preferences, self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted and dialog.choice:
                engine, choice = self.engine, dialog.choice
                if isinstance(engine, DemoConflictEngine):
                    self.write_database(lambda writer: engine.resolve_conflict(
                        conflict.id, choice, expected=conflict, store=writer), preserve_context=False)
                else:
                    engine.resolve_conflict(conflict.id, choice, expected=conflict)
        finally:
            dialog.deleteLater()

    def select_by_arrow(self, direction):
        events = self.visible_events
        current = self.event_by_id(self.selected_id or '')
        if direction in ('left', 'right') and current is None:
            day = self.selected_day + timedelta(days=-1 if direction == 'left' else 1)
            self.select_day(day, reveal=day not in self.dates())
            return
        if not events:
            return
        if direction in ('left', 'right') and current:
            step = -1 if direction == 'left' else 1
            zone = local_zone()
            current_day = event_day(current, zone)
            if hasattr(events, 'adjacent_start_day'):
                day = events.adjacent_start_day(current_day, step)
                options = events.events_starting_on(day) if day is not None else []
            else:
                options = [event for event in events if (event_day(event, zone) - current_day).days * step > 0]
                if options:
                    day = min((event_day(event, zone) for event in options), key=lambda value: (value - current_day).days * step)
                    options = [event for event in options if event_day(event, zone) == day]
            if not options:
                calendars = tuple(calendar.id for calendar in self.store.list_calendars() if calendar.visible)
                key = self.store.events_revision(), calendars
                if key != self._navigation_sources_key:
                    self._navigation_sources = self.store.list_events(calendar_ids=calendars)
                    self._navigation_sources_key = key
                query = self.search.text().strip() if self.filter_search.isChecked() else ''
                matches = lambda value, master: not query or event_matches_query(value, query, master)
                day = adjacent_event_day(self._navigation_sources, current_day, step, zone, matches)
                if day is None:
                    return
                lower = at(day) - timedelta(days=2)
                upper = at(day) + timedelta(days=3)
                options = [event for event in self.filter_calendar_events(self.store.query_occurrences(lower, upper, calendars))
                           if event_day(event, zone) == day]
            if not options:
                return
            target = current.start.astimezone(zone).replace(year=day.year, month=day.month, day=day.day)
            event = min(options, key=lambda value: (abs((value.start - target).total_seconds()), value.id))
            if day not in self.dates():
                self.anchor = day
                self.refresh()
        else:
            if hasattr(events, 'adjacent_event'):
                event = events.adjacent_event(self.selected_id, -1 if direction == 'up' else 1)
                if event is None:
                    return
            else:
                ids = [e.id for e in events]
                index = ids.index(self.selected_id) if self.selected_id in ids else (-1 if direction == 'down' else 0)
                event = events[(index + (-1 if direction == 'up' else 1)) % len(events)]
        self.select_event(event.id)
        self.ensure_event_visible(event.id)

    def eventFilter(self, obj, event):
        if (event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape
                and self.isActiveWindow() and not QApplication.activeModalWidget()
                and not QApplication.activePopupWidget() and self.view in ('day', 'week')):
            for source in (self.canvas, self.all_day_canvas):
                if source.drag_kind() is not None:
                    source.cancel_drag()
                    return True
        if (self.occurrence_picker and event.type() == QEvent.Type.KeyPress
                and not QApplication.activeModalWidget() and not QApplication.activePopupWidget()):
            if any(shortcut_matches(event, self.bindings.get(action, DEFAULT_DIALOG_BINDINGS[action]))
                   for action in ('dialog_close', 'dialog_accept')):
                self.finish_occurrence_picking()
                return True
        if event.type() == QEvent.Type.FocusIn and isinstance(obj, (
                QAbstractButton, QAbstractItemView, QLineEdit, QAbstractSpinBox, QComboBox, QTextEdit, QPlainTextEdit)):
            QTimer.singleShot(0, self, self.reveal_workspace_focus)
        if (event.type() in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
                and self.isActiveWindow() and not QApplication.activeModalWidget()):
            modifiers = event.modifiers()
            bit = {Qt.Key.Key_Control: Qt.KeyboardModifier.ControlModifier,
                   Qt.Key.Key_Shift: Qt.KeyboardModifier.ShiftModifier,
                   Qt.Key.Key_Alt: Qt.KeyboardModifier.AltModifier,
                   Qt.Key.Key_Meta: Qt.KeyboardModifier.MetaModifier}.get(event.key())
            if bit:
                modifiers = (modifiers | bit if event.type() == QEvent.Type.KeyPress else modifiers & ~bit)
            for widget in self.event_surfaces:
                widget.set_drag_modifiers(modifiers)
            if self._drag_preview_request is not None:
                event_id, start, end, previous = self._drag_preview_request
                if bool(previous & Qt.KeyboardModifier.ControlModifier) != bool(modifiers & Qt.KeyboardModifier.ControlModifier):
                    self.preview_drag(event_id, start, end, modifiers)
        if event.type() == QEvent.Type.Resize and hasattr(self, 'scroll') and obj is self.scroll.viewport():
            QTimer.singleShot(0, self.fit_calendar)
        if event.type() == QEvent.Type.Resize and hasattr(self, 'all_day_scroll') and obj is self.all_day_scroll.viewport():
            QTimer.singleShot(0, self.sync_week_columns)
        if event.type() == QEvent.Type.Resize and hasattr(self, 'stack') and obj is self.stack:
            QTimer.singleShot(0, self.sync_week_columns)
        if event.type() == QEvent.Type.Resize and hasattr(self, 'year_scroll') and obj is self.year_scroll.viewport():
            QTimer.singleShot(0, self.fit_year)
        if (event.type() != QEvent.Type.KeyPress or not self.isActiveWindow()
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
            return super().eventFilter(obj, event)
        focus = QApplication.focusWidget()
        text_focus = isinstance(focus, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox, QComboBox))
        for action, scope in (('scope_single', 'single'), ('scope_all', 'group'), ('scope_following', 'future')):
            if shortcut_matches(event, self.bindings.get(action, '')):
                self.set_selection_mode(scope)
                return True
        if self.pending_paste is not None:
            if event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Delete):
                self.cancel_paste()
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.confirm_paste()
                return True
        command_modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier
        if ((event.modifiers() & command_modifiers or event.key() >= Qt.Key.Key_Escape)
                and shortcut_matches(event, self.bindings.get('search', ''))):
            self.focus_search()
            return True
        searching = focus in (self.search, self.results)
        if searching and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.flush_search()
        if event.key() == Qt.Key.Key_Escape:
            if searching or (self.search.text() and self.results.isVisible()):
                self.exit_search()
                return True
            if self.selection.refs:
                self.selection.clear()
                self.selected_id = None
                self.sync_selection()
                return True
        if searching and not event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier:
            if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                self.cycle_search_result(-1 if event.key() == Qt.Key.Key_Up else 1)
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                item = self.results.currentItem()
                if item is None:
                    self.cycle_search_result(1)
                    item = self.results.currentItem()
                if self.results.is_paging_action(item):
                    self.results.load_more(item)
                    self.sync_search_selection()
                    return True
                if (focus is self.results and self.results.event_id(item)
                        and shortcut_matches(event, self.bindings.get('edit_event', ''))):
                    self.edit_event()
                else:
                    self.open_search_result(item)
                return True
            if focus is self.results and event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
                return super().eventFilter(obj, event)
        if text_focus:
            return super().eventFilter(obj, event)
        action = self.match_shortcut(event)
        if (focus is self.results and self.results.is_paging_action(self.results.currentItem())
                and action in ('edit_event', 'delete_event', 'copy_event')):
            return True
        actions = {
            'new_event': self.create_event, 'edit_event': self.edit_event,
            'preferences': self.show_preferences,
            'delete_event': self.delete_event, 'search': self.focus_search,
            'copy_event': self.copy_event, 'paste_event': self.paste_events,
            'scope_single': lambda: self.set_selection_mode('single'),
            'scope_all': lambda: self.set_selection_mode('group'),
            'scope_following': lambda: self.set_selection_mode('future'),
            'today': self.today, 'previous': lambda: self.navigate(-1), 'next': lambda: self.navigate(1),
            'day_view': lambda: self.set_view('day'), 'week_view': lambda: self.set_view('week'),
            'full_day': self.toggle_full_day,
            'month_view': lambda: self.set_view('month'), 'year_view': lambda: self.set_view('year'),
            'undo': self.undo, 'redo': self.redo, 'history': self.show_history,
            'export_selection': self.export_selection,
            'sync': self.sync_now,
            'select_left': lambda: self.select_by_arrow('left'), 'select_right': lambda: self.select_by_arrow('right'),
            'select_up': lambda: self.select_by_arrow('up'), 'select_down': lambda: self.select_by_arrow('down'),
        }
        if action in actions:
            actions[action]()
            return True
        return super().eventFilter(obj, event)

    def match_shortcut(self, event):
        if event.key() in (Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt, Qt.Key.Key_Meta):
            return None
        # A deliberately assigned physical chord wins over a printable alias
        # from a keyboard layout (for example Shift+7 producing '/').
        for printable_alias in (False, True):
            action = next((action for action, binding in self.bindings.items()
                           if action not in DIALOG_ACTIONS and shortcut_matches(
                               event, binding, printable_alias=printable_alias)), None)
            if action is not None:
                return action
        return None

    def restore_workspace(self) -> None:
        if self._closed:
            return
        self._hidden_to_tray = False
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        target = QApplication.activeModalWidget() or self
        target.raise_()
        target.activateWindow()

    def _tray_availability_changed(self, available):
        if not available and self._hidden_to_tray:
            self.restore_workspace()
        self._reminder_availability()

    def request_quit(self, *, force: bool = False) -> None:
        if self._closed:
            return
        self._force_close = force
        try:
            self.close()
        finally:
            self._force_close = False

    def retire_for_replacement(self, open_replacement):
        self._open_replacement = open_replacement
        self.request_quit(force=True)

    def _resume_quit(self, attempt):
        if attempt is self._quit_attempt and not self._closed:
            self.request_quit(force=True)

    def _cancel_quit(self, *, restore=True):
        if self._quit_attempt is not None:
            self._quit_attempt = None
            self._open_replacement = None
            if restore:
                self.restore_workspace()

    def closeEvent(self, event):
        if self._closed:
            event.accept()
            return
        if (self._quit_attempt is None and not self._force_close
                and self.reminder_preferences.close_behavior == 'tray' and self.tray.available()):
            event.ignore()
            if self.occurrence_picker or self._import_dialog_active or QApplication.activeModalWidget():
                self.restore_workspace()
            else:
                self._hidden_to_tray = True
                self.hide()
            return

        if self._quit_attempt is None:
            self._quit_attempt = object()
        if self._peer_reservations()[0] or self._import_requests or self._import_dialog_active or self._failed_imports:
            self._cancel_quit()
            event.ignore()
            return
        if self._import_jobs or self.database_commands.request_close(partial(self._resume_quit, self._quit_attempt)):
            event.ignore()
            return
        if self._open_replacement is not None and not self._open_replacement():
            self._cancel_quit()
            event.ignore()
            return
        self._open_replacement = None
        self._closed = True
        self._editor_request += 1
        if self.reminder_controller:
            self.reminder_controller.stop()
        if self._reminder_dialog:
            self._reminder_dialog.close()
        if self.occurrence_picker:
            self.occurrence_picker.abort()
        QApplication.instance().removeEventFilter(self)
        self.poll_timer.stop()
        self.sync_timer.stop()
        self.clock_timer.stop()
        self.search_timer.stop()
        self._import_timer.stop()
        self._view_issues = ()
        if self.engine:
            self.engine.close()
        self.tray.close()
        self.database_commands.shutdown()
        self.history_availability.shutdown()
        self._editor_executor.shutdown(wait=False, cancel_futures=True)
        self.executor.shutdown(wait=False, cancel_futures=True)
        event.accept()
        self.workspaceClosed.emit()
