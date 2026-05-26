"""
Streaming transcription wrapper around faster-whisper.

Key tricks for low latency on a 6 GB RTX 4050:
  - Auto-inject pip-installed CUDA / cuDNN DLLs into PATH (no global CUDA install needed).
  - Default to GPU FP16 with fallback to CPU int8 if CUDA fails.
  - Tiny beam_size=1, condition_on_previous_text=False, no-speech filtering tuned for
    short conversational chunks.
  - Optional `model_size_or_path` so users can drop in distil-whisper for ~5-6x speedup.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np


def _inject_nvidia_dlls():
    """Add pip-installed nvidia DLL dirs to the DLL search path on Windows.

    `pip install nvidia-cudnn-cu12 nvidia-cublas-cu12` puts the .dlls inside
    the venv but ctranslate2 won't find them unless the directories are
    discoverable. We use BOTH `os.add_dll_directory()` (process-wide LoadLibrary
    search) AND prepend to %PATH% — the latter is needed because ctranslate2
    lazily loads `cublas64_12.dll` on first inference from a worker thread,
    and on Windows the per-process DLL search list set via add_dll_directory
    is inherited but PATH-based fallback is what some loaders actually use.
    """
    if sys.platform != "win32":
        return
    try:
        import importlib.util
        added: list[str] = []
        for pkg in ("nvidia.cudnn", "nvidia.cublas", "nvidia.cuda_runtime",
                    "nvidia.cuda_nvrtc", "nvidia.cuda_nvcc"):
            spec = importlib.util.find_spec(pkg)
            if not spec or not spec.submodule_search_locations:
                continue
            for loc in spec.submodule_search_locations:
                bin_dir = Path(loc) / "bin"
                if bin_dir.is_dir():
                    bdir = str(bin_dir)
                    try:
                        os.add_dll_directory(bdir)
                    except Exception:
                        pass
                    added.append(bdir)
        if added:
            current = os.environ.get("PATH", "")
            # prepend (uniquely)
            parts = [p for p in current.split(os.pathsep) if p]
            for d in reversed(added):
                if d not in parts:
                    parts.insert(0, d)
            os.environ["PATH"] = os.pathsep.join(parts)
    except Exception:
        pass


_inject_nvidia_dlls()

from faster_whisper import WhisperModel


class Transcriber:
    def __init__(
        self,
        model_size: str = "small.en",
        device: str = "auto",       # auto | cuda | cpu
        compute_type: str = "auto", # auto = float16 on cuda, int8 on cpu
        beam_size: int = 1,
        vad_filter: bool = True,
    ):
        self.beam_size = beam_size
        self.vad_filter = vad_filter

        # Resolve device + compute_type
        chosen_device, chosen_ct = self._resolve(device, compute_type)
        self.device = chosen_device
        self.compute_type = chosen_ct

        try:
            self.model = WhisperModel(model_size, device=chosen_device,
                                      compute_type=chosen_ct)
        except Exception as e:
            # CUDA cuDNN/cuBLAS load can fail on first run if PATH is wrong.
            # Fall back gracefully to CPU int8.
            if chosen_device == "cuda":
                print(f"[transcriber] CUDA init failed ({e!r}); falling back to CPU",
                      file=sys.stderr, flush=True)
                self.device = "cpu"
                self.compute_type = "int8"
                self.model = WhisperModel(model_size, device="cpu",
                                          compute_type="int8")
            else:
                raise

    @staticmethod
    def _resolve(device: str, ct: str) -> Tuple[str, str]:
        if device == "auto":
            try:
                import ctranslate2
                if ctranslate2.get_cuda_device_count() > 0:
                    device = "cuda"
                else:
                    device = "cpu"
            except Exception:
                device = "cpu"
        if ct == "auto":
            ct = "float16" if device == "cuda" else "int8"
        return device, ct

    # ------------------------------------------------------------------ api
    def _do_transcribe(self, audio_f32: np.ndarray):
        return self.model.transcribe(
            audio_f32,
            beam_size=self.beam_size,
            vad_filter=self.vad_filter,
            language="en",
            condition_on_previous_text=False,
            no_speech_threshold=0.6,
        )

    def _fallback_to_cpu(self, model_size: str = "small.en"):
        print(f"[transcriber] swapping to CPU/int8 after CUDA inference error",
              file=sys.stderr, flush=True)
        self.device = "cpu"
        self.compute_type = "int8"
        self.model = WhisperModel(model_size, device="cpu", compute_type="int8")

    def transcribe(self, audio_f32: np.ndarray) -> str:
        if audio_f32.size == 0:
            return ""
        try:
            segments, _info = self._do_transcribe(audio_f32)
        except (RuntimeError, OSError) as e:
            # cuBLAS / cuDNN late-load failures land here. Swap to CPU and
            # retry this chunk so the user doesn't lose audio.
            msg = str(e).lower()
            if self.device == "cuda" and (
                "cublas" in msg or "cudnn" in msg or "cuda" in msg or
                "library" in msg or "dll" in msg
            ):
                self._fallback_to_cpu()
                segments, _info = self._do_transcribe(audio_f32)
            else:
                raise
        parts: List[str] = []
        for seg in segments:
            text = seg.text.strip()
            if text:
                parts.append(text)
        return " ".join(parts).strip()

    def info(self) -> str:
        return f"{self.device}/{self.compute_type}"
