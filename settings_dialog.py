"""
Settings dialog for MeetingAgent.

- Reads/writes config.yaml in place.
- Most settings hot-apply (LLM models, suggestion cadence, RAG budget,
  insight extraction interval, mode/persona, opacity, always-on-top).
- Whisper model / device / chunk size require a restart — the dialog flags
  these with a small note, and adds a Restart button that re-launches
  the app with the new config.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List

import html as _html

def html_escape(s: str) -> str:
    return _html.escape(s)

import yaml
from PyQt6 import QtCore, QtGui, QtWidgets


# --- known LLM presets, ordered fast → smart ----------------------------------
SUGGEST_MODEL_PRESETS = [
    "qwen2.5:1.5b-instruct-q4_K_M",
    "qwen2.5:3b-instruct-q4_K_M",
    "llama3.2:3b-instruct-q4_K_M",
    "llama3.1:8b-instruct-q4_K_M",
]

ANSWER_MODEL_PRESETS = [
    "qwen2.5:7b-instruct-q4_K_M",
    "llama3.1:8b-instruct-q4_K_M",
    "qwen2.5:14b-instruct-q4_K_M",
    "llama3.1:70b-instruct-q4_K_M",
]

WHISPER_MODELS = [
    "tiny.en", "base.en", "small.en", "distil-small.en",
    "medium.en", "distil-medium.en", "large-v3",
]


class SettingsDialog(QtWidgets.QDialog):
    """Modal-ish settings editor. Emits `applied(dict)` with the new config
    when the user hits Apply or Save (Save also persists to disk)."""

    applied = QtCore.pyqtSignal(dict)
    request_restart = QtCore.pyqtSignal()

    def __init__(self, config_path: Path, current_cfg: Dict[str, Any], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Meeting Agent — Settings")
        self.resize(620, 720)
        self.config_path = config_path
        self.cfg = dict(current_cfg)  # working copy

        tabs = QtWidgets.QTabWidget(self)
        tabs.addTab(self._tab_general(), "General")
        tabs.addTab(self._tab_llm(), "LLM")
        tabs.addTab(self._tab_audio(), "Audio / Whisper")
        tabs.addTab(self._tab_behavior(), "Behavior")
        tabs.addTab(self._tab_appearance(), "Appearance")
        tabs.addTab(self._tab_modes(), "Modes / Persona")
        tabs.addTab(self._tab_onenote(), "OneNote")

        # Footer
        btn_apply = QtWidgets.QPushButton("Apply")
        btn_apply.clicked.connect(self._on_apply)
        btn_save = QtWidgets.QPushButton("Save")
        btn_save.setDefault(True)
        btn_save.clicked.connect(self._on_save)
        btn_cancel = QtWidgets.QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_restart = QtWidgets.QPushButton("Save && Restart")
        btn_restart.clicked.connect(self._on_save_restart)

        bot = QtWidgets.QHBoxLayout()
        bot.addWidget(QtWidgets.QLabel(f"<i>{self.config_path}</i>"))
        bot.addStretch(1)
        bot.addWidget(btn_cancel)
        bot.addWidget(btn_apply)
        bot.addWidget(btn_save)
        bot.addWidget(btn_restart)

        v = QtWidgets.QVBoxLayout(self)
        v.addWidget(tabs, 1)
        v.addLayout(bot)

    # ------------------------------------------------------------------ tabs
    def _tab_general(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        f = QtWidgets.QFormLayout(w)

        self.window_title = QtWidgets.QLineEdit(self.cfg.get("window_title", "Meeting Agent"))
        f.addRow("Window title", self.window_title)

        self.always_on_top = QtWidgets.QCheckBox()
        self.always_on_top.setChecked(bool(self.cfg.get("window_always_on_top", True)))
        f.addRow("Always on top", self.always_on_top)

        self.opacity = self._pct_slider("window_opacity", 0.5, 1.0, 0.94, "%")
        f.addRow("Opacity", self.opacity["w"])

        self.global_hotkeys = QtWidgets.QCheckBox(
            "Use global hotkeys (Ctrl+Shift+Space suggest, Ctrl+Shift+Q ask, Ctrl+Shift+N note, Ctrl+Shift+H hide)"
        )
        self.global_hotkeys.setChecked(bool(self.cfg.get("global_hotkeys", True)))
        f.addRow("Hotkeys", self.global_hotkeys)

        self.minimize_to_tray = QtWidgets.QCheckBox(
            "Hide to system tray instead of closing"
        )
        self.minimize_to_tray.setChecked(bool(self.cfg.get("minimize_to_tray", True)))
        f.addRow("System tray", self.minimize_to_tray)

        return w

    def _tab_llm(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        f = QtWidgets.QFormLayout(w)

        self.ollama_host = QtWidgets.QLineEdit(self.cfg.get("ollama_host", "http://localhost:11434"))
        f.addRow("Ollama host", self.ollama_host)

        self.suggest_model = self._combo(SUGGEST_MODEL_PRESETS, self.cfg.get("ollama_suggest_model", SUGGEST_MODEL_PRESETS[1]))
        f.addRow("Suggest model (small, fast)", self.suggest_model)

        self.answer_model = self._combo(ANSWER_MODEL_PRESETS, self.cfg.get("ollama_answer_model", ANSWER_MODEL_PRESETS[1]))
        f.addRow("Answer model (Ask box)", self.answer_model)

        self.keep_alive = QtWidgets.QLineEdit(self.cfg.get("ollama_keep_alive", "30m"))
        f.addRow("Keep-alive (e.g. 30m, -1)", self.keep_alive)

        self.num_ctx_suggest = self._spin(512, 8192, int(self.cfg.get("ollama_num_ctx_suggest", 2048)))
        f.addRow("num_ctx (suggest)", self.num_ctx_suggest)

        self.num_ctx_answer = self._spin(2048, 32768, int(self.cfg.get("ollama_num_ctx_answer", 8192)))
        f.addRow("num_ctx (answer)", self.num_ctx_answer)

        self.temp_suggest = self._dspin(0.0, 1.5, 0.05, float(self.cfg.get("ollama_temperature_suggest", 0.4)))
        f.addRow("temperature (suggest)", self.temp_suggest)

        self.temp_answer = self._dspin(0.0, 1.5, 0.05, float(self.cfg.get("ollama_temperature_answer", 0.2)))
        f.addRow("temperature (answer)", self.temp_answer)

        self.answer_ctx_chars = self._spin(2_000, 60_000, int(self.cfg.get("answer_context_chars", 12_000)), 1_000)
        f.addRow("Ask context budget (chars)", self.answer_ctx_chars)

        return w

    def _tab_audio(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        f = QtWidgets.QFormLayout(w)

        self.whisper_model = self._combo(WHISPER_MODELS, self.cfg.get("whisper_model", "small.en"))
        f.addRow("Whisper model", self.whisper_model)

        self.whisper_device = self._combo(["auto", "cuda", "cpu"], self.cfg.get("whisper_device", "auto"))
        f.addRow("Device", self.whisper_device)

        self.whisper_compute_type = self._combo(
            ["auto", "float16", "int8_float16", "int8", "float32"],
            self.cfg.get("whisper_compute_type", "auto"),
        )
        f.addRow("Compute type", self.whisper_compute_type)

        self.chunk_seconds = self._dspin(1.0, 10.0, 0.5, float(self.cfg.get("chunk_seconds", 3.0)))
        f.addRow("Chunk seconds", self.chunk_seconds)

        self.vad_filter = QtWidgets.QCheckBox()
        self.vad_filter.setChecked(bool(self.cfg.get("whisper_vad_filter", True)))
        f.addRow("VAD filter (silence skipping)", self.vad_filter)

        # Loopback device picker — populates with available speakers so users
        # can pick a Bluetooth headset etc. instead of relying on the OS default.
        self.loopback_device = QtWidgets.QComboBox()
        self.loopback_device.setEditable(True)
        self.loopback_device.addItem("(default speaker)")
        try:
            import soundcard as _sc
            for spk in _sc.all_speakers():
                self.loopback_device.addItem(spk.name)
        except Exception:
            pass
        cur_dev = (self.cfg.get("loopback_device") or "").strip()
        if cur_dev:
            self.loopback_device.setCurrentText(cur_dev)
        else:
            self.loopback_device.setCurrentIndex(0)
        f.addRow("Loopback device", self.loopback_device)

        note = QtWidgets.QLabel(
            "<i>Audio/Whisper changes apply on restart. Click "
            "<b>Save &amp; Restart</b> to relaunch.</i>"
        )
        note.setWordWrap(True)
        f.addRow(note)

        return w

    def _tab_behavior(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        f = QtWidgets.QFormLayout(w)

        self.suggest_every_seconds = self._spin(5, 300, int(self.cfg.get("suggest_every_seconds", 25)))
        f.addRow("Suggest every (s)", self.suggest_every_seconds)

        self.suggest_min_new_words = self._spin(1, 200, int(self.cfg.get("suggest_min_new_words", 12)))
        f.addRow("Min new words to trigger", self.suggest_min_new_words)

        self.max_suggestion_chars = self._spin(120, 1500, int(self.cfg.get("max_suggestion_chars", 500)))
        f.addRow("Max suggestion chars", self.max_suggestion_chars)

        self.transcript_keep_seconds = self._spin(60, 7200, int(self.cfg.get("transcript_keep_seconds", 600)))
        f.addRow("Transcript keep (s)", self.transcript_keep_seconds)

        self.insight_every_seconds = self._spin(0, 600, int(self.cfg.get("insight_every_seconds", 90)))
        f.addRow("Insight extraction every (s, 0=off)", self.insight_every_seconds)

        self.autosave_every_seconds = self._spin(0, 3600, int(self.cfg.get("autosave_every_seconds", 120)))
        f.addRow("Autosave transcript every (s, 0=off)", self.autosave_every_seconds)

        self.ptt_seconds = self._dspin(1.0, 30.0, 0.5, float(self.cfg.get("ptt_seconds", 6.0)))
        f.addRow("Push-to-talk capture (s)", self.ptt_seconds)

        return w

    def _tab_appearance(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        f = QtWidgets.QFormLayout(w)

        self.win_w = self._spin(360, 2000, int(self.cfg.get("window_width", 520)), 10)
        f.addRow("Window width", self.win_w)

        self.win_h = self._spin(420, 2000, int(self.cfg.get("window_height", 760)), 10)
        f.addRow("Window height", self.win_h)

        self.font_size = self._spin(8, 18, int(self.cfg.get("font_size", 11)))
        f.addRow("Font size (pt)", self.font_size)

        return w

    def _tab_modes(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)

        v.addWidget(QtWidgets.QLabel(
            "<b>Modes</b> swap the persona prompt + context folder so the agent\n"
            "behaves differently for different meeting types."
        ))

        self.mode_combo = QtWidgets.QComboBox()
        modes = self._discover_modes()
        if not modes:
            modes = ["default"]
        self.mode_combo.addItems(modes)
        cur = self.cfg.get("mode", "default")
        if cur in modes:
            self.mode_combo.setCurrentText(cur)
        v.addWidget(self.mode_combo)

        v.addWidget(QtWidgets.QLabel(
            "<i>To add a mode: create a folder <code>modes/&lt;name&gt;/</code> "
            "containing a <code>system_prompt.md</code> and (optionally) "
            "context <code>.md</code> files. Restart to pick up new modes.</i>"
        ))

        # Quick context drop hint
        v.addStretch(1)
        v.addWidget(QtWidgets.QLabel(
            "Drag-and-drop any <code>.md</code> or <code>.txt</code> file onto "
            "the main window to add it to the active context."
        ))
        return w

    def _tab_onenote(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        f = QtWidgets.QFormLayout(w)

        f.addRow(QtWidgets.QLabel(
            "<b>OneNote export</b> creates a new page after each meeting.<br>"
            "Notebook is the workbook (e.g. <i>Work</i>); Section is the project "
            "(auto-created if missing); Page is the meeting itself."
        ))

        self.onenote_enabled = QtWidgets.QCheckBox("Enable OneNote export")
        self.onenote_enabled.setChecked(bool(self.cfg.get("onenote_enabled", True)))
        f.addRow("Enable", self.onenote_enabled)

        self.onenote_notebook = QtWidgets.QLineEdit(self.cfg.get("onenote_notebook", ""))
        self.onenote_notebook.setPlaceholderText("(blank = first/default notebook)")
        f.addRow("Notebook name", self.onenote_notebook)

        self.onenote_section = QtWidgets.QLineEdit(self.cfg.get("onenote_section", ""))
        self.onenote_section.setPlaceholderText("Project / section name (e.g. LBB01)")
        f.addRow("Section (project)", self.onenote_section)

        self.onenote_use_mode = QtWidgets.QCheckBox(
            "Use the active Mode name as the section if Section is blank"
        )
        self.onenote_use_mode.setChecked(bool(self.cfg.get("onenote_use_mode_as_section", True)))
        f.addRow("", self.onenote_use_mode)

        self.onenote_default_title = QtWidgets.QLineEdit(
            self.cfg.get("onenote_default_title", "Meeting"))
        f.addRow("Default page title", self.onenote_default_title)

        self.onenote_navigate = QtWidgets.QCheckBox("Open the page in OneNote after export")
        self.onenote_navigate.setChecked(bool(self.cfg.get("onenote_navigate_after", True)))
        f.addRow("", self.onenote_navigate)

        self.onenote_include_transcript = QtWidgets.QCheckBox(
            "Include full transcript on the page"
        )
        self.onenote_include_transcript.setChecked(
            bool(self.cfg.get("onenote_include_transcript", True)))
        f.addRow("", self.onenote_include_transcript)

        # Test/refresh
        btn = QtWidgets.QPushButton("Test connection / list notebooks")
        result = QtWidgets.QLabel("")
        result.setWordWrap(True)
        def _test():
            try:
                from onenote_export import list_notebooks
                nbs = list_notebooks()
                result.setText("Found notebooks:<br>" + "<br>".join(
                    f"• {html_escape(n)}" for n, _ in nbs
                ))
            except Exception as e:
                result.setText(f"<span style='color:#c66'>OneNote error: {e}</span>")
        btn.clicked.connect(_test)
        f.addRow(btn, result)

        return w

    # ------------------------------------------------------------------ helpers
    def _combo(self, options: List[str], current: str) -> QtWidgets.QComboBox:
        cb = QtWidgets.QComboBox()
        cb.setEditable(True)
        cb.addItems(options)
        if current and current not in options:
            cb.addItem(current)
        cb.setCurrentText(current or options[0])
        return cb

    def _spin(self, lo: int, hi: int, val: int, step: int = 1) -> QtWidgets.QSpinBox:
        s = QtWidgets.QSpinBox()
        s.setRange(lo, hi)
        s.setSingleStep(step)
        s.setValue(val)
        return s

    def _dspin(self, lo: float, hi: float, step: float, val: float) -> QtWidgets.QDoubleSpinBox:
        s = QtWidgets.QDoubleSpinBox()
        s.setRange(lo, hi)
        s.setSingleStep(step)
        s.setDecimals(2)
        s.setValue(val)
        return s

    def _pct_slider(self, key: str, lo: float, hi: float, default: float, suffix: str):
        sl = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        sl.setRange(int(lo * 100), int(hi * 100))
        v = float(self.cfg.get(key, default))
        sl.setValue(int(v * 100))
        lbl = QtWidgets.QLabel(f"{int(v*100)}{suffix}")
        sl.valueChanged.connect(lambda x: lbl.setText(f"{x}{suffix}"))
        wrap = QtWidgets.QWidget()
        h = QtWidgets.QHBoxLayout(wrap)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(sl, 1)
        h.addWidget(lbl)
        return {"w": wrap, "slider": sl}

    def _discover_modes(self) -> List[str]:
        modes_dir = self.config_path.parent / "modes"
        if not modes_dir.exists():
            return ["default"]
        return ["default"] + sorted(
            d.name for d in modes_dir.iterdir() if d.is_dir() and not d.name.startswith(".")
        )

    # ------------------------------------------------------------------ collect
    def _collect(self) -> Dict[str, Any]:
        c = dict(self.cfg)
        # general
        c["window_title"] = self.window_title.text().strip() or "Meeting Agent"
        c["window_always_on_top"] = self.always_on_top.isChecked()
        c["window_opacity"] = round(self.opacity["slider"].value() / 100.0, 2)
        c["global_hotkeys"] = self.global_hotkeys.isChecked()
        c["minimize_to_tray"] = self.minimize_to_tray.isChecked()
        # llm
        c["ollama_host"] = self.ollama_host.text().strip()
        c["ollama_suggest_model"] = self.suggest_model.currentText().strip()
        c["ollama_answer_model"] = self.answer_model.currentText().strip()
        c["ollama_keep_alive"] = self.keep_alive.text().strip()
        c["ollama_num_ctx_suggest"] = int(self.num_ctx_suggest.value())
        c["ollama_num_ctx_answer"] = int(self.num_ctx_answer.value())
        c["ollama_temperature_suggest"] = float(self.temp_suggest.value())
        c["ollama_temperature_answer"] = float(self.temp_answer.value())
        c["answer_context_chars"] = int(self.answer_ctx_chars.value())
        # audio
        c["whisper_model"] = self.whisper_model.currentText().strip()
        c["whisper_device"] = self.whisper_device.currentText().strip()
        c["whisper_compute_type"] = self.whisper_compute_type.currentText().strip()
        c["chunk_seconds"] = float(self.chunk_seconds.value())
        c["whisper_vad_filter"] = self.vad_filter.isChecked()
        # loopback device — store empty string for "(default)"
        dev_text = self.loopback_device.currentText().strip()
        c["loopback_device"] = "" if dev_text.startswith("(default") else dev_text
        # behavior
        c["suggest_every_seconds"] = int(self.suggest_every_seconds.value())
        c["suggest_min_new_words"] = int(self.suggest_min_new_words.value())
        c["max_suggestion_chars"] = int(self.max_suggestion_chars.value())
        c["transcript_keep_seconds"] = int(self.transcript_keep_seconds.value())
        c["insight_every_seconds"] = int(self.insight_every_seconds.value())
        c["autosave_every_seconds"] = int(self.autosave_every_seconds.value())
        c["ptt_seconds"] = float(self.ptt_seconds.value())
        # appearance
        c["window_width"] = int(self.win_w.value())
        c["window_height"] = int(self.win_h.value())
        c["font_size"] = int(self.font_size.value())
        # mode
        c["mode"] = self.mode_combo.currentText()
        # onenote
        c["onenote_enabled"] = self.onenote_enabled.isChecked()
        c["onenote_notebook"] = self.onenote_notebook.text().strip()
        c["onenote_section"] = self.onenote_section.text().strip()
        c["onenote_use_mode_as_section"] = self.onenote_use_mode.isChecked()
        c["onenote_default_title"] = self.onenote_default_title.text().strip() or "Meeting"
        c["onenote_navigate_after"] = self.onenote_navigate.isChecked()
        c["onenote_include_transcript"] = self.onenote_include_transcript.isChecked()
        return c

    # ------------------------------------------------------------------ actions
    def _on_apply(self):
        c = self._collect()
        self.applied.emit(c)

    def _on_save(self):
        c = self._collect()
        self._write_yaml(c)
        self.applied.emit(c)
        self.accept()

    def _on_save_restart(self):
        c = self._collect()
        self._write_yaml(c)
        self.applied.emit(c)
        self.request_restart.emit()
        self.accept()

    def _write_yaml(self, c: Dict[str, Any]):
        # Round-trip preserve order roughly by writing in the order we collect.
        try:
            self.config_path.write_text(
                yaml.safe_dump(c, sort_keys=False, default_flow_style=False),
                encoding="utf-8",
            )
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "Save failed", f"{e}")
