"""
Outlook calendar peek via COM (no Microsoft Graph, no Azure app reg).

Talks to the locally-running Outlook desktop app via `Outlook.Application`
(same surface we already use for OneNote). Returns the meeting that is
"current right now" so the rest of the agent can rotate transcripts when
the user jumps between calls.

Notes:
- Pure read. We never write back to Outlook.
- Uses `Application.GetNamespace("MAPI").GetDefaultFolder(9)` (olFolderCalendar = 9).
- Recurring instances are correctly expanded via `Items.IncludeRecurrences = True`
  + Restrict() on a date window.
- Returns a `MeetingInfo` dataclass with EntryID, subject, organizer, start/end,
  attendees-string, body excerpt. EntryID is what we key the session rotation
  off of - it's stable across Outlook restarts for a single occurrence.
"""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from typing import List, Optional

import pythoncom
import win32com.client


OL_FOLDER_CALENDAR = 9


@dataclass
class MeetingInfo:
    entry_id: str
    subject: str
    organizer: str
    start: _dt.datetime
    end: _dt.datetime
    location: str
    attendees: str
    body_excerpt: str

    def session_key(self) -> str:
        """Key used to detect 'is this still the same meeting?'

        EntryID + start instant — the start covers recurring-series instances
        which can share an EntryID base. If we ever can't get an EntryID
        (rare), we fall back to subject+start.
        """
        eid = (self.entry_id or "").strip()
        start_iso = self.start.strftime("%Y%m%dT%H%M")
        if eid:
            return f"{eid}@{start_iso}"
        return f"NOENTRYID:{self.subject[:40]}@{start_iso}"

    def safe_filename(self) -> str:
        """Filesystem-safe version of subject + date."""
        import re as _re
        subj = _re.sub(r"[^\w\-_. ]+", "_", self.subject or "Meeting")[:80]
        subj = subj.strip().rstrip(".")
        ts = self.start.strftime("%Y%m%d-%H%M")
        return f"{ts}__{subj}"


def _get_app():
    pythoncom.CoInitialize()
    try:
        return win32com.client.Dispatch("Outlook.Application")
    except Exception as e:
        raise RuntimeError(
            "Could not connect to Outlook desktop app via COM. "
            "Outlook needs to be installed and at least running once. "
            f"Underlying error: {e}"
        )


def _to_dt(com_dt) -> _dt.datetime:
    """COM datetime -> naive Python datetime (local time)."""
    try:
        return _dt.datetime(
            com_dt.year, com_dt.month, com_dt.day,
            com_dt.hour, com_dt.minute, com_dt.second,
        )
    except Exception:
        # win32com sometimes returns pywintypes.datetime which already is dt-like
        return _dt.datetime.fromtimestamp(com_dt.timestamp())


def list_meetings_in_window(minutes_back: int = 60,
                            minutes_forward: int = 30) -> List[MeetingInfo]:
    """Return calendar items overlapping [now-back, now+forward]."""
    app = _get_app()
    ns = app.GetNamespace("MAPI")
    cal = ns.GetDefaultFolder(OL_FOLDER_CALENDAR)
    items = cal.Items
    items.Sort("[Start]")
    items.IncludeRecurrences = True

    now = _dt.datetime.now()
    win_start = now - _dt.timedelta(minutes=minutes_back)
    win_end = now + _dt.timedelta(minutes=minutes_forward)

    # Outlook DASL/jet date format: 'M/D/YYYY h:mm AM/PM'
    fmt = "%m/%d/%Y %I:%M %p"
    restrict = (
        f"[Start] <= '{win_end.strftime(fmt)}' "
        f"AND [End] >= '{win_start.strftime(fmt)}'"
    )
    try:
        filtered = items.Restrict(restrict)
    except Exception:
        # Fall back to manual scan
        filtered = items

    out: List[MeetingInfo] = []
    # Iterating COM collections can be slow if there are thousands of items.
    # We trust IncludeRecurrences + Restrict to keep this small.
    count = 0
    for itm in filtered:
        count += 1
        if count > 200:
            break
        try:
            start = _to_dt(itm.Start)
            end = _to_dt(itm.End)
        except Exception:
            continue
        if end < win_start or start > win_end:
            continue
        try:
            entry_id = str(itm.EntryID or "")
        except Exception:
            entry_id = ""
        try:
            subject = str(itm.Subject or "(no subject)")
        except Exception:
            subject = "(no subject)"
        try:
            organizer = str(getattr(itm, "Organizer", "") or "")
        except Exception:
            organizer = ""
        try:
            location = str(getattr(itm, "Location", "") or "")
        except Exception:
            location = ""
        try:
            attendees = str(getattr(itm, "RequiredAttendees", "") or "")
        except Exception:
            attendees = ""
        try:
            body = str(getattr(itm, "Body", "") or "")
        except Exception:
            body = ""
        out.append(MeetingInfo(
            entry_id=entry_id,
            subject=subject,
            organizer=organizer,
            start=start,
            end=end,
            location=location,
            attendees=attendees,
            body_excerpt=(body[:600] + "…") if len(body) > 600 else body,
        ))
    return out


def get_upcoming_meetings(hours_forward: int = 8,
                          include_in_progress: bool = True) -> List[MeetingInfo]:
    """Return everything from now → now+hours_forward, sorted by start.

    If `include_in_progress`, also include meetings that started up to 60 min
    ago and have not ended yet (so the agenda always shows the call you're
    actually on at the top)."""
    back = 60 if include_in_progress else 0
    items = list_meetings_in_window(minutes_back=back, minutes_forward=hours_forward * 60)
    now = _dt.datetime.now()
    items = [m for m in items if m.end >= now and (m.end - m.start) < _dt.timedelta(hours=20)]
    items.sort(key=lambda m: m.start)
    return items


def get_current_meeting(grace_before_minutes: int = 5,
                        grace_after_minutes: int = 5) -> Optional[MeetingInfo]:
    """Return the meeting most likely happening *right now*.

    Logic:
      1. Pull all calendar items overlapping a wide window.
      2. Prefer one whose [start - grace_before, end + grace_after] contains now.
      3. If multiple match, pick the one whose start is closest to now and
         the longest one breaks ties (people care about the longer call).
      4. Skip items marked as all-day or with subject "" (junk).
    """
    candidates = list_meetings_in_window(minutes_back=60, minutes_forward=30)
    now = _dt.datetime.now()
    matching: List[MeetingInfo] = []
    for m in candidates:
        if not m.subject:
            continue
        # All-day events: end - start >= 24 hours -> skip
        if (m.end - m.start) >= _dt.timedelta(hours=20):
            continue
        s = m.start - _dt.timedelta(minutes=grace_before_minutes)
        e = m.end + _dt.timedelta(minutes=grace_after_minutes)
        if s <= now <= e:
            matching.append(m)
    if not matching:
        return None
    # Pick the one with start closest to now (favoring already-started over upcoming),
    # then longest duration.
    def score(m: MeetingInfo):
        delta_to_start = abs((now - m.start).total_seconds())
        duration = (m.end - m.start).total_seconds()
        # smaller delta first, then longer duration first (negate)
        return (delta_to_start, -duration)
    matching.sort(key=score)
    return matching[0]


# ---------------------------------------------------------------- CLI smoke test
if __name__ == "__main__":
    cur = get_current_meeting()
    if cur:
        print(f"NOW: {cur.subject}  {cur.start} -> {cur.end}")
        print(f"     Organizer: {cur.organizer}")
        print(f"     Location:  {cur.location}")
        print(f"     Key:       {cur.session_key()}")
    else:
        print("No meeting matched.")
        upcoming = list_meetings_in_window(minutes_back=0, minutes_forward=180)
        for m in upcoming[:5]:
            print(f"  upcoming: {m.start}  {m.subject}")
