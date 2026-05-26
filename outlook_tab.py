"""
Outlook integration UI tab.

A self-contained QWidget you drop into the main QTabWidget. Shows the user
exactly what the meeting-aware autosave is going to do — current meeting,
upcoming agenda, where the file will be written, what cleanup happens at
boundaries — and exposes a bunch of one-click power features:

  * Now / Up Next / Today's agenda (from Outlook COM)
  * Live "what gets saved & where" preview for the *current* session
  * "Force rotate now" (advance to next agenda item without waiting)
  * "Pin this meeting" — lock the session to one Outlook entry even if your
    foreground call switches (useful for back-to-back meetings on the same
    bridge).
  * "Skip this meeting" — don't auto-rotate into the *next* meeting, stay
    ad-hoc until manually changed.
  * Open the linked file in File Explorer, copy Teams join link, open the
    Outlook item itself.
  * Cleanup queue & retention controls (autosave cadence, cache TTL,
    transcript retention days).
  * Live status of the poller (last poll, next poll, last error).

The widget is intentionally read-only against Outlook (no writes). All side
effects route through `SessionManager` and a small `OutlookHooks` adapter
so the tab doesn't reach into MainWindow internals.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, List, Optional

from PyQt6 import QtCore, QtGui, QtWidgets

try:
    import outlook_calendar
    from outlook_calendar import MeetingInfo
    OUTLOOK_AVAILABLE = True
except Exception:
    outlook_calendar = None  # type: ignore
    MeetingInfo = None       # type: ignore
    OUTLOOK_AVAILABLE = False


# ----------------------------------------------------------------- helpers
TEAMS_LINK_RE = re.compile(
    r"https://teams\.microsoft\.com/l/meetup-join/[^\s\"'<>]+", re.IGNORECASE
)
ZOOM_LINK_RE = re.compile(
    r"https://[a-zA-Z0-9.-]*zoom\.us/[^\s\"'<>]+", re.IGNORECASE
)
WEBEX_LINK_RE = re.compile(
    r"https://[a-zA-Z0-9.-]*webex\.com/[^\s\"'<>]+", re.IGNORECASE
)


def _extract_join_link(body: str) -> Optional[str]:
    if not body:
        return None
    for rx in (TEAMS_LINK_RE, ZOOM_LINK_RE, WEBEX_LINK_RE):
        m = rx.search(body)
        if m:
            return m.group(0)
    return None


def _fmt_time(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def _fmt_relative(dt: datetime) -> str:
    delta = (dt - datetime.now()).total_seconds()
    if abs(delta) < 60:
        return "now"
    mins = int(delta / 60)
    if -2 <= mins <= 0:
        return "starting"
    if mins < 0:
        mins = -mins
        if mins < 60:
            return f"{mins} min ago"
        return f"{mins // 60}h {mins % 60}m ago"
    if mins < 60:
        return f"in {mins} min"
    return f"in {mins // 60}h {mins % 60}m"


# ----------------------------------------------------------------- adapter
@dataclass
class OutlookHooks:
    """Small façade so the tab doesn't poke MainWindow internals."""
    get_session: Callable[[], object]                        # -> active Session
    get_cfg: Callable[[], dict]                              # -> live config
    set_cfg_value: Callable[[str, object], None]             # persist single key
    save_now: Callable[[str], Optional[Path]]                # SessionManager.save_now
    rotate_to: Callable[[Optional["MeetingInfo"], str], None]
    get_transcripts_dir: Callable[[], Path]
    get_cache_dir: Callable[[], Path]
    set_status: Callable[[str], None]
    poller_force_now: Optional[Callable[[], None]] = None    # MeetingPollerWorker.force_now


# ----------------------------------------------------------------- worker
class _AgendaFetchWorker(QtCore.QThread):
    """Fetches today's agenda + current meeting off the GUI thread (COM is slow)."""
    fetched = QtCore.pyqtSignal(object, list, str)   # current, upcoming, error

    def __init__(self, hours_forward: int):
        super().__init__()
        self._hours = hours_forward

    def run(self):
        if not OUTLOOK_AVAILABLE:
            self.fetched.emit(None, [], "Outlook COM not available on this machine.")
            return
        try:
            cur = outlook_calendar.get_current_meeting(
                grace_before_minutes=2, grace_after_minutes=5)
            agenda = outlook_calendar.get_upcoming_meetings(
                hours_forward=self._hours, include_in_progress=True)
            self.fetched.emit(cur, agenda, "")
        except Exception as e:
            self.fetched.emit(None, [], str(e))


# ----------------------------------------------------------------- main widget
class OutlookTab(QtWidgets.QWidget):
    """Drop-in tab. Construct with an `OutlookHooks` adapter."""

    request_force_rotate = QtCore.pyqtSignal(object)   # MeetingInfo | None
    request_pin = QtCore.pyqtSignal(object)            # MeetingInfo
    request_unpin = QtCore.pyqtSignal()
    request_open_folder = QtCore.pyqtSignal()

    def __init__(self, hooks: OutlookHooks, parent=None):
        super().__init__(parent)
        self.hooks = hooks
        self._pinned_key: Optional[str] = None
        self._skipped_key: Optional[str] = None
        self._current: Optional[MeetingInfo] = None
        self._agenda: List[MeetingInfo] = []
        self._last_poll_at: Optional[datetime] = None
        self._last_error: str = ""
        self._build_ui()
        # Refresh every 60s; user can also click Refresh.
        self._refresh_timer = QtCore.QTimer(self)
        self._refresh_timer.timeout.connect(self.refresh_async)
        self._refresh_timer.start(60_000)
        # First fetch shortly after construction so UI shows real data fast.
        QtCore.QTimer.singleShot(800, self.refresh_async)
        # Live "preview" updater so file path / countdowns stay fresh.
        self._tick = QtCore.QTimer(self)
        self._tick.timeout.connect(self._update_dynamic_labels)
        self._tick.start(5_000)

    # --------------------------------------------------------------- UI
    def _build_ui(self):
        v = QtWidgets.QVBoxLayout(self)

        # Header banner
        banner = QtWidgets.QLabel(
            "<b>📅 Outlook integration</b> &nbsp;—&nbsp; "
            "transcripts auto-rotate per scheduled meeting. "
            "Pure read of your local Outlook calendar (no Graph/cloud)."
        )
        banner.setWordWrap(True)
        v.addWidget(banner)

        if not OUTLOOK_AVAILABLE:
            warn = QtWidgets.QLabel(
                "<span style='color:#e0a060'>⚠ Outlook COM not available — "
                "this tab is read-only and cannot rotate sessions.</span>"
            )
            warn.setWordWrap(True)
            v.addWidget(warn)

        # Splitter: top = current+agenda, bottom = preview+controls
        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        v.addWidget(split, 1)

        # ---------------- top: current + agenda ----------------
        top = QtWidgets.QWidget()
        tg = QtWidgets.QGridLayout(top)

        # NOW card
        self.now_card = QtWidgets.QGroupBox("Right now")
        nl = QtWidgets.QVBoxLayout(self.now_card)
        self.now_title = QtWidgets.QLabel("—")
        self.now_title.setStyleSheet("font-size: 14pt; font-weight: 600;")
        self.now_title.setWordWrap(True)
        self.now_when = QtWidgets.QLabel("")
        self.now_when.setObjectName("status")
        self.now_organizer = QtWidgets.QLabel("")
        self.now_location = QtWidgets.QLabel("")
        self.now_attendees = QtWidgets.QLabel("")
        self.now_attendees.setWordWrap(True)
        self.now_join_btn = QtWidgets.QPushButton("📞 Copy join link")
        self.now_join_btn.clicked.connect(self._copy_join_link)
        self.now_open_btn = QtWidgets.QPushButton("📨 Open in Outlook")
        self.now_open_btn.clicked.connect(self._open_in_outlook)
        self.now_pin_btn = QtWidgets.QPushButton("📌 Pin this session")
        self.now_pin_btn.setCheckable(True)
        self.now_pin_btn.toggled.connect(self._toggle_pin)
        self.now_skip_btn = QtWidgets.QPushButton("🚫 Skip auto-rotate")
        self.now_skip_btn.setCheckable(True)
        self.now_skip_btn.toggled.connect(self._toggle_skip)
        nl.addWidget(self.now_title)
        nl.addWidget(self.now_when)
        nl.addWidget(self.now_organizer)
        nl.addWidget(self.now_location)
        nl.addWidget(self.now_attendees)
        btns = QtWidgets.QHBoxLayout()
        btns.addWidget(self.now_join_btn)
        btns.addWidget(self.now_open_btn)
        btns.addWidget(self.now_pin_btn)
        btns.addWidget(self.now_skip_btn)
        nl.addLayout(btns)
        nl.addStretch(1)

        # Agenda list
        self.agenda_box = QtWidgets.QGroupBox("Today's agenda")
        ag = QtWidgets.QVBoxLayout(self.agenda_box)
        self.agenda_list = QtWidgets.QTreeWidget()
        self.agenda_list.setColumnCount(4)
        self.agenda_list.setHeaderLabels(["Start", "Subject", "Organizer", "Status"])
        self.agenda_list.setRootIsDecorated(False)
        self.agenda_list.setAlternatingRowColors(True)
        self.agenda_list.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.agenda_list.itemDoubleClicked.connect(self._on_agenda_double_click)
        self.agenda_list.setContextMenuPolicy(
            QtCore.Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.agenda_list.customContextMenuRequested.connect(self._agenda_menu)
        ag.addWidget(self.agenda_list, 1)

        ar = QtWidgets.QHBoxLayout()
        self.refresh_btn = QtWidgets.QPushButton("🔄 Refresh")
        self.refresh_btn.clicked.connect(self.refresh_async)
        self.force_rotate_btn = QtWidgets.QPushButton("⏭ Force rotate to selected")
        self.force_rotate_btn.clicked.connect(self._force_rotate_selected)
        self.poll_now_btn = QtWidgets.QPushButton("📡 Poll Outlook now")
        self.poll_now_btn.clicked.connect(self._poll_now)
        ar.addWidget(self.refresh_btn)
        ar.addWidget(self.force_rotate_btn)
        ar.addWidget(self.poll_now_btn)
        ar.addStretch(1)
        ag.addLayout(ar)

        tg.addWidget(self.now_card, 0, 0)
        tg.addWidget(self.agenda_box, 0, 1)
        tg.setColumnStretch(0, 1)
        tg.setColumnStretch(1, 2)
        split.addWidget(top)

        # ---------------- bottom: preview + controls ----------------
        bottom = QtWidgets.QWidget()
        bv = QtWidgets.QVBoxLayout(bottom)

        # Save preview
        prev = QtWidgets.QGroupBox("What will be saved & where")
        pl = QtWidgets.QFormLayout(prev)
        self.preview_session = QtWidgets.QLabel("—")
        self.preview_path = QtWidgets.QLabel("—")
        self.preview_path.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.preview_words = QtWidgets.QLabel("—")
        self.preview_next_save = QtWidgets.QLabel("—")
        self.preview_next_rotate = QtWidgets.QLabel("—")
        self.preview_cleanup = QtWidgets.QLabel(
            "On rotate: save → clear UI panes → reset LLM state → sweep cache (>7d)"
        )
        self.preview_cleanup.setWordWrap(True)
        pl.addRow("Active session:", self.preview_session)
        pl.addRow("Will write to:", self.preview_path)
        pl.addRow("Buffered words:", self.preview_words)
        pl.addRow("Next autosave:", self.preview_next_save)
        pl.addRow("Auto-rotate at:", self.preview_next_rotate)
        pl.addRow("Cleanup hooks:", self.preview_cleanup)

        prev_btns = QtWidgets.QHBoxLayout()
        self.save_now_btn = QtWidgets.QPushButton("💾 Save current session now")
        self.save_now_btn.clicked.connect(self._save_now)
        self.open_folder_btn = QtWidgets.QPushButton("📂 Open transcripts folder")
        self.open_folder_btn.clicked.connect(self._open_folder)
        self.purge_cache_btn = QtWidgets.QPushButton("🧹 Sweep cache now")
        self.purge_cache_btn.clicked.connect(self._sweep_cache)
        prev_btns.addWidget(self.save_now_btn)
        prev_btns.addWidget(self.open_folder_btn)
        prev_btns.addWidget(self.purge_cache_btn)
        prev_btns.addStretch(1)
        pl.addRow("", self._wrap(prev_btns))
        bv.addWidget(prev)

        # Settings
        settings = QtWidgets.QGroupBox("Behavior")
        sl = QtWidgets.QFormLayout(settings)
        cfg = self.hooks.get_cfg()

        self.cb_enable = QtWidgets.QCheckBox("Auto-rotate session on Outlook meeting change")
        self.cb_enable.setChecked(bool(cfg.get("outlook_poll_enabled", True)))
        self.cb_enable.toggled.connect(lambda v: self._set("outlook_poll_enabled", v))

        self.sp_poll = QtWidgets.QSpinBox()
        self.sp_poll.setRange(5, 600)
        self.sp_poll.setSuffix(" s")
        self.sp_poll.setValue(int(cfg.get("outlook_poll_seconds", 30)))
        self.sp_poll.valueChanged.connect(lambda v: self._set("outlook_poll_seconds", v))

        self.sp_grace_before = QtWidgets.QSpinBox()
        self.sp_grace_before.setRange(0, 30)
        self.sp_grace_before.setSuffix(" min")
        self.sp_grace_before.setValue(int(cfg.get("outlook_grace_before_minutes", 2)))
        self.sp_grace_before.valueChanged.connect(
            lambda v: self._set("outlook_grace_before_minutes", v))

        self.sp_grace_after = QtWidgets.QSpinBox()
        self.sp_grace_after.setRange(0, 60)
        self.sp_grace_after.setSuffix(" min")
        self.sp_grace_after.setValue(int(cfg.get("outlook_grace_after_minutes", 5)))
        self.sp_grace_after.valueChanged.connect(
            lambda v: self._set("outlook_grace_after_minutes", v))

        self.sp_autosave = QtWidgets.QSpinBox()
        self.sp_autosave.setRange(0, 1800)
        self.sp_autosave.setSuffix(" s   (0 = disabled)")
        self.sp_autosave.setValue(int(cfg.get("autosave_every_seconds", 120)))
        self.sp_autosave.valueChanged.connect(lambda v: self._set("autosave_every_seconds", v))

        self.sp_keep = QtWidgets.QSpinBox()
        self.sp_keep.setRange(60, 7200)
        self.sp_keep.setSuffix(" s")
        self.sp_keep.setValue(int(cfg.get("transcript_keep_seconds", 600)))
        self.sp_keep.valueChanged.connect(lambda v: self._set("transcript_keep_seconds", v))

        self.sp_cache_days = QtWidgets.QSpinBox()
        self.sp_cache_days.setRange(0, 90)
        self.sp_cache_days.setSuffix(" days")
        self.sp_cache_days.setValue(int(cfg.get("cache_retention_days", 7)))
        self.sp_cache_days.valueChanged.connect(lambda v: self._set("cache_retention_days", v))

        self.cb_export_on_end = QtWidgets.QCheckBox(
            "Auto-export to OneNote when meeting ends")
        self.cb_export_on_end.setChecked(bool(cfg.get("onenote_auto_export_on_rotate", False)))
        self.cb_export_on_end.toggled.connect(
            lambda v: self._set("onenote_auto_export_on_rotate", v))

        self.cb_pause_outside = QtWidgets.QCheckBox(
            "Pause transcription when not in any scheduled meeting")
        self.cb_pause_outside.setChecked(bool(cfg.get("pause_when_no_meeting", False)))
        self.cb_pause_outside.toggled.connect(
            lambda v: self._set("pause_when_no_meeting", v))

        self.cb_subject_filter = QtWidgets.QCheckBox(
            "Skip meetings whose subject matches the ignore list")
        self.cb_subject_filter.setChecked(bool(cfg.get("subject_ignore_enabled", True)))
        self.cb_subject_filter.toggled.connect(
            lambda v: self._set("subject_ignore_enabled", v))

        self.le_ignore = QtWidgets.QLineEdit(cfg.get("subject_ignore_patterns",
                                                     "Focus time, Lunch, Hold, Tentative"))
        self.le_ignore.setPlaceholderText("comma-separated substrings")
        self.le_ignore.editingFinished.connect(
            lambda: self._set("subject_ignore_patterns", self.le_ignore.text()))

        sl.addRow(self.cb_enable)
        sl.addRow("Poll interval:", self.sp_poll)
        sl.addRow("Grace before start:", self.sp_grace_before)
        sl.addRow("Grace after end:", self.sp_grace_after)
        sl.addRow("Autosave cadence:", self.sp_autosave)
        sl.addRow("Prompt-tail window:", self.sp_keep)
        sl.addRow("Cache file retention:", self.sp_cache_days)
        sl.addRow(self.cb_export_on_end)
        sl.addRow(self.cb_pause_outside)
        sl.addRow(self.cb_subject_filter)
        sl.addRow("Ignore patterns:", self.le_ignore)
        bv.addWidget(settings)

        # Status row
        st = QtWidgets.QHBoxLayout()
        self.status_lbl = QtWidgets.QLabel("idle")
        self.status_lbl.setObjectName("status")
        self.last_poll_lbl = QtWidgets.QLabel("last poll: never")
        self.last_poll_lbl.setObjectName("status")
        st.addWidget(self.status_lbl, 1)
        st.addWidget(self.last_poll_lbl)
        bv.addLayout(st)

        split.addWidget(bottom)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 1)

    def _wrap(self, layout) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        w.setLayout(layout)
        return w

    # --------------------------------------------------------------- API
    @QtCore.pyqtSlot()
    def refresh_async(self):
        if not OUTLOOK_AVAILABLE:
            self._render_no_outlook()
            return
        self.status_lbl.setText("polling Outlook…")
        cfg = self.hooks.get_cfg()
        hours = int(cfg.get("agenda_hours_forward", 8))
        w = _AgendaFetchWorker(hours_forward=hours)
        w.fetched.connect(self._on_fetched)
        w.finished.connect(w.deleteLater)
        w.start()
        self._fetch_worker = w  # keep ref

    def notify_meeting_changed(self, meeting):
        """Called by MainWindow whenever the poller rotates the session."""
        self._current = meeting
        self._render_current()
        self._update_dynamic_labels()

    # --------------------------------------------------------------- handlers
    def _on_fetched(self, current, agenda, err):
        self._last_poll_at = datetime.now()
        self._last_error = err or ""
        self._current = current
        self._agenda = list(agenda or [])
        if err:
            self.status_lbl.setText(f"⚠ {err}")
        else:
            self.status_lbl.setText("Outlook OK")
        self.last_poll_lbl.setText(
            f"last poll: {self._last_poll_at.strftime('%H:%M:%S')}"
        )
        self._render_current()
        self._render_agenda()
        self._update_dynamic_labels()

    def _render_no_outlook(self):
        self.now_title.setText("Outlook not available")
        self.now_when.setText("")
        self.now_organizer.setText("")
        self.now_location.setText("")
        self.now_attendees.setText("")
        for b in (self.now_join_btn, self.now_open_btn,
                  self.now_pin_btn, self.now_skip_btn,
                  self.refresh_btn, self.force_rotate_btn, self.poll_now_btn):
            b.setEnabled(False)

    def _render_current(self):
        m = self._current
        if m is None:
            self.now_title.setText("No scheduled meeting (ad-hoc session)")
            self.now_when.setText("")
            self.now_organizer.setText("")
            self.now_location.setText("")
            self.now_attendees.setText("")
            self.now_join_btn.setEnabled(False)
            self.now_open_btn.setEnabled(False)
            self.now_pin_btn.setEnabled(False)
            self.now_skip_btn.setEnabled(False)
            return
        self.now_title.setText(m.subject or "(untitled)")
        when = (
            f"{_fmt_time(m.start)} → {_fmt_time(m.end)}  "
            f"·  {_fmt_relative(m.start)}  ·  "
            f"{int((m.end - m.start).total_seconds() // 60)} min"
        )
        self.now_when.setText(when)
        self.now_organizer.setText(f"👤 {m.organizer}" if m.organizer else "")
        self.now_location.setText(f"📍 {m.location}" if m.location else "")
        if m.attendees:
            short = m.attendees if len(m.attendees) < 240 else m.attendees[:240] + "…"
            self.now_attendees.setText(f"👥 {short}")
        else:
            self.now_attendees.setText("")
        join = _extract_join_link(m.body_excerpt or "")
        self.now_join_btn.setEnabled(bool(join))
        self.now_join_btn.setToolTip(join or "no join link found in invite body")
        self.now_open_btn.setEnabled(True)
        self.now_pin_btn.setEnabled(True)
        self.now_pin_btn.blockSignals(True)
        self.now_pin_btn.setChecked(self._pinned_key == m.session_key())
        self.now_pin_btn.blockSignals(False)
        self.now_skip_btn.blockSignals(True)
        self.now_skip_btn.setChecked(self._skipped_key == m.session_key())
        self.now_skip_btn.blockSignals(False)

    def _render_agenda(self):
        self.agenda_list.clear()
        now = datetime.now()
        cur_key = self._current.session_key() if self._current else None
        for m in self._agenda:
            status = ""
            if cur_key and m.session_key() == cur_key:
                status = "🔴 in progress"
            elif m.start <= now <= m.end:
                status = "in window"
            else:
                status = _fmt_relative(m.start)
            it = QtWidgets.QTreeWidgetItem([
                _fmt_time(m.start),
                m.subject or "(untitled)",
                m.organizer or "",
                status,
            ])
            it.setData(0, QtCore.Qt.ItemDataRole.UserRole, m)
            if status.startswith("🔴"):
                f = it.font(1)
                f.setBold(True)
                for c in range(4):
                    it.setFont(c, f)
            self.agenda_list.addTopLevelItem(it)
        for c in range(4):
            self.agenda_list.resizeColumnToContents(c)

    def _update_dynamic_labels(self):
        sess = self.hooks.get_session()
        cfg = self.hooks.get_cfg()
        try:
            self.preview_session.setText(
                f"{getattr(sess, 'title', '?')}  ({getattr(sess, 'session_id', '?')})"
            )
            wc = sess.word_count() if hasattr(sess, "word_count") else 0
            self.preview_words.setText(f"{wc} words buffered")
        except Exception:
            self.preview_session.setText("?")
            self.preview_words.setText("?")
        # Path preview
        try:
            tdir = self.hooks.get_transcripts_dir()
            if getattr(sess, "meeting", None) is not None:
                base = sess.meeting.safe_filename()
            else:
                started = getattr(sess, "started_at", datetime.now())
                title = (getattr(sess, "title", "Ad-hoc") or "Ad-hoc").replace(" ", "_")[:60]
                base = f"{started.strftime('%Y%m%d-%H%M%S')}__{title}"
            self.preview_path.setText(str(tdir / f"{base}.md"))
        except Exception as e:
            self.preview_path.setText(f"<error: {e}>")
        # Next autosave estimate (we don't have the QTimer remaining; show cadence)
        autosave = int(cfg.get("autosave_every_seconds", 0))
        self.preview_next_save.setText(
            f"every {autosave}s" if autosave > 0 else "disabled"
        )
        # Next rotate = next agenda meeting after current
        try:
            cur_key = self._current.session_key() if self._current else None
            nxt = None
            for m in self._agenda:
                if cur_key and m.session_key() == cur_key:
                    continue
                if m.start >= datetime.now():
                    nxt = m
                    break
            if nxt:
                self.preview_next_rotate.setText(
                    f"{_fmt_time(nxt.start)} — {nxt.subject}  ({_fmt_relative(nxt.start)})"
                )
            else:
                self.preview_next_rotate.setText("nothing else on the agenda")
        except Exception:
            self.preview_next_rotate.setText("?")

    # --------------------------------------------------------------- buttons
    def _set(self, key: str, value):
        try:
            self.hooks.set_cfg_value(key, value)
        except Exception as e:
            self.hooks.set_status(f"settings save failed: {e}")

    def _save_now(self):
        path = self.hooks.save_now("manual-tab")
        if path is None:
            self.hooks.set_status("nothing to save yet")
        else:
            self.hooks.set_status(f"saved: {path.name}")
        self._update_dynamic_labels()

    def _open_folder(self):
        d = self.hooks.get_transcripts_dir()
        try:
            d.mkdir(parents=True, exist_ok=True)
            os.startfile(str(d))  # type: ignore[attr-defined]
        except Exception as e:
            self.hooks.set_status(f"open folder failed: {e}")

    def _sweep_cache(self):
        cfg = self.hooks.get_cfg()
        days = int(cfg.get("cache_retention_days", 7))
        cutoff = time.time() - days * 86400
        d = self.hooks.get_cache_dir()
        n = 0
        try:
            d.mkdir(parents=True, exist_ok=True)
            for p in d.iterdir():
                try:
                    if p.is_file() and p.stat().st_mtime < cutoff:
                        p.unlink()
                        n += 1
                except Exception:
                    pass
        except Exception as e:
            self.hooks.set_status(f"cache sweep failed: {e}")
            return
        self.hooks.set_status(f"cache sweep removed {n} file(s)")

    def _copy_join_link(self):
        if not self._current:
            return
        link = _extract_join_link(self._current.body_excerpt or "")
        if not link:
            self.hooks.set_status("no join link in invite body")
            return
        QtWidgets.QApplication.clipboard().setText(link)
        self.hooks.set_status("join link copied to clipboard")

    def _open_in_outlook(self):
        if not (self._current and OUTLOOK_AVAILABLE):
            return
        try:
            ns = outlook_calendar._get_app().GetNamespace("MAPI")
            item = ns.GetItemFromID(self._current.entry_id)
            item.Display(False)  # non-modal
            self.hooks.set_status("opened in Outlook")
        except Exception as e:
            self.hooks.set_status(f"open in Outlook failed: {e}")

    def _toggle_pin(self, on: bool):
        if not self._current:
            return
        self._pinned_key = self._current.session_key() if on else None
        self.hooks.set_status(
            f"pinned to {self._current.subject}" if on else "unpinned"
        )

    def _toggle_skip(self, on: bool):
        if not self._current:
            return
        self._skipped_key = self._current.session_key() if on else None
        self.hooks.set_status(
            f"will skip auto-rotate for {self._current.subject}" if on else "skip cleared"
        )

    def _force_rotate_selected(self):
        sel = self.agenda_list.selectedItems()
        if not sel:
            self.hooks.set_status("select an agenda row first")
            return
        m = sel[0].data(0, QtCore.Qt.ItemDataRole.UserRole)
        if m is None:
            return
        self.hooks.rotate_to(m, "manual-force")
        self.hooks.set_status(f"forced rotate → {m.subject}")
        self._current = m
        self._render_current()
        self._render_agenda()

    def _on_agenda_double_click(self, item, _col):
        m = item.data(0, QtCore.Qt.ItemDataRole.UserRole)
        if m is None:
            return
        self.hooks.rotate_to(m, "manual-doubleclick")
        self.hooks.set_status(f"rotated → {m.subject}")
        self._current = m
        self._render_current()

    def _agenda_menu(self, pos):
        item = self.agenda_list.itemAt(pos)
        if item is None:
            return
        m: MeetingInfo = item.data(0, QtCore.Qt.ItemDataRole.UserRole)
        if m is None:
            return
        menu = QtWidgets.QMenu(self)
        a_rot = menu.addAction("⏭ Force rotate to this meeting")
        a_join = menu.addAction("📞 Copy join link")
        a_open = menu.addAction("📨 Open in Outlook")
        a_skip = menu.addAction("🚫 Add subject to ignore list")
        chosen = menu.exec(self.agenda_list.mapToGlobal(pos))
        if chosen is a_rot:
            self.hooks.rotate_to(m, "manual-menu")
            self.hooks.set_status(f"rotated → {m.subject}")
        elif chosen is a_join:
            link = _extract_join_link(m.body_excerpt or "")
            if link:
                QtWidgets.QApplication.clipboard().setText(link)
                self.hooks.set_status("join link copied")
            else:
                self.hooks.set_status("no join link in invite body")
        elif chosen is a_open and OUTLOOK_AVAILABLE:
            try:
                ns = outlook_calendar._get_app().GetNamespace("MAPI")
                ns.GetItemFromID(m.entry_id).Display(False)
            except Exception as e:
                self.hooks.set_status(f"open failed: {e}")
        elif chosen is a_skip:
            cur = self.le_ignore.text().strip()
            patterns = [p.strip() for p in cur.split(",") if p.strip()]
            if m.subject and m.subject not in patterns:
                patterns.append(m.subject)
            new = ", ".join(patterns)
            self.le_ignore.setText(new)
            self._set("subject_ignore_patterns", new)
            self.hooks.set_status(f"added '{m.subject}' to ignore list")

    def _poll_now(self):
        if self.hooks.poller_force_now is not None:
            try:
                self.hooks.poller_force_now()
                self.hooks.set_status("kicked Outlook poller")
            except Exception as e:
                self.hooks.set_status(f"poller kick failed: {e}")
        # Also refresh the agenda view immediately
        self.refresh_async()
