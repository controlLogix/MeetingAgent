"""
LLM brain. Talks to a local Ollama server.

Performance notes:
  - We hold TWO models warm via keep_alive=-1:
      * suggest_model  — small (e.g. qwen2.5:3b) for proactive bullets every ~20s
      * answer_model   — bigger (e.g. llama3.1:8b) for the on-demand Ask box
  - We pre-warm both at startup so the first user-visible call doesn't pay the
    cold-load tax.
  - Suggestions stream tokens to the UI so the user sees the first word in
    ~300-800ms instead of waiting for the full bullet list.
  - Suggestion prompt is intentionally short (last 60s of transcript + tiny
    persona block); full SOO context is only injected for `answer()`. This is
    the single biggest latency win — most of the cost was tokenizing 30 KB
    of context every 20 seconds.
"""
from __future__ import annotations

from pathlib import Path
from threading import Thread
from typing import Callable, List, Optional, Tuple

import ollama


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""


def _load_files(context_dir: Path) -> List[Tuple[str, str]]:
    """Return [(filename, body), ...] for every .md/.txt in context_dir."""
    out: List[Tuple[str, str]] = []
    if not context_dir.exists():
        return out
    for p in sorted(context_dir.glob("*")):
        if p.suffix.lower() not in {".md", ".txt"}:
            continue
        body = _read(p)
        if body:
            out.append((p.name, body))
    return out


def _score(query: str, body: str) -> int:
    """Cheap keyword score: count of distinct query terms appearing in body."""
    q_terms = {w for w in query.lower().split() if len(w) >= 4}
    body_l = body.lower()
    return sum(1 for w in q_terms if w in body_l)


def _pack_context(files: List[Tuple[str, str]], query: str, max_chars: int) -> str:
    """RAG-lite: rank files by keyword overlap with the query, pack the top
    ones up to max_chars. Falls back to all files if no query (or if scores
    are all zero)."""
    ranked = sorted(files, key=lambda fb: -_score(query, fb[1])) if query else list(files)
    out: List[str] = []
    used = 0
    for name, body in ranked:
        header = f"\n\n=== FILE: {name} ===\n"
        budget = max(0, max_chars - used - len(header))
        if budget <= 0:
            break
        chunk = body if len(body) <= budget else body[:budget]
        out.append(header + chunk)
        used += len(header) + len(chunk)
        if used >= max_chars:
            break
    return "".join(out).strip()



# Tight, fast prompt. No SOO dump — just last 60s of transcript.
SUGGEST_TEMPLATE = """\
You are a meeting co-pilot. Output 2-4 SHORT bullets the user can say RIGHT NOW
to look sharp, based on the last ~60 seconds of the meeting.

Rules:
- One short sentence per bullet, starting with "•"
- Be specific to what was actually said
- Prefer: a precise correction, a probing question, a quantitative fact, or a
  concrete next step
- Total <= {max_chars} chars
- No preamble, no headings
- If the transcript is silence/small-talk, output exactly: (nothing actionable yet)

Transcript:
{transcript}
"""

SUMMARY_TEMPLATE = """\
You are writing a meeting page for OneNote. Produce an executive summary
in Markdown with these sections, in this exact order:

# {title}

## Overview
2-4 sentences: what the meeting was about, who was there (use only names you
heard), key takeaway.

## Highlights
3-6 bullets, the most important things said.

## Discussion
1-2 short paragraphs, structured by topic, neutral tone.

Rules:
- Plain Markdown. Bullets use "- ".
- Don't invent facts. If something isn't in the transcript, omit it.
- Keep total under ~400 words.

Transcript:
{transcript}

Notes the user took during the meeting (incorporate where relevant):
{notes}
"""


INSIGHT_TEMPLATE = """\
You are a meeting note-taker. From the transcript below, extract:

✅ DECISIONS — what was decided (verbatim if possible)
📌 ACTION ITEMS — who-does-what-by-when, one per line
❓ OPEN QUESTIONS — unresolved items that still need an answer
⚠ RISKS / BLOCKERS — anything that might derail the project

Format exactly:
DECISIONS:
- ...
ACTION ITEMS:
- [owner] action — due [date or "TBD"]
OPEN QUESTIONS:
- ...
RISKS:
- ...

If a section has nothing, write "- (none)". Be concise. Do not invent owners.

Transcript:
{transcript}
"""


# Heavy prompt with full SOO context, used only when user explicitly Asks.
ANSWER_TEMPLATE = """\
You are the user's SME assistant during a live meeting. Answer concisely
(<=250 words). Cite section numbers from the context docs when possible.
If not in the docs, say so and reason from first principles.

USER CONTEXT DOCS:
{context}

LATEST MEETING TRANSCRIPT:
{transcript}

USER QUESTION:
{question}
"""


class Assistant:
    def __init__(
        self,
        host: str,
        suggest_model: str,
        answer_model: str,
        context_dir: Path,
        system_prompt_path: Optional[Path] = None,
        num_ctx_suggest: int = 2048,
        num_ctx_answer: int = 8192,
        temperature_suggest: float = 0.4,
        temperature_answer: float = 0.2,
        max_suggestion_chars: int = 500,
        keep_alive: str = "30m",
        answer_context_chars: int = 12_000,
    ):
        self.client = ollama.Client(host=host)
        self.suggest_model = suggest_model
        self.answer_model = answer_model
        self.num_ctx_suggest = num_ctx_suggest
        self.num_ctx_answer = num_ctx_answer
        self.temperature_suggest = temperature_suggest
        self.temperature_answer = temperature_answer
        self.max_suggestion_chars = max_suggestion_chars
        self.keep_alive = keep_alive
        self.answer_context_chars = answer_context_chars
        self._files = _load_files(context_dir)
        self.system_prompt = (
            _read(system_prompt_path)
            if system_prompt_path and system_prompt_path.exists()
            else ""
        )
        self._warm_started = False

    # ----------------------------------------------------------- warm-up
    def warm_up_async(self, on_done: Optional[Callable[[str], None]] = None):
        """Fire-and-forget background warm-up of both models so the first
        real call is instant.
        """
        def _w():
            for m in (self.suggest_model, self.answer_model):
                try:
                    self.client.generate(
                        model=m,
                        prompt="hi",
                        options={"num_predict": 1},
                        keep_alive=self.keep_alive,
                    )
                except Exception as e:
                    if on_done:
                        on_done(f"warm-up failed for {m}: {e}")
                    return
            self._warm_started = True
            if on_done:
                on_done("models warm")
        Thread(target=_w, name="warmup", daemon=True).start()

    # ----------------------------------------------------------- streaming
    def suggest_stream(
        self,
        transcript_tail: str,
        on_token: Callable[[str], None],
    ) -> str:
        """Stream a suggestion bullet list to `on_token` as the model emits tokens.

        Returns the full text once complete.
        """
        # Cap transcript to last ~600 words for speed (≈60-90 seconds of speech).
        words = (transcript_tail or "").split()
        if len(words) > 600:
            words = words[-600:]
        tail = " ".join(words) if words else "(silence)"

        prompt = SUGGEST_TEMPLATE.format(
            transcript=tail,
            max_chars=self.max_suggestion_chars,
        )
        msgs = []
        if self.system_prompt.strip():
            msgs.append({"role": "system", "content": self.system_prompt})
        msgs.append({"role": "user", "content": prompt})

        full = []
        try:
            for chunk in self.client.chat(
                model=self.suggest_model,
                messages=msgs,
                stream=True,
                keep_alive=self.keep_alive,
                options={
                    "temperature": self.temperature_suggest,
                    "num_ctx": self.num_ctx_suggest,
                    "num_predict": 220,
                    "top_p": 0.9,
                    "stop": ["\n\n\n"],
                },
            ):
                tok = (chunk.get("message", {}) or {}).get("content", "")
                if tok:
                    full.append(tok)
                    on_token(tok)
                if chunk.get("done"):
                    break
        except Exception as e:
            err = f"[suggest error: {e}]"
            on_token(err)
            return err
        return "".join(full).strip()

    def insight_stream(
        self,
        transcript_tail: str,
        on_token: Callable[[str], None],
    ) -> str:
        """Extract decisions / action items / open questions / risks from
        the recent transcript. Uses the small suggest_model for speed."""
        words = (transcript_tail or "").split()
        if len(words) > 1500:
            words = words[-1500:]
        tail = " ".join(words) if words else "(silence)"

        prompt = INSIGHT_TEMPLATE.format(transcript=tail)
        msgs = []
        if self.system_prompt.strip():
            msgs.append({"role": "system", "content": self.system_prompt})
        msgs.append({"role": "user", "content": prompt})

        full = []
        try:
            for chunk in self.client.chat(
                model=self.suggest_model,
                messages=msgs,
                stream=True,
                keep_alive=self.keep_alive,
                options={
                    "temperature": 0.1,
                    "num_ctx": max(self.num_ctx_suggest, 4096),
                    "num_predict": 600,
                    "top_p": 0.9,
                },
            ):
                tok = (chunk.get("message", {}) or {}).get("content", "")
                if tok:
                    full.append(tok)
                    on_token(tok)
                if chunk.get("done"):
                    break
        except Exception as e:
            err = f"[insight error: {e}]"
            on_token(err)
            return err
        return "".join(full).strip()

    def summary_stream(
        self,
        transcript_tail: str,
        notes_text: str,
        title: str,
        on_token: Callable[[str], None],
    ) -> str:
        """Generate an executive summary suitable for OneNote/email.
        Returns the full Markdown.
        """
        words = (transcript_tail or "").split()
        if len(words) > 4000:
            words = words[-4000:]
        tail = " ".join(words) if words else "(silence)"
        prompt = SUMMARY_TEMPLATE.format(
            title=title.strip() or "Meeting",
            transcript=tail,
            notes=(notes_text or "(none)").strip(),
        )
        msgs = []
        if self.system_prompt.strip():
            msgs.append({"role": "system", "content": self.system_prompt})
        msgs.append({"role": "user", "content": prompt})

        full = []
        try:
            for chunk in self.client.chat(
                model=self.answer_model,
                messages=msgs,
                stream=True,
                keep_alive=self.keep_alive,
                options={
                    "temperature": 0.2,
                    "num_ctx": self.num_ctx_answer,
                    "num_predict": 900,
                    "top_p": 0.9,
                },
            ):
                tok = (chunk.get("message", {}) or {}).get("content", "")
                if tok:
                    full.append(tok)
                    on_token(tok)
                if chunk.get("done"):
                    break
        except Exception as e:
            err = f"[summary error: {e}]"
            on_token(err)
            return err
        return "".join(full).strip()

    def answer_stream(
        self,
        question: str,
        transcript_tail: str,
        on_token: Callable[[str], None],
    ) -> str:
        # Pick the most-relevant context files for THIS question only —
        # huge prompt-prefill speedup vs. always sending the whole SOO bundle.
        ctx = _pack_context(self._files, question, self.answer_context_chars)
        prompt = ANSWER_TEMPLATE.format(
            context=ctx or "(none provided)",
            transcript=transcript_tail or "(no recent transcript)",
            question=question.strip(),
        )
        msgs = []
        if self.system_prompt.strip():
            msgs.append({"role": "system", "content": self.system_prompt})
        msgs.append({"role": "user", "content": prompt})

        full = []
        try:
            for chunk in self.client.chat(
                model=self.answer_model,
                messages=msgs,
                stream=True,
                keep_alive=self.keep_alive,
                options={
                    "temperature": self.temperature_answer,
                    "num_ctx": self.num_ctx_answer,
                    "num_predict": 600,
                    "top_p": 0.9,
                },
            ):
                tok = (chunk.get("message", {}) or {}).get("content", "")
                if tok:
                    full.append(tok)
                    on_token(tok)
                if chunk.get("done"):
                    break
        except Exception as e:
            err = f"[answer error: {e}]"
            on_token(err)
            return err
        return "".join(full).strip()
