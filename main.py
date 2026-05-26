"""
MeetingAgent — main entry point (rev 3: settings dialog, insights, PTT, tray, modes).
"""
from __future__ import annotations

import os
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

import sys
if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.ole32.CoInitializeEx(None, 0x2 | 0x4)
    except Exception:
        pass

import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parent
CRASH_LOG = ROOT / "crash.log"


def _crash_hook(exc_type, exc, tb):
    try:
        with open(CRASH_LOG, "w", encoding="utf-8") as f:
            f.write("UNHANDLED EXCEPTION:\n")
            traceback.print_exception(exc_type, exc, tb, file=f)
    except Exception:
        pass
    traceback.print_exception(exc_type, exc, tb)


sys.excepthook = _crash_hook

import numpy as np
import yaml

# import faster-whisper / ctranslate2 BEFORE PyQt6 (Windows DLL load order).
from transcriber import Transcriber
from assistant import Assistant
from audio_capture import LoopbackCapture, record_seconds

from PyQt6 import QtCore, QtGui, QtWidgets

from settings_dialog import SettingsDialog
import onenote_export

from session_manager import SessionManager, Session
from outlook_tab import OutlookTab, OutlookHooks
from about_tab import AboutTab
try:
    import outlook_calendar
    from outlook_calendar import MeetingInfo
    OUTLOOK_AVAILABLE = True
except Exception:
    outlook_calendar = None  # type: ignore
    MeetingInfo = None  # type: ignore
    OUTLOOK_AVAILABLE = False


CONFIG_PATH = ROOT / "config.yaml"
CONTEXT_DIR = ROOT / "context"
PROMPTS_DIR = ROOT / "prompts"
TRANSCRIPTS_DIR = ROOT / "transcripts"
CACHE_DIR = ROOT / "cache"
MODES_DIR = ROOT / "modes"


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def save_config_value(key: str, value):
    """Persist a single key into config.yaml, preserving everything else."""
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    cfg[key] = value
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, sort_keys=False, allow_unicode=True)


def resolve_mode_paths(mode: str) -> Tuple[Path, Path]:
    """Return (context_dir, system_prompt_path) for the active mode.

    "default" → ./context, ./prompts/system_prompt.md
    other     → ./modes/<name>/context (or the mode dir itself), ./modes/<name>/system_prompt.md
    """
    if not mode or mode == "default":
        return CONTEXT_DIR, PROMPTS_DIR / "system_prompt.md"
    base = MODES_DIR / mode
    sp = base / "system_prompt.md"
    if not sp.exists():
        sp = PROMPTS_DIR / "system_prompt.md"
    ctx = base / "context"
    if not ctx.exists():
        ctx = base if base.is_dir() else CONTEXT_DIR
    return ctx, sp


# =============================================================== workers
class TranscribeWorker(QtCore.QThread):
    new_text = QtCore.pyqtSignal(str, float)
    status = QtCore.pyqtSignal(str)

    def __init__(self, capture: LoopbackCapture, transcriber: Transcriber):
        super().__init__()
        self._capture = capture
        self._t = transcriber
        self._running = True
        self.paused = False

    def run(self):
        self.status.emit(
            f"listening → whisper {self._t.info()} on: {self._capture.device_label()}"
        )
        for chunk in self._capture.chunks():
            if not self._running:
                break
            if self.paused:
                continue
            t0 = time.time()
            try:
                text = self._t.transcribe(chunk.astype(np.float32))
            except Exception as e:
                self.status.emit(f"transcribe error: {e}")
                continue
            dt = time.time() - t0
            if text:
                self.new_text.emit(text, dt)

    def stop(self):
        self._running = False


class SuggestWorker(QtCore.QThread):
    started_thinking = QtCore.pyqtSignal()
    token = QtCore.pyqtSignal(str)
    finished_one = QtCore.pyqtSignal(float)

    def __init__(self, get_assistant, get_tail, get_interval, get_min_words):
        super().__init__()
        self._get_a = get_assistant
        self._get_tail = get_tail
        self._get_interval = get_interval
        self._get_min_words = get_min_words
        self._running = True
        self._last_word_count = 0
        self._force = QtCore.QSemaphore(0)

    def force_now(self):
        self._force.release()

    def run(self):
        while self._running:
            interval = max(1, int(self._get_interval()))
            forced = self._force.tryAcquire(1, interval * 1000)
            if not self._running:
                break
            tail = self._get_tail()
            words = len(tail.split())
            new_words = words - self._last_word_count
            if not forced and new_words < self._get_min_words():
                continue
            self._last_word_count = words

            self.started_thinking.emit()
            t0 = time.time()
            self._get_a().suggest_stream(tail, on_token=self.token.emit)
            self.finished_one.emit(time.time() - t0)

    def stop(self):
        self._running = False
        self._force.release()


class InsightWorker(QtCore.QThread):
    started_thinking = QtCore.pyqtSignal()
    token = QtCore.pyqtSignal(str)
    finished_one = QtCore.pyqtSignal(float)

    def __init__(self, get_assistant, get_tail, get_interval):
        super().__init__()
        self._get_a = get_assistant
        self._get_tail = get_tail
        self._get_interval = get_interval
        self._running = True
        self._force = QtCore.QSemaphore(0)

    def force_now(self):
        self._force.release()

    def run(self):
        while self._running:
            interval = self._get_interval()
            if interval <= 0:
                # disabled; sleep with a wakeup so we can be re-enabled
                self._force.tryAcquire(1, 5000)
                continue
            forced = self._force.tryAcquire(1, int(interval * 1000))
            if not self._running:
                break
            tail = self._get_tail()
            if len(tail.split()) < 30 and not forced:
                continue
            self.started_thinking.emit()
            t0 = time.time()
            self._get_a().insight_stream(tail, on_token=self.token.emit)
            self.finished_one.emit(time.time() - t0)

    def stop(self):
        self._running = False
        self._force.release()


class AnswerWorker(QtCore.QThread):
    started_thinking = QtCore.pyqtSignal(str)
    token = QtCore.pyqtSignal(str)
    finished_one = QtCore.pyqtSignal(float)

    def __init__(self, assistant: Assistant, question: str, tail: str):
        super().__init__()
        self._a = assistant
        self._q = question
        self._tail = tail

    def run(self):
        self.started_thinking.emit(self._q)
        t0 = time.time()
        self._a.answer_stream(self._q, self._tail, on_token=self.token.emit)
        self.finished_one.emit(time.time() - t0)


class OneNoteExportWorker(QtCore.QThread):
    """Builds an executive summary, then writes the meeting page to OneNote."""
    status = QtCore.pyqtSignal(str)
    summary_token = QtCore.pyqtSignal(str)
    finished_ok = QtCore.pyqtSignal(str, str)   # (page_id, label)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, assistant: Assistant, cfg: dict, *,
                 title: str, notebook: str, section: str,
                 transcript: str, notes: str, insights: str,
                 include_transcript: bool):
        super().__init__()
        self._a = assistant
        self._cfg = cfg
        self.title = title
        self.notebook = notebook
        self.section = section
        self.transcript = transcript
        self.notes = notes
        self.insights = insights
        self.include_transcript = include_transcript

    def run(self):
        # Step 1: get a clean executive summary from the LLM (streaming).
        self.status.emit("generating summary…")
        chunks: list[str] = []
        def _on(tok: str):
            chunks.append(tok)
            self.summary_token.emit(tok)
        try:
            summary_md = self._a.summary_stream(
                self.transcript, self.notes, self.title, on_token=_on)
        except Exception as e:
            self.failed.emit(f"summary failed: {e}")
            return

        # Step 2: write to OneNote.
        self.status.emit("writing OneNote page…")
        page = onenote_export.MeetingPage(
            title=self.title,
            notebook=self.notebook,
            section=self.section,
            summary_md=summary_md,
            insights_text=self.insights,
            notes_text=self.notes,
            transcript_text=self.transcript if self.include_transcript else "",
            mode=self._cfg.get("mode", "default"),
        )
        try:
            page_id, label = onenote_export.export_meeting(
                page,
                section_per_meeting=bool(self._cfg.get(
                    "onenote_section_per_meeting", True)),
            )
        except Exception as e:
            self.failed.emit(f"OneNote write failed: {e}")
            return

        if self._cfg.get("onenote_navigate_after", True):
            try:
                onenote_export.navigate_to_page(page_id)
            except Exception:
                pass

        self.finished_ok.emit(page_id, label)


class MeetingPollerWorker(QtCore.QThread):
    """Polls Outlook every N seconds for the *current* meeting and emits
    `meeting_changed(MeetingInfo or None)` when the active session needs to
    rotate. Skips the poll when paused or when Outlook is unavailable."""
    meeting_changed = QtCore.pyqtSignal(object)  # MeetingInfo | None
    status = QtCore.pyqtSignal(str)

    def __init__(self, get_interval, get_grace_before, get_grace_after):
        super().__init__()
        self._get_interval = get_interval
        self._get_grace_before = get_grace_before
        self._get_grace_after = get_grace_after
        self._running = True
        self._last_key: Optional[str] = None
        self._force = QtCore.QSemaphore(0)

    def force_now(self):
        self._force.release()

    def run(self):
        if not OUTLOOK_AVAILABLE:
            self.status.emit("Outlook not available — calendar polling disabled")
            return
        # First poll quickly so we land on the right session at startup.
        first = True
        while self._running:
            interval = max(5, int(self._get_interval()))
            if first:
                first = False
                self._force.tryAcquire(1, 500)  # ~0.5s after start
            else:
                self._force.tryAcquire(1, interval * 1000)
            if not self._running:
                break
            try:
                cur = outlook_calendar.get_current_meeting(
                    grace_before_minutes=int(self._get_grace_before()),
                    grace_after_minutes=int(self._get_grace_after()),
                )
            except Exception as e:
                self.status.emit(f"Outlook poll error: {e}")
                continue
            new_key = cur.session_key() if cur is not None else None
            if new_key != self._last_key:
                self._last_key = new_key
                self.meeting_changed.emit(cur)

    def stop(self):
        self._running = False
        self._force.release()


class PttWorker(QtCore.QThread):
    """Records N seconds from the microphone, transcribes via whisper,
    then asks the LLM as if the user typed the transcribed question."""
    status = QtCore.pyqtSignal(str)
    answered_started = QtCore.pyqtSignal(str)
    token = QtCore.pyqtSignal(str)
    finished_one = QtCore.pyqtSignal(float)

    def __init__(self, transcriber: Transcriber, assistant: Assistant,
                 seconds: float, tail: str):
        super().__init__()
        self._t = transcriber
        self._a = assistant
        self._sec = seconds
        self._tail = tail

    def run(self):
        self.status.emit(f"PTT recording {self._sec:.1f}s…")
        try:
            audio = record_seconds(seconds=self._sec, sample_rate=16000,
                                   include_loopback=False)
        except Exception as e:
            self.status.emit(f"PTT error: {e}")
            return
        self.status.emit("PTT transcribing…")
        try:
            q = self._t.transcribe(audio)
        except Exception as e:
            self.status.emit(f"PTT whisper error: {e}")
            return
        if not q:
            self.status.emit("PTT: nothing recognized")
            return
        self.answered_started.emit(q)
        t0 = time.time()
        self._a.answer_stream(q, self._tail, on_token=self.token.emit)
        self.finished_one.emit(time.time() - t0)


# =============================================================== UI
DARK_QSS_TEMPLATE = """
QWidget {{ background-color: #161819; color: #e6e6e6; font-family: 'Segoe UI', sans-serif; font-size: {fs}pt; }}
QTextEdit, QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{ background-color: #1f2326; border: 1px solid #2a2f33; border-radius: 6px; padding: 6px; }}
QLabel#section {{ color: #9aa0a6; font-size: {fss}pt; text-transform: uppercase; letter-spacing: 1px; padding-top: 4px; }}
QLabel#status {{ color: #6c8eef; font-size: {fss}pt; }}
QLabel#timing {{ color: #7aa67a; font-size: {fss}pt; }}
QPushButton {{ background-color: #2a2f33; border: 1px solid #383d42; border-radius: 6px; padding: 4px 10px; }}
QPushButton:hover {{ background-color: #353b40; }}
QTabWidget::pane {{ border: 1px solid #2a2f33; border-radius: 6px; }}
QTabBar::tab {{ background: #1f2326; padding: 6px 12px; border-top-left-radius: 4px; border-top-right-radius: 4px; }}
QTabBar::tab:selected {{ background: #2a2f33; color: #e6e6e6; }}
"""


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = cfg
        self._build_ui(cfg)

        self._suggest_buffer = ""
        self._answer_buffer = ""
        self._answer_question = ""
        self._insight_buffer = ""

        # Per-meeting session manager: rotates and saves transcripts when
        # Outlook reports the user has switched calls. Keeps a single
        # in-memory transcript per meeting so the prompt tail is meaningful
        # and we don't bleed one call's content into another.
        self.session = SessionManager(
            transcripts_dir=TRANSCRIPTS_DIR,
            cache_dir=CACHE_DIR,
            transcript_keep_seconds=float(cfg.get("transcript_keep_seconds", 600)),
        )
        # Cleanup hook fired AFTER save and BEFORE the new session begins.
        self.session.register_cleanup(self._clear_session_caches)

        self.setAcceptDrops(True)

        self.transcribe_worker: Optional[TranscribeWorker] = None
        self.suggest_worker: Optional[SuggestWorker] = None
        self.insight_worker: Optional[InsightWorker] = None
        self.poller_worker: Optional[MeetingPollerWorker] = None
        self.assistant: Optional[Assistant] = None
        self.transcriber: Optional[Transcriber] = None
        self.capture: Optional[LoopbackCapture] = None
        self._last_save_path: Optional[Path] = None
        self._autosave_timer = QtCore.QTimer(self)
        self._autosave_timer.timeout.connect(self._autosave_tick)
        # Live audio-level meter — polls the LoopbackCapture every 250 ms.
        self._level_timer = QtCore.QTimer(self)
        self._level_timer.timeout.connect(self._poll_audio_level)
        self._level_timer.start(250)
        self._global_hotkey_listener = None
        self._restart_requested = False

    # ------------------------------------------------------------------ ui
    def _build_ui(self, cfg: dict):
        self.setWindowTitle(cfg.get("window_title", "Meeting Agent"))
        self.apply_appearance(cfg)

        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        v = QtWidgets.QVBoxLayout(central)

        # Top status row
        top = QtWidgets.QHBoxLayout()
        self.status_lbl = QtWidgets.QLabel("starting…")
        self.status_lbl.setObjectName("status")
        self.timing_lbl = QtWidgets.QLabel("")
        self.timing_lbl.setObjectName("timing")
        self.level_bar = QtWidgets.QProgressBar()
        self.level_bar.setRange(0, 100)
        self.level_bar.setValue(0)
        self.level_bar.setFormat("🎚 %p%")
        self.level_bar.setMaximumWidth(160)
        self.level_bar.setToolTip("Audio level being captured. If this stays at 0, "
                                  "no audio is reaching the loopback device. "
                                  "Try Settings → Audio → pick a different "
                                  "Loopback device, or change the system default "
                                  "audio output.")
        self.mode_lbl = QtWidgets.QLabel(f"mode: {cfg.get('mode', 'default')}")
        self.mode_lbl.setObjectName("status")
        self.meeting_lbl = QtWidgets.QLabel("📅 Ad-hoc")
        self.meeting_lbl.setObjectName("status")
        self.meeting_lbl.setToolTip(
            "Current meeting per Outlook. Transcripts auto-rotate when this changes."
        )
        self.pause_btn = QtWidgets.QPushButton("⏸ Pause")
        self.pause_btn.setCheckable(True)
        self.pause_btn.toggled.connect(self.on_pause_toggled)
        self.settings_btn = QtWidgets.QPushButton("⚙ Settings")
        self.settings_btn.clicked.connect(self.open_settings)
        top.addWidget(self.status_lbl, 2)
        top.addWidget(self.level_bar)
        top.addWidget(self.timing_lbl, 1)
        top.addWidget(self.meeting_lbl)
        top.addWidget(self.mode_lbl)
        top.addWidget(self.pause_btn)
        top.addWidget(self.settings_btn)
        v.addLayout(top)

        # Tabs
        self.tabs = QtWidgets.QTabWidget()
        v.addWidget(self.tabs, 1)

        # --- Live tab ---
        live = QtWidgets.QWidget()
        lv = QtWidgets.QVBoxLayout(live)

        self.suggestion_lbl = QtWidgets.QLabel("💡 Smart things to say  (live)")
        self.suggestion_lbl.setObjectName("section")
        self.suggestion_box = QtWidgets.QTextEdit()
        self.suggestion_box.setReadOnly(True)
        self.suggestion_box.setMinimumHeight(140)
        lv.addWidget(self.suggestion_lbl)
        lv.addWidget(self.suggestion_box)

        row = QtWidgets.QHBoxLayout()
        btn_suggest = QtWidgets.QPushButton("Suggest now (Ctrl+Space)")
        btn_suggest.clicked.connect(self.on_force_suggest)
        btn_save = QtWidgets.QPushButton("Save transcript (Ctrl+S)")
        btn_save.clicked.connect(self.on_save_transcript)
        btn_ptt = QtWidgets.QPushButton("🎤 Ask by voice (Ctrl+M)")
        btn_ptt.clicked.connect(self.on_ptt_ask)
        btn_note = QtWidgets.QPushButton("📌 Note (Ctrl+N)")
        btn_note.clicked.connect(self.on_quick_note)
        btn_onenote = QtWidgets.QPushButton("📓 Send to OneNote (Ctrl+E)")
        btn_onenote.clicked.connect(self.on_send_to_onenote)
        row.addWidget(btn_suggest)
        row.addWidget(btn_ptt)
        row.addWidget(btn_note)
        row.addWidget(btn_save)
        row.addWidget(btn_onenote)
        lv.addLayout(row)

        self.ask_lbl = QtWidgets.QLabel("❓ Ask (Ctrl+Q to focus)")
        self.ask_lbl.setObjectName("section")
        self.ask_input = QtWidgets.QLineEdit()
        self.ask_input.setPlaceholderText("Ask the SME…")
        self.ask_input.returnPressed.connect(self.on_ask)
        self.answer_box = QtWidgets.QTextEdit()
        self.answer_box.setReadOnly(True)
        self.answer_box.setMinimumHeight(140)
        lv.addWidget(self.ask_lbl)
        lv.addWidget(self.ask_input)
        lv.addWidget(self.answer_box)

        self.tabs.addTab(live, "Live")

        # --- Insights tab ---
        ins = QtWidgets.QWidget()
        iv = QtWidgets.QVBoxLayout(ins)
        head = QtWidgets.QHBoxLayout()
        head.addWidget(QtWidgets.QLabel(
            "<b>Auto-extracted Decisions / Action Items / Open Questions / Risks</b><br>"
            "<i>Refreshes on the schedule from Settings → Behavior, or hit the button.</i>"
        ))
        head.addStretch(1)
        btn_ins_now = QtWidgets.QPushButton("🔄 Extract now")
        btn_ins_now.clicked.connect(self.on_force_insight)
        head.addWidget(btn_ins_now)
        iv.addLayout(head)
        self.insight_box = QtWidgets.QTextEdit()
        self.insight_box.setReadOnly(True)
        iv.addWidget(self.insight_box, 1)
        self.tabs.addTab(ins, "🧠 Insights")

        # --- Transcript tab ---
        tr = QtWidgets.QWidget()
        tv = QtWidgets.QVBoxLayout(tr)
        self.search_input = QtWidgets.QLineEdit()
        self.search_input.setPlaceholderText("Search transcript (Ctrl+F)…")
        self.search_input.textChanged.connect(self._filter_transcript)
        tv.addWidget(self.search_input)
        self.transcript_box = QtWidgets.QTextEdit()
        self.transcript_box.setReadOnly(True)
        tv.addWidget(self.transcript_box, 1)
        self.tabs.addTab(tr, "📝 Transcript")

        # --- Outlook tab ---
        self.outlook_tab = OutlookTab(OutlookHooks(
            get_session=lambda: self.session.active(),
            get_cfg=lambda: self.cfg,
            set_cfg_value=self._set_cfg_value,
            save_now=lambda reason: self.session.save_now(reason),
            rotate_to=lambda m, reason: self._manual_rotate(m, reason),
            get_transcripts_dir=lambda: TRANSCRIPTS_DIR,
            get_cache_dir=lambda: CACHE_DIR,
            set_status=self.set_status,
            poller_force_now=lambda: (self.poller_worker.force_now()
                                      if self.poller_worker else None),
        ))
        self.tabs.addTab(self.outlook_tab, "📅 Outlook")

        # --- Notes tab ---
        nt = QtWidgets.QWidget()
        nv = QtWidgets.QVBoxLayout(nt)
        nv.addWidget(QtWidgets.QLabel(
            "<i>Quick timestamped notes (Ctrl+N to add). Saved with the transcript.</i>"
        ))
        self.notes_box = QtWidgets.QTextEdit()
        self.notes_box.setReadOnly(False)  # editable
        # Mirror notes into the active session whenever the user types
        self.notes_box.textChanged.connect(self._on_notes_changed)
        nv.addWidget(self.notes_box, 1)
        self.tabs.addTab(nt, "📌 Notes")

        # --- About tab ---
        self.about_tab = AboutTab(self.cfg, ROOT)
        self.tabs.addTab(self.about_tab, "ℹ About")

        # --- Hotkeys (window-local) ---
        QtGui.QShortcut(QtGui.QKeySequence("Ctrl+Q"), self, activated=self.ask_input.setFocus)
        QtGui.QShortcut(QtGui.QKeySequence("Ctrl+Space"), self, activated=self.on_force_suggest)
        QtGui.QShortcut(QtGui.QKeySequence("Ctrl+S"), self, activated=self.on_save_transcript)
        QtGui.QShortcut(QtGui.QKeySequence("Ctrl+H"), self, activated=self.toggle_visible)
        QtGui.QShortcut(QtGui.QKeySequence("Ctrl+N"), self, activated=self.on_quick_note)
        QtGui.QShortcut(QtGui.QKeySequence("Ctrl+M"), self, activated=self.on_ptt_ask)
        QtGui.QShortcut(QtGui.QKeySequence("Ctrl+F"), self, activated=self._focus_search)
        QtGui.QShortcut(QtGui.QKeySequence("Ctrl+I"), self, activated=self.on_force_insight)
        QtGui.QShortcut(QtGui.QKeySequence("Ctrl+E"), self, activated=self.on_send_to_onenote)

    # ------------------------------------------------------------------ helpers
    def apply_appearance(self, cfg: dict):
        fs = int(cfg.get("font_size", 11))
        self.setStyleSheet(DARK_QSS_TEMPLATE.format(fs=fs, fss=max(8, fs - 2)))
        flags = QtCore.Qt.WindowType.Window
        if cfg.get("window_always_on_top", True):
            flags |= QtCore.Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.resize(int(cfg.get("window_width", 520)), int(cfg.get("window_height", 760)))
        self.setWindowOpacity(float(cfg.get("window_opacity", 0.94)))

    def get_tail(self) -> str:
        # SessionManager owns the rolling per-meeting buffer now.
        self.session.transcript_keep_seconds = float(
            self.cfg.get("transcript_keep_seconds", 600)
        )
        return self.session.tail()

    # ------------------------------------------------------------------ live audio meter
    def _poll_audio_level(self):
        if not self.capture:
            return
        # Show audio init/recorder error prominently if it happened
        err = getattr(self.capture, "error_message", "")
        if err:
            self.status_lbl.setText(f"⚠ audio: {err}  (Settings → Audio to pick a different device)")
            self.level_bar.setValue(0)
            return
        rms = float(getattr(self.capture, "last_rms", 0.0))
        # crude log scale so quiet speech still shows up
        import math as _m
        pct = 0
        if rms > 1e-6:
            db = 20 * _m.log10(max(rms, 1e-6))
            # map -60 dB → 0%, 0 dB → 100%
            pct = max(0, min(100, int((db + 60) * 100 / 60)))
        self.level_bar.setValue(pct)

    # ------------------------------------------------------------------ live transcript
    def append_transcript(self, text: str, latency: float):
        # Push to the session manager (per-meeting buffer + autosave source)
        self.session.append_transcript(text)
        cur = self.transcript_box.toPlainText()
        self.transcript_box.setPlainText((cur + " " + text).strip()[-20000:])
        sb = self.transcript_box.verticalScrollBar()
        sb.setValue(sb.maximum())
        self.timing_lbl.setText(f"whisper: {latency*1000:.0f} ms")

    def _set_cfg_value(self, key: str, value):
        """Update one config value live + persist to disk so it survives restart."""
        self.cfg[key] = value
        try:
            save_config_value(key, value)
        except Exception as e:
            self.set_status(f"settings save failed: {e}")
        # If autosave cadence changed, restart the timer
        if key == "autosave_every_seconds":
            self._restart_autosave()

    def _manual_rotate(self, meeting, reason: str):
        """Force-rotate from the Outlook tab. Bypasses filter/pin so the user
        always wins."""
        try:
            self.session.set_notes(self.notes_box.toPlainText())
            self.session.set_insights(self.insight_box.toPlainText())
        except Exception:
            pass
        self.session.rotate_to(meeting, reason=reason)
        title = self.session.title()
        self.meeting_lbl.setText(f"📅 {title[:40]}" if meeting else "📅 Ad-hoc")
        # Sync poller's last_key so it doesn't immediately undo us.
        if self.poller_worker:
            self.poller_worker._last_key = (
                meeting.session_key() if meeting is not None else None
            )
        if hasattr(self, "outlook_tab"):
            self.outlook_tab.notify_meeting_changed(meeting)

    def _on_notes_changed(self):
        # Mirror the Notes tab into the active session so saves include them.
        try:
            self.session.set_notes(self.notes_box.toPlainText())
        except Exception:
            pass

    def _filter_transcript(self, q: str):
        # Lightweight client-side highlight; full text remains as-is
        cursor = self.transcript_box.textCursor()
        cursor.setPosition(0)
        self.transcript_box.setTextCursor(cursor)
        if q:
            self.transcript_box.find(q)

    def _focus_search(self):
        self.tabs.setCurrentIndex(2)
        self.search_input.setFocus()

    # ------------------------------------------------------------------ suggest
    def on_force_suggest(self):
        if self.suggest_worker:
            self.suggest_worker.force_now()
            self.status_lbl.setText("suggesting (streaming)…")

    def on_suggest_started(self):
        self._suggest_buffer = ""
        ts = datetime.now().strftime("%H:%M:%S")
        self.suggestion_box.setPlainText(f"[{ts}]\n")

    def on_suggest_token(self, tok: str):
        self._suggest_buffer += tok
        ts = self.suggestion_box.toPlainText().split("\n", 1)[0]
        self.suggestion_box.setPlainText(f"{ts}\n{self._suggest_buffer}")
        sb = self.suggestion_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def on_suggest_done(self, dt: float):
        self.timing_lbl.setText(f"suggestion: {dt:.1f} s")
        self.status_lbl.setText("listening")

    # ------------------------------------------------------------------ insight
    def on_force_insight(self):
        if self.insight_worker:
            self.insight_worker.force_now()
            self.status_lbl.setText("extracting insights…")

    def on_insight_started(self):
        self._insight_buffer = ""
        ts = datetime.now().strftime("%H:%M:%S")
        self.insight_box.setPlainText(f"[updated {ts}]\n")

    def on_insight_token(self, tok: str):
        self._insight_buffer += tok
        ts = self.insight_box.toPlainText().split("\n", 1)[0]
        self.insight_box.setPlainText(f"{ts}\n{self._insight_buffer}")
        sb = self.insight_box.verticalScrollBar()
        sb.setValue(sb.maximum())
        # Keep session's insight snapshot fresh for autosave/rotation.
        try:
            self.session.set_insights(self.insight_box.toPlainText())
        except Exception:
            pass

    def on_insight_done(self, dt: float):
        self.timing_lbl.setText(f"insights: {dt:.1f} s")
        self.status_lbl.setText("listening")

    # ------------------------------------------------------------------ ask
    def on_ask(self):
        q = self.ask_input.text().strip()
        if not q or not self.assistant:
            return
        self.ask_input.clear()
        worker = AnswerWorker(self.assistant, q, self.get_tail())
        worker.started_thinking.connect(self._on_answer_started)
        worker.token.connect(self._on_answer_token)
        worker.finished_one.connect(self._on_answer_done)
        worker.finished.connect(worker.deleteLater)
        worker.start()
        self._answer_worker = worker

    def _on_answer_started(self, q: str):
        self._answer_question = q
        self._answer_buffer = ""
        self.answer_box.setPlainText(f"Q: {q}\n\n…")
        self.status_lbl.setText("answering (streaming)…")
        self.tabs.setCurrentIndex(0)

    def _on_answer_token(self, tok: str):
        self._answer_buffer += tok
        self.answer_box.setPlainText(f"Q: {self._answer_question}\n\n{self._answer_buffer}")
        sb = self.answer_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_answer_done(self, dt: float):
        self.timing_lbl.setText(f"answer: {dt:.1f} s")
        self.status_lbl.setText("listening")

    # ------------------------------------------------------------------ ptt
    def on_ptt_ask(self):
        if not (self.assistant and self.transcriber):
            return
        secs = float(self.cfg.get("ptt_seconds", 6.0))
        worker = PttWorker(self.transcriber, self.assistant, secs, self.get_tail())
        worker.status.connect(self.set_status)
        worker.answered_started.connect(self._on_answer_started)
        worker.token.connect(self._on_answer_token)
        worker.finished_one.connect(self._on_answer_done)
        worker.finished.connect(worker.deleteLater)
        worker.start()
        self._ptt_worker = worker

    # ------------------------------------------------------------------ notes
    def on_quick_note(self):
        ts = datetime.now().strftime("%H:%M:%S")
        text, ok = QtWidgets.QInputDialog.getText(self, "Quick note", f"Note @ {ts}:")
        if not ok or not text.strip():
            return
        self.notes_box.append(f"[{ts}] {text.strip()}")
        # Notes tab moved to index 4 after Outlook tab was added
        idx = self.tabs.indexOf(self.notes_box.parentWidget())
        self.tabs.setCurrentIndex(idx if idx >= 0 else 4)

    # ------------------------------------------------------------------ save
    def on_save_transcript(self):
        # Make sure session has the latest UI snapshots, then delegate.
        try:
            self.session.set_notes(self.notes_box.toPlainText())
            self.session.set_insights(self.insight_box.toPlainText())
        except Exception:
            pass
        path = self.session.save_now(reason="manual")
        if path is None:
            self.status_lbl.setText("nothing to save yet")
            return
        self._last_save_path = path
        self.status_lbl.setText(f"saved: {path}")

    def _autosave_tick(self):
        # Only autosave when there's something in the active session.
        try:
            self.session.set_notes(self.notes_box.toPlainText())
            self.session.set_insights(self.insight_box.toPlainText())
        except Exception:
            pass
        sess = self.session.active()
        if sess.word_count() == 0 and not sess.notes_text.strip():
            return
        path = self.session.save_now(reason="autosave")
        if path is not None:
            self._last_save_path = path
            self.status_lbl.setText(f"autosaved: {path.name}")

    # ------------------------------------------------------------------ meetings
    @QtCore.pyqtSlot(object)
    def on_meeting_changed(self, meeting):
        """Outlook poller said the active meeting changed (or ended).
        Save the old session, clear caches, and start a fresh one."""
        try:
            # snapshot UI state into the outgoing session before rotation
            self.session.set_notes(self.notes_box.toPlainText())
            self.session.set_insights(self.insight_box.toPlainText())
        except Exception:
            pass
        # ---- subject ignore-list filter ----
        if meeting is not None and self.cfg.get("subject_ignore_enabled", True):
            patterns = [
                p.strip().lower()
                for p in str(self.cfg.get(
                    "subject_ignore_patterns",
                    "Focus time, Lunch, Hold, Tentative")).split(",")
                if p.strip()
            ]
            subj = (meeting.subject or "").lower()
            if any(p in subj for p in patterns):
                self.status_lbl.setText(f"ignoring meeting (filtered): {meeting.subject}")
                meeting = None  # treat as ad-hoc

        # ---- pin: ignore Outlook changes if user pinned current session ----
        try:
            pinned = getattr(self.outlook_tab, "_pinned_key", None)
        except Exception:
            pinned = None
        if pinned:
            cur_sess = self.session.active()
            cur_key = getattr(getattr(cur_sess, "meeting", None), "session_key",
                              lambda: None)()
            if cur_key == pinned:
                self.status_lbl.setText("session pinned — skipping auto-rotate")
                return

        self.session.rotate_to(meeting, reason="outlook-changed")
        title = self.session.title()
        if meeting is not None:
            self.meeting_lbl.setText(f"📅 {title[:40]}")
            self.status_lbl.setText(f"new meeting: {title}")
        else:
            self.meeting_lbl.setText("📅 Ad-hoc")
            self.status_lbl.setText("no scheduled meeting — ad-hoc session")
        # Mirror to the Outlook tab if present
        if hasattr(self, "outlook_tab"):
            self.outlook_tab.notify_meeting_changed(meeting)
        # Pause transcription if user wants quiet outside meetings
        if self.transcribe_worker is not None:
            pause_outside = bool(self.cfg.get("pause_when_no_meeting", False))
            self.transcribe_worker.paused = (pause_outside and meeting is None)
            self.pause_btn.setChecked(self.transcribe_worker.paused)

    def _clear_session_caches(self, old_session):
        """Cleanup hook: wipe UI panes + LLM/whisper-side scratch state so the
        next meeting starts with a clean slate. Runs AFTER the old session has
        been written to disk."""
        # Clear visible UI
        try:
            self.transcript_box.clear()
            self.suggestion_box.clear()
            self.insight_box.clear()
            self.answer_box.clear()
            # Block signal so we don't re-mirror the cleared notes back into
            # the freshly created session.
            self.notes_box.blockSignals(True)
            self.notes_box.clear()
            self.notes_box.blockSignals(False)
        except Exception:
            pass
        # Reset streaming buffers
        self._suggest_buffer = ""
        self._answer_buffer = ""
        self._answer_question = ""
        self._insight_buffer = ""
        # Drop any in-flight worker scratch
        try:
            if self.suggest_worker:
                self.suggest_worker.last_words_seen = 0  # type: ignore[attr-defined]
        except Exception:
            pass
        # Force a fresh assistant context (drops any model-side conversation
        # state without reloading weights).
        try:
            if self.assistant and hasattr(self.assistant, "reset_state"):
                self.assistant.reset_state()
        except Exception:
            pass

    def _restart_autosave(self):
        secs = int(self.cfg.get("autosave_every_seconds", 0))
        self._autosave_timer.stop()
        if secs > 0:
            self._autosave_timer.start(secs * 1000)

    # ------------------------------------------------------------------ onenote
    def on_send_to_onenote(self):
        if not self.assistant:
            return
        if not self.cfg.get("onenote_enabled", True):
            QtWidgets.QMessageBox.information(
                self, "OneNote disabled",
                "Enable OneNote export in Settings → OneNote first.")
            return

        # Single-notebook mode: notebook is the "tab", each meeting becomes
        # its own section. We default the title to the active session subject
        # so meetings rotated by the Outlook poller export with the right name.
        sess = self.session.active()
        default_title = (
            getattr(sess, "title", None)
            or self.cfg.get("onenote_default_title", "Meeting")
        )
        # Fallback section (legacy mode only)
        section = (self.cfg.get("onenote_section") or "").strip()
        if not section and self.cfg.get("onenote_use_mode_as_section", True):
            mode = self.cfg.get("mode", "default")
            section = mode if mode != "default" else "Meetings"
        if not section:
            section = "Meetings"

        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Send to OneNote")
        dlg.resize(460, 240)
        f = QtWidgets.QFormLayout(dlg)
        title_in = QtWidgets.QLineEdit(default_title)
        title_in.selectAll()
        notebook_in = QtWidgets.QLineEdit(self.cfg.get("onenote_notebook", ""))
        notebook_in.setPlaceholderText("(blank = default notebook)")
        section_per_meeting_cb = QtWidgets.QCheckBox(
            "New section per meeting (recommended)")
        section_per_meeting_cb.setToolTip(
            "When on, the notebook above is the single tab for all meetings, "
            "and each meeting becomes its own section under it. "
            "When off, all meetings share the section below.")
        section_per_meeting_cb.setChecked(
            bool(self.cfg.get("onenote_section_per_meeting", True)))
        section_in = QtWidgets.QLineEdit(section)
        section_in.setEnabled(not section_per_meeting_cb.isChecked())
        section_per_meeting_cb.toggled.connect(
            lambda v: section_in.setEnabled(not v))
        include_tx = QtWidgets.QCheckBox("Include full transcript on the page")
        include_tx.setChecked(bool(self.cfg.get("onenote_include_transcript", True)))
        f.addRow("Title", title_in)
        f.addRow("Notebook (the tab)", notebook_in)
        f.addRow("", section_per_meeting_cb)
        f.addRow("Section (legacy)", section_in)
        f.addRow("", include_tx)
        bb = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok |
            QtWidgets.QDialogButtonBox.StandardButton.Cancel
        )
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        f.addRow(bb)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return

        title = title_in.text().strip() or default_title
        section_name = section_in.text().strip() or "Meetings"
        notebook = notebook_in.text().strip()
        include_transcript = include_tx.isChecked()
        # Persist user's choice so future exports remember the layout
        self.cfg["onenote_section_per_meeting"] = section_per_meeting_cb.isChecked()
        self.cfg["onenote_notebook"] = notebook
        try:
            save_config_value("onenote_section_per_meeting",
                              section_per_meeting_cb.isChecked())
            save_config_value("onenote_notebook", notebook)
        except Exception:
            pass

        # Reuse the answer pane to show the streaming summary
        self._answer_question = f"📓 OneNote summary: {title} → {section_name}"
        self._answer_buffer = ""
        self.answer_box.setPlainText(f"Q: {self._answer_question}\n\n…generating summary…")
        self.tabs.setCurrentIndex(0)
        self.status_lbl.setText("OneNote: generating summary…")

        worker = OneNoteExportWorker(
            assistant=self.assistant,
            cfg=self.cfg,
            title=title,
            notebook=notebook,
            section=section_name,
            transcript=self.transcript_box.toPlainText(),
            notes=self.notes_box.toPlainText(),
            insights=self.insight_box.toPlainText(),
            include_transcript=include_transcript,
        )
        worker.status.connect(self.set_status)
        worker.summary_token.connect(self._on_answer_token)  # reuse stream UI
        worker.finished_ok.connect(self._on_onenote_ok)
        worker.failed.connect(self._on_onenote_failed)
        worker.finished.connect(worker.deleteLater)
        worker.start()
        self._onenote_worker = worker

    def _on_onenote_ok(self, page_id: str, label: str):
        self.status_lbl.setText(f"📓 OneNote page created: {label}")
        try:
            self._tray_icon.showMessage(
                "Meeting Agent — OneNote",
                f"Created page:\n{label}",
                QtWidgets.QSystemTrayIcon.MessageIcon.Information,
                4000,
            )
        except Exception:
            pass

    def _on_onenote_failed(self, msg: str):
        self.status_lbl.setText(f"OneNote: {msg}")
        QtWidgets.QMessageBox.warning(self, "OneNote export failed", msg)

    # ------------------------------------------------------------------ pause
    def on_pause_toggled(self, checked: bool):
        if self.transcribe_worker:
            self.transcribe_worker.paused = checked
        self.pause_btn.setText("▶ Resume" if checked else "⏸ Pause")
        self.status_lbl.setText("paused" if checked else "listening")

    # ------------------------------------------------------------------ visibility
    def toggle_visible(self):
        self.setVisible(not self.isVisible())

    def set_status(self, msg: str):
        self.status_lbl.setText(msg)

    # ------------------------------------------------------------------ drag-drop
    def dragEnterEvent(self, e: QtGui.QDragEnterEvent):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e: QtGui.QDropEvent):
        added = []
        for url in e.mimeData().urls():
            p = Path(url.toLocalFile())
            if p.suffix.lower() in {".md", ".txt"} and p.is_file():
                dst = CONTEXT_DIR / p.name
                CONTEXT_DIR.mkdir(exist_ok=True)
                try:
                    dst.write_text(p.read_text(encoding="utf-8", errors="ignore"),
                                   encoding="utf-8")
                    added.append(p.name)
                except Exception as ex:
                    self.status_lbl.setText(f"drop failed for {p.name}: {ex}")
        if added and self.assistant:
            # rebuild assistant context
            ctx_dir, sp = resolve_mode_paths(self.cfg.get("mode", "default"))
            self._rebuild_assistant_ctx(ctx_dir, sp)
            self.status_lbl.setText(f"added to context: {', '.join(added)}")

    def _rebuild_assistant_ctx(self, ctx_dir: Path, sp: Path):
        # Cheapest path: rebuild the Assistant with same settings
        self.assistant = Assistant(
            host=self.cfg["ollama_host"],
            suggest_model=self.cfg["ollama_suggest_model"],
            answer_model=self.cfg["ollama_answer_model"],
            context_dir=ctx_dir,
            system_prompt_path=sp,
            num_ctx_suggest=self.cfg.get("ollama_num_ctx_suggest", 2048),
            num_ctx_answer=self.cfg.get("ollama_num_ctx_answer", 8192),
            temperature_suggest=self.cfg.get("ollama_temperature_suggest", 0.4),
            temperature_answer=self.cfg.get("ollama_temperature_answer", 0.2),
            max_suggestion_chars=self.cfg.get("max_suggestion_chars", 500),
            keep_alive=self.cfg.get("ollama_keep_alive", "30m"),
            answer_context_chars=self.cfg.get("answer_context_chars", 12_000),
        )

    # ------------------------------------------------------------------ settings
    def open_settings(self):
        dlg = SettingsDialog(CONFIG_PATH, self.cfg, self)
        dlg.applied.connect(self.apply_settings)
        dlg.request_restart.connect(self.request_restart)
        dlg.exec()

    def apply_settings(self, new_cfg: Dict[str, Any]):
        old_mode = self.cfg.get("mode", "default")
        self.cfg = new_cfg
        self.apply_appearance(new_cfg)
        self.mode_lbl.setText(f"mode: {new_cfg.get('mode','default')}")

        # Rebuild assistant if anything LLM-side changed (cheap).
        ctx_dir, sp = resolve_mode_paths(new_cfg.get("mode", "default"))
        self._rebuild_assistant_ctx(ctx_dir, sp)

        # If mode changed, kick off warm-up for the new persona.
        if new_cfg.get("mode") != old_mode and self.assistant:
            self.assistant.warm_up_async()

        self._restart_autosave()
        self.status_lbl.setText("settings applied")

    def request_restart(self):
        self._restart_requested = True
        self.close()

    # ------------------------------------------------------------------ close
    def closeEvent(self, ev):
        if (self.cfg.get("minimize_to_tray", True) and not self._restart_requested
                and getattr(self, "_tray_icon", None) is not None
                and self._tray_icon.isVisible()):
            ev.ignore()
            self.hide()
            self._tray_icon.showMessage("Meeting Agent",
                                        "Still listening. Right-click the tray icon to quit.",
                                        QtWidgets.QSystemTrayIcon.MessageIcon.Information,
                                        2000)
            return
        if self.transcribe_worker:
            self.transcribe_worker.stop()
        if self.suggest_worker:
            self.suggest_worker.stop()
        if self.insight_worker:
            self.insight_worker.stop()
        if self.poller_worker:
            self.poller_worker.stop()
        # Final save of whatever's in the active session before exit
        try:
            self.session.set_notes(self.notes_box.toPlainText())
            self.session.set_insights(self.insight_box.toPlainText())
            self.session.save_now(reason="shutdown")
        except Exception:
            pass
        ev.accept()


# =============================================================== global hotkeys
def install_global_hotkeys(win: MainWindow):
    """Use the `keyboard` library to register global hotkeys that work even
    when Teams has focus. Fails gracefully on permission errors."""
    try:
        import keyboard
    except Exception as e:
        win.set_status(f"global hotkeys disabled: {e}")
        return

    def safe_call(slot):
        QtCore.QMetaObject.invokeMethod(win, slot, QtCore.Qt.ConnectionType.QueuedConnection)

    try:
        keyboard.add_hotkey("ctrl+shift+space", lambda: safe_call("on_force_suggest"))
        keyboard.add_hotkey("ctrl+shift+q",     lambda: QtCore.QMetaObject.invokeMethod(
            win.ask_input, "setFocus", QtCore.Qt.ConnectionType.QueuedConnection) or safe_call("toggle_visible") and None)
        keyboard.add_hotkey("ctrl+shift+m",     lambda: safe_call("on_ptt_ask"))
        keyboard.add_hotkey("ctrl+shift+n",     lambda: safe_call("on_quick_note"))
        keyboard.add_hotkey("ctrl+shift+h",     lambda: safe_call("toggle_visible"))
        keyboard.add_hotkey("ctrl+shift+i",     lambda: safe_call("on_force_insight"))
    except Exception as e:
        win.set_status(f"global hotkeys partial: {e}")


# =============================================================== tray
def install_tray(app: QtWidgets.QApplication, win: MainWindow):
    if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
        return None
    icon = app.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MediaPlay)
    tray = QtWidgets.QSystemTrayIcon(icon, app)
    tray.setToolTip("Meeting Agent — listening")
    menu = QtWidgets.QMenu()
    a_show = menu.addAction("Show / Hide")
    a_show.triggered.connect(win.toggle_visible)
    a_suggest = menu.addAction("Suggest now")
    a_suggest.triggered.connect(win.on_force_suggest)
    a_ptt = menu.addAction("Ask by voice (PTT)")
    a_ptt.triggered.connect(win.on_ptt_ask)
    a_settings = menu.addAction("Settings…")
    a_settings.triggered.connect(win.open_settings)
    menu.addSeparator()
    a_quit = menu.addAction("Quit")
    a_quit.triggered.connect(lambda: (setattr(win, "_restart_requested", True), win.close(), app.quit()))
    tray.setContextMenu(menu)
    tray.activated.connect(lambda r: win.toggle_visible() if r == QtWidgets.QSystemTrayIcon.ActivationReason.Trigger else None)
    tray.show()
    win._tray_icon = tray
    return tray


# =============================================================== entry
def main():
    cfg = load_config()

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("MeetingAgent")
    app.setQuitOnLastWindowClosed(False)

    win = MainWindow(cfg)
    win.show()
    win.raise_()
    win.activateWindow()
    win.set_status("loading whisper…")
    app.processEvents()

    try:
        transcriber = Transcriber(
            model_size=cfg.get("whisper_model", "small.en"),
            device=cfg.get("whisper_device", "auto"),
            compute_type=cfg.get("whisper_compute_type", "auto"),
            beam_size=cfg.get("whisper_beam_size", 1),
            vad_filter=cfg.get("whisper_vad_filter", True),
        )
    except Exception as e:
        QtWidgets.QMessageBox.critical(
            win, "Whisper failed",
            f"Could not load faster-whisper.\n\n{e}\n\n"
            "Try whisper_device: cpu / whisper_compute_type: int8 in config.yaml.",
        )
        return
    win.transcriber = transcriber

    win.set_status("connecting to ollama + warming models…")
    app.processEvents()

    ctx_dir, sp = resolve_mode_paths(cfg.get("mode", "default"))
    assistant = Assistant(
        host=cfg["ollama_host"],
        suggest_model=cfg["ollama_suggest_model"],
        answer_model=cfg["ollama_answer_model"],
        context_dir=ctx_dir,
        system_prompt_path=sp,
        num_ctx_suggest=cfg.get("ollama_num_ctx_suggest", 2048),
        num_ctx_answer=cfg.get("ollama_num_ctx_answer", 8192),
        temperature_suggest=cfg.get("ollama_temperature_suggest", 0.4),
        temperature_answer=cfg.get("ollama_temperature_answer", 0.2),
        max_suggestion_chars=cfg.get("max_suggestion_chars", 500),
        keep_alive=cfg.get("ollama_keep_alive", "30m"),
        answer_context_chars=cfg.get("answer_context_chars", 12_000),
    )
    win.assistant = assistant

    def _on_warm(msg: str):
        QtCore.QMetaObject.invokeMethod(
            win.status_lbl, "setText", QtCore.Qt.ConnectionType.QueuedConnection,
            QtCore.Q_ARG(str, msg),
        )
    assistant.warm_up_async(on_done=_on_warm)

    capture = LoopbackCapture(
        sample_rate=cfg.get("sample_rate", 16000),
        chunk_seconds=cfg.get("chunk_seconds", 3.0),
        device_substring=cfg.get("loopback_device"),
    )
    capture.start()
    win.capture = capture

    win.transcribe_worker = TranscribeWorker(capture, transcriber)
    win.transcribe_worker.new_text.connect(win.append_transcript)
    win.transcribe_worker.status.connect(win.set_status)
    win.transcribe_worker.start()

    win.suggest_worker = SuggestWorker(
        get_assistant=lambda: win.assistant,
        get_tail=win.get_tail,
        get_interval=lambda: float(win.cfg.get("suggest_every_seconds", 25)),
        get_min_words=lambda: int(win.cfg.get("suggest_min_new_words", 12)),
    )
    win.suggest_worker.started_thinking.connect(win.on_suggest_started)
    win.suggest_worker.token.connect(win.on_suggest_token)
    win.suggest_worker.finished_one.connect(win.on_suggest_done)
    win.suggest_worker.start()

    win.insight_worker = InsightWorker(
        get_assistant=lambda: win.assistant,
        get_tail=win.get_tail,
        get_interval=lambda: int(win.cfg.get("insight_every_seconds", 90)),
    )
    win.insight_worker.started_thinking.connect(win.on_insight_started)
    win.insight_worker.token.connect(win.on_insight_token)
    win.insight_worker.finished_one.connect(win.on_insight_done)
    win.insight_worker.start()

    # Outlook calendar poller — auto-rotates the transcript session whenever
    # the user moves between scheduled meetings (or out to ad-hoc).
    if cfg.get("outlook_poll_enabled", True) and OUTLOOK_AVAILABLE:
        win.poller_worker = MeetingPollerWorker(
            get_interval=lambda: int(win.cfg.get("outlook_poll_seconds", 30)),
            get_grace_before=lambda: int(win.cfg.get("outlook_grace_before_minutes", 2)),
            get_grace_after=lambda: int(win.cfg.get("outlook_grace_after_minutes", 5)),
        )
        win.poller_worker.meeting_changed.connect(win.on_meeting_changed)
        win.poller_worker.status.connect(win.set_status)
        win.poller_worker.start()
    elif not OUTLOOK_AVAILABLE:
        win.set_status("Outlook unavailable — meeting auto-rotation disabled")

    win.set_status(
        f"listening — whisper {transcriber.info()} | "
        f"suggest:{cfg['ollama_suggest_model']} | ask:{cfg['ollama_answer_model']}"
    )

    install_tray(app, win)
    if cfg.get("global_hotkeys", True):
        install_global_hotkeys(win)

    win._restart_autosave()

    rc = app.exec()
    capture.stop()

    if win._restart_requested:
        # Re-launch ourselves
        os.execv(sys.executable, [sys.executable, str(ROOT / "main.py")])

    sys.exit(rc)


if __name__ == "__main__":
    main()
