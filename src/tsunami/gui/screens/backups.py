"""Backups tab: browse a device's config backups and compare two, secrets always masked.

Backups are saved unredacted (core/backups.py), so everything this tab shows goes through
Tsunami's redactor for the customer first: the exact values of every stored secret and
login, the platform line rules and the user's extra rules. If Tsunami is locked the
stored values cannot be read, so the content is not shown at all (names, times and sizes
still are). There is deliberately no "open the raw file" action; "Show in folder" only
selects the file in Explorer. View full backup opens the redacted backup in a tab of its
own, and Open in VS Code writes a redacted copy (core/backups.py, write_redacted_copy) and
opens that, or VS Code's diff of two such copies.

See design.md, Backups; Secrets and credentials: Redactor.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QItemSelectionModel, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tsunami.core import reveal
from tsunami.core.backups import (
    RUN_TAGS,
    BackupEntry,
    BackupError,
    BackupSummary,
    backup_summaries,
    diff_redacted,
    list_backups,
    read_redacted,
    taken_by,
    write_redacted_copy,
)
from tsunami.core.device_report import ReportScope, write_report
from tsunami.core.issues import TsunamiError
from tsunami.core.models.common import require_slug
from tsunami.core.redact import Redactor
from tsunami.core.vault import VaultLocked
from tsunami.gui import theme, wheel
from tsunami.gui.context import AppContext
from tsunami.gui.icons import icon
from tsunami.gui.screens import credentials
from tsunami.gui.screens.history import relative_time
from tsunami.gui.shell import Shell
from tsunami.gui.widgets.diff_view import DiffView
from tsunami.gui.widgets.find_bar import FindBar
from tsunami.gui.widgets.reveal_text import BackupRevealer, RevealTextView

log = logging.getLogger(__name__)

LOCKED_TEXT = "Unlock Tsunami to view backups"
NO_BACKUPS_TEXT = (
    "No backups yet for this device.\n"
    "Tsunami saves one before each change it applies, while backups are on for the play, "
    "and when discovery or a drift check reads the device."
)
HINT_TEXT = (
    "Select a backup to view it.\nSelect two, or choose one and press Compare, to see what changed."
)
IDENTICAL_TEXT = (
    "These two backups are identical once secret values are masked.\n"
    "A changed password or key does not show as a difference."
)
PREVIOUS = "Previous backup"
NEWEST = "Newest backup"

_ENTRY_ROLE = Qt.ItemDataRole.UserRole
_PAGE_MESSAGE, _PAGE_CONTENT, _PAGE_DIFF = 0, 1, 2


def secret_redactor(ctx: AppContext) -> Redactor:
    """A redactor holding every stored secret and login plus the user's extra rules, or
    TsunamiError naming why it cannot be built. Fails closed: if any stored value cannot
    be read, there is no redactor."""
    lock = getattr(ctx, "lock", None)
    if lock is not None and not lock.unlocked:
        raise TsunamiError("Tsunami is locked.")
    try:
        values = list(ctx.secrets.all_secret_values())
    except VaultLocked:
        raise TsunamiError("Tsunami is locked.") from None
    except Exception:  # noqa: BLE001
        log.warning("cannot read the credential store to build a redactor", exc_info=True)
        raise TsunamiError("The credential store cannot be read.") from None
    return Redactor(values, extra_rules=ctx.settings.extra_rules())


def redactor_or_reason(ctx: AppContext) -> Redactor | str:
    """The redactor, or the text to show instead when it cannot be built. Fails closed: if
    any stored value cannot be read, nothing is shown."""
    try:
        return secret_redactor(ctx)
    except TsunamiError as exc:
        if "locked" in str(exc):
            return LOCKED_TEXT
        return "Backups cannot be shown: the credential store cannot be read."


def open_redacted_in_vscode(
    ctx: AppContext, shell: Shell, customer: str, device: str, entries: list[BackupEntry]
) -> list[Path]:
    """Open one backup, or the diff of two (oldest first), in VS Code as redacted copies.
    The raw backup is never opened. Returns the copies written."""
    redactor = redactor_or_reason(ctx)
    if isinstance(redactor, str):
        shell.notify(redactor, "warning")
        return []
    try:
        copies = [
            write_redacted_copy(ctx.paths, customer, device, e.path, redactor) for e in entries
        ]
    except BackupError as exc:
        shell.notify(f"Cannot open the backup in VS Code: {exc}", "error")
        return []
    if len(copies) == 1:
        shell.open_in_vscode(copies[0])
    elif len(copies) == 2:
        shell.diff_in_vscode(copies[0], copies[1])
    return copies


def reveal_in_folder(path: Path) -> None:
    """Show the file selected in Explorer. Tests replace this."""
    if sys.platform == "win32":
        subprocess.Popen(f'explorer.exe /select,"{path}"', close_fds=True)  # noqa: S602
    else:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _local_time(value: datetime) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M:%S")


class BackupsTab(QWidget):
    def __init__(self, ctx: AppContext, shell: Shell, customer: str, device: str) -> None:
        super().__init__()
        self.ctx = ctx
        self.shell = shell
        self.customer = customer
        self.device = device
        self.entries: list[BackupEntry] = []
        self._error: str | None = None
        self._cached_redactor: Redactor | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(8)

        title = QLabel(f"Backups of {device}")
        title.setObjectName("Title")
        layout.addWidget(title)
        self.subtitle = QLabel()
        self.subtitle.setObjectName("Muted")
        layout.addWidget(self.subtitle)

        bar = QHBoxLayout()
        compare_label = QLabel("Compare with")
        self.compare_combo = wheel.ComboBox()
        self.compare_combo.addItems([PREVIOUS, NEWEST])
        compare_label.setBuddy(self.compare_combo)
        self.compare_combo.setToolTip("Used when one backup is selected")
        self.compare_button = QPushButton("Compare")
        self.compare_button.setProperty("primary", True)
        self.compare_button.setIcon(icon("git-compare", theme.current().accent_text))
        self.compare_button.setToolTip("Show what changed between two backups")
        self.compare_button.clicked.connect(lambda _=False: self.compare())
        self.full_button = QPushButton("View full backup")
        self.full_button.setIcon(icon("go-to-file", theme.current().muted))
        self.full_button.setToolTip("Open the selected backup in its own tab (or double-click)")
        self.full_button.clicked.connect(lambda _=False: self.view_full())
        self.vscode_button = QPushButton("Open in VS Code")
        self.vscode_button.setIcon(icon("code", theme.current().muted))
        self.vscode_button.setToolTip(
            "Open a redacted copy of the selected backup in VS Code; with two selected, "
            "VS Code's diff of them"
        )
        self.vscode_button.clicked.connect(lambda _=False: self.open_in_vscode())
        self.folder_button = QPushButton("Show in folder")
        self.folder_button.setIcon(icon("folder-opened", theme.current().muted))
        self.folder_button.setToolTip("Select the selected backup file in Explorer")
        self.folder_button.clicked.connect(lambda _=False: self.show_in_folder())
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setIcon(icon("refresh", theme.current().muted))
        self.refresh_button.clicked.connect(lambda _=False: self.refresh())
        self.restore_button = QPushButton("Restore…")
        self.restore_button.setIcon(icon("history", theme.current().muted))
        self.restore_button.setToolTip(
            "Send the selected backup to the device, over SSH or a console"
        )
        self.restore_button.clicked.connect(lambda _=False: self.restore())
        bar.addWidget(compare_label)
        bar.addWidget(self.compare_combo)
        bar.addWidget(self.compare_button)
        bar.addStretch(1)
        bar.addWidget(self.restore_button)
        bar.addWidget(self.full_button)
        bar.addWidget(self.vscode_button)
        bar.addWidget(self.folder_button)
        bar.addWidget(self.refresh_button)
        layout.addLayout(bar)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Taken", "Job", "Size"])
        self.table.setFrameShape(QTableWidget.Shape.NoFrame)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(1, 120)
        header.setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(lambda row, _col: self._view_row(row))
        self.splitter.addWidget(self.table)

        lower = QWidget()
        lower_layout = QVBoxLayout(lower)
        lower_layout.setContentsMargins(0, 4, 0, 0)
        lower_layout.setSpacing(4)
        self.caption = QLabel()
        self.caption.setObjectName("Section")
        lower_layout.addWidget(self.caption)
        self.stack = QStackedWidget()
        self.message = QLabel()
        self.message.setObjectName("Muted")
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.message.setWordWrap(True)
        # Press and hold a <redacted> token to reveal it (Tsunami password first; audited).
        self.content_view = RevealTextView()
        self.diff_view = DiffView()
        self.stack.addWidget(self.message)
        self.stack.addWidget(self.content_view)
        self.stack.addWidget(self.diff_view)
        lower_layout.addWidget(self.stack, 1)
        # Ctrl+F searches the backup or the diff shown (its redacted text).
        self.find_bar = FindBar(self, lambda: self.stack.currentWidget())
        lower_layout.addWidget(self.find_bar)
        self.splitter.addWidget(lower)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([180, 420])
        layout.addWidget(self.splitter, 1)

        ctx.jobs_changed.connect(self.refresh)
        ctx.settings_changed.connect(self._invalidate_redactor)
        credentials._CHANGES.changed.connect(self._invalidate_redactor)
        lock = getattr(ctx, "lock", None)
        changed = getattr(lock, "lock_changed", None)
        if changed is not None:
            changed.connect(self._on_lock_changed)
        self.refresh()

    def _on_lock_changed(self, _unlocked: bool = False) -> None:
        self._cached_redactor = None
        self._selection_changed()

    def _invalidate_redactor(self) -> None:
        self._cached_redactor = None
        self._selection_changed()

    # -- listing -------------------------------------------------------------------------

    def refresh(self) -> None:
        self._cached_redactor = None
        selected = {e.path for e in self.selected_entries()}
        self._error = None
        try:
            self.entries = list_backups(self.ctx.paths, self.customer, self.device)
        except BackupError as exc:
            self.entries, self._error = [], str(exc)
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.entries))
        for row, entry in enumerate(self.entries):
            self._fill_row(row, entry)
            if entry.path in selected:
                self.table.selectionModel().select(
                    self.table.model().index(row, 0),
                    QItemSelectionModel.SelectionFlag.Select
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
        self.table.blockSignals(False)
        count = len(self.entries)
        self.subtitle.setText(
            f"{self.customer}  |  {count} backup{'s' if count != 1 else ''}"
            "  |  secret values are masked"
        )
        self.table.setVisible(bool(self.entries))
        has = bool(self.entries)
        self.compare_button.setEnabled(has)
        self.compare_combo.setEnabled(has)
        self.folder_button.setEnabled(has)
        self.full_button.setEnabled(has)
        self.vscode_button.setEnabled(has)
        self.restore_button.setEnabled(has)
        self._selection_changed()

    def _fill_row(self, row: int, entry: BackupEntry) -> None:
        taken = QTableWidgetItem(_local_time(entry.taken_at))
        taken.setData(_ENTRY_ROLE, entry)
        taken.setToolTip(entry.taken_at.strftime("%Y-%m-%d %H:%M:%S UTC"))
        self.table.setItem(row, 0, taken)
        if entry.job_id in RUN_TAGS:  # taken by discovery or a drift check, not a job
            self.table.setItem(row, 1, QTableWidgetItem(RUN_TAGS[entry.job_id]))
        else:
            link = QPushButton(entry.job_id[:8])
            link.setObjectName("Link")
            link.setCursor(Qt.CursorShape.PointingHandCursor)
            link.setToolTip(f"Open job {entry.job_id}")
            link.clicked.connect(lambda _=False, j=entry.job_id: self.shell.open_job(j))
            self.table.setCellWidget(row, 1, link)
        size = QTableWidgetItem(format_size(entry.size))
        size.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.table.setItem(row, 2, size)
        self.table.setRowHeight(row, 30)

    def selected_entries(self) -> list[BackupEntry]:
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        out = []
        for row in rows:
            item = self.table.item(row, 0)
            if item is not None:
                out.append(item.data(_ENTRY_ROLE))
        return out

    # -- showing -------------------------------------------------------------------------

    def _redactor(self) -> Redactor | str:
        lock = getattr(self.ctx, "lock", None)
        if lock is not None and not lock.unlocked:
            self._cached_redactor = None
            return LOCKED_TEXT
        if self._cached_redactor is not None:
            return self._cached_redactor
        redactor = redactor_or_reason(self.ctx)
        if isinstance(redactor, Redactor):
            self._cached_redactor = redactor
        return redactor

    def _say(self, text: str, caption: str = "") -> None:
        self.content_view.clear()
        self.diff_view.clear()
        self.message.setText(text)
        self.caption.setText(caption)
        self.stack.setCurrentIndex(_PAGE_MESSAGE)

    def _selection_changed(self) -> None:
        chosen = self.selected_entries()
        self.folder_button.setEnabled(len(chosen) == 1)
        self.full_button.setEnabled(len(chosen) == 1)
        self.restore_button.setEnabled(len(chosen) == 1)
        self.compare_button.setEnabled(len(chosen) in (1, 2))
        self.vscode_button.setEnabled(len(chosen) in (1, 2))
        if self._error:
            self._say(self._error)
        elif not self.entries:
            self._say(NO_BACKUPS_TEXT)
        elif len(chosen) == 1:
            self._show_one(chosen[0])
        elif len(chosen) == 2:
            self._show_diff(chosen[1], chosen[0])  # table is newest first
        elif len(chosen) > 2:
            self._say("Select one or two backups.")
        else:
            self._say(HINT_TEXT)

    @staticmethod
    def _label(entry: BackupEntry) -> str:
        if entry.job_id in RUN_TAGS:
            return f"{_local_time(entry.taken_at)} ({RUN_TAGS[entry.job_id].lower()})"
        return f"{_local_time(entry.taken_at)} (job {entry.job_id[:8]})"

    def _show_one(self, entry: BackupEntry) -> None:
        redactor = self._redactor()
        if isinstance(redactor, str):
            self._say(redactor, self._label(entry))
            return
        try:
            text = read_redacted(entry.path, redactor, root=self.ctx.paths.backups_dir)
        except BackupError as exc:
            self._say(str(exc), self._label(entry))
            return
        self.diff_view.clear()
        revealer = BackupRevealer(
            self.ctx, customer=self.customer, device=self.device, path=entry.path
        )
        self.content_view.set_reveal(text, reveal.backup_spans(text), revealer)
        self.caption.setText(self._label(entry))
        self.stack.setCurrentIndex(_PAGE_CONTENT)

    def _show_diff(self, old: BackupEntry, new: BackupEntry) -> None:
        caption = f"Changes from {self._label(old)} to {self._label(new)}"
        redactor = self._redactor()
        if isinstance(redactor, str):
            self._say(redactor, caption)
            return
        try:
            text = diff_redacted(old.path, new.path, redactor, root=self.ctx.paths.backups_dir)
        except BackupError as exc:
            self._say(str(exc), caption)
            return
        if not text:
            self._say(IDENTICAL_TEXT, caption)
            return
        self.content_view.clear()
        self.diff_view.set_diff(text)
        self.caption.setText(caption)
        self.stack.setCurrentIndex(_PAGE_DIFF)

    # -- actions -------------------------------------------------------------------------

    def compare(self) -> None:
        """Two selected: diff them. One selected: diff it with the "Compare with" choice."""
        chosen = self.selected_entries()
        if len(chosen) == 2:
            self._show_diff(chosen[1], chosen[0])
            return
        if len(chosen) != 1:
            self._say("Select a backup to compare.")
            return
        picked = chosen[0]
        index = self.entries.index(picked)
        if self.compare_combo.currentText() == NEWEST:
            other = self.entries[0]
            if other == picked:
                self._say("This is the newest backup; there is nothing newer to compare with.")
                return
            self._show_diff(picked, other)
            return
        if index + 1 >= len(self.entries):
            self._say("This is the oldest backup; there is no earlier one to compare with.")
            return
        self._show_diff(self.entries[index + 1], picked)

    def show_in_folder(self) -> None:
        chosen = self.selected_entries()
        if len(chosen) == 1:
            reveal_in_folder(chosen[0].path)

    def view_full(self) -> QWidget | None:
        """Open the selected backup, redacted, in a tab of its own."""
        chosen = self.selected_entries()
        if len(chosen) != 1:
            return None
        return open_backup_view(self.ctx, self.shell, self.customer, self.device, chosen[0])

    def _view_row(self, row: int) -> None:
        item = self.table.item(row, 0)
        if item is not None:
            open_backup_view(
                self.ctx, self.shell, self.customer, self.device, item.data(_ENTRY_ROLE)
            )

    def restore(self) -> QWidget | None:
        """Restore the selected backup to the device (gui/screens/restore.py)."""
        from tsunami.gui.screens.restore import start_restore

        chosen = self.selected_entries()
        if len(chosen) != 1:
            return None
        return start_restore(self.ctx, self.shell, self.customer, self.device, chosen[0], self)

    def open_in_vscode(self) -> list[Path]:
        """One selected: open its redacted copy. Two: VS Code's diff of them, older left."""
        chosen = self.selected_entries()
        if len(chosen) not in (1, 2):
            return []
        return open_redacted_in_vscode(
            self.ctx, self.shell, self.customer, self.device, list(reversed(chosen))
        )


class BackupViewTab(QWidget):
    """One backup, redacted, filling a tab: press and hold a <redacted> token to reveal it,
    Ctrl+F to search, Open in VS Code for a redacted copy. Nothing shows while locked."""

    def __init__(
        self, ctx: AppContext, shell: Shell, customer: str, device: str, entry: BackupEntry
    ) -> None:
        super().__init__()
        self.ctx, self.shell = ctx, shell
        self.customer, self.device, self.entry = customer, device, entry
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(8)
        title = QLabel(f"Backup of {device}")
        title.setObjectName("Title")
        layout.addWidget(title)
        subtitle = QLabel(
            f"{customer}  |  {BackupsTab._label(entry)}  |  {format_size(entry.size)}"
            "  |  secret values are masked"
        )
        subtitle.setObjectName("Muted")
        subtitle.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(subtitle)

        bar = QHBoxLayout()
        bar.addStretch(1)
        self.vscode_button = QPushButton("Open in VS Code")
        self.vscode_button.setIcon(icon("code", theme.current().muted))
        self.vscode_button.setToolTip("Open a redacted copy of this backup in VS Code")
        self.vscode_button.clicked.connect(lambda _=False: self.open_in_vscode())
        self.backups_button = QPushButton("All backups")
        self.backups_button.setIcon(icon("archive", theme.current().muted))
        self.backups_button.clicked.connect(
            lambda _=False: open_backups(ctx, shell, customer, device)
        )
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setIcon(icon("refresh", theme.current().muted))
        self.refresh_button.clicked.connect(lambda _=False: self.refresh())
        self.restore_button = QPushButton("Restore…")
        self.restore_button.setIcon(icon("history", theme.current().muted))
        self.restore_button.setToolTip("Send this backup to the device, over SSH or a console")
        self.restore_button.clicked.connect(lambda _=False: self.restore())
        for button in (
            self.backups_button,
            self.refresh_button,
            self.restore_button,
            self.vscode_button,
        ):
            bar.addWidget(button)
        layout.addLayout(bar)

        self.stack = QStackedWidget()
        self.message = QLabel()
        self.message.setObjectName("Muted")
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.message.setWordWrap(True)
        self.content_view = RevealTextView()
        self.stack.addWidget(self.message)
        self.stack.addWidget(self.content_view)
        layout.addWidget(self.stack, 1)
        self.find_bar = FindBar(self, lambda: self.stack.currentWidget())
        layout.addWidget(self.find_bar)

        lock = getattr(ctx, "lock", None)
        changed = getattr(lock, "lock_changed", None)
        if changed is not None:
            changed.connect(self._on_lock_changed)
        self.refresh()

    def _on_lock_changed(self, _unlocked: bool = False) -> None:
        self.refresh()

    def refresh(self) -> None:
        redactor = redactor_or_reason(self.ctx)
        text: str | None = None
        if isinstance(redactor, str):
            reason = redactor
        else:
            try:
                text = read_redacted(self.entry.path, redactor, root=self.ctx.paths.backups_dir)
            except BackupError as exc:
                reason = str(exc)
        if text is None:
            self.content_view.clear()
            self.message.setText(reason)
            self.stack.setCurrentIndex(0)
            self.vscode_button.setEnabled(False)
            return
        scroll = self.content_view.verticalScrollBar().value()
        revealer = BackupRevealer(
            self.ctx, customer=self.customer, device=self.device, path=self.entry.path
        )
        self.content_view.set_reveal(text, reveal.backup_spans(text), revealer)
        self.content_view.verticalScrollBar().setValue(scroll)
        self.stack.setCurrentIndex(1)
        self.vscode_button.setEnabled(True)

    def open_in_vscode(self) -> list[Path]:
        return open_redacted_in_vscode(
            self.ctx, self.shell, self.customer, self.device, [self.entry]
        )

    def restore(self) -> QWidget | None:
        from tsunami.gui.screens.restore import start_restore

        return start_restore(self.ctx, self.shell, self.customer, self.device, self.entry, self)


OVERVIEW_COLUMNS = ["Device", "Site", "Host", "Backups", "Newest backup", "Taken by"]
NO_BACKUP = "none"


def backup_cell(summary: BackupSummary | None, now: datetime | None = None) -> tuple[str, str]:
    """The Backup column's text and tooltip for a device: how old its newest backup is."""
    if summary is None or summary.newest is None:
        return NO_BACKUP, "No backup yet. Back up and check for drift takes one."
    newest = summary.newest
    count = f"{summary.count} backup{'s' if summary.count != 1 else ''}"
    return (
        relative_time(newest.taken_at, now or datetime.now(UTC)),
        f"{count}; newest {_local_time(newest.taken_at)} ({taken_by(newest)})",
    )


def pick_report_path(parent: QWidget | None, suggested: str) -> Path | None:
    """Ask where to save a CSV report. A seam: tests replace it."""
    name, _ = QFileDialog.getSaveFileName(
        parent, "Export to CSV", suggested, "CSV files (*.csv);;All files (*)"
    )
    return Path(name) if name else None


def export_csv(
    ctx: AppContext,
    shell: Shell,
    customer: str,
    site: str | None = None,
    parent: QWidget | None = None,
) -> Path | None:
    """Save the customer's (or site's) device, job and backup status as CSV where the person
    chooses. Returns the path written, or None if cancelled or it failed."""
    stem = f"{customer}-{site}" if site else customer
    stamp = datetime.now().strftime("%Y%m%d")
    path = pick_report_path(parent, str(Path.home() / f"tsunami-{stem}-{stamp}.csv"))
    if path is None:
        return None
    if not path.suffix:
        path = path.with_suffix(".csv")
    try:
        count = write_report(
            path, ctx.workspace, ctx.history, ctx.paths, ReportScope(customer, site)
        )
    except (OSError, TsunamiError) as exc:
        shell.notify(f"Could not save {path.name}: {exc}", "error")
        return None
    shell.notify(f"Saved {count} device{'s' if count != 1 else ''} to {path}.")
    return path


class BackupOverviewTab(QWidget):
    """Every device of a customer or site with its backups. Double-click opens a device's."""

    def __init__(
        self, ctx: AppContext, shell: Shell, customer: str, site: str | None = None
    ) -> None:
        super().__init__()
        self.ctx, self.shell, self.customer, self.site = ctx, shell, customer, site
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(8)
        title = QLabel(f"Backups: {customer} / {site}" if site else f"Backups: {customer}")
        title.setObjectName("Title")
        layout.addWidget(title)
        self.subtitle = QLabel()
        self.subtitle.setObjectName("Muted")
        layout.addWidget(self.subtitle)

        bar = QHBoxLayout()
        bar.addStretch(1)
        self.drift_button = QPushButton("Back up and check for drift")
        self.drift_button.setProperty("primary", True)
        self.drift_button.setIcon(icon("git-compare", theme.current().accent_text))
        self.drift_button.clicked.connect(lambda _=False: self.check_drift())
        self.export_button = QPushButton("Export CSV…")
        self.export_button.setIcon(icon("save", theme.current().muted))
        self.export_button.setToolTip("Devices, last job and contact, and backups, as CSV")
        self.export_button.clicked.connect(lambda _=False: self.export())
        self.open_button = QPushButton("Open backups")
        self.open_button.setIcon(icon("archive", theme.current().muted))
        self.open_button.clicked.connect(lambda _=False: self.open_selected())
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setIcon(icon("refresh", theme.current().muted))
        self.refresh_button.clicked.connect(lambda _=False: self.refresh())
        for button in (
            self.open_button,
            self.refresh_button,
            self.export_button,
            self.drift_button,
        ):
            bar.addWidget(button)
        layout.addLayout(bar)

        self.table = QTableWidget(0, len(OVERVIEW_COLUMNS))
        self.table.setHorizontalHeaderLabels(OVERVIEW_COLUMNS)
        self.table.setFrameShape(QTableWidget.Shape.NoFrame)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        self.table.cellDoubleClicked.connect(lambda row, _col: self._open_row(row))
        layout.addWidget(self.table, 1)

        ctx.jobs_changed.connect(self.refresh)
        ctx.workspace_changed.connect(self.refresh)
        self.refresh()

    def devices(self) -> list[Any]:
        ws = self.ctx.workspace
        inv = ws.customers.get(self.customer) if ws is not None else None
        if inv is None:
            return []
        return sorted(
            (d for d in inv.devices if self.site is None or d.site == self.site),
            key=lambda d: (d.site, d.name),
        )

    def refresh(self) -> None:
        selected = self.selected_device()
        devices = self.devices()
        summaries = backup_summaries(self.ctx.paths, self.customer, [d.name for d in devices])
        colors = theme.current()
        now = datetime.now(UTC)
        self.table.setRowCount(len(devices))
        for row, dev in enumerate(devices):
            summary = summaries[dev.name]
            newest = summary.newest
            age, tip = backup_cell(summary, now)
            cells = [
                (dev.name, dev.name),
                (dev.site, dev.site),
                (str(dev.host), str(dev.host)),
                (str(summary.count), tip),
                (f"{_local_time(newest.taken_at)} ({age})" if newest else NO_BACKUP, tip),
                (taken_by(newest) if newest else "", tip),
            ]
            for col, (text, tooltip) in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setToolTip(tooltip)
                if col == 0:
                    item.setData(_ENTRY_ROLE, dev.name)
                if newest is None and col in (3, 4):
                    item.setForeground(QColor(colors.warning))
                self.table.setItem(row, col, item)
            if dev.name == selected:
                self.table.selectRow(row)
        without = sum(1 for d in devices if summaries[d.name].newest is None)
        count = len(devices)
        text = f"{count} device{'s' if count != 1 else ''}"
        if count:
            text += f"  |  {without} without a backup" if without else "  |  all backed up"
        self.subtitle.setText(text + "  |  double-click a device to see its backups")
        self.drift_button.setEnabled(bool(devices))
        self.export_button.setEnabled(self.ctx.workspace is not None)
        self._update_buttons()

    def selected_device(self) -> str | None:
        rows = {i.row() for i in self.table.selectedIndexes()}
        if len(rows) != 1:
            return None
        item = self.table.item(rows.pop(), 0)
        return item.data(_ENTRY_ROLE) if item is not None else None

    def _update_buttons(self) -> None:
        self.open_button.setEnabled(self.selected_device() is not None)

    def _open_row(self, row: int) -> None:
        item = self.table.item(row, 0)
        if item is not None:
            open_backups(self.ctx, self.shell, self.customer, item.data(_ENTRY_ROLE))

    def open_selected(self) -> None:
        name = self.selected_device()
        if name is not None:
            open_backups(self.ctx, self.shell, self.customer, name)

    def check_drift(self) -> None:
        from tsunami.gui.screens.drift import open_drift_tab

        open_drift_tab(self.ctx, self.shell, self.customer, self.site)

    def export(self) -> Path | None:
        return export_csv(self.ctx, self.shell, self.customer, self.site, self)


def open_backup_overview(
    ctx: AppContext, shell: Shell, customer: str, site: str | None = None
) -> QWidget | None:
    """Open (or focus) the backups overview of a customer, or of one of its sites."""
    if ctx.workspace is None or customer not in ctx.workspace.customers:
        shell.notify(f"Unknown customer {customer!r}.", "error")
        return None
    key = f"backups-overview:{customer}/{site}" if site else f"backups-overview:{customer}"
    return shell.open_tab(
        key,
        f"Backups: {site or customer}",
        lambda: BackupOverviewTab(ctx, shell, customer, site),
        "archive",
    )


def open_backups(ctx: AppContext, shell: Shell, customer: str, device: str) -> None:
    """Open (or focus) the Backups tab for one device."""
    try:
        require_slug(customer)
        require_slug(device)
    except Exception:  # noqa: BLE001
        shell.notify(f"Cannot show backups: {device!r} is not a valid device name.", "error")
        return
    shell.open_tab(
        f"backups:{customer}/{device}",
        f"Backups: {device}",
        lambda: BackupsTab(ctx, shell, customer, device),
        "archive",
    )


def open_backup_view(
    ctx: AppContext, shell: Shell, customer: str, device: str, entry: BackupEntry
) -> QWidget | None:
    """Open (or focus) one backup, redacted, in a tab of its own."""
    return shell.open_tab(
        f"backup:{customer}/{device}/{entry.path.name}",
        f"{device} {entry.taken_at.astimezone().strftime('%m-%d %H:%M')}",
        lambda: BackupViewTab(ctx, shell, customer, device, entry),
        "archive",
    )


def register(shell: Shell) -> None:
    shell.set_handler(
        "backups.open", lambda customer, device: open_backups(shell.ctx, shell, customer, device)
    )
