"""
Per-meeting session lifecycle.

Owns the rolling transcript + notes + insights for the *current* meeting and
handles the moment a new meeting starts:
  1. Save the current meeting's transcript / notes / insights to disk.
  2. Optionally export to OneNote.
  3. Clear in-memory caches so the next meeting starts clean.
  4. Open a fresh session keyed by Outlook EntryID (or "ad-hoc" if no calendar
     match).

Design goals:
  - Thread-safe (audio + Qt main both touch the buffer).
  - Side-effect-free until a save() is requested or the session boundary fires.
  - Safe to call when Outlook isn't running (just stays in "ad-hoc" mode).
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Deque, List, Optional, Tuple

# Lazy import — only used at type-check / save time
try:
    from outlook_calendar import MeetingInfo
except Exception:  # pragma: no cover
    MeetingInfo = None  # type: ignore


@dataclass
class Session:
    """One meeting's state. Created on every rotation."""
    session_id: str                    # stable key (Outlook session_key or 'adhoc-...')
    title: str
    started_at: datetime
    meeting: Optional["MeetingInfo"] = None  # None = ad-hoc / no calendar match
    transcript_segments: Deque[Tuple[float, str]] = field(default_factory=deque)
    notes_text: str = ""
    insights_text: str = ""
    last_save_path: Optional[Path] = None

    def transcript_text(self) -> str:
        return " ".join(t for _, t in self.transcript_segments).strip()

    def word_count(self) -> int:
        return len(self.transcript_text().split())


class SessionManager:
    """Owns the active Session and rotates between meetings.

    Public API:
      - active() -> Session
      - append_transcript(text)
      - set_notes(text), set_insights(text)
      - tail(seconds) -> str   (used by suggest/insight/answer prompts)
      - save_now(reason='manual') -> Path | None
      - rotate_to(meeting=None, ad_hoc_title=None) -> Session
      - on_meeting_changed(meeting) — call this when Outlook reports a new
        current meeting; will save+clear+rotate atomically.
    """

    def __init__(self,
                 transcripts_dir: Path,
                 cache_dir: Path,
                 transcript_keep_seconds: float = 600.0,
                 on_save: Optional[Callable[[Path, Session], None]] = None):
        self.transcripts_dir = transcripts_dir
        self.cache_dir = cache_dir
        self.transcripts_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.transcript_keep_seconds = float(transcript_keep_seconds)
        self.on_save = on_save  # optional notifier
        self._lock = threading.RLock()
        self._session: Session = self._new_adhoc("Ad-hoc")
        self._cleanup_callbacks: List[Callable[[Session], None]] = []

    # ------------------------------------------------------------------ helpers
    def _new_adhoc(self, label: str = "Ad-hoc") -> Session:
        ts = datetime.now()
        sid = f"adhoc-{ts.strftime('%Y%m%dT%H%M%S')}"
        return Session(session_id=sid, title=label, started_at=ts)

    def register_cleanup(self, fn: Callable[[Session], None]):
        """Register a callback that runs *after* save and *before* the new
        session begins. Use it to clear UI panes, suggestion buffers,
        whisper-internal state, etc."""
        self._cleanup_callbacks.append(fn)

    # ------------------------------------------------------------------ accessors
    def active(self) -> Session:
        with self._lock:
            return self._session

    def title(self) -> str:
        with self._lock:
            return self._session.title

    def session_id(self) -> str:
        with self._lock:
            return self._session.session_id

    # ------------------------------------------------------------------ buffer
    def append_transcript(self, text: str):
        if not text:
            return
        with self._lock:
            self._session.transcript_segments.append((time.time(), text))
            self._trim_locked()

    def _trim_locked(self):
        cutoff = time.time() - self.transcript_keep_seconds
        seg = self._session.transcript_segments
        while seg and seg[0][0] < cutoff:
            seg.popleft()

    def set_notes(self, text: str):
        with self._lock:
            self._session.notes_text = text or ""

    def set_insights(self, text: str):
        with self._lock:
            self._session.insights_text = text or ""

    def tail(self) -> str:
        """Recent transcript window for prompt building (LLM)."""
        with self._lock:
            self._trim_locked()
            return self._session.transcript_text()

    # ------------------------------------------------------------------ save
    def save_now(self, reason: str = "manual") -> Optional[Path]:
        """Persist the current session to a per-meeting Markdown file.

        Returns the path written, or None if the session had no transcript +
        no notes yet (nothing to save)."""
        with self._lock:
            sess = self._session
            transcript = sess.transcript_text()
            notes = (sess.notes_text or "").strip()
            insights = (sess.insights_text or "").strip()
            if not transcript and not notes and not insights:
                return None
            fname = self._filename_for(sess)
            path = self.transcripts_dir / fname
            body = self._format_md(sess, reason=reason)
            path.write_text(body, encoding="utf-8")
            sess.last_save_path = path
        if self.on_save:
            try:
                self.on_save(path, sess)
            except Exception:
                pass
        return path

    def _filename_for(self, sess: Session) -> str:
        if sess.meeting is not None:
            base = sess.meeting.safe_filename()
        else:
            base = f"{sess.started_at.strftime('%Y%m%d-%H%M%S')}__{sess.title.replace(' ', '_')[:60]}"
        return base + ".md"

    def _format_md(self, sess: Session, reason: str) -> str:
        lines: List[str] = []
        lines.append(f"# {sess.title}")
        lines.append("")
        lines.append(f"- **Session ID:** `{sess.session_id}`")
        lines.append(f"- **Started:** {sess.started_at.isoformat(timespec='seconds')}")
        lines.append(f"- **Saved:** {datetime.now().isoformat(timespec='seconds')} ({reason})")
        if sess.meeting is not None:
            m = sess.meeting
            lines.append(f"- **Outlook subject:** {m.subject}")
            lines.append(f"- **Outlook organizer:** {m.organizer}")
            lines.append(f"- **Outlook time:** {m.start.isoformat(timespec='minutes')} → {m.end.isoformat(timespec='minutes')}")
            if m.location:
                lines.append(f"- **Location:** {m.location}")
            if m.attendees:
                lines.append(f"- **Attendees:** {m.attendees[:500]}")
        lines.append("")
        if sess.insights_text.strip():
            lines.append("## Insights")
            lines.append("")
            lines.append(sess.insights_text.strip())
            lines.append("")
        if sess.notes_text.strip():
            lines.append("## Notes")
            lines.append("")
            lines.append(sess.notes_text.strip())
            lines.append("")
        if sess.meeting is not None and sess.meeting.body_excerpt.strip():
            lines.append("## Outlook invite excerpt")
            lines.append("")
            lines.append(sess.meeting.body_excerpt.strip())
            lines.append("")
        lines.append("## Transcript")
        lines.append("")
        lines.append(sess.transcript_text())
        lines.append("")
        return "\n".join(lines)

    # ------------------------------------------------------------------ rotation
    def rotate_to(self,
                  meeting: Optional["MeetingInfo"] = None,
                  ad_hoc_title: Optional[str] = None,
                  reason: str = "rotate") -> Session:
        """End current session (save + cleanup) and start a new one."""
        with self._lock:
            old = self._session
        # save outside the lock so on_save callbacks can grab it again
        try:
            self.save_now(reason=reason)
        except Exception:
            pass
        # run cleanup callbacks for the old session
        for fn in list(self._cleanup_callbacks):
            try:
                fn(old)
            except Exception:
                pass
        # build the new session
        with self._lock:
            if meeting is not None:
                title = meeting.subject or "(unnamed meeting)"
                sid = meeting.session_key()
                self._session = Session(
                    session_id=sid,
                    title=title,
                    started_at=datetime.now(),
                    meeting=meeting,
                )
            else:
                self._session = self._new_adhoc(ad_hoc_title or "Ad-hoc")
            self._maybe_cleanup_cache_locked()
            return self._session

    def on_meeting_changed(self, new_meeting: Optional["MeetingInfo"]) -> bool:
        """Call this when the Outlook poller reports the current meeting.

        Returns True if a rotation actually happened.
        """
        with self._lock:
            cur = self._session
            cur_key = cur.session_id
        if new_meeting is None:
            new_key = None
        else:
            new_key = new_meeting.session_key()
        # Same meeting? no-op.
        if new_key == cur_key:
            return False
        # If there's no Outlook match and we're already on an ad-hoc session
        # with no transcript, nothing to do.
        if new_key is None and cur.session_id.startswith("adhoc-"):
            if cur.word_count() == 0:
                return False
        self.rotate_to(new_meeting, reason="outlook-changed")
        return True

    # ------------------------------------------------------------------ cache
    def _maybe_cleanup_cache_locked(self):
        """Remove stale files in cache_dir to keep things tidy.

        We only sweep cache_dir (not transcripts_dir).
        """
        try:
            cutoff = time.time() - 7 * 24 * 3600  # 7 days
            for p in self.cache_dir.iterdir():
                try:
                    if p.is_file() and p.stat().st_mtime < cutoff:
                        p.unlink()
                except Exception:
                    pass
        except Exception:
            pass


# -------------------------------------------------------------- CLI smoke test
if __name__ == "__main__":
    sm = SessionManager(
        transcripts_dir=Path("./transcripts"),
        cache_dir=Path("./cache"),
    )
    sm.append_transcript("Hello world from session manager.")
    p = sm.save_now("smoke")
    print("saved:", p)
    new = sm.rotate_to(None, "test rotation")
    print("new session:", new.session_id)
