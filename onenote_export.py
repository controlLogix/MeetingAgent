"""
OneNote export — create a new page per meeting under a notebook/section
named after the project (a.k.a. mode), via the OneNote COM API.

No Microsoft Graph / Azure app registration required: this talks to the
locally-installed OneNote desktop app's Application COM object. Works with
OneNote for Microsoft 365 / OneNote 2016 (the desktop app — not the legacy
UWP "OneNote for Windows 10" Store app, which has no COM surface).

Page structure (Section = project, Page = "<Title> — YYYY-MM-DD HH:MM"):

    <h1>Meeting title</h1>
    <p>Summary paragraph</p>
    <h2>Decisions</h2>          <ul>...</ul>
    <h2>Action Items</h2>       <ul>...</ul>
    <h2>Open Questions</h2>     <ul>...</ul>
    <h2>Risks</h2>              <ul>...</ul>
    <h2>Notes</h2>              <pre>raw notes...</pre>
    <h2>Transcript</h2>         <pre>full transcript...</pre>
"""
from __future__ import annotations

import datetime as _dt
import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import pythoncom
import win32com.client


ONE_NS = "{http://schemas.microsoft.com/office/onenote/2013/onenote}"


# =============================================================================
# Markdown → simple HTML for OneNote
# =============================================================================
def _md_blocks_to_html(md: str) -> str:
    """Convert a tiny subset of markdown to OneNote-friendly HTML.

    - Lines starting with "- " or "* " or "• " → <ul><li>
    - Blank line ends a list
    - Other paragraphs become <p>...</p>
    """
    if not md:
        return ""
    lines = md.splitlines()
    out: List[str] = []
    in_list = False

    def close_list():
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            close_list()
            continue
        m = re.match(r"^\s*[-*•]\s+(.*)$", line)
        if m:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{html.escape(m.group(1))}</li>")
        else:
            close_list()
            out.append(f"<p>{html.escape(line)}</p>")
    close_list()
    return "\n".join(out)


def _split_insights(insights_text: str) -> dict:
    """Best-effort parse of the INSIGHT_TEMPLATE output into 4 buckets."""
    buckets = {"DECISIONS": [], "ACTION ITEMS": [], "OPEN QUESTIONS": [], "RISKS": []}
    cur: Optional[str] = None
    for raw in (insights_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        head = line.upper().rstrip(":")
        # Match "DECISIONS", "ACTION ITEMS", etc. with or without leading icons
        for k in buckets:
            if k in head:
                cur = k
                break
        else:
            if cur and (line.startswith(("-", "*", "•"))):
                buckets[cur].append(re.sub(r"^[-*•]\s*", "", line))
            elif cur:
                buckets[cur].append(line)
    return buckets


# =============================================================================
# OneNote COM helpers
# =============================================================================
def _get_app():
    """Return the OneNote.Application COM object. Lazy COM init for the
    calling thread."""
    pythoncom.CoInitialize()
    try:
        return win32com.client.Dispatch("OneNote.Application")
    except Exception as e:
        raise RuntimeError(
            "Could not connect to OneNote desktop app via COM. "
            "Install OneNote (Microsoft 365) — the UWP Store app won't work. "
            f"Underlying error: {e}"
        )


def _hierarchy_xml(app, scope_id: str = "", scope: int = 4) -> ET.Element:
    """GetHierarchy for the entire tree (scope=hsPages=4)."""
    xml = app.GetHierarchy(scope_id, scope, "")
    return ET.fromstring(xml)


def list_notebooks() -> List[Tuple[str, str]]:
    """Return [(name, id), ...] for all open notebooks."""
    app = _get_app()
    root = _hierarchy_xml(app)
    return [(nb.attrib["name"], nb.attrib["ID"]) for nb in root.findall(f"{ONE_NS}Notebook")]


def find_or_create_notebook(name: str) -> Tuple[str, ET.Element]:
    """Return (notebook_id, notebook_xml). Picks the first existing notebook
    whose name matches case-insensitively. If none, falls back to OneNote's
    default notebook (we don't create new notebooks because that's an
    intrusive operation — we only create sections/pages)."""
    app = _get_app()
    root = _hierarchy_xml(app)
    candidates = root.findall(f"{ONE_NS}Notebook")
    if not candidates:
        raise RuntimeError("OneNote has no open notebooks.")
    if name:
        for nb in candidates:
            if nb.attrib.get("name", "").strip().lower() == name.strip().lower():
                return nb.attrib["ID"], nb
        # second pass: substring match
        for nb in candidates:
            if name.strip().lower() in nb.attrib.get("name", "").lower():
                return nb.attrib["ID"], nb
    # fall through: first notebook
    nb = candidates[0]
    return nb.attrib["ID"], nb


def find_or_create_section(notebook_id: str, section_name: str) -> str:
    """Return the section ID under notebook_id whose name matches
    section_name. Creates the section if it doesn't exist."""
    app = _get_app()
    root = _hierarchy_xml(app, notebook_id)
    # OpenHierarchy can also create; but we'll search first, then OpenHierarchy
    # with createIfNeeded=True to materialize a missing section.
    for sec in root.iter(f"{ONE_NS}Section"):
        if sec.attrib.get("name", "").strip().lower() == section_name.strip().lower():
            return sec.attrib["ID"]
    # Section doesn't exist: ask OneNote to create it.
    # OpenHierarchy(path, parentID, [out]objectID, createFileType=cftSection=1)
    obj_id_out = app.OpenHierarchy(section_name + ".one", notebook_id, "", 1)
    return obj_id_out


def create_page(section_id: str, title: str, body_html: str,
                date_iso: Optional[str] = None) -> str:
    """Create a new page in the given section. Returns the page ID."""
    app = _get_app()
    page_id = app.CreateNewPage(section_id, "", 0)
    # CreateNewPage gives you a blank page; fetch its current XML, splice
    # in title + outline, then UpdatePageContent.
    page_xml_str = app.GetPageContent(page_id, "", 0)
    page = ET.fromstring(page_xml_str)

    # Title
    title_el = page.find(f"{ONE_NS}Title")
    if title_el is not None:
        oe = title_el.find(f"{ONE_NS}OE")
        if oe is None:
            oe = ET.SubElement(title_el, f"{ONE_NS}OE")
        # clear and add a T element with our title
        for child in list(oe):
            oe.remove(child)
        t = ET.SubElement(oe, f"{ONE_NS}T")
        t.text = f"<![CDATA[{html.escape(title)}]]>"
    # Date
    if date_iso and "dateTime" in page.attrib:
        page.attrib["dateTime"] = date_iso
    # Outline with the body
    outline = ET.SubElement(page, f"{ONE_NS}Outline")
    pos = ET.SubElement(outline, f"{ONE_NS}Position")
    pos.attrib["x"] = "36"
    pos.attrib["y"] = "86"
    size = ET.SubElement(outline, f"{ONE_NS}Size")
    size.attrib["width"] = "650"
    size.attrib["height"] = "200"
    oec = ET.SubElement(outline, f"{ONE_NS}OEChildren")
    oe = ET.SubElement(oec, f"{ONE_NS}OE")
    t = ET.SubElement(oe, f"{ONE_NS}T")
    # OneNote accepts HTML inside CDATA inside the T element
    t.text = f"<![CDATA[{body_html}]]>"

    # Serialize and pass back
    new_xml = ET.tostring(page, encoding="unicode")
    # ET escapes the CDATA brackets; un-escape so OneNote sees a real CDATA section.
    new_xml = (new_xml
               .replace("&lt;![CDATA[", "<![CDATA[")
               .replace("]]&gt;", "]]>"))
    app.UpdatePageContent(new_xml, _dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    return page_id


def navigate_to_page(page_id: str):
    try:
        app = _get_app()
        app.NavigateTo(page_id, "", False)
    except Exception:
        pass


# =============================================================================
# High-level: build a meeting page
# =============================================================================
@dataclass
class MeetingPage:
    title: str
    notebook: str = ""             # name; "" → default
    section: str = "Meetings"      # section name; auto-created
    summary_md: str = ""           # exec summary markdown
    insights_text: str = ""        # raw INSIGHT_TEMPLATE output
    notes_text: str = ""
    transcript_text: str = ""
    mode: str = "default"
    extras: List[Tuple[str, str]] = field(default_factory=list)  # [(heading, text)]

    def to_html(self) -> str:
        out: List[str] = []
        # Header line
        ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        out.append(f"<p><b>Date:</b> {html.escape(ts)} &nbsp; "
                   f"<b>Mode:</b> {html.escape(self.mode)}</p>")
        # Summary
        if self.summary_md.strip():
            out.append("<h2>Executive Summary</h2>")
            out.append(_md_blocks_to_html(self.summary_md))
        # Parsed insights
        buckets = _split_insights(self.insights_text)
        labels = [
            ("DECISIONS", "Decisions"),
            ("ACTION ITEMS", "Action Items"),
            ("OPEN QUESTIONS", "Open Questions"),
            ("RISKS", "Risks / Blockers"),
        ]
        for key, label in labels:
            items = [i for i in buckets[key] if i and i.lower() != "(none)"]
            out.append(f"<h2>{label}</h2>")
            if items:
                out.append("<ul>" + "".join(
                    f"<li>{html.escape(x)}</li>" for x in items) + "</ul>")
            else:
                out.append("<p><i>(none)</i></p>")
        # Notes
        if self.notes_text.strip():
            out.append("<h2>Notes</h2>")
            out.append(_md_blocks_to_html(self.notes_text))
        # Extras
        for h, body in self.extras:
            out.append(f"<h2>{html.escape(h)}</h2>")
            out.append(_md_blocks_to_html(body))
        # Transcript collapsed at the end
        if self.transcript_text.strip():
            out.append("<h2>Transcript</h2>")
            out.append("<p><i>Full transcript below — collapse this outline if you don't need it.</i></p>")
            out.append("<p>" + html.escape(self.transcript_text).replace("\n", "<br/>") + "</p>")
        return "\n".join(out)


def _safe_section_name(s: str) -> str:
    """OneNote section names can't contain \\ / : * ? " < > | and a few others."""
    s = re.sub(r'[\\/:*?"<>|#%&{}~]+', " ", s or "").strip()
    s = re.sub(r"\s+", " ", s)
    return s[:50] or "Meeting"


def export_meeting(page: MeetingPage,
                   section_per_meeting: bool = True) -> Tuple[str, str]:
    """Create a new OneNote page.

    If `section_per_meeting` is True (default), every meeting gets its own
    brand-new section under the configured notebook — i.e. the notebook is
    the single "tab" the user wanted, and each meeting hangs off it as a
    separate section. The section name is derived from the meeting title +
    date so back-to-back occurrences of the same recurring meeting stay
    distinct.

    If False, falls back to the legacy behavior (one section per project,
    one page per meeting).

    Returns (page_id, full_path_label).
    """
    nb_id, nb_xml = find_or_create_notebook(page.notebook)
    ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    if section_per_meeting:
        # Section = meeting itself (one tab per meeting under the notebook).
        sec_name = _safe_section_name(
            f"{page.title} {_dt.datetime.now().strftime('%Y-%m-%d %H%M')}"
        )
        sec_id = find_or_create_section(nb_id, sec_name)
        page_title = f"{page.title} — {ts}"
        page_id = create_page(sec_id, page_title, page.to_html())
        label = f"{nb_xml.attrib.get('name','?')} / {sec_name} / {page_title}"
        return page_id, label
    # Legacy: one shared section per project, page per meeting.
    sec_id = find_or_create_section(nb_id, page.section)
    page_title = f"{page.title} — {ts}"
    page_id = create_page(sec_id, page_title, page.to_html())
    label = f"{nb_xml.attrib.get('name','?')} / {page.section} / {page_title}"
    return page_id, label
