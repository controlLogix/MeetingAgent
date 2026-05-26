"""
About tab — author info, contact, links, runtime diagnostics.

Self-contained QWidget. Construct with a `cfg` dict (live config).
"""
from __future__ import annotations

import platform
import sys
from datetime import datetime
from pathlib import Path

from PyQt6 import QtCore, QtGui, QtWidgets


APP_NAME = "Meeting Agent"
APP_VERSION = "1.0.0"
AUTHOR = "Nick Klute"
AUTHOR_EMAIL = "nick@nickklute.com"
GITHUB_URL = "https://github.com/ControlLogix"
WEBSITE_URL = "https://nickklute.com"


class AboutTab(QtWidgets.QWidget):
    def __init__(self, cfg: dict, root_dir: Path, parent=None):
        super().__init__(parent)
        self._cfg = cfg
        self._root = root_dir
        self._build_ui()

    def _build_ui(self):
        outer = QtWidgets.QVBoxLayout(self)

        # Header card
        head = QtWidgets.QFrame()
        head.setStyleSheet(
            "QFrame { background:#1f2326; border:1px solid #2a2f33; border-radius:8px; }"
        )
        hl = QtWidgets.QVBoxLayout(head)
        title = QtWidgets.QLabel(f"<b style='font-size:18pt'>🎙 {APP_NAME}</b>")
        subtitle = QtWidgets.QLabel(
            f"<span style='color:#9aa0a6'>v{APP_VERSION} · "
            "Local-first AI meeting copilot</span>"
        )
        blurb = QtWidgets.QLabel(
            "Real-time speech transcription, on-the-fly LLM suggestions, "
            "Outlook-aware per-meeting transcripts, and one-click OneNote "
            "export — all running on your own machine. No cloud, no telemetry, "
            "no SaaS subscriptions."
        )
        blurb.setWordWrap(True)
        hl.addWidget(title)
        hl.addWidget(subtitle)
        hl.addWidget(blurb)
        outer.addWidget(head)

        # Two-column area: author / system
        cols = QtWidgets.QHBoxLayout()
        outer.addLayout(cols, 1)

        # ---- Author / contact ----
        author_box = QtWidgets.QGroupBox("Author")
        af = QtWidgets.QFormLayout(author_box)
        af.addRow("Name:", QtWidgets.QLabel(f"<b>{AUTHOR}</b>"))
        email_lbl = QtWidgets.QLabel(
            f"<a href='mailto:{AUTHOR_EMAIL}' style='color:#6c8eef'>{AUTHOR_EMAIL}</a>"
        )
        email_lbl.setOpenExternalLinks(True)
        af.addRow("Email:", email_lbl)
        gh_lbl = QtWidgets.QLabel(
            f"<a href='{GITHUB_URL}' style='color:#6c8eef'>{GITHUB_URL}</a>"
        )
        gh_lbl.setOpenExternalLinks(True)
        af.addRow("GitHub:", gh_lbl)
        site_lbl = QtWidgets.QLabel(
            f"<a href='{WEBSITE_URL}' style='color:#6c8eef'>{WEBSITE_URL}</a>"
        )
        site_lbl.setOpenExternalLinks(True)
        af.addRow("Website:", site_lbl)

        # Quick action buttons
        ab = QtWidgets.QHBoxLayout()
        copy_email_btn = QtWidgets.QPushButton("📋 Copy email")
        copy_email_btn.clicked.connect(self._copy_email)
        report_btn = QtWidgets.QPushButton("🐛 Report a bug")
        report_btn.clicked.connect(self._open_bug_report)
        donate_btn = QtWidgets.QPushButton("☕ Buy me a coffee")
        donate_btn.clicked.connect(
            lambda: QtGui.QDesktopServices.openUrl(
                QtCore.QUrl("https://www.buymeacoffee.com/nickklute")))
        ab.addWidget(copy_email_btn)
        ab.addWidget(report_btn)
        ab.addWidget(donate_btn)
        af.addRow("", self._wrap(ab))
        cols.addWidget(author_box, 1)

        # ---- System / runtime ----
        sys_box = QtWidgets.QGroupBox("Runtime")
        sf = QtWidgets.QFormLayout(sys_box)
        sf.addRow("Python:", QtWidgets.QLabel(
            f"{sys.version.split()[0]} ({platform.architecture()[0]})"))
        sf.addRow("Platform:", QtWidgets.QLabel(
            f"{platform.system()} {platform.release()}"))
        try:
            from PyQt6.QtCore import QT_VERSION_STR, PYQT_VERSION_STR
            sf.addRow("Qt / PyQt:",
                      QtWidgets.QLabel(f"{QT_VERSION_STR} / {PYQT_VERSION_STR}"))
        except Exception:
            pass
        sf.addRow("Mode:", QtWidgets.QLabel(self._cfg.get("mode", "default")))
        sf.addRow("LLM (suggest):",
                  QtWidgets.QLabel(self._cfg.get("ollama_suggest_model", "?")))
        sf.addRow("LLM (answer):",
                  QtWidgets.QLabel(self._cfg.get("ollama_answer_model", "?")))
        sf.addRow("Whisper:",
                  QtWidgets.QLabel(self._cfg.get("whisper_model", "?")))
        sf.addRow("Install path:",
                  QtWidgets.QLabel(f"<code>{self._root}</code>"))
        sf.addRow("Started:",
                  QtWidgets.QLabel(datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        cols.addWidget(sys_box, 1)

        # ---- Stack: license / privacy / shortcuts ----
        stack_row = QtWidgets.QHBoxLayout()
        outer.addLayout(stack_row, 2)

        # Privacy / what runs locally
        priv_box = QtWidgets.QGroupBox("Privacy & data")
        pl = QtWidgets.QVBoxLayout(priv_box)
        pl.addWidget(QtWidgets.QLabel(
            "<ul>"
            "<li>🎤 Audio is captured from your loopback device and "
            "transcribed by <b>faster-whisper</b> on your CPU/GPU. "
            "Audio bytes never leave the machine.</li>"
            "<li>🧠 LLM calls go to your local Ollama instance "
            "(<code>http://localhost:11434</code> by default).</li>"
            "<li>📅 Outlook calendar reads use the local desktop COM API. "
            "No Microsoft Graph, no Azure app registration.</li>"
            "<li>📓 OneNote writes use the local desktop COM API.</li>"
            "<li>💾 Transcripts/notes/insights are written to "
            "<code>./transcripts/</code>. Cache files older than the "
            "configured TTL are swept on each meeting boundary.</li>"
            "<li>📡 No telemetry. No analytics. No phoning home.</li>"
            "</ul>"
        ))
        pl.itemAt(0).widget().setWordWrap(True)
        stack_row.addWidget(priv_box, 2)

        # Shortcuts
        sc_box = QtWidgets.QGroupBox("Keyboard shortcuts")
        sl = QtWidgets.QVBoxLayout(sc_box)
        sc_table = QtWidgets.QTextEdit()
        sc_table.setReadOnly(True)
        sc_table.setHtml("""
            <table cellpadding='3'>
              <tr><td><b>Ctrl+Q</b></td><td>focus Ask box</td></tr>
              <tr><td><b>Ctrl+Space</b></td><td>force suggestion</td></tr>
              <tr><td><b>Ctrl+S</b></td><td>save transcript</td></tr>
              <tr><td><b>Ctrl+N</b></td><td>quick note</td></tr>
              <tr><td><b>Ctrl+M</b></td><td>push-to-talk ask</td></tr>
              <tr><td><b>Ctrl+F</b></td><td>search transcript</td></tr>
              <tr><td><b>Ctrl+I</b></td><td>force insights extract</td></tr>
              <tr><td><b>Ctrl+E</b></td><td>send to OneNote</td></tr>
              <tr><td><b>Ctrl+H</b></td><td>show / hide window</td></tr>
              <tr><td colspan='2'><i>Global (work even when Teams has focus):</i></td></tr>
              <tr><td><b>Ctrl+Shift+Space</b></td><td>force suggestion</td></tr>
              <tr><td><b>Ctrl+Shift+M</b></td><td>push-to-talk ask</td></tr>
              <tr><td><b>Ctrl+Shift+N</b></td><td>quick note</td></tr>
              <tr><td><b>Ctrl+Shift+H</b></td><td>show / hide window</td></tr>
              <tr><td><b>Ctrl+Shift+I</b></td><td>force insights extract</td></tr>
            </table>
        """)
        sl.addWidget(sc_table)
        stack_row.addWidget(sc_box, 2)

        # ---- Bottom row: open folders + license ----
        bot = QtWidgets.QHBoxLayout()
        open_install = QtWidgets.QPushButton("📂 Open install folder")
        open_install.clicked.connect(lambda: self._open_path(self._root))
        open_logs = QtWidgets.QPushButton("📜 Open crash log")
        open_logs.clicked.connect(
            lambda: self._open_path(self._root / "crash.log"))
        open_tx = QtWidgets.QPushButton("📁 Open transcripts folder")
        open_tx.clicked.connect(lambda: self._open_path(self._root / "transcripts"))
        copy_diag = QtWidgets.QPushButton("📋 Copy diagnostics")
        copy_diag.clicked.connect(self._copy_diagnostics)
        bot.addWidget(open_install)
        bot.addWidget(open_tx)
        bot.addWidget(open_logs)
        bot.addWidget(copy_diag)
        bot.addStretch(1)
        outer.addLayout(bot)

        legal = QtWidgets.QLabel(
            f"<span style='color:#7a8088;font-size:9pt'>"
            f"© {datetime.now().year} {AUTHOR}. Distributed for personal use. "
            f"Provided as-is, no warranty. "
            f"Built with PyQt6, faster-whisper, Ollama, and pywin32."
            f"</span>"
        )
        legal.setWordWrap(True)
        legal.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(legal)

    # ----------------- helpers
    def _wrap(self, layout) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        w.setLayout(layout)
        return w

    def _copy_email(self):
        QtWidgets.QApplication.clipboard().setText(AUTHOR_EMAIL)
        QtWidgets.QToolTip.showText(
            QtGui.QCursor.pos(), "email copied", self, QtCore.QRect(), 1500)

    def _open_bug_report(self):
        body = (
            f"App: {APP_NAME} v{APP_VERSION}%0D%0A"
            f"OS: {platform.system()} {platform.release()}%0D%0A"
            f"Python: {sys.version.split()[0]}%0D%0A"
            f"Mode: {self._cfg.get('mode','default')}%0D%0A"
            f"%0D%0ADescribe what happened:%0D%0A"
        )
        url = f"mailto:{AUTHOR_EMAIL}?subject=Meeting%20Agent%20bug%20report&body={body}"
        QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))

    def _open_path(self, p: Path):
        try:
            import os as _os
            if not p.exists() and p.is_dir():
                p.mkdir(parents=True, exist_ok=True)
            _os.startfile(str(p))  # type: ignore[attr-defined]
        except Exception:
            pass

    def _copy_diagnostics(self):
        from PyQt6.QtCore import QT_VERSION_STR, PYQT_VERSION_STR
        text = (
            f"{APP_NAME} v{APP_VERSION}\n"
            f"Author: {AUTHOR} <{AUTHOR_EMAIL}>\n"
            f"GitHub: {GITHUB_URL}\n"
            f"OS: {platform.system()} {platform.release()} ({platform.architecture()[0]})\n"
            f"Python: {sys.version.split()[0]}\n"
            f"Qt/PyQt: {QT_VERSION_STR} / {PYQT_VERSION_STR}\n"
            f"Mode: {self._cfg.get('mode','default')}\n"
            f"Whisper: {self._cfg.get('whisper_model','?')} "
            f"({self._cfg.get('whisper_device','auto')}/"
            f"{self._cfg.get('whisper_compute_type','auto')})\n"
            f"LLM suggest: {self._cfg.get('ollama_suggest_model','?')}\n"
            f"LLM answer:  {self._cfg.get('ollama_answer_model','?')}\n"
            f"Install: {self._root}\n"
        )
        QtWidgets.QApplication.clipboard().setText(text)
