from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from PySide6.QtCore import QEvent, QObject, QPointF, Qt, QTimer
from PySide6.QtGui import QInputMethodEvent, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPlainTextEdit, QTextEdit, QWidget


Selection = tuple[int, str]
TextWidget = QLineEdit | QTextEdit | QPlainTextEdit | QLabel
TextEdit = QTextEdit | QPlainTextEdit

_NAVIGATION_KEYS = {
    Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down,
    Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
}
_MODIFIER_KEYS = {Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Meta}
_MOUSE_EVENTS = {
    QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
    QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease,
}
_KEY_EVENTS = {QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride}
_TRACKED_EVENTS = _MOUSE_EVENTS | _KEY_EVENTS | {QEvent.Type.InputMethod, QEvent.Type.FocusOut}


def is_selection_shortcut(key: int, modifiers: Qt.KeyboardModifier) -> bool:
    return (
        key in _NAVIGATION_KEYS
        and bool(modifiers & Qt.KeyboardModifier.ShiftModifier)
        and not modifiers & (Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier)
    )


class SelectionCopyPolicy:
    """Decide whether to write a completed selection without accessing Qt widgets."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._last_write: tuple[str, float] | None = None

    def copy_if_selected(
        self,
        before: Selection | None,
        after: Selection,
        *,
        composing: bool,
        write_text: Callable[[str], None],
    ) -> None:
        # None means no deliberate selection gesture was observed.
        if not self.enabled or composing or before is None or before == after:
            return
        text = after[1]
        if not text.strip():
            return
        now = monotonic()
        if self._last_write is not None:
            last_text, last_time = self._last_write
            if text == last_text and now - last_time < 0.75:
                return
        try:
            write_text(text)
        except Exception:
            return
        self._last_write = (text, now)


def _selection_widget(watched: QWidget) -> TextWidget | None:
    if isinstance(watched, (QLineEdit, QTextEdit, QPlainTextEdit)):
        return watched
    if isinstance(watched, QLabel) and watched.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse:
        return watched
    parent = watched.parentWidget()
    if isinstance(parent, TextEdit) and watched is parent.viewport():
        return parent
    return None


def _read_selection(widget: TextWidget) -> Selection:
    if isinstance(widget, QLineEdit):
        return widget.selectionStart(), widget.selectedText()
    if isinstance(widget, QLabel):
        start, text = widget.selectionStart(), widget.selectedText()
    else:
        cursor = widget.textCursor()
        start, text = cursor.selectionStart(), cursor.selectedText()
    return start, text.replace("\u2029", "\n").replace("\u2028", "\n")


@dataclass
class _MouseSelection:
    widget: TextWidget
    press_position: QPointF
    before: Selection | None = None


class SelectionAutoCopy(QObject):
    def __init__(self, app: QApplication, *, enabled: bool) -> None:
        super().__init__(app)
        self._policy = SelectionCopyPolicy(enabled)
        self._composing: TextWidget | None = None
        self._mouse: _MouseSelection | None = None
        self._keys: dict[int, tuple[TextWidget, Selection]] = {}
        self._pending: tuple[TextWidget, Selection] | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._copy_pending)

    def set_enabled(self, enabled: bool) -> None:
        self._policy.enabled = enabled
        self._mouse = None
        self._keys.clear()
        self._pending = None

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()
        # The native window receives input before forwarding it to a widget.
        if kind not in _TRACKED_EVENTS or not isinstance(watched, QWidget):
            return False

        widget = _selection_widget(watched)
        if kind == QEvent.Type.FocusOut:
            if widget is not None:
                if self._composing is widget:
                    self._composing = None
                self._keys.clear()
                if self._mouse is not None and self._mouse.widget is widget:
                    self._mouse = None
                if self._pending is not None and self._pending[0] is widget:
                    self._pending = None
        elif isinstance(event, QInputMethodEvent) and widget is not None:
            # InputMethodQuery is a query and does not report preedit state.
            self._composing = widget if event.preeditString() else None
            self._mouse = None
            self._keys.clear()
            self._pending = None
        elif self._policy.enabled:
            if isinstance(event, QMouseEvent):
                self._handle_mouse(widget, event)
            elif isinstance(event, QKeyEvent):
                self._handle_key(widget, event)
        return False

    def _handle_mouse(self, widget: TextWidget | None, event: QMouseEvent) -> None:
        kind = event.type()
        left_button = Qt.MouseButton.LeftButton
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            self._pending = None
            self._keys.clear()
            self._mouse = None
            if widget is not None and widget is not self._composing and event.button() == left_button:
                before = _read_selection(widget) if kind == QEvent.Type.MouseButtonDblClick else None
                self._mouse = _MouseSelection(widget, event.globalPosition(), before)

        mouse = self._mouse
        if mouse is None:
            return
        if kind == QEvent.Type.MouseMove and widget is mouse.widget:
            if mouse.before is None and event.buttons() & left_button and event.globalPosition() != mouse.press_position:
                # Read after the press has been handled so focus-driven selection is the baseline.
                mouse.before = _read_selection(mouse.widget)
        elif kind == QEvent.Type.MouseButtonRelease and event.button() == left_button:
            self._mouse = None
            if widget is mouse.widget and mouse.before is not None:
                self._queue_copy(mouse.widget, mouse.before)

    def _handle_key(self, widget: TextWidget | None, event: QKeyEvent) -> None:
        key = event.key()
        if key in _MODIFIER_KEYS:
            return
        navigation = is_selection_shortcut(key, event.modifiers())
        if event.type() != QEvent.Type.KeyRelease:
            self._pending = None
            if not navigation:
                self._keys.clear()
                self._mouse = None
            elif event.type() == QEvent.Type.KeyPress and widget is not None and widget is not self._composing:
                if not event.isAutoRepeat():
                    self._keys[key] = (widget, _read_selection(widget))
        elif not event.isAutoRepeat():
            started = self._keys.pop(key, None)
            if navigation and widget is not None and started is not None and started[0] is widget:
                self._queue_copy(widget, started[1])

    def _queue_copy(self, widget: TextWidget, before: Selection) -> None:
        # The widget handles the release before we read its final selection.
        self._pending = (widget, before)
        self._timer.start(0)

    def _copy_pending(self) -> None:
        pending, self._pending = self._pending, None
        if pending is None:
            return
        widget, before = pending
        try:
            after = _read_selection(widget)
        except RuntimeError:
            return  # The widget can be destroyed before the timer runs.
        self._policy.copy_if_selected(
            before, after,
            composing=widget is self._composing,
            write_text=lambda text: QApplication.clipboard().setText(text),
        )
