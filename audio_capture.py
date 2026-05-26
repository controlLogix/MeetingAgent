"""
WASAPI loopback audio capture.

Captures whatever the system speakers are playing (i.e. the Teams call audio)
without needing a virtual cable, a Teams bot, or admin rights.

IMPORTANT: All `soundcard` API calls must happen ON THE CAPTURE THREAD.
soundcard initializes COM as MTA on whatever thread first touches it; Qt
needs STA on the main thread, so doing any soundcard work before
QApplication.exec() will produce:
    QWindowsContext: OleInitialize() failed: "Cannot change thread mode..."
"""
from __future__ import annotations

import queue
import sys
import threading
from typing import Iterator, Optional

import numpy as np


class LoopbackCapture:
    def __init__(
        self,
        sample_rate: int = 16000,
        chunk_seconds: float = 5.0,
        device_substring: Optional[str] = None,
    ):
        self.sample_rate = sample_rate
        self.chunk_seconds = chunk_seconds
        self.frames_per_chunk = int(sample_rate * chunk_seconds)
        self.device_substring = device_substring

        self._q: queue.Queue[np.ndarray] = queue.Queue(maxsize=8)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._device_label: str = "(not started)"
        self._device_label_lock = threading.Lock()
        # Lightweight RMS level (0..1) of the most recent chunk so the UI
        # can show a "I am hearing audio" indicator. Avoids the situation
        # where transcription seems "broken" but in reality nothing is
        # actually playing through the captured device (e.g. user is on
        # a Bluetooth headset that bypasses the default speaker).
        self.last_rms: float = 0.0
        self.error_message: str = ""

    # ------------------------------------------------------------------ utils
    def _select_loopback_mic(self):
        # IMPORTED HERE so soundcard's COM init happens on the capture thread.
        import soundcard as sc

        if self.device_substring:
            for spk in sc.all_speakers():
                if self.device_substring.lower() in spk.name.lower():
                    return sc.get_microphone(id=str(spk.name), include_loopback=True)
            raise RuntimeError(
                f"No loopback device matched substring {self.device_substring!r}"
            )
        default = sc.default_speaker()
        return sc.get_microphone(id=str(default.name), include_loopback=True)

    def device_label(self) -> str:
        with self._device_label_lock:
            return self._device_label

    # ------------------------------------------------------------------ loop
    def _run(self):
        # WASAPI / soundcard requires COM to be initialized on the calling thread.
        # Without this, opening the recorder will trigger an access violation on
        # Windows (exit code 0xC0000005).
        import sys as _sys
        if _sys.platform == "win32":
            try:
                import ctypes as _ct
                # COINIT_APARTMENTTHREADED = 0x2 ; COINIT_DISABLE_OLE1DDE = 0x4
                _ct.windll.ole32.CoInitializeEx(None, 0x2 | 0x4)
            except Exception:
                pass

        try:
            mic = self._select_loopback_mic()
        except Exception as e:
            with self._device_label_lock:
                self._device_label = f"audio init failed: {e}"
                self.error_message = str(e)
            return

        with self._device_label_lock:
            self._device_label = mic.name

        frame = max(1024, int(self.sample_rate * 0.1))
        buf = np.zeros((0, 1), dtype=np.float32)
        try:
            with mic.recorder(samplerate=self.sample_rate, channels=1, blocksize=frame) as rec:
                while not self._stop.is_set():
                    data = rec.record(numframes=frame)
                    if data.ndim == 2 and data.shape[1] > 1:
                        data = data.mean(axis=1, keepdims=True)
                    buf = np.vstack([buf, data])
                    while buf.shape[0] >= self.frames_per_chunk:
                        chunk = buf[: self.frames_per_chunk, 0].copy()
                        buf = buf[self.frames_per_chunk:]
                        # update RMS for UI level meter
                        try:
                            self.last_rms = float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2)))
                        except Exception:
                            pass
                        try:
                            self._q.put_nowait(chunk)
                        except queue.Full:
                            try:
                                self._q.get_nowait()
                            except queue.Empty:
                                pass
                            self._q.put_nowait(chunk)
        except Exception as e:
            with self._device_label_lock:
                self._device_label = f"audio recorder error: {e}"
                self.error_message = str(e)

    # ------------------------------------------------------------------ api
    def start(self):
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="LoopbackCapture", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    def chunks(self, timeout: float = 1.0) -> Iterator[np.ndarray]:
        """Yield float32 mono chunks of length ~chunk_seconds*sample_rate."""
        while not self._stop.is_set():
            try:
                yield self._q.get(timeout=timeout)
            except queue.Empty:
                continue


def record_seconds(seconds: float = 6.0,
                   sample_rate: int = 16000,
                   device_substring: Optional[str] = None,
                   include_loopback: bool = False) -> np.ndarray:
    """Synchronous, blocking single-shot recording from the *microphone*
    (or the speaker loopback if include_loopback=True). Used for the
    push-to-talk Ask flow so we record the user's voice rather than
    whatever Teams is playing.

    Returns float32 mono of length seconds*sample_rate.
    """
    # COM init for the calling thread (idempotent)
    if sys.platform == "win32":
        try:
            import ctypes as _ct
            _ct.windll.ole32.CoInitializeEx(None, 0x2 | 0x4)
        except Exception:
            pass
    import soundcard as sc

    if include_loopback:
        spk = sc.default_speaker()
        mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
    else:
        mic = sc.default_microphone()
        if device_substring:
            for m in sc.all_microphones():
                if device_substring.lower() in m.name.lower():
                    mic = m
                    break

    n = int(sample_rate * seconds)
    with mic.recorder(samplerate=sample_rate, channels=1) as rec:
        data = rec.record(numframes=n)
    if data.ndim == 2 and data.shape[1] > 1:
        data = data.mean(axis=1, keepdims=True)
    return data[:, 0].astype(np.float32)


if __name__ == "__main__":
    import time
    cap = LoopbackCapture()
    cap.start()
    time.sleep(0.5)
    print("Capturing from:", cap.device_label())
    try:
        for i, ch in enumerate(cap.chunks()):
            rms = float(np.sqrt(np.mean(ch.astype(np.float64) ** 2)))
            print(f"chunk {i}: {ch.shape[0]} samples, rms={rms:.4f}")
            if i >= 4:
                break
    finally:
        cap.stop()
