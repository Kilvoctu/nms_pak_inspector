"""Main window: frameless Housekeeper-style layout, TaskWorkers, persisted settings."""

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import webbrowser
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import (
    QByteArray,
    QEvent,
    QPoint,
    QRect,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QDesktopServices,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QFontDatabase,
    QGuiApplication,
    QIcon,
    QImage,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPalette,
    QPixmap,
    QPolygon,
    QRadialGradient,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import (
    archivelib,
    audit_injected,
    index_paks,
    inject_mods,
    install_mods,
    mbincompiler,
    merge_mods,
    nexus,
    paklib,
    repo,
    verify_mods,
)
from ..conflicts import (
    K_AMBIGUOUS,
    K_CONFLICT,
    K_DUPLICATE,
    FieldConflict,
    compute_field_conflicts,
)
from . import theme
from .pak_inspector import PakInspectorDialog
from .search_toggles import SearchToggles
from .worker import (
    FileHit,
    ModScan,
    TaskWorker,
    _zip_wrapper_name,
    audit_worker,
    compiler_status_worker,
    compiler_update_worker,
    fields_prep_worker,
    index_worker,
    inject_all_worker,
    inject_group_worker,
    inject_mod_worker,
    install_mod_worker,
    merge_preview_worker,
    nexus_info_worker,
    nexus_updates_worker,
    remove_loose_worker,
    revert_all_worker,
    revert_mod_worker,
    scan_mods_worker,
    stash_replaced_zip,
    uninstall_mod_worker,
    verify_worker,
)

# --- identity -----------------------------------------------------------------

# Status colors re-point at the theme (semantics unchanged, NMS hues).
COLOR_ACCENT = theme.COLOR_ACCENT  # cyan: hover tint, busy wash, structure
COLOR_CLEAN = theme.COLOR_CLEAN
COLOR_MERGE = theme.COLOR_MERGE
COLOR_UNMATCHED = theme.COLOR_UNMATCHED
COLOR_ERROR = theme.COLOR_ERROR
COLOR_DIM = theme.COLOR_DIM

_TREE_COLUMNS = ["MOD", "STATUS", "FIELDS", "TARGET PAK(S)", "FILES", "ACTIONS"]
_TREE_COLUMN_WIDTHS = (
    (0, 300), (1, 115), (2, 90), (3, 230), (4, 50), (5, 112),
)
_OLD_ACTIONS_WIDTH = 170  # two-button layout; migrate saved widths silently
_ACTION_ROLE = Qt.ItemDataRole.UserRole + 1  # per-mod action state (dict)
_SCANTIP_ROLE = Qt.ItemDataRole.UserRole + 2  # scan-derived part of a file tooltip

_RECHUNK_PCT = re.compile(r"^re-chunking .*?: (\d+)% ")  # paklib re-chunk log lines

_RESIZE_MARGIN = 8  # resizable window border thickness
_PATH_LABEL_WIDTH = 78  # aligns the Mods folder / PCBANKS path rows
_PROJECT_ROOT = repo.project_root()
_DEFAULT_MODS_DIR = repo.mods_dir()
_INDEX_PATH = repo.index_file()

# Status keys shared by tree rows and tooltips.
ST_CLEAN = "clean"
ST_MERGE = "merge"
ST_CONFLICT = "conflict"
ST_UNMATCHED = "unmatched"

# Field-verification statuses (from verify_mods).
FV_VERIFIED = "verified"
FV_NO_EFFECT = "no_effect"
FV_FORMAT = "format"
FV_OUTDATED = "outdated"
FV_ERROR = "error"
_FIELDS_LABEL = {
    FV_VERIFIED: "Verified",
    FV_NO_EFFECT: "No effect",
    FV_FORMAT: "Format",
    FV_OUTDATED: "Extra",
    FV_ERROR: "Error",
}
_FIELDS_COLOR = {
    FV_VERIFIED: COLOR_CLEAN,
    FV_NO_EFFECT: COLOR_MERGE,
    FV_FORMAT: COLOR_MERGE,
    FV_OUTDATED: COLOR_ERROR,
    FV_ERROR: COLOR_ERROR,
}
_EXTRA_VERDICT_COLOR = {
    "MISSING": COLOR_ERROR,
    "TEMPLATE": COLOR_ERROR,
    "FORMAT": COLOR_MERGE,
    "NO-OP": COLOR_MERGE,
    "INSERT": COLOR_MERGE,
}
_FIELDS_WORST_FIRST = [FV_ERROR, FV_OUTDATED, FV_FORMAT, FV_NO_EFFECT, FV_VERIFIED]


# --- small helpers ------------------------------------------------------------


def _settings():
    from PySide6.QtCore import QSettings

    return QSettings(str(repo.state_file()), QSettings.Format.IniFormat)


def _restored_geometry(raw: object) -> QByteArray | None:
    """Decode a stored geometry (hex of saveGeometry bytes); None when unusable."""
    if isinstance(raw, QByteArray):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return QByteArray.fromHex(raw.encode("ascii"))
        except UnicodeEncodeError:
            return None
    return None


def _status_color(status: str) -> QColor:
    return {
        ST_CLEAN: COLOR_CLEAN,
        ST_MERGE: COLOR_MERGE,
        ST_CONFLICT: COLOR_ERROR,
        ST_UNMATCHED: COLOR_UNMATCHED,
    }.get(status, COLOR_ERROR)


def _dimmed(palette: QPalette, amount: float = 0.4) -> QColor:
    """Palette text color blended toward the window background."""
    text = palette.color(QPalette.ColorGroup.Normal, QPalette.ColorRole.WindowText)
    back = palette.color(QPalette.ColorGroup.Normal, QPalette.ColorRole.Window)
    blend = lambda a, b: a + round((b - a) * amount)
    return QColor(
        blend(text.red(), back.red()),
        blend(text.green(), back.green()),
        blend(text.blue(), back.blue()),
    )


# --- custom title bar ---------------------------------------------------------


class _TitleBar(QWidget):
    """Frameless title bar: drag to move, hamburger menu, window buttons, busy wash."""

    def __init__(self, window: "MainWindow") -> None:
        super().__init__(window)
        self._window = window
        self.setObjectName("nmsTitleBar")
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setFixedHeight(34)
        self._busy_count = 0
        self._pulse_phase = 0.0
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(33)  # ~30 fps pulse
        self._pulse_timer.timeout.connect(self._on_pulse)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 4, 0)
        layout.setSpacing(6)

        icon_path = repo.app_icon_file()
        if icon_path.exists():
            icon_label = QLabel(self)
            icon_label.setPixmap(
                QIcon(str(icon_path)).pixmap(18, 18)
            )
            layout.addWidget(icon_label)

        self._menu_button = QToolButton(self)
        self._menu_button.setObjectName("menuButton")
        self._menu_button.setText("☰")
        self._menu_button.setAutoRaise(True)
        self._menu_button.setFixedSize(28, 28)
        self._menu_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._menu_button.setToolTip("Menu")
        self.app_menu = QMenu(self)
        self._menu_button.clicked.connect(self._show_menu)
        layout.addWidget(self._menu_button)

        title_label = QLabel("NMS PAK INSPECTOR", self)
        title_font = title_label.font()
        title_font.setPointSize(10)
        title_font.setBold(True)
        # Wide tracking, the NMS caps-header signature (not expressible in QSS).
        title_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.6)
        title_label.setFont(title_font)
        layout.addWidget(title_label)
        layout.addStretch(1)

        self._min_button = QToolButton(self)
        self._min_button.setObjectName("minButton")
        self._min_button.setAutoRaise(True)
        self._min_button.setFixedSize(28, 28)
        self._min_button.setToolTip("Minimize")
        self._min_button.clicked.connect(window.showMinimized)
        layout.addWidget(self._min_button)
        self._max_button = QToolButton(self)
        self._max_button.setObjectName("maxButton")
        self._max_button.setAutoRaise(True)
        self._max_button.setFixedSize(28, 28)
        self._max_button.setToolTip("Maximize")
        self._max_button.clicked.connect(self._toggle_maximized)
        layout.addWidget(self._max_button)
        self._close_button = QToolButton(self)
        self._close_button.setObjectName("closeButton")
        self._close_button.setAutoRaise(True)
        self._close_button.setFixedSize(28, 28)
        self._close_button.setToolTip("Close")
        self._close_button.clicked.connect(window.close)
        layout.addWidget(self._close_button)

        # Segoe Fluent Icons / Segoe MDL2 Assets: ChromeMinimize, ChromeClose,
        # ChromeRestore, ChromeMaximize.
        glyph_font = QFont()
        glyph_font.setFamilies(["Segoe Fluent Icons", "Segoe MDL2 Assets"])
        glyph_font.setPointSize(9)
        self._min_button.setFont(glyph_font)
        self._max_button.setFont(glyph_font)
        self._close_button.setFont(glyph_font)
        self._min_button.setText("\uE921")
        self._close_button.setText("\uE8BB")
        self._sync_max_glyph()

        accent = COLOR_ACCENT
        self.setStyleSheet(
            "QToolButton:hover {"
            f" background-color: rgba({accent.red()}, {accent.green()}, {accent.blue()}, 15%);"
            " }"
            "QToolButton:pressed {"
            f" background-color: rgba({accent.red()}, {accent.green()}, {accent.blue()}, 30%);"
            " }"
            "QToolButton#closeButton:hover {"
            " background-color: #e81123;"
            " color: white;"
            " }"
            "QToolButton#closeButton:pressed {"
            " background-color: #c50f1f;"
            " }"
        )
        window.installEventFilter(self)
        self._menu_closed_at = 0.0
        self.app_menu.aboutToHide.connect(self._remember_menu_close)

    def _remember_menu_close(self) -> None:
        import time

        self._menu_closed_at = time.monotonic()

    def _show_menu(self) -> None:
        import time

        if self.app_menu.isVisible():
            self.app_menu.close()
            return
        if time.monotonic() - self._menu_closed_at < 0.3:
            return  # the click that closed it also lands here - don't reopen
        self.app_menu.popup(
            self._menu_button.mapToGlobal(QPoint(0, self._menu_button.height()))
        )

    def eventFilter(self, obj, event) -> bool:
        if obj is self._window and event.type() == QEvent.Type.WindowStateChange:
            self._sync_max_glyph()
        return super().eventFilter(obj, event)

    def _toggle_maximized(self) -> None:
        if self._window.isMaximized():
            self._window.showNormal()
        else:
            self._window.showMaximized()

    def _sync_max_glyph(self) -> None:
        """Set the Fluent ChromeRestore (maximized) / ChromeMaximize glyph."""
        self._max_button.setText("\uE923" if self._window.isMaximized() else "\uE922")

    def add_right_info(self, widget) -> None:
        """Insert a widget at the right edge, left of the window buttons."""
        lay = self.layout()
        lay.insertWidget(lay.indexOf(self._min_button), widget)

    def set_busy(self, busy: bool) -> None:
        self._busy_count += 1 if busy else -1
        self._busy_count = max(0, self._busy_count)
        if self._busy_count > 0:
            if not self._pulse_timer.isActive():
                self._pulse_phase = 0.0
                self._pulse_timer.start()
        else:
            self._pulse_timer.stop()
        self.update()

    def _on_pulse(self) -> None:
        """Advance the busy-wash pulse and repaint the title bar."""
        self._pulse_phase += 0.21  # ~1.4 s per full cycle at 33 ms ticks
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(theme.BG_BASE))
        if self._busy_count > 0:
            # Breathing accent wash: alpha oscillates smoothly between a dim
            # base and a brighter peak so activity reads at a glance.
            import math

            wave = 0.5 + 0.5 * math.sin(self._pulse_phase)
            alpha = int(35 + 50 * wave)
            accent = QColor(
                COLOR_ACCENT.red(), COLOR_ACCENT.green(), COLOR_ACCENT.blue(), alpha
            )
            painter.fillRect(self.rect(), accent)
        # Cyan top-strip with a diagonal cut at the right end, the NMS
        # resources-bar signature: the line angles down into a short dim tail.
        cut, drop = 26, 6
        y = self.height() - 3
        w = self.width()
        strip = [
            QPoint(0, y),
            QPoint(w - cut, y),
            QPoint(w, y + drop),
            QPoint(w, y + drop + 2),
            QPoint(w - cut, y + 2),
            QPoint(0, y + 2),
        ]
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.ACCENT))
        painter.drawPolygon(strip)
        painter.setBrush(QColor(theme.BORDER))
        tail = [
            QPoint(w, y + drop),
            QPoint(w - 44, y + drop),
            QPoint(w - 44, y + drop + 2),
            QPoint(w, y + drop + 2),
        ]
        painter.drawPolygon(tail)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        handle = self._window.windowHandle()
        if handle is not None:
            handle.startSystemMove()
        event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._toggle_maximized()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


# --- collision detail dialog --------------------------------------------------


class _AmbientCentral(QWidget):
    """Central surface: faint NMS ambience (soft glow, dot-matrix) over the window gradient."""

    _dot_tile: "QPixmap | None" = None

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        # One soft magenta glow behind the tree, barely there.
        glow = QRadialGradient(
            self.width() * 0.42, self.height() * 0.5,
            min(self.width(), self.height()) * 0.65,
        )
        glow.setColorAt(0.0, QColor(232, 60, 112, 14))
        glow.setColorAt(1.0, QColor(232, 60, 112, 0))
        painter.fillRect(self.rect(), QBrush(glow))
        # Dot-matrix texture in two opposing corners.
        tile = self._dot_tile or self._make_dot_tile()
        corner = 190
        painter.setOpacity(0.5)
        painter.drawTiledPixmap(
            self.width() - corner, 0, corner, corner, tile
        )
        painter.drawTiledPixmap(0, self.height() - corner, corner, corner, tile)
        painter.setOpacity(1.0)

    def _make_dot_tile(self) -> QPixmap:
        """16x16 tile with a single dim dot, cached for tiled fills."""
        tile = QPixmap(16, 16)
        tile.fill(Qt.GlobalColor.transparent)
        p = QPainter(tile)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(63, 216, 216, 26))
        p.drawRect(0, 0, 1, 1)
        p.end()
        _AmbientCentral._dot_tile = tile
        return tile


class _CollisionDialog(QDialog):
    """Show which mods assign the same pak path and how their edits relate."""

    _KIND_COLOR = {
        K_CONFLICT: COLOR_ERROR,
        K_AMBIGUOUS: COLOR_MERGE,
        K_DUPLICATE: COLOR_DIM,
    }

    def __init__(
        self,
        stored_path: str,
        entries: list[tuple[str, str]],
        conflicts: list[FieldConflict] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Collision Detail")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.MARGIN_WINDOW, theme.MARGIN_WINDOW,
                                  theme.MARGIN_WINDOW, theme.MARGIN_WINDOW)
        layout.setSpacing(theme.SPACING_SECTIONS)
        header = QLabel(f"Pak path assigned by {len(entries)} mods:")
        f = header.font()
        f.setBold(True)
        header.setFont(f)
        layout.addWidget(header)
        for mod_name, entry in sorted(entries):
            row = QLabel(f"• {mod_name}\n    {entry}")
            row.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(row)

        conflicts = conflicts or []
        if conflicts:
            shared = QLabel("Shared fields (edited by more than one mod):")
            sf = shared.font()
            sf.setBold(True)
            shared.setFont(sf)
            layout.addSpacing(theme.SPACING_ROW)
            layout.addWidget(shared)
            for c in conflicts:
                color = self._KIND_COLOR.get(c.kind, COLOR_DIM)
                kind_text = {
                    K_CONFLICT: "CONFLICT",
                    K_AMBIGUOUS: "possible conflict (repeated field)",
                    K_DUPLICATE: "duplicate (same value)",
                }[c.kind]
                title = QLabel(f"{c.path}  —  {kind_text}")
                title.setStyleSheet(
                    f"color: rgb({color.red()}, {color.green()}, {color.blue()});"
                )
                layout.addWidget(title)
                for mod_name, value in sorted(c.edits.items()):
                    row = QLabel(f"      {mod_name} = {value}")
                    row.setTextInteractionFlags(
                        Qt.TextInteractionFlag.TextSelectableByMouse
                    )
                    layout.addWidget(row)

        note = QLabel(
            "Only one MBIN per pak path can exist - these mods must be merged "
            "into a single MBIN before injection."
        )
        note.setWordWrap(True)
        note.setForegroundRole(QPalette.ColorRole.WindowText)
        layout.addSpacing(theme.SPACING_ROW)
        layout.addWidget(note)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        layout.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)


class _OutdatedDialog(QDialog):
    """Show why a mod is marked extra: the fields it brings that vanilla lacks."""

    _MAX_ROWS = 40  # per file; overflow collapses into a count row

    def __init__(self, mod_name: str, files: list[tuple[str, str, object, list]],
                 parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Extra Fields Detail - {mod_name}")
        self.setMinimumWidth(760)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.MARGIN_WINDOW, theme.MARGIN_WINDOW,
                                  theme.MARGIN_WINDOW, theme.MARGIN_WINDOW)
        layout.setSpacing(theme.SPACING_SECTIONS)
        tree = QTreeWidget(self)
        tree.setColumnCount(4)
        tree.setHeaderLabels(["Field", "Mod value", "Vanilla value", "Verdict"])
        tree.header().resizeSection(0, 330)
        tree.header().resizeSection(1, 150)
        tree.header().resizeSection(2, 150)
        layout.addWidget(tree)
        for rel, status, color, rows in files:
            head = QTreeWidgetItem([Path(rel).name, "", "", status])
            head.setForeground(0, color)
            font = head.font(0)
            font.setBold(True)
            head.setFont(0, font)
            head.setToolTip(0, rel)
            tree.addTopLevelItem(head)
            for issue in rows[: self._MAX_ROWS]:
                child = QTreeWidgetItem([
                    issue.path,
                    "-" if issue.mod_value is None else str(issue.mod_value),
                    "-" if issue.vanilla_value is None else str(issue.vanilla_value),
                    issue.verdict,
                ])
                vcolor = _EXTRA_VERDICT_COLOR.get(issue.verdict, COLOR_DIM)
                child.setForeground(0, vcolor)
                child.setForeground(3, vcolor)
                tip = f"mod: {issue.mod_value}\nvanilla: {issue.vanilla_value}"
                if issue.note:
                    tip += f"\n{issue.note}"
                child.setToolTip(0, tip)
                head.addChild(child)
            if len(rows) > self._MAX_ROWS:
                more = QTreeWidgetItem([f"... {len(rows) - self._MAX_ROWS} more rows", "", "", ""])
                more.setDisabled(True)
                head.addChild(more)
            head.setExpanded(True)
        note = QLabel(
            "MISSING rows are fields/entries this mod brings that the current game does "
            "not have - the reason for the extra mark. Either an older game build or "
            "intentional new content; check before installing."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        layout.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)


class _RowActionDelegate(QStyledItemDelegate):
    """Paints the per-mod action buttons into the Actions column; clicks route to handlers."""

    _SLIVER = 14  # arrow sliver on the button's right edge (opens the menu)

    def __init__(self, tree: QTreeWidget, on_action, parent=None) -> None:
        super().__init__(parent)
        self._tree = tree
        self._on_action = on_action
        self._mouse_pos: QPoint | None = None
        self._hover_row = -1
        self._pressed: tuple[int, str] | None = None
        tree.viewport().installEventFilter(self)
        tree.viewport().setMouseTracking(True)

    # --- geometry -----------------------------------------------------------

    def _button_rects(self, cell: QRect) -> tuple[QRect, QRect]:
        margins = 5
        area = cell.adjusted(margins, 3, -margins, -3)
        sliver = self._SLIVER
        return (
            QRect(area.left(), area.top(), area.width(), area.height()),
            QRect(area.right() - sliver + 1, area.top(), sliver, area.height()),
        )

    def sizeHint(self, option, index) -> QSize:
        """Rows must be tall enough for the painted action buttons."""
        hint = super().sizeHint(option, index)
        if index.column() == 5:
            hint.setHeight(max(hint.height(), 28))
        return hint

    def _hit_button(self, pos: QPoint) -> tuple[int, str] | None:
        index = self._tree.indexAt(pos)
        if not index.isValid() or index.column() != 5:
            return None
        state = index.sibling(index.row(), 0).data(_ACTION_ROLE)
        if not state or state.get("busy"):
            return None
        rect = self._tree.visualRect(index)
        primary, arrow = self._button_rects(rect)
        local = pos  # viewport coords == visualRect coords
        if arrow.contains(local) and state.get("menu", ("", False))[0]:
            return (index.row(), "menu")
        if primary.contains(local):
            return (index.row(), "primary")
        return None

    # --- event filter: hover + click -----------------------------------------

    def eventFilter(self, obj, event) -> bool:
        etype = event.type()
        if etype in (
            QEvent.Type.MouseMove, QEvent.Type.Enter, QEvent.Type.Wheel,
            QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
        ):
            pos = event.position().toPoint() if hasattr(event, "position") else QPoint(0, 0)
            self._mouse_pos = pos
            index = self._tree.indexAt(pos)
            new_hover = index.row() if index.isValid() else -1
            if new_hover != self._hover_row or etype == QEvent.Type.MouseMove:
                self._hover_row = new_hover
                self._tree.viewport().update()
            if etype == QEvent.Type.MouseButtonPress:
                self._pressed = self._hit_button(pos)
                self._tree.viewport().update()
            elif etype == QEvent.Type.MouseButtonRelease:
                hit = self._hit_button(pos)
                if hit is not None and self._pressed == hit:
                    index = self._tree.indexAt(pos)
                    name_item = self._tree.itemFromIndex(index.sibling(index.row(), 0))
                    if name_item is not None:
                        self._on_action(name_item.text(0), hit[1], index)
                self._pressed = None
                self._tree.viewport().update()
        elif etype == QEvent.Type.Leave:
            self._mouse_pos = None
            self._hover_row = -1
            self._pressed = None
            self._tree.viewport().update()
        return False

    # Tooltips: Qt's native item tooltips show the combined Actions-cell text
    # from MainWindow._update_action_states (no manual QToolTip calls here).

    # --- painting ------------------------------------------------------------

    def paint(self, painter, option, index) -> None:
        super().paint(painter, option, index)  # row background / selection
        if index.column() != 5:
            return
        state = index.sibling(index.row(), 0).data(_ACTION_ROLE)
        if not state:
            return
        painter.save()
        if state.get("busy"):
            painter.setPen(COLOR_DIM)
            painter.drawText(option.rect, Qt.AlignmentFlag.AlignCenter, state["busy"])
            painter.restore()
            return
        hover = index.row() == self._hover_row
        primary, arrow = self._button_rects(option.rect)
        mouse = self._mouse_pos or QPoint(-1, -1)
        menu_label, menu_enabled = state.get("menu", ("", False))
        has_menu = bool(menu_label)
        # Center the label on the clickable part, excluding the arrow sliver.
        self._paint_button(
            painter, primary, state["primary"][0], state["primary"][1],
            hover and primary.contains(mouse) and not (has_menu and arrow.contains(mouse)),
            self._pressed == (index.row(), "primary"),
            text_rect=primary.adjusted(0, 0, -self._SLIVER, 0),
        )
        self._paint_arrow(
            painter, arrow,
            hover and arrow.contains(mouse),
            self._pressed == (index.row(), "menu"),
            menu_enabled,
            show_triangle=has_menu,
        )
        painter.restore()

    def _paint_button(self, painter, rect: QRect, label: str, enabled: bool,
                      hovered: bool, pressed: bool, text_rect: QRect | None = None) -> None:
        if not label:
            return
        painter.save()
        if not enabled:
            fill, border, text = theme.BG_PANEL, theme.BORDER, "#5a5864"
        elif pressed or hovered:
            fill, border, text = "#242030", theme.ACCENT, "#ffffff"
        else:
            fill, border, text = theme.BG_LIFT, "#3a3744", "#e8e6ee"
        painter.setPen(QColor(border))
        painter.setBrush(QColor(fill))
        painter.drawRect(rect.adjusted(0, 0, -1, -1))  # sharp corners, NMS style
        painter.setPen(QColor(text))
        painter.drawText(text_rect or rect, Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()

    def _paint_arrow(self, painter, rect: QRect, hovered: bool, pressed: bool,
                     enabled: bool, show_triangle: bool) -> None:
        """Divider line (always, for visual balance) + down triangle when a menu exists."""
        painter.save()
        painter.setPen(QColor("#3a3744"))
        painter.drawLine(rect.left(), rect.top() + 3, rect.left(), rect.bottom() - 3)
        if show_triangle:
            if not enabled:
                color = "#5a5864"
            elif pressed or hovered:
                color = "#ffffff"
            else:
                color = "#e8e6ee"
            cx, cy = rect.center().x(), rect.center().y()
            painter.setPen(QColor(color))
            painter.setBrush(QColor(color))
            painter.drawPolygon(QPolygon([
                QPoint(cx - 4, cy - 2), QPoint(cx + 4, cy - 2), QPoint(cx, cy + 3),
            ]))
        painter.restore()


class _MergedPreview(QTreeWidget):
    """Merged-result tree with diff highlighting; shared by editor and merge dialog."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setColumnCount(1)
        self.setHeaderHidden(True)

    def set_data(self, mod_root, van_root) -> None:
        """Merged view; on a strict-merge failure, explain and defer to compare view."""
        try:
            merged, _notes = merge_mods.merge_tree(mod_root, van_root)
        except merge_mods.MergeError as exc:
            self.set_raw_note(
                f"Merged preview unavailable: {exc}\n"
                "This file is injected byte-exact as shipped - use the side-by-side "
                "compare to see the real difference."
            )
            return
        self.set_merged(merged, van_root)

    def set_merged(self, merged_root, van_root, changed_only: bool = False) -> None:
        self.clear()
        self._fill(
            list(merged_root.findall("Property")),
            list(van_root.findall("Property")),
            self.invisibleRootItem(),
            changed_only,
        )
        self.expandAll()

    def set_raw_note(self, text: str) -> None:
        """Raw (non-MBIN) file: no merge tree - show a single note item."""
        self.clear()
        item = QTreeWidgetItem(self, [text])
        item.setForeground(0, COLOR_DIM)
        self.expandAll()

    def _fill(self, merged_props, van_props, parent_item, changed_only=False) -> bool:
        """Build items; returns whether anything was kept (changed_only prunes the rest)."""
        van_by_id: dict[tuple[str | None, str], object] = {}
        van_by_index: dict[tuple[str | None, str], object] = {}
        for vp in van_props:
            vid, vidx = vp.get("_id"), vp.get("_index")
            if vid is not None:
                van_by_id[(vp.get("name"), vid)] = vp
            if vidx is not None:
                van_by_index[(vp.get("name"), vidx)] = vp
        picker = merge_mods.VanillaPicker(van_props)

        kept = False
        for mp in merged_props:
            name = mp.get("name")
            mid, mindex = mp.get("_id"), mp.get("_index")
            inserted = False
            renamed_from = None
            if mid is not None:
                vp = van_by_id.get((name, mid))
                if vp is not None:
                    picker.mark(vp)
                else:
                    renamed = merge_mods._renamed_counterpart(
                        None, van_props, merged_props, mp, name, mid)
                    if renamed is not None:
                        renamed_from = renamed.get("_id")
                        vp = renamed
                        picker.mark(renamed)
            elif mindex is not None and van_by_index.get((name, mindex)) is not None:
                vp = van_by_index[(name, mindex)]
                picker.mark(vp)
            elif mindex is not None:
                vp = None
                inserted = True
            else:
                vp = picker.pick(name, mp)
            label = name or "?"
            if renamed_from is not None:
                label = f"{label}  (renamed from {renamed_from})"
            children = list(mp.findall("Property"))
            if children:
                item = QTreeWidgetItem(parent_item, [label])
                item.setForeground(0, COLOR_MERGE if inserted else QBrush())
                if inserted:
                    item.setText(0, f"{label}  (inserted)")
                sub = self._fill(
                    children, list(vp.findall("Property")) if vp is not None else [],
                    item, changed_only,
                )
                if changed_only and not (sub or inserted):
                    parent_item.removeChild(item)
                else:
                    kept = True
                continue
            value = mp.get("value")
            if value is None:
                if changed_only:
                    continue
                item = QTreeWidgetItem(parent_item, [label])
                item.setForeground(0, QBrush())
                continue
            text = f"{label} = {value}"
            changed = inserted or (
                vp is not None and not vp.findall("Property") and vp.get("value") != value
            )
            if changed_only and not changed:
                continue
            item = QTreeWidgetItem(parent_item, [text])
            if inserted:
                item.setText(0, f"{text}  (inserted)")
                item.setForeground(0, COLOR_CLEAN)
            elif changed:
                item.setForeground(0, COLOR_MERGE)
            else:
                item.setForeground(0, QBrush())
            kept = True
        return kept


class _TreeValueDelegate(QStyledItemDelegate):
    """Inline editor for a mod-tree leaf: edits only the value part of
    'name = value', committing to the underlying element."""

    def __init__(self, tree, on_commit, parent=None) -> None:
        super().__init__(parent)
        self._tree = tree
        self._on_commit = on_commit

    def setEditorData(self, editor, index) -> None:
        item = self._tree.itemFromIndex(index)
        elem = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        text = elem.get("value") if elem is not None else (index.data() or "")
        editor.setText(text or "")

    def setModelData(self, editor, model, index) -> None:
        item = self._tree.itemFromIndex(index)
        elem = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        if elem is None:
            return
        name = item.text(0).partition(" = ")[0]
        new_value = editor.text()
        item.setText(0, f"{name} = {new_value}")
        if new_value != (elem.get("value") or ""):
            self._on_commit(elem, new_value)


class _CompareTrees(QWidget):
    """Side-by-side mod/vanilla trees: linked nav, diff highlight, inline edits."""

    edited = Signal()

    def __init__(self, mod_root, van_root, editable: bool, parent=None) -> None:
        super().__init__(parent)
        self._mod_root = mod_root
        self._van_root = van_root
        self._editable = editable
        self._building = False
        self._syncing = False
        self._pairs: dict[int, QTreeWidgetItem] = {}  # left item -> right item
        self._pairs_r: dict[int, QTreeWidgetItem] = {}  # right item -> left item
        self._pair_vpid: dict[int, QTreeWidgetItem] = {}  # id(van elem) -> left item
        self._dups: dict[int, int] = {}  # id(elem) -> duplicate group size

        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.MARGIN_TAB, theme.MARGIN_TAB,
                                  theme.MARGIN_TAB, theme.MARGIN_TAB)
        layout.setSpacing(theme.SPACING_ROW)
        top = QHBoxLayout()
        self._search = QLineEdit(self)
        self._search.setPlaceholderText("Search field name…")
        self._search.textChanged.connect(lambda _t: self.rebuild())
        self._search_toggles = SearchToggles(self._search)
        self._search_toggles.changed.connect(self.rebuild)
        top.addWidget(self._search, 1)
        self._changed_only = QCheckBox("Changed only", self)
        # Persisted globally (shared with the merge dialog's preview filter).
        self._changed_only.blockSignals(True)
        self._changed_only.setChecked(
            _settings().value("changed_only", False) in (True, "true")
        )
        self._changed_only.blockSignals(False)
        self._changed_only.toggled.connect(self._on_changed_only)
        top.addWidget(self._changed_only)
        layout.addLayout(top)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self._left = QTreeWidget(self)
        self._left.setHeaderLabel("Mod file" + ("" if editable else " (read-only)"))
        self._right = QTreeWidget(self)
        self._right.setHeaderLabel("Vanilla - full tree (right-click to pull into mod)")
        for tree in (self._left, self._right):
            tree.setColumnCount(1)
            tree.setAlternatingRowColors(True)
            tree.setWordWrap(False)
        splitter.addWidget(self._left)
        splitter.addWidget(self._right)
        splitter.setSizes((1, 1))
        layout.addWidget(splitter, 1)

        self._left.itemExpanded.connect(lambda item: self._sync_expand(item, True))
        self._left.itemCollapsed.connect(lambda item: self._sync_expand(item, False))
        self._left.itemSelectionChanged.connect(
            lambda: self._align_to_selection(self._left)
        )
        self._right.itemSelectionChanged.connect(
            lambda: self._align_to_selection(self._right)
        )
        self._left.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._left.customContextMenuRequested.connect(self._on_left_menu)
        # Anchor-based scroll sync: align the panes on the paired item.
        self._left.verticalScrollBar().valueChanged.connect(
            lambda _v: self._sync_scroll_from(self._left)
        )
        self._right.verticalScrollBar().valueChanged.connect(
            lambda _v: self._sync_scroll_from(self._right)
        )
        self._last_anchor: tuple[int, int] | None = None
        if editable:
            self._left.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked)
            self._left.setItemDelegate(
                _TreeValueDelegate(self._left, self._commit_value, self)
            )
        self._right.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._right.customContextMenuRequested.connect(self._on_right_menu)

    # --- building -----------------------------------------------------------

    def _on_changed_only(self, checked: bool) -> None:
        """Persist the global preference, then rebuild with the new filter."""
        _settings().setValue("changed_only", checked)
        self.rebuild()

    def rebuild(self) -> None:
        _ok, match = self._search_toggles.matcher(self._search.text())
        if not self._search.text().strip():
            match = None  # no query: unfiltered browse (preserves pair-linking mode)
        changed_only = self._changed_only.isChecked()
        self._building = True
        try:
            self._left.clear()
            self._right.clear()
            self._pairs.clear()
            self._pairs_r.clear()
            self._pair_vpid.clear()
            self._dups = verify_mods._duplicate_groups(self._mod_root, self._van_root)
            van_props = list(self._van_root.findall("Property"))
            left_items, right_items = self._fill_mod(
                list(self._mod_root.findall("Property")), van_props,
                match, changed_only,
            )
            for item in left_items:
                self._left.invisibleRootItem().addChild(item)
            if changed_only:
                for item in right_items:
                    self._right.invisibleRootItem().addChild(item)
            else:
                # Full vanilla tree for browsing (linked to paired mod nodes).
                for item in self._fill_van(van_props, match):
                    self._right.invisibleRootItem().addChild(item)
            self._left.expandAll()
            self._right.expandAll()
        finally:
            self._building = False

    def _fill_mod(self, mod_props, van_props, match: Callable | None,
                  changed_only: bool) -> tuple[list, list]:
        """Build the left (mod) tree items; filtered mode also returns vanilla mirrors."""
        van_by_id: dict[tuple[str | None, str], object] = {}
        van_by_index: dict[tuple[str | None, str], object] = {}
        for vp in van_props:
            vid, vidx = vp.get("_id"), vp.get("_index")
            if vid is not None:
                van_by_id[(vp.get("name"), vid)] = vp
            if vidx is not None:
                van_by_index[(vp.get("name"), vidx)] = vp
        picker = merge_mods.VanillaPicker(van_props)

        left_out: list[QTreeWidgetItem] = []
        right_out: list[QTreeWidgetItem] = []
        for mp in mod_props:
            name = mp.get("name") or "?"
            mid, mindex = mp.get("_id"), mp.get("_index")
            mremove = mp.get("_remove") is not None
            renamed_from = None
            if mid is not None:
                vp = van_by_id.get((name, mid))
                if vp is not None:
                    picker.mark(vp)
                else:
                    renamed = merge_mods._renamed_counterpart(
                        None, van_props, mod_props, mp, name, mid)
                    if renamed is not None:
                        renamed_from = renamed.get("_id")
                        vp = renamed
                        picker.mark(renamed)
            elif mindex is not None and van_by_index.get((name, mindex)) is not None:
                vp = van_by_index[(name, mindex)]
                picker.mark(vp)
            elif mindex is not None:
                vp = None
            else:
                vp = picker.pick(name, mp)
            children = list(mp.findall("Property"))
            van_children = list(vp.findall("Property")) if vp is not None else []
            value = mp.get("value")
            inserted = vp is None and not mremove
            child_left, child_right = ([], [])
            if children:
                child_left, child_right = self._fill_mod(
                    children, van_children, match, changed_only
                )
            changed = (
                mremove or inserted
                or (
                    value is not None and not children and not van_children
                    and vp is not None and vp.get("value") != value
                )
                or bool(child_left)
            )
            if changed_only and not changed:
                continue
            if match and not self._matches(name, value, match) and not child_left:
                continue
            ltext = f"{name} = {value}" if value is not None and not children else name
            if renamed_from is not None:
                ltext += f"  [renamed from {renamed_from}]"
            if mremove:
                ltext = f"{name}  [removed]"
            elif inserted and not children:
                ltext = (
                    f"{name} = {value}  [inserted]"
                    if value is not None else f"{name}  [inserted]"
                )
            dup_n = self._dups.get(id(mp))
            if dup_n:
                ltext += "  [duplicate]"
            litem = QTreeWidgetItem([ltext])
            litem.setData(0, Qt.ItemDataRole.UserRole, mp)
            if dup_n:
                litem.setToolTip(
                    0,
                    f"this field name appears {dup_n} times in the same table "
                    "- keep one copy (right-click to remove/move)",
                )
            if mremove:
                litem.setForeground(0, COLOR_ERROR)
            elif inserted:
                litem.setForeground(0, COLOR_CLEAN)
            elif changed:
                litem.setForeground(0, COLOR_MERGE)
            if match and self._matches(name, value, match):
                litem.setBackground(0, QColor(255, 154, 60, 60))
            if self._editable and not children and vp is not None and not mremove:
                litem.setFlags(litem.flags() | Qt.ItemFlag.ItemIsEditable)
            for child in child_left:
                litem.addChild(child)
            # Filtered mode builds the right counterpart here; full mode lets
            # _fill_van link via _pair_vpid.
            if vp is not None:
                self._pair_vpid[id(vp)] = litem
            left_out.append(litem)
            if vp is not None and changed_only:
                rtext = (
                    f"{name} = {vp.get('value')}"
                    if value is not None and not van_children else name
                )
                ritem = QTreeWidgetItem([rtext])
                self._pairs[id(litem)] = ritem
                self._pairs_r[id(ritem)] = litem
                for rc in child_right:
                    ritem.addChild(rc)
                right_out.append(ritem)
        return left_out, right_out

    @staticmethod
    def _matches(name: str, value, match: Callable[[str], bool]) -> bool:
        return match(name) or (value is not None and match(str(value)))

    def _fill_van(self, van_props, match: Callable | None) -> list[QTreeWidgetItem]:
        """Right tree: the complete vanilla file; mod-touched leaves get highlight colors."""
        right_out: list[QTreeWidgetItem] = []
        for vp in van_props:
            name = vp.get("name") or "?"
            children = list(vp.findall("Property"))
            value = vp.get("value")
            child_items = self._fill_van(children, match) if children else []
            if match and not self._matches(name, value, match) and not child_items:
                continue
            rtext = f"{name} = {value}" if value is not None and not children else name
            ritem = QTreeWidgetItem([rtext])
            ritem.setData(0, Qt.ItemDataRole.UserRole, vp)
            # Link to the left counterpart when the mod touches this node,
            # and mirror the mod-side change highlighting.
            litem = self._pair_vpid.get(id(vp))
            if litem is not None:
                self._pairs[id(litem)] = ritem
                self._pairs_r[id(ritem)] = litem
                mp = litem.data(0, Qt.ItemDataRole.UserRole)
                if (
                    value is not None and not children and mp is not None
                    and not mp.findall("Property")
                ):
                    if mp.get("_remove") is not None:
                        ritem.setForeground(0, COLOR_ERROR)
                        ritem.setToolTip(0, "removed by the mod")
                    elif mp.get("value") != value:
                        ritem.setForeground(0, COLOR_MERGE)
                        ritem.setToolTip(0, f"the mod changes this to: {mp.get('value')}")
            for child in child_items:
                ritem.addChild(child)
            # Mirror the left side's "region changed" cue: containers whose
            # descendant changed turn amber there, so they must here too.
            if value is None or children:
                if any(c.foreground(0).color() == COLOR_MERGE for c in child_items):
                    ritem.setForeground(0, COLOR_MERGE)
            right_out.append(ritem)
        return right_out

    # --- interaction ----------------------------------------------------------

    def _sync_expand(self, item: QTreeWidgetItem, expanded: bool) -> None:
        if self._building or self._syncing:
            return
        counterpart = self._pairs.get(id(item))
        if counterpart is None:
            return
        self._syncing = True
        try:
            counterpart.setExpanded(expanded)
        finally:
            self._syncing = False

    def _sync_scroll_from(self, source: QTreeWidget) -> None:
        """Align the other pane on the counterpart of the first visible item
        (unpaired items anchor to the nearest preceding paired one)."""
        if self._building or self._syncing:
            return
        item = source.itemAt(QPoint(0, 0))
        if item is None:
            return
        anchor = (id(source), id(item))
        if self._last_anchor == anchor:
            return  # same anchor as the last sync; nothing to do
        pairs = self._pairs if source is self._left else self._pairs_r
        target = self._nearest_pair_at_or_above(item, pairs)
        if target is None:
            return  # no relation at all: leave the other pane alone
        self._last_anchor = anchor
        self._syncing = True
        try:
            other = self._right if source is self._left else self._left
            other.scrollToItem(target, QAbstractItemView.ScrollHint.PositionAtTop)
        finally:
            self._syncing = False

    @staticmethod
    def _prev_sibling(item: QTreeWidgetItem) -> QTreeWidgetItem | None:
        """The item's previous sibling (PySide6 has no previousSibling())."""
        parent = item.parent()
        if parent is None:
            tree = item.treeWidget()
            idx = tree.indexOfTopLevelItem(item) if tree is not None else 0
            return tree.topLevelItem(idx - 1) if tree is not None and idx > 0 else None
        idx = parent.indexOfChild(item)
        return parent.child(idx - 1) if idx > 0 else None

    def _nearest_pair_at_or_above(self, item: QTreeWidgetItem, pairs: dict):
        """The paired counterpart of this item, or of the closest item at or
        above it (previous siblings, then ancestors and their predecessors)."""
        node = item
        while node is not None:
            sib = node
            while sib is not None:
                pair = pairs.get(id(sib))
                if pair is not None:
                    return pair
                sib = self._prev_sibling(sib)
            node = node.parent()
        return None

    def _align_to_selection(self, tree: QTreeWidget) -> None:
        """Clicking/arrowing to a row in one pane aligns the other pane on
        its counterpart (same nearest-paired rule)."""
        item = tree.currentItem()
        if item is None or self._building or self._syncing:
            return
        pairs = self._pairs if tree is self._left else self._pairs_r
        target = self._nearest_pair_at_or_above(item, pairs)
        if target is None:
            return
        self._syncing = True
        try:
            other = self._right if tree is self._left else self._left
            other.scrollToItem(target, QAbstractItemView.ScrollHint.PositionAtTop)
        finally:
            self._syncing = False

    def _commit_value(self, elem, new_value: str) -> None:
        elem.set("value", new_value)
        self.rebuild()
        self.edited.emit()

    def _on_left_menu(self, pos) -> None:
        item = self._left.itemAt(pos)
        if item is None or not self._editable:
            return
        elem = item.data(0, Qt.ItemDataRole.UserRole)
        if elem is None:
            return
        menu = QMenu(self)
        if elem.get("_remove") is not None:
            action = menu.addAction("Undo removal")
            action.triggered.connect(lambda: self._apply_op("undo_removal", elem))
        elif self._paired_van(elem) is not None:
            heal = self._unpaired_same_name_sibling(elem) is not None
            action = menu.addAction(
                "Remove duplicate copy (sibling pairs with vanilla)"
                if heal else "Remove this entry"
            )
            action.triggered.connect(lambda: self._apply_op("delete", elem))
            if not heal:
                action_rm = menu.addAction("Remove from game (deletes from pak file)")
                action_rm.triggered.connect(lambda: self._apply_op("remove", elem))
            action2 = menu.addAction("Insert duplicate as new list entry")
            action2.triggered.connect(lambda: self._apply_op("insert", elem))
            conformed = _format_drift(elem, self._paired_van(elem))
            if conformed is not None:
                action3 = menu.addAction(f"Fix formatting (write as {conformed})")
                action3.triggered.connect(lambda: self._apply_op("fix_format", elem))
        else:
            # Dead entry: vanilla doesn't have it, so a _remove directive
            # would be a no-op - the fix is deleting it from the mod file.
            action = menu.addAction("Delete from mod (dead entry)")
            action.triggered.connect(lambda: self._apply_op("delete", elem))
        self._add_move_actions(menu, elem)
        menu.exec(self._left.viewport().mapToGlobal(pos))

    def _add_move_actions(self, menu: QMenu, elem) -> None:
        """Move up/down within the same parent (keeps hand-edited files tidy)."""
        mod_parents = {c: p for p in self._mod_root.iter() for c in p}
        parent = mod_parents.get(elem)
        if parent is None:
            return
        sibs = list(parent)
        idx = sibs.index(elem)
        if idx > 0:
            menu.addAction("Move up").triggered.connect(
                lambda: self._apply_op("move_up", elem))
        if idx < len(sibs) - 1:
            menu.addAction("Move down").triggered.connect(
                lambda: self._apply_op("move_down", elem))

    def _apply_op(self, op: str, elem) -> None:
        if op == "remove" and self._unpaired_same_name_sibling(elem) is not None:
            # Duplicate consume: delete this copy so its unpaired same-name
            # sibling takes the vanilla pairing (a _remove would strand it).
            op = "delete"
        if op == "remove":
            elem.set("_remove", "")
        elif op == "fix_format":
            conformed = _format_drift(elem, self._paired_van(elem))
            if conformed is not None:
                elem.set("value", conformed)
        elif op == "undo_removal":
            elem.attrib.pop("_remove", None)
        elif op == "delete":
            mod_parents = {c: p for p in self._mod_root.iter() for c in p}
            parent = mod_parents.get(elem)
            if parent is not None:
                parent.remove(elem)
        elif op == "insert":
            mod_parents = {c: p for p in self._mod_root.iter() for c in p}
            parent = mod_parents.get(elem)
            if parent is None:
                return
            duplicate = copy.deepcopy(elem)
            duplicate.attrib.pop("_id", None)
            duplicate.attrib.pop("_remove", None)
            van_parent = self._find_van_parent(elem)
            if van_parent is not None:
                van_count = sum(
                    1 for c in van_parent if c.get("name") == elem.get("name")
                )
                duplicate.set("_index", str(van_count))
            parent.insert(list(parent).index(elem) + 1, duplicate)
        elif op in ("move_up", "move_down"):
            mod_parents = {c: p for p in self._mod_root.iter() for c in p}
            parent = mod_parents.get(elem)
            if parent is not None:
                sibs = list(parent)
                idx = sibs.index(elem)
                new = idx - 1 if op == "move_up" else idx + 1
                if 0 <= new < len(sibs):
                    parent.remove(elem)
                    parent.insert(new, elem)
        self.rebuild()
        self.edited.emit()

    # --- right tree menu (browse vanilla, pull into mod) ------------------------

    def _on_right_menu(self, pos) -> None:
        item = self._right.itemAt(pos)
        if item is None or not self._editable:
            return
        elem = item.data(0, Qt.ItemDataRole.UserRole)
        if elem is None:
            return
        menu = QMenu(self)
        if elem.findall("Property"):
            action = menu.addAction("Pull whole entry into mod")
        else:
            action = menu.addAction(f"Pull into mod (value: {elem.get('value')})")
        action.triggered.connect(lambda: self._pull_into_mod(elem))
        menu.exec(self._right.viewport().mapToGlobal(pos))

    def _pull_into_mod(self, van_elem) -> None:
        """Adopt a vanilla field into the mod (minimal container chain, value = vanilla's)."""
        new_elem, _action = merge_mods.adopt_vanilla_field(
            self._mod_root, self._van_root, van_elem
        )
        self.rebuild()
        self.edited.emit()
        # Select the new node and open its inline editor, ready to type.
        stack = [
            self._left.topLevelItem(i)
            for i in range(self._left.topLevelItemCount())
        ]
        while stack:
            item = stack.pop()
            if item.data(0, Qt.ItemDataRole.UserRole) is new_elem:
                self._left.setCurrentItem(item)
                self._left.scrollToItem(item)
                if self._editable and not item.childCount():
                    self._left.editItem(item, 0)
                return
            stack.extend(item.child(i) for i in range(item.childCount()))

    def _find_van_parent(self, mod_elem):
        """Vanilla parent of the mod element's pairing, if it has one."""
        van_elem = self._paired_van(mod_elem)
        if van_elem is None:
            return None
        for p in self._van_root.iter():
            if any(c is van_elem for c in p):
                return p
        return None

    def _paired_van(self, mod_elem):
        """Locate the vanilla counterpart of a mod element (keyed walk)."""
        def walk(mod_props, van_props):
            van_by_id = {
                (vp.get("name"), vp.get("_id")): vp
                for vp in van_props if vp.get("_id") is not None
            }
            van_by_index = {
                (vp.get("name"), vp.get("_index")): vp
                for vp in van_props if vp.get("_index") is not None
            }
            by_name: dict[str | None, list] = {}
            for vp in van_props:
                by_name.setdefault(vp.get("name"), []).append(vp)
            consumed: dict[str | None, int] = {}
            for mp in mod_props:
                name = mp.get("name")
                mid, mindex = mp.get("_id"), mp.get("_index")
                vp = None
                if mid is not None:
                    vp = van_by_id.get((name, mid))
                elif mindex is not None and van_by_index.get((name, mindex)) is not None:
                    vp = van_by_index[(name, mindex)]
                elif mindex is None:
                    cands = by_name.get(name, [])
                    i = consumed.get(name, 0)
                    consumed[name] = i + 1
                    vp = cands[i] if i < len(cands) else None
                if mp is mod_elem:
                    return mp, vp
                if mp.get("_remove") is not None or (
                    mindex is not None and vp is None
                ):
                    continue  # directive subtrees have no vanilla pairing
                result = walk(list(mp.findall("Property")),
                              list(vp.findall("Property")) if vp is not None else [])
                if result is not None:
                    return result
            return None

        result = walk(list(self._mod_root.findall("Property")),
                      list(self._van_root.findall("Property")))
        if result is None:
            return None
        _mp, vp = result
        return vp

    def _unpaired_same_name_sibling(self, elem):
        """A same-name sibling of elem in the mod tree that has no vanilla
        pairing (an inserted duplicate copy), or None."""
        mod_parents = {c: p for p in self._mod_root.iter() for c in p}
        parent = mod_parents.get(elem)
        if parent is None:
            return None
        for sib in parent:
            if sib is elem or sib.get("name") != elem.get("name"):
                continue
            if sib.get("_remove") is not None:
                continue
            if self._paired_van(sib) is None:
                return sib
        return None


class _AboutDialog(QDialog):
    """About box: feature summary, credits, license."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("About NMS Pak Inspector")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.MARGIN_WINDOW, theme.MARGIN_WINDOW,
                                  theme.MARGIN_WINDOW, theme.MARGIN_WINDOW)
        layout.setSpacing(theme.SPACING_SECTIONS)
        name_label = QLabel(
            '<span style="font-size:13pt; font-weight:bold;">NMS Pak Inspector</span>',
            self,
        )
        layout.addWidget(name_label)
        body_label = QLabel(
            "A simple tool that can inspect, edit, and install No Man's Sky mods",
            self,
        )
        body_label.setWordWrap(True)
        layout.addWidget(body_label)
        author_label = QLabel(
            'By Kilvoctu: <a href="https://github.com/Kilvoctu/nms_pak_inspector">Source</a>',
            self,
        )
        author_label.setOpenExternalLinks(True)
        layout.addWidget(author_label)
        credit_label = QLabel(
            'Uses <a href="https://github.com/monkeyman192/MBINCompiler">MBINCompiler</a> '
            "by monkeyman192.",
            self,
        )
        credit_label.setOpenExternalLinks(True)
        layout.addWidget(credit_label)
        license_label = QLabel("Released under the MIT License.", self)
        layout.addWidget(license_label)
        self.adjustSize()

    def showEvent(self, event: QShowEvent) -> None:
        """Lock the measured size once, after the real-font layout exists."""
        if self.minimumHeight() != self.maximumHeight():
            self.setFixedSize(self.sizeHint())
        super().showEvent(event)


class _NexusInfoDialog(QDialog):
    """Nexus metadata for one mod: versions, update verdict, page link."""

    def __init__(self, mod_name: str, result: dict, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Nexus Info")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.MARGIN_WINDOW, theme.MARGIN_WINDOW,
                                  theme.MARGIN_WINDOW, theme.MARGIN_WINDOW)
        layout.setSpacing(theme.SPACING_SECTIONS)

        parsed = result.get("parsed")
        if parsed is None:
            note = QLabel(
                f"\"{mod_name}\" was not recognized as a Nexus download.<br>"
                "Nexus archives are named like:<br>"
                "<code>Name ModID Version YYYY-MM-DDTHH-MMZ Hash.zip</code>",
                self,
            )
            note.setWordWrap(True)
            layout.addWidget(note)
            self.setFixedWidth(480)
            self.adjustSize()
            return

        mod = result.get("mod")
        latest = result.get("latest")
        error = result.get("error")

        # The Nexus page name follows the page's primary file, which may be a
        # different download than the one installed - lead with ours.
        page_name = mod.get("name", "?") if mod else None
        title_text = parsed["name"] if not page_name else (
            f'{parsed["name"]}  <span style="font-size:8pt; color:#808080;">'
            f"(Nexus page: {page_name})</span>"
        )
        title = QLabel(
            f'<span style="font-size:13pt; font-weight:bold;">{title_text}</span>',
            self,
        )
        title.setWordWrap(True)
        layout.addWidget(title)

        def row(label: str, value: str, color: QColor | None = None) -> None:
            # No wordWrap: the dialog width adapts to the widest row instead.
            text = QLabel(f"<b>{label}:</b> {value}", self)
            if color is not None:
                text.setStyleSheet(
                    f"color: rgb({color.red()}, {color.green()}, {color.blue()});"
                )
            layout.addWidget(text)

        def stamp(epoch) -> str:
            if not epoch:
                return "?"
            from datetime import datetime, timezone

            return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M UTC"
            )

        if mod:
            uploader = (mod.get("user") or {}).get("name") or "?"
            row(
                "Author",
                f"{uploader} · {mod.get('mod_downloads', 0):,} downloads",
            )
            if mod.get("summary"):
                summary = QLabel(mod["summary"], self)
                summary.setWordWrap(True)
                layout.addWidget(summary)
        row("Your version", f"{parsed['version']}  (uploaded {stamp(parsed['uploaded'])})")
        if latest:
            latest_stamp = stamp(latest.get("uploaded_timestamp"))
            row(
                "Latest on Nexus",
                f"{latest.get('version') or '?'}  (uploaded {latest_stamp})",
            )
        if error:
            row("Status", f"Nexus request failed - {error}", COLOR_ERROR)
        elif latest is None:
            row("Status", "no downloadable files listed on Nexus", COLOR_UNMATCHED)
        else:
            if nexus.is_update_available(parsed, latest, bool(result.get("family_match"))):
                row(
                    "Status",
                    f"update available: {parsed['version']} → {latest.get('version')}",
                    COLOR_MERGE,
                )
            else:
                row("Status", "up to date", COLOR_CLEAN)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        page = QPushButton(f"Open Nexus page (mod {parsed['mod_id']})")
        page.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(nexus.page_url(parsed["mod_id"])))
        )
        buttons.addWidget(page)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self.adjustSize()
        # Content-derived width: wide enough for the widest row, capped so a
        # long summary/error wraps instead of stretching the dialog.
        self.setFixedWidth(min(max(self.sizeHint().width(), 420), 800))
        self.adjustSize()

    def showEvent(self, event: QShowEvent) -> None:
        """Re-measure the height once real fonts exist; the width stays fixed."""
        self.setFixedHeight(self.sizeHint().height())
        super().showEvent(event)


class _NexusKeyDialog(QDialog):
    """Set the personal Nexus API key (paste, or import from SingularityMM)."""

    def __init__(self, current: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Nexus API Key")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.MARGIN_WINDOW, theme.MARGIN_WINDOW,
                                  theme.MARGIN_WINDOW, theme.MARGIN_WINDOW)
        layout.setSpacing(theme.SPACING_SECTIONS)
        info = QLabel(
            "Nexus metadata needs a <b>personal API key</b> (one-time setup):<br>"
            '1. Open <a href="https://www.nexusmods.com/users/myaccount?tab=api+access">'
            "nexusmods.com → Settings → API Access</a><br>"
            "2. Generate/copy a personal key and paste it below.",
            self,
        )
        info.setWordWrap(True)
        info.setOpenExternalLinks(True)
        layout.addWidget(info)
        self._edit = QLineEdit(self)
        self._edit.setPlaceholderText("Paste API key…")
        self._edit.setText(current)
        layout.addWidget(self._edit)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        clear = QPushButton("Clear")
        clear.clicked.connect(self._clear)
        buttons.addWidget(clear)
        save = QPushButton("Save")
        save.setDefault(True)
        save.clicked.connect(self.accept)
        buttons.addWidget(save)
        layout.addLayout(buttons)
        self.adjustSize()

    def _clear(self) -> None:
        self._edit.clear()
        self.accept()

    def key(self) -> str:
        return self._edit.text().strip()

    def showEvent(self, event: QShowEvent) -> None:
        """Lock the measured size once, after the real-font layout exists."""
        if self.minimumHeight() != self.maximumHeight():
            self.setFixedSize(self.sizeHint())
        super().showEvent(event)


class _NexusUpdatesDialog(QDialog):
    """Results of the bulk Nexus update check: mods with updates, or an all-clear."""

    def __init__(self, result: dict, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Nexus Update Check")
        layout = QVBoxLayout(self)

        updates = result.get("updates") or []
        errors = result.get("errors") or []
        skipped = result.get("skipped") or []
        summary = QLabel(
            f"{result.get('checked', 0)} mod(s) checked · "
            f"{len(updates)} update(s) · {len(skipped)} skipped (no Nexus id)"
            + (f" · {len(errors)} failed" if errors else ""),
            self,
        )
        layout.addWidget(summary)

        if updates:
            table = QTableWidget(len(updates), 4, self)
            table.setHorizontalHeaderLabels(
                ["Mod", "Your version", "Latest on Nexus", "Uploaded"])
            table.verticalHeader().setVisible(False)
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
            table.setWordWrap(False)
            table.setTextElideMode(Qt.TextElideMode.ElideRight)
            table.itemDoubleClicked.connect(self._open_page)
            from datetime import datetime, timezone

            for r, u in enumerate(updates):
                stamp = datetime.fromtimestamp(
                    u["uploaded"], tz=timezone.utc
                ).strftime("%Y-%m-%d") if u.get("uploaded") else "?"
                name_item = QTableWidgetItem(u["name"])
                name_item.setData(Qt.ItemDataRole.UserRole, u["mod_id"])
                table.setItem(r, 0, name_item)
                table.setItem(r, 1, QTableWidgetItem(str(u["version"])))
                table.setItem(r, 2, QTableWidgetItem(str(u["latest_version"])))
                table.setItem(r, 3, QTableWidgetItem(stamp))
            table.item(0, 0).setSelected(True)
            table.resizeColumnsToContents()
            table.setColumnWidth(0, min(table.columnWidth(0), 340))
            hint = table.verticalHeader().defaultSectionSize() * len(updates) + 46
            table.setFixedHeight(min(hint, 420))
            layout.addWidget(table, 1)
            note = QLabel("Double-click a row to open its Nexus page.", self)
            note.setForeground(COLOR_DIM)
            layout.addWidget(note)
        else:
            message = QLabel("All Nexus mods are up to date.", self)
            message.setWordWrap(True)
            layout.addWidget(message)

        for name, err in errors:
            row = QLabel(f"{name}: {err}", self)
            row.setForeground(COLOR_UNMATCHED)
            row.setWordWrap(True)
            layout.addWidget(row)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)

    def _open_page(self, item: QTableWidgetItem) -> None:
        mod_id = item.tableWidget().item(item.row(), 0).data(Qt.ItemDataRole.UserRole)
        if mod_id:
            QDesktopServices.openUrl(QUrl(nexus.page_url(mod_id)))


class _RawConflictsDialog(QDialog):
    """Pick a winner per raw file that several loose mods ship with differing bytes."""

    def __init__(self, conflicts: list, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Raw File Conflicts")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.MARGIN_WINDOW, theme.MARGIN_WINDOW,
                                  theme.MARGIN_WINDOW, theme.MARGIN_WINDOW)
        layout.setSpacing(theme.SPACING_SECTIONS)
        intro = QLabel(
            "These files cannot be merged (not property trees) - each is "
            "shipped by several loose mods with different bytes. Pick which "
            "mod's copy wins; your choice is remembered.", self)
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self._combos: dict[str, QComboBox] = {}
        for c in conflicts:
            label = QLabel(f"{c['target']}", self)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(label)
            combo = QComboBox(self)
            for contrib in c["contributors"]:
                size = f"{contrib['size']:,} B" if contrib["size"] else "?"
                combo.addItem(
                    f"{contrib['name']}  ({size}, install order {contrib['order']})",
                    userData=contrib["name"],
                )
            if c.get("pick"):
                idx = combo.findData(c["pick"])
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            self._combos[c["key"]] = combo
            layout.addWidget(combo)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel install")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        ok = QPushButton("Save picks and install")
        ok.clicked.connect(self.accept)
        ok.setDefault(True)
        buttons.addWidget(ok)
        layout.addLayout(buttons)

    def picks(self) -> dict:
        return {key: combo.currentData() for key, combo in self._combos.items()}


class _MergeDialog(QDialog):
    """Resolve cross-mod conflicts for a group injection and preview the merged result before writing."""

    def __init__(self, preview: dict, injected_names: list[str], parent=None) -> None:
        super().__init__(parent)
        self._preview = preview
        self.accepted_inject = False
        self.resolutions: dict[str, int] = {}
        names = preview["mod_names"]
        n_files = len(preview["files"])
        n_conflicts = sum(
            len(f["conflicts"]) for f in preview["files"].values()
        )
        self.setWindowTitle("Merge Mods for Injection")
        self.setMinimumSize(720, 480)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.MARGIN_WINDOW, theme.MARGIN_WINDOW,
                                  theme.MARGIN_WINDOW, theme.MARGIN_WINDOW)
        layout.setSpacing(theme.SPACING_SECTIONS)

        header = QLabel(
            f"{len(names)} mod(s) share {n_files} pak file(s): "
            + ", ".join(names)
        )
        f = header.font()
        f.setBold(True)
        header.setFont(f)
        layout.addWidget(header)
        injected_note = [
            n for n in names if n in injected_names
        ]
        if injected_note:
            note = QLabel(
                "Already injected (will be updated in place): "
                + ", ".join(injected_note)
            )
            note.setWordWrap(True)
            layout.addWidget(note)

        if n_conflicts:
            info = QLabel(
                f"{n_conflicts} field(s) are claimed by more than one mod with "
                "different values - pick the winner for each. Everything else "
                "merges automatically."
            )
            info.setWordWrap(True)
            layout.addWidget(info)

            self._table = QTableWidget(n_conflicts, 3, self)
            self._table.setHorizontalHeaderLabels(
                ["Field", "Values", "Winner"]
            )
            self._table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            self._table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            self._table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            self._table.verticalHeader().setVisible(False)
            self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            row = 0
            for file in preview["files"].values():
                for conflict in file["conflicts"]:
                    participants = file["participants"]
                    field_item = QTableWidgetItem(
                        f"{conflict.path}\n({file['stored']})"
                    )
                    field_item.setFlags(field_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self._table.setItem(row, 0, field_item)
                    values_text = "\n".join(
                        f"{participants[idx]}: {value}"
                        for idx, value in conflict.choices
                    )
                    values_item = QTableWidgetItem(values_text)
                    values_item.setFlags(values_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self._table.setItem(row, 1, values_item)
                    combo = QComboBox(self)
                    for idx, value in conflict.choices:
                        combo.addItem(f"{participants[idx]}: {value}", idx)
                    combo.setCurrentIndex(0)
                    combo.currentIndexChanged.connect(
                        lambda _i, c=conflict, cb=combo: self._set_winner(c, cb)
                    )
                    self._table.setCellWidget(row, 2, combo)
                    row += 1
            layout.addWidget(self._table, 1)
        else:
            layout.addWidget(QLabel(
                "All fields merge automatically - no conflicts."
            ))

        if n_files:
            selector_row = QHBoxLayout()
            selector_row.addWidget(QLabel("Preview:", self))
            self._file_combo = QComboBox(self)
            for key, file in preview["files"].items():
                self._file_combo.addItem(file["stored"], key)
            self._file_combo.currentIndexChanged.connect(self._refresh_preview)
            selector_row.addWidget(self._file_combo, 1)
            self._changed_only = QCheckBox("Changed only", self)
            # Same global preference as the compare trees; checked state is
            # applied before the connect so the initial render picks it up.
            self._changed_only.setChecked(
                _settings().value("changed_only", False) in (True, "true")
            )
            self._changed_only.toggled.connect(
                lambda c: _settings().setValue("changed_only", c)
            )
            self._changed_only.toggled.connect(
                lambda _c: self._refresh_preview(self._file_combo.currentIndex())
            )
            selector_row.addWidget(self._changed_only)
            layout.addLayout(selector_row)
            self._merge_preview = _MergedPreview(self)
            layout.addWidget(self._merge_preview, 2)
            self._refresh_preview(0)

        self._always_first = QCheckBox(
            "Always let the first mod win conflicts (don't ask again)", self
        )
        self._always_first.setChecked(
            _settings().value("merge_first_wins", False) in (True, "true")
        )
        # Always lay it out: a parented widget left out of the layout floats
        # at (0, 0) over the header (the jank seen with 0 conflicts).
        layout.addWidget(self._always_first)

        buttons = QHBoxLayout()
        inject_btn = QPushButton("Merge && inject")
        inject_btn.clicked.connect(self._on_inject)
        buttons.addWidget(inject_btn)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        buttons.addStretch(1)
        layout.addLayout(buttons)

    def _set_winner(self, conflict, combo: QComboBox) -> None:
        idx = combo.currentData()
        if idx is not None:
            self.resolutions[conflict.path] = int(idx)
            self._refresh_preview(self._file_combo.currentIndex())

    def _refresh_preview(self, index: int) -> None:
        key = self._file_combo.itemData(index)
        if key is None:
            return
        file = self._preview["files"][key]
        if file.get("raw"):
            self._merge_preview.set_raw_note(
                "Raw file (no field merge) - all mods ship identical bytes."
                if not file["conflicts"]
                else "Raw file (no field merge) - the mods ship different bytes;"
                " the winner chosen below is baked in."
            )
            return
        merged, _notes, _conflicts = merge_mods.merge_many(
            file["mod_roots"], file["van_root"], self.resolutions or None
        )
        self._merge_preview.set_merged(
            merged, file["van_root"], self._changed_only.isChecked()
        )

    def _on_inject(self) -> None:
        if self._always_first.isChecked():
            _settings().setValue("merge_first_wins", True)
        self.accepted_inject = True
        self.accept()


class _RawAssetDialog(QDialog):
    """Read-only inspector for non-MBIN mod files: sizes, diff verdict, image preview."""

    def __init__(self, ver, mod, hit, pcbanks: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Raw asset — {ver.mod_name}")
        self.setMinimumSize(520, 420)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.MARGIN_WINDOW, theme.MARGIN_WINDOW,
                                  theme.MARGIN_WINDOW, theme.MARGIN_WINDOW)
        layout.setSpacing(theme.SPACING_SECTIONS)

        header = QLabel(
            f"{ver.rel}\n{ver.pak} : {ver.stored} — {_FIELDS_LABEL[ver.status]}"
        )
        f = header.font()
        f.setBold(True)
        header.setFont(f)
        layout.addWidget(header)

        mod_bytes = verify_mods._read_mod_data(mod, hit.entry)
        try:
            with paklib.Pak(Path(pcbanks) / hit.pak) as pk:
                van_bytes = pk.read_file(hit.stored)
            same = mod_bytes == van_bytes
            size_line = (
                f"Mod file: {len(mod_bytes):,} bytes · "
                f"Vanilla: {len(van_bytes):,} bytes · "
                + ("contents identical" if same else "contents differ")
            )
        except Exception as exc:  # noqa: BLE001 - shown, not fatal
            size_line = f"Mod file: {len(mod_bytes):,} bytes · vanilla read failed: {exc}"
        info = QLabel(size_line)
        info.setWordWrap(True)
        layout.addWidget(info)

        suffix = hit.entry.lower().rsplit(".", 1)[-1]
        preview: QLabel | None = None
        if suffix == "dds":
            preview = self._dds_preview(mod_bytes)
        if preview is None:
            note = QLabel(
                "No preview available for this format."
                if suffix != "dds"
                else "DDS preview unavailable (Pillow could not decode this variant)."
            )
            note.setForegroundRole(QPalette.ColorRole.WindowText)
            layout.addWidget(note)
            layout.addStretch(1)
        else:
            layout.addWidget(preview, 1)

        close = QPushButton("Close", self)
        close.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close)
        layout.addLayout(row)

    def _dds_preview(self, data: bytes) -> QLabel | None:
        """Decode a DDS texture with Pillow (best effort) into a label."""
        try:
            import io

            from PIL import Image

            img = Image.open(io.BytesIO(data))
            width, height = img.size
            img = img.convert("RGBA")
            data_bytes = img.tobytes("raw", "RGBA")
            qimg = QImage(
                data_bytes, width, height, width * 4, QImage.Format.Format_RGBA8888
            )
            if qimg.isNull():
                return None
            label = QLabel()
            pixmap = QPixmap.fromImage(qimg)
            scaled = pixmap.scaled(
                480, 400,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            label.setPixmap(scaled)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setToolTip(f"{width} x {height} px")
            label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            return label
        except Exception:  # noqa: BLE001 - undecodable variant: no preview
            return None


class _FieldDialog(QDialog):
    """Review/edit one mod file's fields (changed / all / merged views); Save writes the source."""

    _VERDICT_COLOR = {
        "OK": COLOR_CLEAN,
        "SAME": COLOR_DIM,
        "NO-OP": COLOR_MERGE,
        "INSERT": COLOR_MERGE,
        "REMOVE": COLOR_MERGE,
        "FORMAT": COLOR_MERGE,
        "MISSING": COLOR_ERROR,
        "TEMPLATE": COLOR_ERROR,
    }

    def __init__(self, ver, mod, hit, van_root, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Mod File Editor - {ver.mod_name}")
        self.setMinimumSize(780, 540)
        self._ver = ver
        self._mod = mod
        self._hit = hit
        self._van_root = van_root
        self._dirty = False
        self.saved = False
        self._edit_work = repo.cache_dir() / "_editwork"
        self._table_rows: dict[int, list] = {}
        self._dups: dict[int, int] = {}  # id(elem) -> duplicate group size

        # In-memory mod tree; shipped MBINs are decompiled for editing and
        # recompiled through the managed compiler on Save.
        data = verify_mods._read_mod_data(mod, hit.entry)
        self._is_exml = hit.entry.lower().endswith((".exml", ".mxml"))
        self._mod_root = verify_mods._parse_mod_tree(
            hit.entry, data, self._edit_work, lambda m: None
        )
        self._refresh_rows()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.MARGIN_WINDOW, theme.MARGIN_WINDOW,
                                  theme.MARGIN_WINDOW, theme.MARGIN_WINDOW)
        layout.setSpacing(theme.SPACING_SECTIONS)
        header = QLabel(f"{ver.rel}\n{ver.pak} : {ver.stored} — {_FIELDS_LABEL[ver.status]}")
        f = header.font()
        f.setBold(True)
        header.setFont(f)
        layout.addWidget(header)
        if ver.message:
            note = QLabel(ver.message)
            note.setWordWrap(True)
            note.setForegroundRole(QPalette.ColorRole.WindowText)
            layout.addWidget(note)
        self._fix_fmt_btn = QPushButton("Fix all formatting", self)
        self._fix_fmt_btn.setToolTip(
            "Rewrites every value whose number format drifts from vanilla "
            "(e.g. 10000 -> 10000.000000). Saves with the normal Save button."
        )
        self._fix_fmt_btn.clicked.connect(self._fix_all_formatting)
        self._fix_fmt_btn.hide()
        layout.addWidget(self._fix_fmt_btn)

        self._tabs = QTabWidget(self)
        fields_page = QWidget(self)
        fields_layout = QVBoxLayout(fields_page)
        fields_layout.setContentsMargins(theme.MARGIN_TAB, theme.MARGIN_TAB,
                                         theme.MARGIN_TAB, theme.MARGIN_TAB)
        fields_layout.setSpacing(theme.SPACING_ROW)
        filter_row = QHBoxLayout()
        self._field_search = QLineEdit(fields_page)
        self._field_search.setPlaceholderText("Filter fields…")
        self._field_search.setClearButtonEnabled(True)
        self._field_search.textChanged.connect(self._on_field_filter_changed)
        self._field_toggles = SearchToggles(self._field_search)
        self._field_toggles.changed.connect(lambda: self._on_field_filter_changed(""))
        filter_row.addWidget(self._field_search, 1)
        self._changed_only = QCheckBox("Changed only", fields_page)
        self._changed_only.setChecked(
            bool(_settings().value("editor_changed_only", True))
        )
        self._changed_only.toggled.connect(self._on_field_filter_changed)
        self._changed_only.setToolTip(
            "Hide fields whose value equals vanilla (unchecked shows every "
            "field the mod file contains). Remembered across sessions."
        )
        filter_row.addWidget(self._changed_only)
        fields_layout.addLayout(filter_row)
        self._fields_table = self._make_table()
        fields_layout.addWidget(self._fields_table, 1)
        self._tabs.addTab(fields_page, "Mod fields")
        self._compare = _CompareTrees(self._mod_root, van_root, True, self)
        self._compare.edited.connect(self._on_compare_edited)
        self._tabs.addTab(self._compare, "Compare trees")
        preview_page = QWidget(self)
        preview_layout = QVBoxLayout(preview_page)
        preview_layout.setContentsMargins(theme.MARGIN_TAB, theme.MARGIN_TAB,
                                          theme.MARGIN_TAB, theme.MARGIN_TAB)
        self._preview_tree = _MergedPreview(self)
        preview_layout.addWidget(self._preview_tree)
        self._tabs.addTab(preview_page, "Merged preview")
        self._tabs.currentChanged.connect(self._on_tab_changed)
        layout.addWidget(self._tabs, 1)

        self._rebuild_tables()

        # Verdict color legend.
        legend = QLabel(
            f'<span style="color:{COLOR_CLEAN.name()};">●</span> applies '
            f'&nbsp; <span style="color:{COLOR_MERGE.name()};">●</span> attention '
            f'(format drift, directives) &nbsp; '
            f'<span style="color:{COLOR_ERROR.name()};">●</span> missing '
            f'&nbsp; <span style="color:{COLOR_DIM.name()};">●</span> unchanged',
            self,
        )
        layout.addWidget(legend)

        self._note_label = QLabel(
            "Double-click a Mod value to edit it. Select a row marked with * for its explanation."
            if self._is_exml else
            "Shipped MBIN: edits are saved by recompiling with the managed "
            "MBINCompiler. Double-click a Mod value to edit it."
        )
        self._note_label.setWordWrap(True)
        self._note_label.setForegroundRole(QPalette.ColorRole.WindowText)
        layout.addWidget(self._note_label)

        # Restore the last editor geometry for a familiar window.
        geometry = _restored_geometry(_settings().value("editor_geometry"))
        if geometry is not None:
            self.restoreGeometry(geometry)

        buttons = QHBoxLayout()
        self._save_btn = QPushButton("Save")
        self._save_btn.setEnabled(False)
        self._save_btn.clicked.connect(self._save)
        buttons.addWidget(self._save_btn)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        buttons.addStretch(1)
        layout.addLayout(buttons)

    # --- table construction / filling ------------------------------------------

    def _make_table(self) -> QTableWidget:
        table = QTableWidget(0, 4, self)
        table.setHorizontalHeaderLabels(["Field", "Mod value", "Vanilla value", "Verdict"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        # Value columns are fitted per fill (bounded resize-to-contents, see
        # _fit_value_columns) so Verdict stays visible without horizontal scroll.
        for col in (1, 2, 3):
            table.horizontalHeader().setSectionResizeMode(
                col, QHeaderView.ResizeMode.Interactive
            )
        table.setColumnWidth(3, 96)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(
            lambda pos, t=table: self._on_table_menu(t, pos)
        )
        table.itemChanged.connect(self._on_item_changed)
        table.itemSelectionChanged.connect(
            lambda t=table: self._on_selection_changed(t)
        )
        table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        return table

    def _refresh_rows(self) -> None:
        """Re-enumerate the (possibly edited) mod tree against vanilla."""
        self._all_rows = verify_mods.iter_field_rows(self._mod_root, self._van_root)

    def _visible_field_rows(self) -> list:
        """The mod-field rows passing the Changed-only checkbox and search box."""
        rows = self._all_rows
        if self._changed_only.isChecked():
            rows = [r for r in rows if r.verdict != verify_mods.V_SAME]
        _ok, match = self._field_toggles.matcher(self._field_search.text())
        rows = [
            r for r in rows
            if match(_pretty_path(r.path))
            or match(r.mod_value or "")
            or match(r.vanilla_value or "")
            or match(r.verdict)
            or match(r.note or "")
        ]
        return rows

    def _fill_table(self, table: QTableWidget, rows: list) -> None:
        self._dups = verify_mods._duplicate_groups(self._mod_root, self._van_root)
        self._table_rows[id(table)] = rows
        table.blockSignals(True)
        table.setRowCount(len(rows))
        editable = Qt.ItemFlag.ItemIsEditable
        for row, r in enumerate(rows):
            dup_n = self._dups.get(id(getattr(r, "mod_elem", None)))
            texts = (
                _pretty_path(r.path) + ("  [duplicate]" if dup_n else ""),
                r.mod_value if r.mod_value is not None else "—",
                r.vanilla_value if r.vanilla_value is not None else "—",
                r.verdict,
            )
            for col, text in enumerate(texts):
                item = QTableWidgetItem(text)
                if col == 0:
                    value_tip = _pretty_path(r.path)  # the cell text may clip
                elif col in (1, 2) and r.mod_value is not None:
                    value_tip = (
                        f"{_pretty_path(r.path)}\nmod: {r.mod_value}\n"
                        f"vanilla: {r.vanilla_value}"
                    )
                else:
                    value_tip = ""
                if col == 1 and r.can_edit:
                    item.setFlags(item.flags() | editable)
                else:
                    item.setFlags(item.flags() & ~editable)
                tip = r.note
                if col == 0 and dup_n:
                    tip = (f"{tip}\n" if tip else "") + (
                        f"this field name appears {dup_n} times in the same "
                        "table - keep one copy (right-click to remove/move)"
                    )
                if col == 1 and r.verdict == verify_mods.V_FORMAT:
                    conformed = merge_mods._conform_value(r.mod_value, r.vanilla_value)
                    tip = f"{r.note}\nthe merge will write it as: {conformed}"
                    item.setForeground(COLOR_MERGE)
                if col == 1 and r.verdict == verify_mods.V_MISSING:
                    tip = (
                        f"{r.note}\ndead entry: delete it in Compare trees "
                        "(left pane menu), then find the replacement in the "
                        "vanilla pane and 'Pull into mod'"
                    )
                if tip:
                    item.setToolTip(f"{value_tip}\n\n{tip}" if value_tip else tip)
                elif value_tip:
                    item.setToolTip(value_tip)  # values clip: hover shows full text
                table.setItem(row, col, item)
            verdict_item = table.item(row, 3)
            verdict_item.setForeground(self._VERDICT_COLOR.get(r.verdict, COLOR_DIM))
            if r.note:
                verdict_item.setText(r.verdict + " *")
        table.blockSignals(False)
        self._fit_value_columns(table)

    def _fit_value_columns(self, table: QTableWidget) -> None:
        """Bounded resize-to-contents: value columns hug their widest value but
        clamp (long scene paths clip, tooltips carry the full text)."""
        caps = {1: 300, 2: 300, 3: 96}
        for col, cap in caps.items():
            table.resizeColumnToContents(col)
            table.setColumnWidth(col, min(table.columnWidth(col) + 12, cap))

    def _rebuild_tables(self) -> None:
        self._refresh_rows()
        has_format = any(r.verdict == verify_mods.V_FORMAT for r in self._all_rows)
        self._fix_fmt_btn.setVisible(has_format)
        self._fill_table(self._fields_table, self._visible_field_rows())
        if self._tabs.currentWidget() is self._preview_tree:
            self._preview_tree.set_data(self._mod_root, self._van_root)

    def _on_field_filter_changed(self, *_args) -> None:
        """Search box / Changed-only toggled: re-apply the mod-fields filter."""
        _settings().setValue("editor_changed_only", self._changed_only.isChecked())
        self._fill_table(self._fields_table, self._visible_field_rows())

    # --- editing -----------------------------------------------------------------

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != 1:
            return
        rows = self._table_rows.get(id(item.tableWidget()))
        if rows is None or not (0 <= item.row() < len(rows)):
            return
        r = rows[item.row()]
        if not r.can_edit or r.mod_elem is None:
            return
        new_value = item.text()
        r.mod_elem.set("value", new_value)
        self._set_dirty(True)
        # Live verdict: unchanged / type-compatible / format drift.
        if new_value == r.vanilla_value:
            r.verdict, r.note = verify_mods.V_SAME, "unchanged - equals vanilla"
        else:
            same_class = verify_mods._value_class(new_value) == verify_mods._value_class(r.vanilla_value)
            r.verdict = verify_mods.V_OK if same_class else verify_mods.V_FORMAT
            r.note = "" if same_class else (
                f"mod writes {verify_mods._value_class(new_value)} format, "
                f"vanilla field is {verify_mods._value_class(r.vanilla_value)}"
            )
        table = item.tableWidget()
        table.blockSignals(True)
        verdict_item = table.item(item.row(), 3)
        verdict_item.setText(r.verdict + (" *" if r.note else ""))
        verdict_item.setForeground(self._VERDICT_COLOR.get(r.verdict, COLOR_DIM))
        if r.verdict == verify_mods.V_FORMAT:
            conformed = merge_mods._conform_value(new_value, r.vanilla_value)
            item.setToolTip(f"{r.note}\nthe merge will write it as: {conformed}")
            item.setForeground(COLOR_MERGE)
        else:
            item.setToolTip(r.note)
            item.setForeground(QBrush())
        table.blockSignals(False)

    def _on_table_menu(self, table: QTableWidget, pos) -> None:
        rows = self._table_rows.get(id(table))
        row = table.rowAt(pos.y())
        if rows is None or not (0 <= row < len(rows)):
            return
        r = rows[row]
        menu = QMenu(self)
        if r.verdict == verify_mods.V_REMOVE:
            action = menu.addAction("Undo removal")
            action.triggered.connect(lambda: self._undo_removal(r))
        elif r.van_elem is not None and not r.van_elem.findall("Property"):
            heal = self._compare._unpaired_same_name_sibling(r.mod_elem) is not None
            action = menu.addAction(
                "Remove duplicate copy (sibling pairs with vanilla)"
                if heal else "Remove this entry"
            )
            action.triggered.connect(lambda: self._remove_entry(r))
        if (
            r.van_elem is not None
            and not r.mod_elem.findall("Property")
        ):
            action = menu.addAction("Insert duplicate as new list entry")
            action.triggered.connect(lambda: self._insert_duplicate(r))
        conformed = _format_drift(r.mod_elem, r.van_elem)
        if conformed is not None:
            action = menu.addAction(f"Fix formatting (write as {conformed})")
            action.triggered.connect(lambda: self._fix_formatting(r))
        self._add_move_actions(menu, r.mod_elem)
        if menu.isEmpty():
            return
        menu.exec(table.viewport().mapToGlobal(pos))

    def _remove_entry(self, r) -> None:
        if self._compare._unpaired_same_name_sibling(r.mod_elem) is not None:
            # Duplicate consume: delete this copy so the sibling takes the
            # vanilla pairing instead of stranding it as an insertion.
            mod_parents = {c: p for p in self._mod_root.iter() for c in p}
            parent = mod_parents.get(r.mod_elem)
            if parent is not None:
                parent.remove(r.mod_elem)
        else:
            r.mod_elem.set("_remove", "")
        self._set_dirty(True)
        self._rebuild_tables()

    def _undo_removal(self, r) -> None:
        if "_remove" in r.mod_elem.attrib:
            del r.mod_elem.attrib["_remove"]
            self._set_dirty(True)
            self._rebuild_tables()

    def _fix_formatting(self, r) -> None:
        """Write one field's value in its vanilla counterpart's format."""
        conformed = _format_drift(r.mod_elem, r.van_elem)
        if conformed is None:
            return
        r.mod_elem.set("value", conformed)
        self._set_dirty(True)
        self._rebuild_tables()

    def _fix_all_formatting(self) -> None:
        """Conform every format-drifted value in this file at once."""
        fixed = 0
        for r in self._all_rows:
            conformed = _format_drift(r.mod_elem, r.van_elem)
            if conformed is not None:
                r.mod_elem.set("value", conformed)
                fixed += 1
        if fixed:
            self._set_dirty(True)
            self._rebuild_tables()

    def _insert_duplicate(self, r) -> None:
        mod_parents = {c: p for p in self._mod_root.iter() for c in p}
        van_parents = {c: p for p in self._van_root.iter() for c in p}
        parent = mod_parents.get(r.mod_elem)
        if parent is None:
            return
        duplicate = copy.deepcopy(r.mod_elem)
        duplicate.attrib.pop("_id", None)
        duplicate.attrib.pop("_remove", None)
        van_parent = van_parents.get(r.van_elem)
        if van_parent is not None:
            van_count = sum(
                1 for c in van_parent if c.get("name") == r.mod_elem.get("name")
            )
            duplicate.set("_index", str(van_count))
        parent.insert(list(parent).index(r.mod_elem) + 1, duplicate)
        self._set_dirty(True)
        self._rebuild_tables()

    def _move_entry(self, elem, delta: int) -> None:
        """Move a field up/down within its parent (order is cosmetic)."""
        mod_parents = {c: p for p in self._mod_root.iter() for c in p}
        parent = mod_parents.get(elem)
        if parent is None:
            return
        sibs = list(parent)
        idx = sibs.index(elem)
        new = idx + delta
        if 0 <= new < len(sibs):
            parent.remove(elem)
            parent.insert(new, elem)
            self._set_dirty(True)
            self._rebuild_tables()

    def _add_move_actions(self, menu: QMenu, elem) -> None:
        mod_parents = {c: p for p in self._mod_root.iter() for c in p}
        parent = mod_parents.get(elem)
        if parent is None:
            return
        sibs = list(parent)
        idx = sibs.index(elem)
        if idx > 0:
            menu.addAction("Move up").triggered.connect(
                lambda: self._move_entry(elem, -1))
        if idx < len(sibs) - 1:
            menu.addAction("Move down").triggered.connect(
                lambda: self._move_entry(elem, 1))

    # --- merged preview ------------------------------------------------------------

    def _on_tab_changed(self, _index: int) -> None:
        try:
            if self._tabs.currentWidget() is self._preview_tree:
                self._preview_tree.set_data(self._mod_root, self._van_root)
            elif self._tabs.currentWidget() is self._compare:
                self._compare.rebuild()
        except Exception as exc:  # noqa: BLE001  themed popup instead of a traceback
            self._show_error_popup(f"Editor view failed: {exc}")

    def _on_compare_edited(self) -> None:
        """The compare tree mutated the in-memory mod tree: refresh tables."""
        self._set_dirty(True)
        self._rebuild_tables()

    # --- save / lifecycle ------------------------------------------------------

    def _on_selection_changed(self, table: QTableWidget) -> None:
        rows = self._table_rows.get(id(table), [])
        row = table.currentRow()
        if 0 <= row < len(rows) and rows[row].note:
            self._note_label.setText(f"{rows[row].path}: {rows[row].note}")
        elif self._is_exml:
            self._note_label.setText(
                "Double-click a Mod value to edit it. "
                "Select a row marked with * for its explanation."
            )
        else:
            self._note_label.setText(
                "Shipped MBIN: edits are saved by recompiling with the "
                "managed MBINCompiler."
            )

    def _set_dirty(self, dirty: bool) -> None:
        self._dirty = dirty
        self._save_btn.setEnabled(dirty)

    def _save(self) -> None:
        source = Path(self._mod.path)
        try:
            if self._is_exml:
                text = (
                    '<?xml version="1.0" encoding="utf-8"?>\n'
                    + ET.tostring(self._mod_root, encoding="unicode")
                )
                # The mod convention is a valueless `_remove` flag attribute.
                text = re.sub(r'_remove=""', "_remove", text)
                data = text.encode("utf-8")
            else:
                # Shipped MBIN: recompile the edited tree with the managed
                # compiler; verify the mod's source against the result.
                data = merge_mods.merged_to_mbin(
                    self._mod_root, self._edit_work,
                    hashlib.md5(self._hit.entry.encode()).hexdigest()[:12],
                )
            if source.is_dir():
                (source / self._hit.entry).write_bytes(data)
            else:
                archivelib.rewrite_entry(source, self._hit.entry, data)
        except Exception as exc:  # noqa: BLE001 - surfaced in the dialog
            QMessageBox.critical(self, "Save failed", f"{type(exc).__name__}: {exc}")
            return
        self.saved = True
        self.accept()

    def reject(self) -> None:
        if self._dirty:
            answer = QMessageBox.question(
                self, "Discard changes?",
                "Discard the unsaved edits to this mod file?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.done(QDialog.DialogCode.Rejected)

    def done(self, result: int) -> None:
        _settings().setValue("editor_geometry", self.saveGeometry().data().hex())
        shutil.rmtree(self._edit_work, ignore_errors=True)
        super().done(result)


def _pretty_path(path: str) -> str:
    """Compact field path: drop the list-wrapper hop before named scene nodes
    (Children/Children["X"] -> Children["X"]) and collapse repeated segments."""
    parts = path.split("/")
    kept: list[str] = []
    for i, seg in enumerate(parts):
        if (
            seg == "Children"
            and i + 1 < len(parts)
            and parts[i + 1].startswith('Children["')
        ):
            continue  # list-wrapper hop: the named node segment says it all
        kept.append(seg)
    out: list[str] = []
    for seg in kept:
        if out:
            base, _, n = out[-1].partition("×")
            if base == seg:
                out[-1] = f"{base}×{int(n or 1) + 1}"
                continue
        out.append(seg)
    return "/".join(out)


def _verdict_tooltip(ver) -> str:
    """Short tooltip text summarizing one file's verification."""
    changed = [i for i in ver.fields if i.verdict != "OK"]
    lines = [f"Fields: {_FIELDS_LABEL[ver.status]}"]
    if ver.message:
        lines.append(ver.message)
    for issue in changed[:8]:
        lines.append(
            f"[{issue.verdict}] {_pretty_path(issue.path)}: "
            f"{issue.mod_value} (vanilla {issue.vanilla_value})"
        )
    if len(changed) > 8:
        lines.append(f"… and {len(changed) - 8} more (right-click → Inspect fields…)")
    return _wrap_tooltip("\n".join(lines))


def _format_drift(mp, vp) -> str | None:
    """The conformed value string when a mod leaf's value class (int/float/
    text) differs from its paired vanilla leaf's, else None."""
    if mp is None or vp is None:
        return None
    if mp.findall("Property") or vp.findall("Property"):
        return None
    mv, vv = mp.get("value"), vp.get("value")
    if mv is None or vv is None:
        return None
    if verify_mods._value_class(mv) == verify_mods._value_class(vv):
        return None
    return merge_mods._conform_value(mv, vv)


# --- main window --------------------------------------------------------------


class MainWindow(QMainWindow):
    """Pick the mods folder, keep the pak index fresh, see where mods land."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint)
        self.setWindowTitle("NMS Pak Inspector")
        self._settings = _settings()
        self._worker: TaskWorker | None = None
        self._side_worker: TaskWorker | None = None  # side slot: Nexus fetches, editor prep (may overlap _worker)
        self._active_workers: set[TaskWorker] = set()
        self._index: dict | None = None
        self._index_stale = False
        self._scan: dict | None = None  # {"mods": [...], "collisions": {...}}
        self._verifications: dict | None = None  # (mod, entry) -> FileVerification
        self._verify_counts: dict | None = None
        self._conflicts: list | None = None  # FieldConflict list from conflicts.py
        self._compiler_release: dict | None = None  # remote release pending download
        self._dotnet_warned = False  # only nag about the .NET runtime once per session
        self._inject_state: dict = {}  # inject_mods state: mod name -> files
        self._injecting_mod: str | None = None  # mod whose inject/revert runs
        self._inject_progress: int | None = None  # re-chunk % for the busy label
        self._audit_result: dict | None = None  # last audit_injections result
        self._installed_mods: set[str] = set()  # loose-installed mod names (manifest)
        self._installing_mod: str | None = None  # mod whose install/remove runs
        self._user_col_widths: dict[int, int] = {}  # widths the user chose
        self._fitting_columns = False  # guard: programmatic width changes
        # Deferred re-flex + live persistence: touching the header mid-drag
        # makes the drag snap back and lose the chosen width.
        self._col_fit_timer = QTimer(self)
        self._col_fit_timer.setSingleShot(True)
        self._col_fit_timer.setInterval(200)
        self._col_fit_timer.timeout.connect(self._fit_columns)
        self._col_save_timer = QTimer(self)
        self._col_save_timer.setSingleShot(True)
        self._col_save_timer.setInterval(1000)
        self._col_save_timer.timeout.connect(self._save_col_widths)
        self._mod_items: dict[str, QTreeWidgetItem] = {}
        self._resize_drag_edges: Qt.Edge | None = None
        self._resize_press_global: QPoint | None = None
        self._resize_geometry: QRect | None = None
        self._edge_cursor: Qt.CursorShape | None = None
        self._menu_close_gate = 0.0  # arrow-click toggle: ignore clicks right after close
        raw_column = self._settings.value("mod_sort_column", 0)
        try:
            column = int(raw_column)
        except (TypeError, ValueError):
            column = 0
        self._sort_column = column if 0 <= column < len(_TREE_COLUMNS) else 0
        self._sort_desc = str(self._settings.value("mod_sort_desc", "false")).lower() in (
            "true", "1"
        )

        self._build_ui()
        self._build_menu()

        rescan = QShortcut(QKeySequence(Qt.Key.Key_F5), self)
        rescan.activated.connect(self._scan_mods)

        self.resize(880, 620)
        self.setMinimumSize(720, 460)
        geometry = _restored_geometry(self._settings.value("window_geometry"))
        if geometry is not None:
            self.restoreGeometry(geometry)
        if self._settings.value("window_maximized") in (True, "true"):
            self.showMaximized()
        for column, default in _TREE_COLUMN_WIDTHS:
            try:
                width = int(self._settings.value(f"col_width_{column}", default))
            except (TypeError, ValueError):
                width = default
            if column == 5 and width == _OLD_ACTIONS_WIDTH:
                width = default  # saved under the old two-button layout
            if width > 0:
                self._tree.setColumnWidth(column, width)
            self._user_col_widths[column] = self._tree.columnWidth(column)
        # The Actions column must stay wide enough for its painted buttons.
        actions_floor = _TREE_COLUMN_WIDTHS[-1][1]
        if self._tree.columnWidth(5) < actions_floor:
            self._tree.setColumnWidth(5, actions_floor)
            self._user_col_widths[5] = actions_floor
        self._mods_edit.setText(
            self._settings.value("mods_folder", str(_DEFAULT_MODS_DIR))
        )
        # Game folder: migrate from older settings / the pak index, then
        # resolve PCBANKS from it (re-validated on every startup).
        game_folder = self._migrate_game_folder()
        self._game_edit.setText(game_folder or "")
        self._pcbanks: str | None = None
        self._resolve_pcbanks()
        # Tree expansion: None = first run (expand all); otherwise the set of
        # expanded mod names saved on close.
        raw_expanded = self._settings.value("expanded_mods")
        self._expanded_mods: set[str] | None = (
            None if raw_expanded is None else set(json.loads(raw_expanded or "[]"))
        )
        self._expand_save_timer = QTimer(self)
        self._expand_save_timer.setSingleShot(True)
        self._expand_save_timer.setInterval(500)
        self._expand_save_timer.timeout.connect(self._save_expanded_state)
        self._tree.itemExpanded.connect(self._on_expand_changed)
        self._tree.itemCollapsed.connect(self._on_expand_changed)

        self.installEventFilter(self)
        self.setMouseTracking(True)
        for widget in self.findChildren(QWidget):
            widget.installEventFilter(self)
            widget.setMouseTracking(True)

        # Drag & drop: archives/folders dropped anywhere on the window are
        # copied into the mods folder, then a rescan picks them up.
        self.setAcceptDrops(True)
        self._drop_overlay = QWidget(self)
        self._drop_overlay.setStyleSheet(
            f"background-color: rgba({COLOR_ACCENT.red()}, {COLOR_ACCENT.green()}, "
            f"{COLOR_ACCENT.blue()}, 36);"
            f"border: 2px dashed {COLOR_ACCENT.name()};"
        )
        self._drop_overlay.hide()
        self._rescan_pending = False

        QTimer.singleShot(0, self._startup)

    # --- UI construction ------------------------------------------------------

    def _build_ui(self) -> None:
        central = _AmbientCentral(self)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(theme.MARGIN_WINDOW, 0,
                                  theme.MARGIN_WINDOW, theme.MARGIN_WINDOW)
        layout.setSpacing(theme.SPACING_SECTIONS)

        self._title_bar = _TitleBar(self)
        layout.addWidget(self._title_bar)

        mods_row = QHBoxLayout()
        mods_label = QLabel("Mods folder", central)
        mods_label.setForegroundRole(QPalette.ColorRole.WindowText)
        mods_label.setFixedWidth(_PATH_LABEL_WIDTH)
        mods_row.addWidget(mods_label)
        self._mods_edit = QLineEdit(central)
        self._mods_edit.setReadOnly(True)
        self._mods_edit.setPlaceholderText("Select your mods folder (loose-mod zips)…")
        self._mods_edit.textChanged.connect(self._refresh_actions)
        mods_row.addWidget(self._mods_edit, 1)
        self._browse_btn = QPushButton("Browse…", central)
        mods_row.addWidget(self._browse_btn)
        layout.addLayout(mods_row)

        game_row = QHBoxLayout()
        game_label = QLabel("Game folder", central)
        game_label.setForegroundRole(QPalette.ColorRole.WindowText)
        game_label.setFixedWidth(_PATH_LABEL_WIDTH)
        game_row.addWidget(game_label)
        self._game_edit = QLineEdit(central)
        self._game_edit.setReadOnly(True)
        self._game_edit.setPlaceholderText("Select the game install folder (e.g. G:\\XboxGames\\No Man's Sky)…")
        game_row.addWidget(self._game_edit, 1)
        self._game_browse_btn = QPushButton("Browse…", central)
        game_row.addWidget(self._game_browse_btn)
        layout.addLayout(game_row)

        self._index_status = QLabel("Index: loading…", central)
        self._mods_status = QLabel("", central)
        self._version_status = QLabel("", self._title_bar)
        self._version_status.setTextFormat(Qt.TextFormat.RichText)
        self._version_status.setStyleSheet("font-size: 11px;")
        self._title_bar.add_right_info(self._version_status)

        self._tree = QTreeWidget(central)
        self._tree.setColumnCount(len(_TREE_COLUMNS))
        self._tree.setHeaderLabels(_TREE_COLUMNS)
        for column, width in _TREE_COLUMN_WIDTHS:
            self._tree.setColumnWidth(column, width)
        self._tree.header().setStretchLastSection(False)
        self._tree.header().setMinimumSectionSize(48)
        # Actions column is fixed: its width serves the painted buttons, not the user.
        self._tree.header().setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        # Every width is the user's choice (persisted live); Target pak(s)
        # only flexes when forced, keeping the Inject column pinned visible.
        self._tree.header().sectionResized.connect(self._on_col_resized)
        self._tree.setAlternatingRowColors(True)
        self._tree.setWordWrap(False)
        self._tree.setIndentation(14)
        self._tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        self._tree.header().setSectionsClickable(True)
        self._tree.header().setSortIndicatorShown(True)
        self._tree.header().sectionClicked.connect(self._on_sort_header)
        self._tree.header().setSortIndicator(
            self._sort_column,
            Qt.SortOrder.DescendingOrder if self._sort_desc else Qt.SortOrder.AscendingOrder,
        )
        self._tree.itemDoubleClicked.connect(self._on_tree_double_clicked)
        self._tree.itemSelectionChanged.connect(self._refresh_actions)
        accent = COLOR_ACCENT
        self._tree.setStyleSheet(
            "QTreeWidget::item:hover {"
            f" background-color: rgba({accent.red()}, {accent.green()}, {accent.blue()}, 10%);"
            " }"
            # Solid deep-magenta selection block, the NMS way: flat, sharp,
            # with the per-row status text still readable on top.
            "QTreeWidget::item:selected {"
            f" background-color: {theme.SEL_BLOCK}; color: white;"
            " }"
        )
        self._tree.setItemDelegate(
            _RowActionDelegate(self._tree, self._on_row_action)
        )
        layout.addWidget(self._tree, 3)

        self._log_view = QPlainTextEdit(central)
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(5000)
        self._log_view.setFont(
            QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        )
        layout.addWidget(self._log_view, 1)
        self._log_view.setVisible(
            self._settings.value("show_console", True) in (True, "true")
        )

        self.setCentralWidget(central)

        # Bottom status bar: index (left) · mods summary (right); versions
        # live in the title bar's right side.
        status_bar = self.statusBar()
        status_bar.setSizeGripEnabled(False)  # custom frameless resize edges
        status_bar.addWidget(self._index_status)
        status_bar.addPermanentWidget(self._mods_status)

        self._browse_btn.clicked.connect(self._on_browse)
        self._game_browse_btn.clicked.connect(self._on_browse_game)

        # Compiler folder is a cheap read; version + update check run in the
        # background at the end of the startup chain.
        self._set_version_label(game_span=None, compiler_tag=self._local_compiler_tag())

    def _build_menu(self) -> None:
        menu = self._title_bar.app_menu
        rescan = menu.addAction("Rescan mods")
        rescan.setShortcut(QKeySequence(Qt.Key.Key_F5))
        rescan.triggered.connect(self._scan_mods)
        reindex = menu.addAction("Rebuild pak index")
        reindex.triggered.connect(self._on_rebuild_index)
        inspect = menu.addAction("Inspect paks")
        inspect.triggered.connect(self._on_inspect_paks)
        self._clear_cache_action = menu.addAction("Clear caches")
        self._clear_cache_action.triggered.connect(self._on_clear_cache)
        menu.addSeparator()
        self._restore_action = menu.addAction("Restore vanilla")
        self._restore_action.setEnabled(False)
        self._restore_action.triggered.connect(self._on_restore_vanilla)
        self._inject_all_action = menu.addAction("Inject all mods")
        self._inject_all_action.triggered.connect(self._on_inject_all)
        self._audit_action = menu.addAction("Audit injected mods")
        self._audit_action.triggered.connect(self._on_audit_action)
        self._remove_loose_action = menu.addAction("Remove loose installs")
        self._remove_loose_action.triggered.connect(self._on_remove_loose)
        menu.addSeparator()
        expand_all = menu.addAction("Expand all")
        expand_all.triggered.connect(self._tree.expandAll)
        collapse_all = menu.addAction("Collapse all")
        collapse_all.triggered.connect(self._tree.collapseAll)
        menu.addSeparator()
        open_mods = menu.addAction("Open mods folder")
        open_mods.triggered.connect(self._on_open_mods_folder)
        open_game = menu.addAction("Open GAMEDATA folder")
        open_game.triggered.connect(self._on_open_game_folder)
        menu.addSeparator()
        console = menu.addAction("Show console")
        console.setCheckable(True)
        # isVisible() is always False before the window is first shown, so
        # the checkbox must reflect the persisted setting, not the widget.
        console.setChecked(
            self._settings.value("show_console", True) in (True, "true")
        )
        console.toggled.connect(self._on_console_toggled)
        menu.addSeparator()
        self._compiler_action = menu.addAction("Check for compiler updates")
        self._compiler_action.triggered.connect(self._on_compiler_action)
        nexus_login = menu.addAction("Nexus API key…")
        nexus_login.triggered.connect(self._on_nexus_key_menu)
        self._updates_action = menu.addAction("Check Nexus for mod updates")
        self._updates_action.triggered.connect(self._on_check_updates)
        menu.addSeparator()
        about = menu.addAction("About")
        about.triggered.connect(self._show_about)

    # --- startup / workers ----------------------------------------------------

    def _startup(self) -> None:
        if self._pcbanks is None:
            self.append_log("No game folder set - pick it to enable the index")
            self._update_index_status()
            self._check_compiler_updates()
            return
        if _INDEX_PATH.exists():
            self._index = index_paks.load_index(str(_INDEX_PATH))
            self._load_inject_state()
            if self._index.get("pcbanks") != self._pcbanks:
                self.append_log(
                    "Pak index was built for a different PCBANKS folder - rebuilding…"
                )
                self._on_rebuild_index()
                return
            self._index_stale = index_paks.is_stale(self._index)
            if self._index_stale:
                self.append_log(
                    "Pak index is stale (game paks changed) - rebuilding…"
                )
                self._on_rebuild_index()
                return
            self._update_index_status()
            self.append_log(
                f"Loaded pak index: {self._index['total_paks']} paks, "
                f"{self._index['total_files']} files"
            )
            self._scan_mods()
        else:
            self.append_log("No pak index found - building one…")
            self._on_rebuild_index()

    def _load_inject_state(self) -> None:
        """Load injection state; void it on external pak changes (game update)."""
        state = inject_mods.load_state()
        if state and self._index is not None:
            externally_changed = (
                self._index.get("pcbanks") != self._pcbanks
                or index_paks.is_stale(self._index)
            )
            if externally_changed:
                inject_mods.clear_state()
                state = {}
                self.append_log(
                    "Game paks changed outside the app - cleared injection state "
                    "and pre-injection backups (the game likely updated)",
                    color=COLOR_MERGE,
                )
        self._inject_state = state

    def _start_task(self, fn, *args, on_done) -> None:
        if self._worker is not None:
            self.append_log("A task is already running - ignoring request")
            return
        worker = TaskWorker(fn, *args)
        self._worker = worker
        self._active_workers.add(worker)
        self._title_bar.set_busy(True)
        self._refresh_actions()
        worker.log.connect(self.append_log)
        worker.error.connect(self._on_task_error)
        worker.done.connect(on_done)
        worker.finished.connect(lambda w=worker: self._on_task_finished(w))
        worker.start()

    def _start_side_task(self, fn, *args, on_done) -> None:
        """Like _start_task but uses a separate slot: Nexus fetches may run
        alongside inject/verify/install (they share no state with them)."""
        if self._side_worker is not None:
            self.append_log("A lookup is already running - please wait a moment")
            return
        worker = TaskWorker(fn, *args)
        self._side_worker = worker
        self._active_workers.add(worker)
        self._title_bar.set_busy(True)
        worker.log.connect(self.append_log)
        worker.error.connect(self._on_task_error)
        worker.done.connect(on_done)
        worker.finished.connect(lambda w=worker: self._on_task_finished(w))
        worker.start()

    def _on_task_finished(self, worker: TaskWorker) -> None:
        self._active_workers.discard(worker)
        if self._worker is worker:
            self._worker = None
        if self._side_worker is worker:
            self._side_worker = None
        self._title_bar.set_busy(False)
        self._refresh_actions()
        self._maybe_rescan_for_drop()

    def _on_task_error(self, message: str) -> None:
        self.append_log(f"ERROR: {message}", color=COLOR_ERROR)
        if self._injecting_mod is not None or self._installing_mod is not None:
            # A failed action must not leave its button stuck mid-state.
            self._injecting_mod = None
            self._inject_progress = None
            self._installing_mod = None
        if self._scan is not None:
            self._inject_state = inject_mods.load_state()
            self._fill_tree()
        self._show_error_popup(message)

    def _show_error_popup(self, message: str) -> None:
        """Errors surface as a themed dialog (console stays off if the user keeps it off)."""
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return  # modal dialogs would hang headless test runs
        headline = message.splitlines()[0].strip() or "Task failed"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle("Task Failed")
        box.setText(headline)
        if len(message.splitlines()) > 1 or len(message) > 240:
            box.setDetailedText(message)
        box.exec()

    def _migrate_game_folder(self) -> str | None:
        """Best-effort game folder: saved setting, then old PCBANKS setting,
        then the pak index's recorded PCBANKS, then the Store package."""
        game = self._settings.value("game_folder") or None
        if game:
            return game
        for old_pcbanks in (
            self._settings.value("pcbanks_folder") or None,
            self._index_pcbanks(),
        ):
            if not old_pcbanks:
                continue
            pcb = Path(old_pcbanks)
            # <game>\Content\GAMEDATA\PCBANKS or <game>\GAMEDATA\PCBANKS
            for candidate in (pcb.parents[2], pcb.parents[1]):
                if repo.find_pcbanks(candidate) == old_pcbanks:
                    return str(candidate)
        return repo.appx_install_location()

    def _index_pcbanks(self) -> str | None:
        """The PCBANKS folder recorded in the saved pak index, if any."""
        if not _INDEX_PATH.exists():
            return None
        try:
            index = json.loads(_INDEX_PATH.read_text(encoding="utf-8"))
            return index.get("pcbanks")
        except Exception:  # noqa: BLE001 - corrupt index, ignore
            return None

    def _resolve_pcbanks(self) -> None:
        """Resolve PCBANKS from the game folder and remember both."""
        game = self._game_edit.text().strip()
        self._pcbanks = repo.find_pcbanks(game) if game else None
        self._game_edit.setToolTip(
            f"PCBANKS: {self._pcbanks}" if self._pcbanks else "PCBANKS not found"
        )
        if game:
            self._settings.setValue("game_folder", game)
            self._settings.setValue("pcbanks_folder", self._pcbanks or "")

    def _current_pcbanks(self) -> str:
        return self._pcbanks or ""

    def _on_rebuild_index(self) -> None:
        if not self._pcbanks:
            self.append_log("Cannot rebuild the index: no PCBANKS folder")
            self._update_index_status()
            return
        self._index_status.setText("Index: rebuilding…")
        self._start_task(
            index_worker, self._current_pcbanks(), on_done=self._on_index_built
        )

    def _on_inspect_paks(self) -> None:
        """Open the pak inspector; rescan afterwards if it pulled files into mods."""
        if self._index is None or not self._current_pcbanks():
            self.append_log("Cannot inspect paks: no pak index / PCBANKS folder yet")
            return
        mods = self._scan["mods"] if self._scan else []
        dlg = PakInspectorDialog(
            self._index, self._current_pcbanks(), mods, self._settings, self
        )
        dlg.exec()
        for line in dlg._log_lines:
            self.append_log(line)
        if dlg.pulled:
            self._scan_mods()

    def _on_clear_cache(self) -> None:
        """Delete cached vanilla decompiles and transient work dirs (keep results)."""
        cache = repo.cache_dir()
        size = sum(f.stat().st_size for f in cache.rglob("*") if f.is_file())
        answer = QMessageBox.question(
            self, "Clear caches",
            f"Delete {size / 1e6:.1f} MB of cached vanilla decompiles?\n\n"
            "Your mods are untouched. Opening the mod editor and verification will re-decompile on demand.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        keep = {"verify_cache.json", "loose_built.json"}
        removed = 0
        for entry in cache.iterdir():
            if entry.name in keep:
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
        self.append_log(f"Cleared caches: {size / 1e6:.1f} MB removed "
                        f"({removed} item(s)); verify results and loose-rebuild "
                        "state preserved")

    def _on_index_built(self, index: dict) -> None:
        self._index = index
        self._index_stale = False
        with open(_INDEX_PATH, "w", encoding="utf-8") as f:
            json.dump(index, f, separators=(",", ":"))
        self._update_index_status()
        self.append_log(f"Pak index saved to {_INDEX_PATH.name}")
        # Chain the scan once the index worker has fully finished.
        QTimer.singleShot(0, self._scan_mods)

    def _scan_mods(self) -> None:
        if self._index is None:
            self.append_log("No pak index yet - cannot resolve mods")
            return
        self._start_task(
            scan_mods_worker,
            self._mods_edit.text().strip(),
            self._index,
            self._settings.value("zip_keep_both"),
            on_done=self._on_mods_scanned,
        )

    def _on_mods_scanned(self, result: dict) -> None:
        self._scan = result
        self._verifications = None
        self._verify_counts = None
        self._fill_tree()
        pending = [
            (m, m.superseded_zips)
            for m in result["mods"]
            if m.superseded_zips
        ]
        if pending and self._handle_superseded(pending):
            # Defer: this handler runs before the worker's `finished` clears
            # _worker, so an immediate rescan would be refused.
            QTimer.singleShot(0, self._scan_mods)
            return  # fresh rescan supersedes verification of the old layout
        # Chain verification once the scan worker has fully finished.
        QTimer.singleShot(0, self._start_verify)

    def _handle_superseded(self, pending: list) -> bool:
        """Prompt for newer-archive mods; True when an old archive was replaced."""
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return False  # modal dialogs would hang headless test runs
        replaced = False
        migrated = False
        for mod, old_zips in pending:
            old_names = ", ".join(os.path.basename(z) for z in old_zips)
            self.append_log(
                f"Update found for {mod.name}: superseding {old_names}",
                color=COLOR_MERGE,
            )
            old_candidates = [
                _zip_wrapper_name(Path(old)) or Path(old).stem for old in old_zips
            ]
            injected_old = [n for n in old_candidates if n in self._inject_state]
            # Lean the prompt by comparing normalized Nexus file names: equal
            # bases suggest an update, differing bases a same-page variant.
            new_parsed = nexus.parse_nexus_filename(mod.path)
            new_base = (
                nexus.get_base_name(new_parsed["name"]) if new_parsed else ""
            )
            old_bases = []
            for old in old_zips:
                parsed = nexus.parse_nexus_filename(old)
                old_bases.append(
                    nexus.get_base_name(parsed["name"]) if parsed
                    else nexus.get_base_name(Path(old).stem)
                )
            matches = sum(
                1 for b in old_bases
                if new_base and (
                    b == new_base
                    or (min(len(b), len(new_base)) >= 8
                        and (b.strip("- ") in new_base
                             or new_base in b.strip("- ")))
                )
            )
            if new_base and matches == len(old_bases):
                lean = (
                    "The file name matches your old download - this looks like "
                    "an update of the same file."
                )
            elif new_base and matches == 0:
                lean = (
                    "The file name differs from your old download - this may be "
                    "a different variant from the same mod page."
                )
            else:
                lean = "Some of the old archives have matching file names."
            box = QMessageBox(self)
            box.setWindowTitle("Mod Update")
            box.setText(
                f"Two archives come from Nexus mod page {new_parsed['mod_id']}."
                if new_parsed
                else f"Two archives provide \"{mod.name}\"."
            )
            box.setInformativeText(
                f"New: {os.path.basename(mod.path)}\n"
                f"Old: {old_names}\n\n"
                f"{lean}\n\n"
                "Replace the old archive with the new one? Your choice is "
                "remembered (Keep both never asks about this pair again)."
                + (
                    "\n\nNOTE: the old version is currently injected - revert that "
                    "injection first; its backups are keyed to the old archive name."
                    if injected_old else ""
                )
            )
            replace_btn = box.addButton(
                "Replace (it's an update)", QMessageBox.ButtonRole.AcceptRole
            )
            keep_btn = box.addButton(
                "Keep both (different file)", QMessageBox.ButtonRole.RejectRole
            )
            box.addButton("Decide later", QMessageBox.ButtonRole.ActionRole)
            box.setDefaultButton(keep_btn if matches == 0 and new_base else replace_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked is replace_btn:
                mods_dir = self._mods_edit.text().strip()
                for old in old_zips:
                    try:
                        dest = stash_replaced_zip(old, mods_dir)
                        self.append_log(f"Moved old archive to {dest}")
                    except OSError as exc:
                        self.append_log(
                            f"Could not move {old}: {exc}", color=COLOR_ERROR
                        )
                replaced = True
                if install_mods.migrate_loose_name(old_candidates, mod.name):
                    self.append_log(
                        f"Loose install follows the update: now {mod.name}"
                    )
                    migrated = True
            elif clicked is keep_btn:
                pair = sorted([os.path.basename(mod.path), *map(os.path.basename, old_zips)])
                existing = self._settings.value("zip_keep_both")
                pairs = json.loads(existing) if existing else []
                if pair not in pairs:
                    pairs.append(pair)
                    self._settings.setValue("zip_keep_both", json.dumps(pairs))
        if migrated:
            # The manifest now points at the new archive: refresh the managed
            # folder from it (side slot - independent of the pending rescan).
            self._start_side_task(
                lambda log: install_mods.rebuild(
                    self._scan, self._index, self._current_pcbanks(), log
                ),
                on_done=lambda r: self.append_log(
                    f"Loose folder rebuilt: {r['files']} file(s)"
                ),
            )
        return replaced

    def _start_verify(self) -> None:
        if self._scan is None or self._index is None:
            return
        self._start_task(
            verify_worker, self._scan, self._index, on_done=self._on_verified
        )

    def _on_verified(self, result: dict) -> None:
        self._verifications = result["verifications"]
        self._verify_counts = result["counts"]
        self._conflicts = compute_field_conflicts(self._scan, self._verifications)
        n_conflicts = sum(1 for c in self._conflicts if c.kind == K_CONFLICT)
        if n_conflicts:
            self.append_log(
                f"{n_conflicts} value conflict(s) detected between mods", color=COLOR_ERROR
            )
        self._fill_tree()
        # Chain the version/update check once verification has fully finished.
        QTimer.singleShot(0, self._check_compiler_updates)

    # --- targeted re-verify (post-edit save) ------------------------------------

    def _reverify_mod(self, mod_name: str) -> None:
        """Re-verify just one mod's files and refresh its rows in place."""
        if self._scan is None or self._index is None:
            return
        self._start_task(
            verify_worker, self._scan, self._index, mod_name,
            on_done=lambda result, name=mod_name: self._on_mod_reverified(result, name),
        )

    def _on_mod_reverified(self, result: dict, mod_name: str) -> None:
        if not result["verifications"]:
            # Nothing resolved (mod layout changed on disk): full rescan.
            self._scan_mods()
            return
        if self._verifications is None:
            return  # a full verification is still running and will cover it
        self._verifications.update(result["verifications"])
        self._verify_counts = self._recompute_verify_counts()
        self._conflicts = compute_field_conflicts(self._scan, self._verifications)
        # Conflict status is shared: any mod on a collided pak path with the
        # edited mod may flip (e.g. Conflict -> Merge), so refresh all.
        names = {mod_name}
        mod = next((m for m in self._scan["mods"] if m.name == mod_name), None)
        if mod is not None:
            for h in mod.game_files:
                names.update(self._scan["collisions"].get(h.stored or "", []))
        for name in sorted(names):
            self._update_mod_rows(name)
        self._update_mods_status()
        self._refresh_actions()

    def _recompute_verify_counts(self) -> dict:
        counts = {s: 0 for s in _FIELDS_WORST_FIRST}
        for ver in self._verifications.values():
            counts[ver.status] += 1
        return counts

    def _update_mod_rows(self, mod_name: str) -> None:
        """In-place refresh of one mod's verification-derived rows after a targeted re-verify."""
        mod = next((m for m in self._scan["mods"] if m.name == mod_name), None)
        item = self._mod_items.get(mod_name)
        if mod is None or item is None or self._verifications is None:
            return
        worst_rank = {s: i for i, s in enumerate(_FIELDS_WORST_FIRST)}
        ver_statuses = [
            self._verifications[(mod.name, h.entry)].status
            for h in mod.game_files
            if (mod.name, h.entry) in self._verifications
        ]
        # Header status can shift too (e.g. a resolved field conflict).
        status, mod_conflicts, mod_ambiguous, mod_shared = self._mod_status(mod)
        item.setText(1, _STATUS_LABEL[status])
        item.setForeground(1, _status_color(status))
        item.setToolTip(0, self._mod_tooltip(mod, status, mod_conflicts, mod_shared))
        if ver_statuses:
            worst = min(ver_statuses, key=lambda s: worst_rank[s])
            item.setText(2, _FIELDS_LABEL[worst])
            item.setForeground(2, _FIELDS_COLOR[worst])
        for i in range(item.childCount()):
            child = item.child(i)
            data = child.data(0, Qt.ItemDataRole.UserRole)
            if not data or data[0] != "file":
                continue
            hit = next(
                (h for h in mod.game_files if h.entry == data[2]), None
            )
            if hit is None:
                continue
            # Resolution status can shift if conflicts changed with the edit.
            if hit.stored is not None:
                child_status = self._child_status(hit.stored, mod_conflicts, mod_ambiguous)
                child.setText(1, _STATUS_LABEL[child_status])
                child.setForeground(1, _status_color(child_status))
            ver = self._verifications.get((mod.name, hit.entry))
            if ver is not None:
                child.setText(2, _FIELDS_LABEL[ver.status])
                child.setForeground(2, _FIELDS_COLOR[ver.status])
                scantip = child.data(0, _SCANTIP_ROLE) or ""
                tip = _verdict_tooltip(ver)
                child.setToolTip(
                    0, _wrap_tooltip(f"{scantip}\n\n{tip}" if scantip else tip)
                )

    # --- versions / compiler updates -------------------------------------------

    def _local_compiler_tag(self) -> str | None:
        """Newest compiler tag in the managed folder, if any."""
        local = mbincompiler.local_compilers()
        return local[0]["tag"] if local else None

    def _set_version_label(
        self, *, game_span: str | None, compiler_tag: str | None,
        extra_spans: list[str] | None = None,
    ) -> None:
        """Render the versions row: dim info, amber for attention items."""
        dim = COLOR_DIM.name()
        if game_span is None:
            game_span = f'<span style="color:{dim};">Game: detecting…</span>'
        if compiler_tag:
            compiler_span = f'<span style="color:{dim};">Compiler {compiler_tag}</span>'
        else:
            compiler_span = (
                f'<span style="color:{COLOR_MERGE.name()};">no compiler downloaded</span>'
            )
        spans = [game_span, compiler_span] + (extra_spans or [])
        self._version_status.setText(" · ".join(spans))

    def _check_compiler_updates(self, force: bool = False) -> None:
        """Background check: game version, local compiler, newest release."""
        self._start_task(
            compiler_status_worker, force, on_done=self._on_compiler_status
        )

    def _on_compiler_status(self, result: dict) -> None:
        game = result["game"]
        local = result["local"]
        if game:
            game_span = (
                f'<span style="color:{COLOR_DIM.name()};">'
                f'Game {".".join(map(str, game))}</span>'
            )
        else:
            game_span = (
                f'<span style="color:{COLOR_MERGE.name()};">'
                "Game version not detected</span>"
            )
        compiler_tag = local["tag"] if local else None
        extra: list[str] = []
        remote = result.get("remote")
        release = None
        if remote and (
            local is None
            or mbincompiler.parse_tag(remote["tag"]) > mbincompiler.parse_tag(local["tag"])
        ):
            release = remote
            extra.append(
                f'<span style="color:{COLOR_MERGE.name()};">'
                f'update available: {remote["tag"]}</span>'
            )
        self._compiler_release = release
        if result.get("remote_error"):
            extra.append(
                f'<span style="color:{COLOR_DIM.name()};">update check failed</span>'
            )
        self._set_version_label(
            game_span=game_span, compiler_tag=compiler_tag, extra_spans=extra
        )
        # The check should report its outcome, not just announce itself.
        game_txt = (
            f"game {'.'.join(map(str, game))}" if game else "game version not detected"
        )
        if result.get("remote_error"):
            outcome = (
                f"release lookup failed ({result['remote_error']})"
                " - using local/cached info"
            )
            color = COLOR_MERGE
        elif local is None:
            if remote is not None:
                outcome = (
                    f"no local compiler - newest release {remote['tag']}, "
                    "download from the menu"
                )
            else:
                outcome = "no local compiler and no release info"
            color = COLOR_MERGE
        elif release is not None:
            outcome = f"update available: {release['tag']} (local {compiler_tag})"
            color = COLOR_MERGE
        else:
            outcome = f"{compiler_tag} is up to date" + (
                " (release info from cache)" if result.get("cached_check") else ""
            )
            color = COLOR_DIM
        self.append_log(f"Compiler check: {game_txt} - {outcome}", color=color)
        tooltip = (
            "Game version: the installed NMS Store package version.\n"
            "Compiler: newest MBINCompiler in the managed compilers folder."
        )
        if result["locals"]:
            tooltip += "\nDownloaded: " + ", ".join(result["locals"])
        if result.get("remote_error"):
            tooltip += f"\nUpdate check failed: {result['remote_error']}"
        elif result.get("cached_check"):
            tooltip += (
                "\nRelease info from cache (max 6 h old) - "
                "'Check again' forces a fresh GitHub fetch"
            )
        self._version_status.setToolTip(tooltip)
        if not mbincompiler.dotnet_runtime_ok() and not self._dotnet_warned:
            self._dotnet_warned = True
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle(".NET 8 runtime missing")
            box.setText(
                "MBINCompiler requires the .NET 8 Desktop Runtime, which doesn't "
                "appear to be installed.\nVerification, editing, and injection "
                "will fail until it is.\n\nOpen the download page?"
            )
            box.setStandardButtons(
                QMessageBox.StandardButton.Open | QMessageBox.StandardButton.Ignore
            )
            box.setDefaultButton(QMessageBox.StandardButton.Open)
            if box.exec() == QMessageBox.StandardButton.Open:
                webbrowser.open(mbincompiler.DOTNET_URL)
        if release:
            self._compiler_action.setText(f"Download MBINCompiler {release['tag']}")
            self._compiler_action.setToolTip(
                f"Downloads MBINCompiler {release['tag']} into the managed "
                "compilers folder (newest release compatible with the game)"
            )
        else:
            self._compiler_action.setText("Check for compiler updates")
            self._compiler_action.setToolTip(
                "Check GitHub for a newer MBINCompiler release"
            )

    def _on_compiler_action(self) -> None:
        if self._compiler_release is not None:
            self._start_task(
                compiler_update_worker,
                self._compiler_release,
                on_done=self._on_compiler_updated,
            )
        else:
            self._check_compiler_updates(force=True)  # manual: fresh fetch

    def _on_compiler_updated(self, entry: dict) -> None:
        self.append_log(
            f"Downloaded MBINCompiler {entry['tag']} - it will be used from now on"
        )
        # Refresh the versions row from the now-updated managed folder.
        QTimer.singleShot(0, self._check_compiler_updates)

    # --- tree filling ---------------------------------------------------------

    def _mod_status(self, mod) -> tuple[str, dict, dict, set]:
        """(status, conflict maps, shared stored paths) - participant-aware (see _fill_tree)."""
        # Only conflicts this mod participates in (name among editors) mark it conflicted.
        mod_conflicts = {
            c.stored: c for c in (self._conflicts or [])
            if c.kind == K_CONFLICT and mod.name in c.edits
        }
        mod_ambiguous = {
            c.stored: c for c in (self._conflicts or [])
            if c.kind == K_AMBIGUOUS and mod.name in c.edits
        }
        mod_shared = {
            h.stored for h in mod.game_files if h.stored in self._scan["collisions"]
        }
        if mod_conflicts:
            status = ST_CONFLICT
        elif mod.has_unmatched:
            status = ST_UNMATCHED
        elif mod_shared or any(h.stored in mod_ambiguous for h in mod.game_files):
            status = ST_MERGE
        else:
            status = ST_CLEAN
        return status, mod_conflicts, mod_ambiguous, mod_shared

    def _child_status(self, stored: str, mod_conflicts: dict, mod_ambiguous: dict) -> str:
        """File-row status: true conflict, else merge (ambiguous or shared pak path)."""
        if stored in mod_conflicts:
            return ST_CONFLICT
        if stored in mod_ambiguous or stored in self._scan["collisions"]:
            return ST_MERGE
        return ST_CLEAN

    def _mod_tooltip(self, mod, status: str, mod_conflicts: dict, mod_shared: set) -> str:
        """Header tooltip for one mod row, with status-dependent detail lines."""
        detail = {
            ST_CLEAN: "All files resolve to exactly one pak location.",
            ST_MERGE: "Shares pak path(s) with other mods - merge before injection: "
            + ", ".join(sorted(mod_shared)),
            ST_CONFLICT: "True field conflict(s) with other mods: "
            + ", ".join(
                f"{c.path} ({c.stored})" for c in mod_conflicts.values()
            ),
            ST_UNMATCHED: "Contains new file(s) no vanilla pak has - pak injection cannot add them "
            "(baked references may crash; use Loose Install).",
        }[status]
        new_count = sum(1 for h in mod.game_files if h.pak is None)
        if new_count and status != ST_UNMATCHED:
            detail += (
                f"\nAlso {new_count} new file(s) not in any vanilla pak - pak injection "
                "cannot add them (use Loose Install)."
            )
        return _wrap_tooltip(
            f"{len(mod.game_files)} game file(s) in {len(mod.paks)} pak(s).\n{detail}"
        )

    def _on_sort_header(self, column: int) -> None:
        """Flip direction on the clicked column, or start ascending on a new one."""
        if column == self._sort_column:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_column, self._sort_desc = column, False
        self._settings.setValue("mod_sort_column", self._sort_column)
        self._settings.setValue("mod_sort_desc", self._sort_desc)
        self._apply_sort()

    def _sort_key(self, item: QTreeWidgetItem):
        """Sort value for the active column; ACTIONS reads the painted button state."""
        column = self._sort_column
        if column == 4:
            try:
                return int(item.text(4))
            except ValueError:
                return 0
        if column == 5:
            state = item.data(0, _ACTION_ROLE) or {}
            return (state.get("busy") or state.get("primary", ("",))[0]).lower()
        return item.text(column).lower()

    def _apply_sort(self) -> None:
        """Reorder top-level mods; each mod's file children keep their own order."""
        order = (
            Qt.SortOrder.DescendingOrder if self._sort_desc
            else Qt.SortOrder.AscendingOrder
        )
        self._tree.header().setSortIndicator(self._sort_column, order)
        count = self._tree.topLevelItemCount()
        if count < 2:
            return
        items = [self._tree.topLevelItem(i) for i in range(count)]
        ordered = sorted(items, key=self._sort_key, reverse=self._sort_desc)
        expanded = {item.text(0): item.isExpanded() for item in items}
        current = self._tree.currentItem()
        self._tree.blockSignals(True)
        try:
            for item in items:
                self._tree.takeTopLevelItem(self._tree.indexOfTopLevelItem(item))
            for item in ordered:
                self._tree.addTopLevelItem(item)
                item.setExpanded(expanded.get(item.text(0), False))
            if current is not None:
                self._tree.setCurrentItem(current)
        finally:
            self._tree.blockSignals(False)

    def _fill_tree(self) -> None:
        if self._scan is None:
            return
        # Snapshot live expansion so refills (post-verification) keep it.
        if self._tree.topLevelItemCount() > 0:
            self._expanded_mods = {
                self._tree.topLevelItem(i).text(0)
                for i in range(self._tree.topLevelItemCount())
                if self._tree.topLevelItem(i).isExpanded()
            }
        self._tree.blockSignals(True)
        self._tree.clear()
        self._mod_items.clear()
        self._installed_mods = (
            install_mods.installed_names(self._pcbanks) if self._pcbanks else set()
        )
        collisions: dict[str, list[str]] = self._scan["collisions"]
        mods: list[ModScan] = self._scan["mods"]

        for mod in sorted(mods, key=lambda m: m.name.lower()):
            game_files = mod.game_files
            status, mod_conflicts, mod_ambiguous, mod_shared = self._mod_status(mod)

            # Fields verdict: worst verification status among this mod's files.
            worst_rank = {s: i for i, s in enumerate(_FIELDS_WORST_FIRST)}
            ver_statuses = [
                self._verifications[(mod.name, h.entry)].status
                for h in game_files
                if self._verifications and (mod.name, h.entry) in self._verifications
            ]
            fields_text = "…"
            fields_color = COLOR_DIM
            if ver_statuses:
                worst = min(ver_statuses, key=lambda s: worst_rank[s])
                fields_text = _FIELDS_LABEL[worst]
                fields_color = _FIELDS_COLOR[worst]

            item = QTreeWidgetItem(self._tree)
            item.setText(0, mod.name)
            item.setText(1, _STATUS_LABEL[status])
            item.setForeground(1, _status_color(status))
            item.setText(2, fields_text)
            item.setForeground(2, fields_color)
            item.setText(3, ", ".join(sorted(mod.paks)))
            item.setForeground(3, COLOR_DIM)
            item.setText(4, str(len(game_files)))
            item.setData(0, Qt.ItemDataRole.UserRole, ("mod", mod.name))
            item.setToolTip(0, self._mod_tooltip(mod, status, mod_conflicts, mod_shared))
            self._mod_items[mod.name] = item

            for hit in sorted(mod.hits, key=lambda h: (h.skipped, h.entry)):
                if hit.skipped and hit.note != "user-excluded":
                    continue  # notes/metadata stay hidden
                child = QTreeWidgetItem(item)
                child.setText(0, hit.rel)
                child.setForeground(0, COLOR_DIM)
                ver = (
                    self._verifications.get((mod.name, hit.entry))
                    if self._verifications
                    else None
                )
                if hit.skipped and hit.note == "user-excluded":
                    child.setText(1, "Excluded")
                    child.setForeground(1, COLOR_DIM)
                    tip = "Excluded by user: not verified or injected (right-click to include)."
                    child.setData(0, _SCANTIP_ROLE, tip)
                    child.setToolTip(0, _wrap_tooltip(tip))
                    child.setData(0, Qt.ItemDataRole.UserRole, ("file", mod.name, hit.entry))
                    continue
                if hit.stored is not None:
                    child_status = self._child_status(hit.stored, mod_conflicts, mod_ambiguous)
                    child.setText(1, _STATUS_LABEL[child_status])
                    child.setForeground(1, _status_color(child_status))
                    child.setText(3, hit.stored)
                    child.setForeground(3, COLOR_DIM)
                    tip = f"Matched as: {hit.match}\nStored in pak as: {hit.stored}"
                    if hit.stored in collisions:
                        tip += (
                            "\nCollision with: "
                            + ", ".join(
                                n for n in collisions[hit.stored] if n != mod.name
                            )
                        )
                    if hit.stored in mod_conflicts:
                        c = mod_conflicts[hit.stored]
                        tip += "\nCONFLICT on " + c.path + ": " + "; ".join(
                            f"{m} = {v}" for m, v in sorted(c.edits.items())
                        )
                else:
                    child.setText(1, _STATUS_LABEL[ST_UNMATCHED])
                    child.setForeground(1, _status_color(ST_UNMATCHED))
                    tip = "No pak entry matched any candidate path form."
                scantip = tip
                if ver is not None:
                    child.setText(2, _FIELDS_LABEL[ver.status])
                    child.setForeground(2, _FIELDS_COLOR[ver.status])
                    vtip = _verdict_tooltip(ver)
                    tip = (tip + "\n\n" + vtip) if tip else vtip
                child.setData(0, _SCANTIP_ROLE, scantip)
                child.setToolTip(0, _wrap_tooltip(tip))
                child.setData(0, Qt.ItemDataRole.UserRole, ("file", mod.name, hit.entry))

        if self._expanded_mods is None:
            self._tree.expandAll()
        else:
            for i in range(self._tree.topLevelItemCount()):
                item = self._tree.topLevelItem(i)
                item.setExpanded(item.text(0) in self._expanded_mods)
        self._tree.blockSignals(False)
        self._update_mods_status()
        self._fit_columns()
        self._refresh_actions()
        self._apply_sort()

    # --- status labels --------------------------------------------------------

    def _update_index_status(self) -> None:
        if self._pcbanks is None:
            self._index_status.setText("Index: no game folder")
            self._index_status.setStyleSheet(f"color: {COLOR_ERROR.name()};")
            return
        if self._index is None:
            self._index_status.setText("Index: missing")
            self._index_status.setStyleSheet(f"color: {COLOR_ERROR.name()};")
            return
        text = (
            f"Index: {self._index['total_paks']} paks · "
            f"{self._index['total_files']:,} files · "
            + ("stale" if self._index_stale else "fresh")
        )
        self._index_status.setText(text)
        color = COLOR_MERGE if self._index_stale else COLOR_CLEAN
        self._index_status.setStyleSheet(f"color: {color.name()};")

    def _update_mods_status(self) -> None:
        if not self._scan:
            return
        mods = self._scan["mods"]
        collisions = self._scan["collisions"]
        game_files = sum(len(m.game_files) for m in mods)
        parts = [f"{len(mods)} mods", f"{game_files} game files"]
        worst = 0  # 0 green, 1 amber, 2 red
        if collisions:
            parts.append(f"{len(collisions)} collision(s)")
            worst = max(worst, 1)
        conflicts = self._conflicts or []
        n_conflicts = sum(1 for c in conflicts if c.kind == K_CONFLICT)
        n_ambiguous = sum(1 for c in conflicts if c.kind == K_AMBIGUOUS)
        if n_conflicts:
            parts.append(f"{n_conflicts} value conflict(s)")
            worst = 2
        elif n_ambiguous:
            parts.append(f"{n_ambiguous} possible conflict(s)")
            worst = max(worst, 1)
        if self._verify_counts:
            total = sum(self._verify_counts.values())
            clean = self._verify_counts[FV_VERIFIED]
            parts.append(f"{clean}/{total} verified")
            issues = []
            if self._verify_counts[FV_OUTDATED]:
                issues.append(f"{self._verify_counts[FV_OUTDATED]} extra")
            if self._verify_counts[FV_FORMAT]:
                issues.append(f"{self._verify_counts[FV_FORMAT]} format")
            if self._verify_counts[FV_NO_EFFECT]:
                issues.append(f"{self._verify_counts[FV_NO_EFFECT]} no effect")
            if self._verify_counts[FV_ERROR]:
                issues.append(f"{self._verify_counts[FV_ERROR]} error(s)")
            if issues:
                parts.append(" · ".join(issues))
                if self._verify_counts[FV_OUTDATED] or self._verify_counts[FV_ERROR]:
                    worst = 2
                else:
                    worst = max(worst, 1)
        self._mods_status.setText(" · ".join(parts))
        color = (COLOR_CLEAN, COLOR_MERGE, COLOR_ERROR)[worst]
        self._mods_status.setStyleSheet(f"color: {color.name()};")

    # --- actions / context menu ----------------------------------------------

    def _on_browse(self) -> None:
        start = self._mods_edit.text() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Select mods folder", start)
        if not chosen:
            return
        self._mods_edit.setText(chosen)
        self._settings.setValue("mods_folder", chosen)
        self.append_log(f"Mods folder: {chosen}")
        self._scan_mods()

    def _on_browse_game(self) -> None:
        start = self._game_edit.text() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(
            self, "Select the game install folder", start
        )
        if not chosen or chosen == self._game_edit.text():
            return
        pcbanks = repo.find_pcbanks(chosen)
        if not pcbanks:
            QMessageBox.warning(
                self,
                "NMS Pak Inspector",
                "No PCBANKS folder with .pak files found under the selected "
                "folder.\nExpected the game's install directory.",
            )
            return
        self._game_edit.setText(chosen)
        self._resolve_pcbanks()
        self.append_log(f"Game folder: {chosen} (PCBANKS: {self._pcbanks})")
        if self._index is not None and self._index.get("pcbanks") == self._pcbanks:
            self._scan_mods()
            return  # index already matches - nothing to rebuild
        self.append_log("Rebuilding pak index for the new PCBANKS folder…")
        self._on_rebuild_index()

    def _on_open_mods_folder(self) -> None:
        self._open_folder(self._mods_edit.text().strip(), "Mods folder")

    def _on_open_game_folder(self) -> None:
        """Open the game's GAMEDATA folder (PCBANKS' parent) to save some clicks."""
        if self._pcbanks:
            self._open_folder(str(Path(self._pcbanks).parent), "GAMEDATA folder")
        else:
            self._open_folder(self._game_edit.text().strip(), "Game folder")

    def _open_folder(self, folder: str, label: str) -> None:
        if Path(folder).is_dir():
            _open_in_explorer(folder)
        else:
            self.append_log(f"{label} does not exist: {folder}", color=COLOR_MERGE)

    def _on_console_toggled(self, shown: bool) -> None:
        self._log_view.setVisible(shown)
        self._settings.setValue("show_console", shown)

    # --- nexus ------------------------------------------------------------------

    def _nexus_key(self) -> str:
        return self._settings.value("nexus_api_key") or ""

    def _on_nexus_key_menu(self) -> None:
        self._show_nexus_key_dialog()

    def _show_nexus_key_dialog(self) -> bool:
        """The API-key dialog; True when a key is set afterwards."""
        dialog = _NexusKeyDialog(self._nexus_key(), self)
        dialog.exec()
        key = dialog.key()
        self._settings.setValue("nexus_api_key", key)
        if key and key != self._nexus_key():
            user = nexus.validate(key)
            self.append_log(
                f"Nexus API key set (account: {user})" if user
                else "Nexus API key set (account check failed - offline?)"
            )
        elif not key:
            self.append_log("Nexus API key cleared")
        return bool(key)

    def _on_nexus_info(self, mod_name: str) -> None:
        mod = next((m for m in self._scan["mods"] if m.name == mod_name), None)
        if mod is None:
            return
        # No key yet (or the user just cleared it): offer the one-time setup.
        if not self._nexus_key() and not self._show_nexus_key_dialog():
            return

        def done(result: dict) -> None:
            _NexusInfoDialog(mod_name, result, self).exec()

        self._start_side_task(
            nexus_info_worker, self._nexus_key(), mod.path, mod.name, on_done=done
        )

    def _on_check_updates(self) -> None:
        """Bulk-check every Nexus-sourced mod for updates (background)."""
        if self._scan is None:
            self.append_log("No mods scanned yet")
            return
        key = self._nexus_key()
        if not key:
            self.append_log(
                "Set a Nexus API key first (hamburger menu > Nexus API key…)",
                color=COLOR_MERGE,
            )
            return
        self._start_side_task(
            nexus_updates_worker, key, self._scan,
            on_done=self._on_updates_checked,
        )

    def _on_updates_checked(self, result: dict) -> None:
        _NexusUpdatesDialog(result, self).exec()

    def _toggle_maximized(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def _show_about(self) -> None:
        _AboutDialog(self).exec()

    def _selected_item(self) -> QTreeWidgetItem | None:
        items = self._tree.selectedItems()
        return items[0] if items else None

    def _on_tree_context_menu(self, pos) -> None:
        item = self._tree.itemAt(pos)
        menu = QMenu(self)
        if item is not None:
            data = item.data(0, Qt.ItemDataRole.UserRole)
            if data and data[0] == "file":
                hit = self._find_hit(data[1], data[2])
                if hit and hit.stored and hit.stored in self._scan["collisions"]:
                    stored = hit.stored
                    action = menu.addAction("Inspect collision…")
                    action.triggered.connect(
                        lambda: self._show_collision(stored)
                    )
                if self._verifications and (data[1], data[2]) in self._verifications:
                    key = (data[1], data[2])
                    action = menu.addAction("Review / edit fields…")
                    action.triggered.connect(
                        lambda: self._show_fields(self._verifications[key])
                    )
                okey = f"{data[1]}|{data[2]}"
                ignored, excluded = verify_mods.load_overrides()
                ver = self._verifications.get((data[1], data[2])) if self._verifications else None
                if (
                    ver is not None
                    and ver.status in (verify_mods.FV_ERROR, verify_mods.FV_OUTDATED)
                    and okey not in ignored
                ):
                    action = menu.addAction("Ignore verification warning")
                    action.triggered.connect(
                        lambda checked=False, k=okey, m=ver.message: self._ignore_file_error(k, m)
                    )
                if okey in excluded:
                    action = menu.addAction("Include file in mod")
                    action.triggered.connect(
                        lambda checked=False, k=okey: self._set_file_excluded(k, False)
                    )
                elif hit is not None and not hit.skipped:
                    action = menu.addAction("Exclude file from mod")
                    action.triggered.connect(
                        lambda checked=False, k=okey: self._set_file_excluded(k, True)
                    )
            if data and data[0] == "mod":
                mod = next(
                    (m for m in self._scan["mods"] if m.name == data[1]), None
                ) if self._scan else None
                mod_path = mod.path if mod else None
                collided = sorted(
                    stored for stored, owners in self._scan["collisions"].items()
                    if data[1] in owners
                ) if self._scan else []
                if mod_path:
                    info = menu.addAction("Info…")
                    info.triggered.connect(
                        lambda checked=False, n=data[1]: self._on_nexus_info(n)
                    )
                    if len(collided) == 1:
                        action = menu.addAction("Inspect collision…")
                        action.triggered.connect(
                            lambda checked=False, s=collided[0]: self._show_collision(s)
                        )
                    elif collided:
                        sub = menu.addMenu("Inspect collision…")
                        for stored in collided:
                            act = sub.addAction(stored)
                            act.triggered.connect(
                                lambda checked=False, s=stored: self._show_collision(s)
                            )
                    if self._verifications and mod is not None:
                        outdated = [
                            (hit.rel, hit.entry) for hit in mod.game_files
                            if (mod.name, hit.entry) in self._verifications
                            and self._verifications[
                                (mod.name, hit.entry)
                            ].status == verify_mods.FV_OUTDATED
                        ]
                        if outdated:
                            action = menu.addAction("Inspect extra fields…")
                            action.triggered.connect(
                                lambda checked=False, n=data[1], o=outdated: self._show_outdated(n, o)
                            )
                    if self._verifications and mod is not None:
                        keys = sorted(
                            (mod.name, hit.entry) for hit in mod.game_files
                            if (mod.name, hit.entry) in self._verifications
                        )
                        if keys:
                            sub = menu.addMenu("Review / edit fields…")
                            for k in keys[:40]:
                                ver = self._verifications[k]
                                label = k[1]
                                if ver.status not in (
                                    verify_mods.FV_VERIFIED, verify_mods.FV_NO_EFFECT
                                ):
                                    label += f"  [{_FIELDS_LABEL[ver.status]}]"
                                act = sub.addAction(label)
                                if ver.status not in (
                                    verify_mods.FV_VERIFIED, verify_mods.FV_NO_EFFECT
                                ):
                                    font = act.font()
                                    font.setBold(True)
                                    act.setFont(font)
                                act.triggered.connect(
                                    lambda checked=False, key=k: self._show_fields(
                                        self._verifications[key]
                                    )
                                )
                            if len(keys) > 40:
                                more = sub.addAction(f"… {len(keys) - 40} more - expand the mod row")
                                more.setEnabled(False)
                    action = menu.addAction("Open in Explorer")
                    action.triggered.connect(
                        lambda: _open_in_explorer(mod_path)
                    )
        menu.exec(self._tree.viewport().mapToGlobal(pos))

    def _find_hit(self, mod_name: str, entry: str) -> FileHit | None:
        for mod in self._scan["mods"]:
            if mod.name == mod_name:
                for hit in mod.hits:
                    if hit.entry == entry:
                        return hit
        return None

    def _ignore_file_error(self, key: str, message: str) -> None:
        """User-accepted verification failure: stop flagging the file; injection is allowed."""
        box = QMessageBox(QMessageBox.Icon.Question, "Ignore verification warning",
                          "Stop flagging this file and allow inject/install despite the warning?",
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                          self)
        box.setDetailedText(message)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        ignored, excluded = verify_mods.load_overrides()
        ignored.add(key)
        verify_mods.save_overrides(ignored, excluded)
        self._scan_mods()  # re-verifies from cache with the override applied

    def _set_file_excluded(self, key: str, exclude: bool) -> None:
        """Drop a file out of verification/injection (mod archive stays untouched)."""
        _mod, entry = key.split("|", 1)
        text = (
            f"Exclude {entry} from this mod?\n\nIt will not be verified or injected; The mod archive is not modified."
            if exclude
            else f"Include {entry} in this mod again?\n\nIt will be scanned, verified and injected like any other file."
        )
        if QMessageBox.question(
            self, "Exclude file" if exclude else "Include file", text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        ignored, excluded = verify_mods.load_overrides()
        (excluded.add if exclude else excluded.discard)(key)
        verify_mods.save_overrides(ignored, excluded)
        self._scan_mods()

    def _show_collision(self, stored: str) -> None:
        entries: list[tuple[str, str]] = []
        for mod in self._scan["mods"]:
            for hit in mod.game_files:
                if hit.stored == stored:
                    entries.append((mod.name, hit.entry))
        related = (
            [c for c in (self._conflicts or []) if c.stored == stored]
            if self._conflicts
            else []
        )
        dlg = _CollisionDialog(stored, entries, related, self)
        dlg.exec()

    def _show_outdated(self, mod_name: str, outdated: list[tuple[str, str]]) -> None:
        """Open the extra-fields detail dialog for a mod's flagged files."""
        files = []
        for rel, entry in outdated:
            ver = self._verifications.get((mod_name, entry))
            if ver is None:
                continue
            rows = [
                i for i in (ver.fields or [])
                if i.verdict not in (verify_mods.V_OK, verify_mods.V_SAME)
            ]
            if not rows:
                continue
            files.append((
                rel, _FIELDS_LABEL.get(ver.status, ver.status),
                _FIELDS_COLOR.get(ver.status, COLOR_DIM), rows,
            ))
        dlg = _OutdatedDialog(mod_name, files, self)
        dlg.exec()

    def _show_fields(self, ver) -> None:
        mod = next((m for m in self._scan["mods"] if m.name == ver.mod_name), None)
        hit = self._find_hit(ver.mod_name, ver.entry)
        if mod is None or hit is None or ver.pak is None or self._pcbanks is None:
            return
        if verify_mods.is_raw_asset(hit.entry) or ver.is_new:
            # Raw assets and scene-relative new files: no vanilla tree to diff
            # (the raw dialog shows the mod payload and degrades gracefully).
            dlg = _RawAssetDialog(ver, mod, hit, self._pcbanks, self)
            dlg.exec()
            return

        def done(van_root) -> None:
            dlg = _FieldDialog(ver, mod, hit, van_root, self)
            dlg.exec()
            if dlg.saved:
                self.append_log(f"Saved edits to {ver.rel} - re-verifying…")
                self._reverify_mod(ver.mod_name)

        self._start_side_task(
            fields_prep_worker, self._pcbanks, ver.pak, ver.stored, self._index,
            on_done=done,
        )

    def _on_tree_double_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data or data[0] != "file" or self._verifications is None:
            return
        ver = self._verifications.get((data[1], data[2]))
        if ver is not None:
            self._show_fields(ver)

    def _refresh_actions(self) -> None:
        busy = self._worker is not None
        # Inject-only menu entries hide entirely when nothing is injected.
        self._restore_action.setVisible(bool(self._inject_state))
        self._audit_action.setVisible(bool(self._inject_state))
        if self._inject_state:
            self._restore_action.setEnabled(not busy)
            self._restore_action.setToolTip(
                f"Reverts all {len(self._inject_state)} injected mod(s), restoring "
                "the vanilla pak bytes from the managed pre-injection backups"
            )
            self._audit_action.setEnabled(not busy)
            self._audit_action.setToolTip(
                "Checks every injected file against its pre-injection backup "
                "(MBIN round-trip, DDS headers, pak integrity) and ranks crash suspects"
            )
        eligible = self._eligible_mods()
        self._inject_all_action.setEnabled(not busy and bool(eligible))
        self._inject_all_action.setToolTip(
            f"Injects {len(eligible)} eligible mod(s), merging mods that share pak files"
            if eligible
            else "No injectable mods (all injected, installed, or blocked by verification)"
        )
        self._remove_loose_action.setVisible(bool(install_mods._load_state()))
        cache = repo.cache_dir()
        self._clear_cache_action.setVisible(
            cache.exists() and any(cache.iterdir())
        )
        self._update_action_states()

    def _is_installed(self, mod_name: str) -> bool:
        return mod_name in self._installed_mods

    def _on_col_resized(self, idx: int, _old: int, new: int) -> None:
        """Record user column sizing; the re-fit is deferred (mid-drag re-layout
        makes Qt abandon the drag and lose the width)."""
        if self._fitting_columns:
            return
        self._user_col_widths[idx] = new
        self._col_fit_timer.start()
        self._col_save_timer.start()

    def _save_col_widths(self) -> None:
        """Persist chosen widths (debounced); closeEvent saves them too."""
        for column in range(len(_TREE_COLUMNS)):
            width = self._user_col_widths.get(column)
            if width:
                self._settings.setValue(f"col_width_{column}", width)

    def _fit_columns(self) -> None:
        """Fit columns to the viewport; Target pak(s) absorbs the difference (drag-deferred)."""
        if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
            self._col_fit_timer.start()  # mid-drag: try again once it ends
            return
        viewport = self._tree.viewport().width()
        if viewport <= 0:
            return
        others = sum(
            self._tree.columnWidth(c)
            for c in range(len(_TREE_COLUMNS))
            if c != 3
        )
        cap = self._user_col_widths.get(3, dict(_TREE_COLUMN_WIDTHS)[3])
        target = min(max(viewport - others, 48), cap)
        self._fitting_columns = True
        try:
            self._tree.setColumnWidth(3, target)
        finally:
            self._fitting_columns = False

    def _update_action_states(self) -> None:
        """Push each mod's action-button state into its tree row for the delegate."""
        busy = self._worker is not None
        for name, item in self._mod_items.items():
            state = self._action_state(name, busy)
            item.setData(0, _ACTION_ROLE, state)
            # Combined tooltip on the Actions cell, shown by Qt's native
            # item-tooltip machinery (per-button QToolTip calls flickered).
            tips = state.get("tips") or ("", "")
            tip = f"Install / Remove / Revert: {tips[0]}"
            if tips[1]:
                tip += f"\nArrow menu: {tips[1]}"
            item.setToolTip(5, tip)
        self._tree.viewport().update()

    def _action_state(self, name: str, busy: bool) -> dict:
        """Per-mod action labels, enabled flags and tooltips for the Actions column."""
        if name == self._injecting_mod:
            verb = "Reverting" if name in self._inject_state else "Injecting"
            label = f"{verb}…"
            if self._inject_progress is not None:
                label += f" {self._inject_progress}%"
            return {"busy": label, "tips": ("", "")}
        if name == self._installing_mod:
            return {"busy": "Installing…", "tips": ("", "")}
        injected = name in self._inject_state
        installed = self._is_installed(name)
        allowed = self._inject_allowed(name)
        busy_tip = "Blocked while another task is running"
        if injected:
            # Injection owns this mod: the button itself reverts; no menu.
            primary = ("Revert", not busy)
            primary_tip = (
                "Restores this mod's pre-injection bytes from the managed backups"
            )
            menu, menu_tip = ("", False), ""
        elif installed:
            # Loose install owns this mod: remove it; no menu (mutually exclusive).
            primary = ("Remove", not busy)
            primary_tip = "Deletes this mod's folder from GAMEDATA\\MODS"
            menu, menu_tip = ("", False), ""
        else:
            primary = ("Install", not busy and allowed)
            if busy:
                primary_tip = busy_tip
            elif not allowed:
                primary_tip = "Blocked: verification has extra/error files"
            else:
                primary_tip = (
                    "Copies this mod's files into GAMEDATA\\MODS "
                    "(the game's loose-mod loader)"
                )
            menu = ("Pak inject", not busy and allowed)
            if busy:
                menu_tip = busy_tip
            elif not allowed:
                menu_tip = "Blocked: verification has extra/error files"
            else:
                menu_tip = (
                    "Bakes this mod's files into the vanilla paks "
                    "(requires verification without blocking issues)"
                )
        return {
            "primary": primary,
            "menu": menu,
            "tips": (primary_tip, menu_tip),
        }

    def _inject_allowed(self, mod_name: str) -> bool:
        """Red mods (extra/error files) may not be injected for now."""
        if self._verifications is None or self._scan is None:
            return False
        mod = next((m for m in self._scan["mods"] if m.name == mod_name), None)
        if mod is None or not mod.game_files:
            return False
        statuses = [
            v.status for (n, _e), v in self._verifications.items() if n == mod_name
        ]
        if not statuses:
            return False
        worst = min(statuses, key=lambda s: _FIELDS_WORST_FIRST.index(s))
        return worst not in (FV_OUTDATED, FV_ERROR)

    # --- inject / revert --------------------------------------------------------

    def _on_row_action(self, mod_name: str, which: str, index) -> None:
        """Delegate-painted Actions column clicked (main button, or arrow menu)."""
        if which == "primary":
            if mod_name in self._inject_state:
                self._on_inject_button(mod_name)  # button reads "Revert"
            else:
                self._on_install_button(mod_name)
            return
        if time.monotonic() < self._menu_close_gate:
            return  # this click just closed the menu - toggle, don't reopen
        label, enabled = self._action_state(mod_name, self._worker is not None)["menu"]
        if not label or not enabled:
            return  # no menu for installed/injected mods or blocked states
        menu = QMenu(self)
        menu.setWindowFlags(
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
        )
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        menu.setStyleSheet(
            f"QMenu {{ background: {theme.BG_PANEL}; border: 1px solid {theme.BORDER};"
            "  padding: 2px 0; border-radius: 0; }"
            "QMenu::item { background: transparent; color: #e8e6ee;"
            "  padding: 5px 12px 5px 10px; border-radius: 0; }"
            "QMenu::item:selected { background: #242030; color: #ffffff; }"
        )
        action = menu.addAction(label)
        action.triggered.connect(lambda checked=False, n=mod_name: self._on_inject_button(n))
        # Drop straight down from the button, exactly the button's width - inline.
        rect = self._tree.visualRect(index)
        width = self._tree.columnWidth(5) - 10  # cell minus the delegate's margins
        menu.setFixedWidth(max(width, 90))
        origin = self._tree.viewport().mapToGlobal(
            QPoint(rect.left() + 5, rect.bottom() + 1)
        )
        menu.exec(origin)
        # The click that dismissed the popup still reaches the delegate's release
        # handler - gate the next arrow click so it toggles instead of reopening.
        self._menu_close_gate = time.monotonic() + 0.35

    def _nms_running(self) -> bool:
        """True if No Man's Sky is running (pak swaps fail while it holds the files)."""
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq NMS.exe", "/NH"],
                capture_output=True, text=True, timeout=10, check=False,
                creationflags=repo._SUBPROCESS_FLAGS,
            ).stdout
        except Exception:  # noqa: BLE001 - detection is best-effort
            return False
        return "nms.exe" in out.lower()

    def _pre_flight(self) -> bool:
        """Guard before pak-mutating actions: warn if the game holds the paks."""
        if self._nms_running():
            answer = QMessageBox.question(
                self, "No Man's Sky is running",
                "The game appears to be running - pak swaps will fail with "
                "access-denied while it holds the pak files.\n\n"
                "Close the game first. Proceed anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return False
        return True

    def _on_inject_button(self, mod_name: str) -> None:
        if self._worker is not None:
            return
        if mod_name not in self._inject_state:
            if self._is_installed(mod_name):
                self.append_log(
                    f"Cannot inject {mod_name}: it is installed in GAMEDATA\\MODS - "
                    "remove that install first (double-application)",
                    color=COLOR_ERROR,
                )
                return
            if not self._inject_allowed(mod_name):
                self.append_log(
                    f"Cannot inject {mod_name}: fix the extra/error files first "
                    "(or update the mod for the current game version)",
                    color=COLOR_ERROR,
                )
                return
            if not self._pre_flight():
                return
            mod = next((m for m in self._scan["mods"] if m.name == mod_name), None)
            new_hits = (
                [h for h in mod.hits if h.pak is None and not h.skipped] if mod else []
            )
            if new_hits and not self._warn_new_files(mod_name, new_hits):
                return
            partners = self._injected_collision_partners(mod_name)
            if partners:
                # Merged group injection with the already-injected mods.
                self._start_merge_preview([mod_name] + partners)
                return
        self._injecting_mod = mod_name
        self._inject_progress = None
        self._refresh_actions()
        if mod_name in self._inject_state:
            self._start_task(
                revert_mod_worker, mod_name, self._scan, self._index,
                self._current_pcbanks(), on_done=self._on_inject_done,
            )
        else:
            self._start_task(
                inject_mod_worker, mod_name, self._scan, self._index,
                self._current_pcbanks(), on_done=self._on_inject_done,
            )

    def _warn_new_files(self, mod_name: str, new_hits: list) -> bool:
        """Pak injection cannot add files; warn when a mod ships ones no pak has."""
        listing = "\n".join(f"   {h.rel}" for h in new_hits[:6])
        more = f"\n   … +{len(new_hits) - 6} more" if len(new_hits) > 6 else ""
        answer = QMessageBox.question(
            self, "Mod contains new files",
            f"{mod_name} contains {len(new_hits)} file(s) that don't exist in any "
            f"vanilla pak:\n\n{listing}{more}\n\n"
            "Pak injection cannot add new files - the mod may end up referencing "
            "missing assets (this is what crashed the game with Diablos Black Hole).\n"
            "Loose Install places new files correctly.\n\n"
            "Continue with pak injection anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _injected_collision_partners(self, mod_name: str) -> list[str]:
        """Injected mods that share pak paths with the given mod."""
        collisions = self._scan["collisions"] if self._scan else {}
        partners = set()
        for stored, owners in collisions.items():
            if mod_name in owners:
                partners.update(o for o in owners if o in self._inject_state)
        return sorted(partners)

    def _start_merge_preview(self, names: list[str]) -> None:
        self._start_task(
            merge_preview_worker, names, self._scan, self._index,
            self._current_pcbanks(), on_done=self._on_merge_preview,
        )

    def _on_merge_preview(self, preview: dict) -> None:
        has_conflicts = any(
            f["conflicts"] for f in preview["files"].values()
        )
        injected_names = list(self._inject_state)
        if has_conflicts and _settings().value("merge_first_wins", False) in (True, "true"):
            dlg = None  # policy: first mod wins without asking
        else:
            dlg = _MergeDialog(preview, injected_names, self)
            dlg.exec()
            if not dlg.accepted_inject:
                self.append_log("Merged injection cancelled")
                return
        self._start_task(
            inject_group_worker, preview["mod_names"], self._scan, self._index,
            self._current_pcbanks(),
            dlg.resolutions if dlg else None,
            on_done=self._on_inject_done,
        )

    def _eligible_mods(self) -> list[str]:
        """Mods that pass the red gate and are neither injected nor installed."""
        if self._scan is None or self._verifications is None:
            return []
        out = []
        for m in self._scan["mods"]:
            if m.name in self._inject_state or self._is_installed(m.name):
                continue
            if self._inject_allowed(m.name):
                out.append(m.name)
        return out

    def _on_inject_all(self) -> None:
        if self._worker is not None:
            return
        eligible = self._eligible_mods()
        if not eligible:
            self.append_log("No injectable mods (all injected, installed, or blocked)")
            return
        if not self._pre_flight():
            return
        with_new = []
        for name in eligible:
            mod = next((m for m in self._scan["mods"] if m.name == name), None)
            n = sum(1 for h in (mod.game_files if mod else []) if h.pak is None)
            if n:
                with_new.append(f"{name} ({n} new file(s))")
        if with_new and not self._warn_new_files_mods(with_new):
            self.append_log("Inject all cancelled")
            return
        self._start_task(
            merge_preview_worker, eligible, self._scan, self._index,
            self._current_pcbanks(),
            on_done=lambda result: self._on_inject_all_preview(eligible, result),
        )

    def _warn_new_files_mods(self, listing: list[str]) -> bool:
        """Inject-all gate: confirm when eligible mods ship files no vanilla pak has."""
        shown = "\n".join(f"   {line}" for line in listing[:8])
        more = f"\n   … +{len(listing) - 8} more" if len(listing) > 8 else ""
        answer = QMessageBox.question(
            self, "Mods contain new files",
            f"{len(listing)} mod(s) contain file(s) that don't exist in any vanilla pak:\n\n"
            f"{shown}{more}\n\n"
            "Pak injection cannot add new files - those mods may end up referencing "
            "missing assets (this is what crashed the game with Diablos Black Hole).\n"
            "Loose Install places new files correctly.\n\n"
            "Inject them anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _on_inject_all_preview(self, eligible: list[str], preview: dict) -> None:
        has_conflicts = any(
            f["conflicts"] for f in preview["files"].values()
        )
        if has_conflicts and _settings().value("merge_first_wins", False) in (True, "true"):
            dlg = None
        else:
            dlg = _MergeDialog(preview, list(self._inject_state), self)
            dlg.exec()
            if not dlg.accepted_inject:
                self.append_log("Inject all cancelled")
                return
        self._start_task(
            inject_all_worker, eligible, self._scan, self._index,
            self._current_pcbanks(),
            dlg.resolutions if dlg else None,
            on_done=self._on_inject_done,
        )

    def _on_inject_done(self, result: dict) -> None:
        self._injecting_mod = None
        self._inject_progress = None
        self._inject_state = inject_mods.load_state()
        self._fill_tree()  # rebuilds the buttons in their new state

    def _on_install_button(self, mod_name: str) -> None:
        if self._worker is not None:
            return
        installed = self._is_installed(mod_name)
        if not installed:
            if mod_name in self._inject_state:
                self.append_log(
                    f"Cannot install {mod_name}: it is injected into the paks - "
                    "revert that first (double-application)",
                    color=COLOR_ERROR,
                )
                return
            if not self._inject_allowed(mod_name):
                self.append_log(
                    f"Cannot install {mod_name}: fix the extra/error files first "
                    "(or update the mod for the current game version)",
                    color=COLOR_ERROR,
                )
                return
        self._installing_mod = mod_name
        self._refresh_actions()
        if installed:
            self._start_task(
                uninstall_mod_worker, mod_name, self._scan, self._index,
                self._current_pcbanks(), on_done=self._on_install_done,
            )
        else:
            mod = next((m for m in self._scan["mods"] if m.name == mod_name), None)
            conflicts = install_mods.detect_raw_conflicts(
                self._scan, pending_mod=mod
            )
            unresolved = [c for c in conflicts if not c["pick"]]
            if unresolved and not self._resolve_raw_conflicts(unresolved):
                self._installing_mod = None
                self._refresh_actions()
                self.append_log("Install cancelled (raw file conflicts)")
                return
            self._start_task(
                install_mod_worker, mod_name, self._scan, self._index,
                self._current_pcbanks(), on_done=self._on_install_done,
            )

    def _resolve_raw_conflicts(self, conflicts: list) -> bool:
        """Pick a winner per raw-file conflict; picks persist. True on OK."""
        dlg = _RawConflictsDialog(conflicts, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False
        picks = dlg.picks()
        if picks:
            install_mods.set_raw_picks(picks)
            self.append_log(
                f"Raw conflict picks saved for {len(picks)} file(s)"
            )
        return True

    def _on_install_done(self, result: dict) -> None:
        self._installing_mod = None
        self._fill_tree()  # re-reads the loose-mod folder state from disk

    def _on_remove_loose(self) -> None:
        """Wipe the managed loose-install folder (nmspi-managed) and its manifest."""
        if self._worker is not None:
            return
        n = len(install_mods.installed_names(self._pcbanks)) if self._pcbanks else 0
        if n == 0:
            self.append_log("No loose installs to remove")
            return
        answer = QMessageBox.question(
            self, "Remove loose installs",
            f"Remove all {n} loose-installed mod(s)?\n\n"
            f"Wipes GAMEDATA\\MODS\\{install_mods.MANAGED_FOLDER} and its manifest. "
            "The mod archives are not modified.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_task(
            remove_loose_worker, self._scan, self._index,
            self._current_pcbanks(), on_done=self._on_install_done,
        )

    def _on_restore_vanilla(self) -> None:
        if self._worker is not None:
            return
        if not self._inject_state:
            self.append_log("Nothing is injected - the paks are already vanilla")
            return
        n_mods = len(self._inject_state)
        n_files = sum(len(s.get("files", [])) for s in self._inject_state.values())
        n_loose = len(self._installed_mods)
        text = (
            f"Revert {n_mods} injected mod(s) ({n_files} baked file(s)) back to "
            f"the vanilla pak content?"
            "\n\nNote: paks will be content-vanilla but byte-different from the "
            "shipped files (re-compressed), so the game may still show its "
            "modification warning. Use Repair for fully pristine paks."
        )
        if n_loose:
            text += (
                f"\n\n{n_loose} loose-installed mod(s) live in GAMEDATA\\MODS\\"
                f"{install_mods.MANAGED_FOLDER} and are not touched by this action "
                "(use Remove loose installs for those)."
            )
        if not self._pre_flight():
            return
        answer = QMessageBox.question(
            self, "Restore vanilla", text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_task(
            revert_all_worker, self._scan, self._index,
            self._current_pcbanks(), on_done=self._on_restore_done,
        )

    def _on_restore_done(self, result: dict) -> None:
        self._inject_state = inject_mods.load_state()
        self._fill_tree()  # refreshes button states (nothing injected now)

    def _on_audit_action(self) -> None:
        if self._worker is not None:
            return
        if not self._inject_state:
            self.append_log("Nothing is injected - nothing to audit")
            return
        if not self._log_view.isVisible():
            self._log_view.setVisible(True)  # findings must never be invisible
        self._start_task(
            audit_worker, self._current_pcbanks(), on_done=self._on_audit_done,
        )

    def _on_audit_done(self, result: dict) -> None:
        self._audit_result = result
        for f in result["findings"]:
            if f["severity"] == "risk":
                color, tag = COLOR_ERROR, "RISK"
            elif f["severity"] == "warn":
                color, tag = theme.COLOR_MERGE, "WARN"
            elif f["severity"] == "info":
                color, tag = COLOR_DIM, "INFO"
            else:
                color, tag = None, None
            boot = " [boot-critical]" if audit_injected._boot_critical(f["file"]) else ""
            line = f"{f['file']}: {f['detail']}{boot}"
            if f["severity"] == "ok":
                continue  # summary counts carry the good news; keep the log readable
            self.append_log(f"[{tag}] {f['mod']} :: {line}", color=color)
        self.append_log(result["summary"], color=COLOR_DIM)
        risks = [f for f in result["findings"] if f["severity"] == "risk"]
        if risks:
            self.append_log(
                "Crash suspects: the RISK lines above - revert those mods first "
                "and boot to confirm (byte-exact revert, no data loss)",
                color=COLOR_ERROR,
            )

    # --- console ---------------------------------------------------------------

    def append_log(self, message: str, color: QColor | None = None) -> None:
        from datetime import datetime

        stamp = datetime.now().strftime("%H:%M:%S")
        self._log_view.appendPlainText(f"[{stamp}] {message}")
        try:
            print(f"[{stamp}] {message}", flush=True)
        except OSError:
            pass
        # Surface re-chunk progress on the grayed-out inject/revert button
        # (the console may not even be open).
        if self._injecting_mod is not None:
            m = _RECHUNK_PCT.search(message)
            if m and int(m.group(1)) != (self._inject_progress or 0):
                self._inject_progress = int(m.group(1))
                self._update_action_states()

    # --- frameless edge resize (ported from ZZZ Mod Housekeeper) ---------------

    def eventFilter(self, obj, event) -> bool:
        """Track the mouse for manual edge resizing, mirror the hover cursor,
        and refit the tree columns when their viewport changes size."""
        if obj is self._tree.viewport() and event.type() == QEvent.Type.Resize:
            self._fit_columns()
            return False
        if not isinstance(event, QMouseEvent):
            return False
        pos = self.mapFromGlobal(event.globalPosition().toPoint())
        if event.type() == QEvent.Type.MouseButtonPress:
            if (
                event.button() == Qt.MouseButton.LeftButton
                and not self.isMaximized()
            ):
                edges = self._resize_edges(pos)
                if edges is not None:
                    self._resize_drag_edges = edges
                    self._resize_press_global = event.globalPosition().toPoint()
                    self._resize_geometry = self.geometry()
                    self._restore_edge_cursor()
                    self.grabMouse(self._resize_cursor(pos))
                    return True
            return False
        if event.type() == QEvent.Type.MouseMove:
            if (
                self._resize_drag_edges is not None
                and self._resize_press_global is not None
                and self._resize_geometry is not None
            ):
                self._apply_resize_drag(event.globalPosition().toPoint())
                return True
            if self.isMaximized():
                self._restore_edge_cursor()
            else:
                self._update_edge_cursor(self._resize_cursor(pos))
            return False
        if (
            event.type() == QEvent.Type.MouseButtonRelease
            and self._resize_drag_edges is not None
        ):
            self._finish_resize_drag()
            return True
        return False

    def _apply_resize_drag(self, global_pos: QPoint) -> None:
        drag_edges = self._resize_drag_edges
        press_global = self._resize_press_global
        base = self._resize_geometry
        if drag_edges is None or press_global is None or base is None:
            return
        delta = global_pos - press_global
        min_width = self.minimumWidth()
        min_height = self.minimumHeight()
        x = base.x()
        y = base.y()
        width = base.width()
        height = base.height()
        if drag_edges & Qt.Edge.LeftEdge:
            x = min(base.x() + delta.x(), base.right() - min_width + 1)
            width = base.right() - x + 1
        if drag_edges & Qt.Edge.TopEdge:
            y = min(base.y() + delta.y(), base.bottom() - min_height + 1)
            height = base.bottom() - y + 1
        if drag_edges & Qt.Edge.RightEdge:
            width = max(base.width() + delta.x(), min_width)
        if drag_edges & Qt.Edge.BottomEdge:
            height = max(base.height() + delta.y(), min_height)
        self.setGeometry(x, y, max(width, min_width), max(height, min_height))

    def _finish_resize_drag(self) -> None:
        self._restore_edge_cursor()
        if self.mouseGrabber() is self:
            self.releaseMouse()
        self._resize_drag_edges = None
        self._resize_press_global = None
        self._resize_geometry = None

    def _resize_edges(self, pos: QPoint) -> Qt.Edge | None:
        rect = self.rect()
        left = pos.x() <= rect.left() + _RESIZE_MARGIN
        right = pos.x() >= rect.right() - _RESIZE_MARGIN
        top = pos.y() <= rect.top() + _RESIZE_MARGIN
        bottom = pos.y() >= rect.bottom() - _RESIZE_MARGIN
        if not (left or right or top or bottom):
            return None
        edges = Qt.Edge(0)
        if left:
            edges |= Qt.Edge.LeftEdge
        if right:
            edges |= Qt.Edge.RightEdge
        if top:
            edges |= Qt.Edge.TopEdge
        if bottom:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _resize_cursor(self, pos: QPoint) -> Qt.CursorShape:
        rect = self.rect()
        left = pos.x() <= rect.left() + _RESIZE_MARGIN
        right = pos.x() >= rect.right() - _RESIZE_MARGIN
        top = pos.y() <= rect.top() + _RESIZE_MARGIN
        bottom = pos.y() >= rect.bottom() - _RESIZE_MARGIN
        if (left and top) or (right and bottom):
            return Qt.CursorShape.SizeFDiagCursor
        if (left and bottom) or (right and top):
            return Qt.CursorShape.SizeBDiagCursor
        if left or right:
            return Qt.CursorShape.SizeHorCursor
        if top or bottom:
            return Qt.CursorShape.SizeVerCursor
        return Qt.CursorShape.ArrowCursor

    def _update_edge_cursor(self, shape: Qt.CursorShape) -> None:
        """Show the OS resize cursor while hovering a window edge."""
        if shape is Qt.CursorShape.ArrowCursor:
            self._restore_edge_cursor()
            return
        if self._edge_cursor is shape:
            return
        self._restore_edge_cursor()
        QGuiApplication.setOverrideCursor(QCursor(shape))
        self._edge_cursor = shape

    def _restore_edge_cursor(self) -> None:
        """Drop the edge-resize cursor override if one is active."""
        if self._edge_cursor is None:
            return
        QGuiApplication.restoreOverrideCursor()
        self._edge_cursor = None

    # --- persistence -----------------------------------------------------------

    # --- drag & drop ------------------------------------------------------------

    def _drop_paths(self, mime) -> list[Path]:
        """Local files/folders from a drag, filtered to mod-shaped entries."""
        out: list[Path] = []
        if mime is None or not mime.hasUrls():
            return out
        for url in mime.urls():
            p = Path(url.toLocalFile()) if url.isLocalFile() else None
            if p is None or not p.exists():
                continue
            if (p.is_file() and archivelib.is_archive(p)) or p.is_dir():
                out.append(p)
        return out

    def _set_drop_active(self, active: bool) -> None:
        """Amber overlay while a drag hovers anywhere over the window."""
        if active:
            self._drop_overlay.setGeometry(self.rect())
            self._drop_overlay.raise_()
            self._drop_overlay.show()
        else:
            self._drop_overlay.hide()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._drop_paths(event.mimeData()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self._set_drop_active(True)
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if self._drop_paths(event.mimeData()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._set_drop_active(False)
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        self._set_drop_active(False)
        paths = self._drop_paths(event.mimeData())
        if not paths:
            event.ignore()
            return
        event.acceptProposedAction()
        self._import_dropped(paths)

    def _import_dropped(self, paths: list[Path]) -> None:
        """Copy dropped archives/folders into the mods folder, then rescan."""
        mods_dir = Path(self._mods_edit.text().strip())
        if not mods_dir.is_dir():
            self.append_log(
                f"Cannot copy drops: mods folder does not exist ({mods_dir})",
                color=COLOR_ERROR,
            )
            return
        copied = 0
        for src in paths:
            target = mods_dir / src.name
            if target.exists():
                answer = QMessageBox.question(
                    self,
                    "Replace mod?",
                    f"{src.name} already exists in the mods folder.\n"
                    "Replace it with the dropped version?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    self.append_log(f"Skipped {src.name} (kept existing)")
                    continue
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            try:
                if src.is_dir():
                    shutil.copytree(src, target)
                else:
                    shutil.copyfile(src, target)
            except OSError as exc:
                self.append_log(
                    f"Could not copy {src.name}: {exc}", color=COLOR_ERROR
                )
                continue
            copied += 1
            self.append_log(f"Copied {src.name} into the mods folder")
        if not copied:
            return
        if self._worker is None:
            self._scan_mods()
        else:
            # A task is running: queue one rescan when it finishes.
            self._rescan_pending = True
            self.append_log("Rescan queued until the current task finishes")

    def _maybe_rescan_for_drop(self) -> None:
        """Consume a queued drop-rescan once the task chain is idle."""
        if self._rescan_pending and self._worker is None:
            self._rescan_pending = False
            self._scan_mods()

    def closeEvent(self, event) -> None:
        for worker in list(self._active_workers):
            worker.wait(5000)
        self._restore_edge_cursor()
        self._settings.setValue("window_geometry", self.saveGeometry().data().hex())
        self._settings.setValue(
            "window_maximized", self.isMaximized()
        )
        self._save_expanded_state()
        for column in range(len(_TREE_COLUMNS)):
            # Persist the width the user chose, not a flexed value.
            width = self._user_col_widths.get(column) or self._tree.columnWidth(column)
            self._settings.setValue(f"col_width_{column}", width)
        self._settings.sync()
        super().closeEvent(event)

    def _save_expanded_state(self) -> None:
        """Remember which mods were expanded/collapsed."""
        expanded = [
            self._tree.topLevelItem(i).text(0)
            for i in range(self._tree.topLevelItemCount())
            if self._tree.topLevelItem(i).isExpanded()
        ]
        self._settings.setValue("expanded_mods", json.dumps(expanded))

    def _on_expand_changed(self, _item) -> None:
        """Debounced save on every expand/collapse, so even an abrupt process
        kill (IDE stop button, crash) loses at most the last moment."""
        self._expand_save_timer.start()


# --- module-level Qt shorthands used above ---------------------------------------

_STATUS_LABEL = {
    ST_CLEAN: "Clean",
    ST_MERGE: "Merge",
    ST_CONFLICT: "Conflict",
    ST_UNMATCHED: "New/unmatched",
}


def _open_in_explorer(path: str) -> None:
    """Open a mod folder in Explorer; for zips, select the file in its folder."""
    import os

    if Path(path).is_dir():
        os.startfile(path)
        return
    # Select the file via the Shell API: command-line forms ('explorer /select,…')
    # break on paths containing spaces unless quoted exactly right.
    import ctypes

    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    ole32.CoInitialize(None)
    try:
        pidl = ctypes.c_void_p()
        if shell32.SHParseDisplayName(
            ctypes.c_wchar_p(path), None, ctypes.byref(pidl), 0, None
        ) == 0:
            shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
            ole32.CoTaskMemFree(pidl)
            return
    finally:
        ole32.CoUninitialize()
    # Fallback: quoted single-string command line.
    import subprocess

    subprocess.Popen(f'explorer /select,"{path}"')


def _wrap_tooltip(text: str, width: int = 70) -> str:
    """Word-wrap text to ``width`` columns, preserving existing breaks."""
    wrapped: list[str] = []
    for paragraph in text.split("\n"):
        if not paragraph:
            wrapped.append("")
            continue
        line = ""
        for word in paragraph.split(" "):
            if line and len(line) + 1 + len(word) > width:
                wrapped.append(line)
                line = word
            elif line:
                line += " " + word
            else:
                line = word
        wrapped.append(line)
    return "\n".join(wrapped)



