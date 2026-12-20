"""Pure helpers for Live notes: prompts, validation, budgets and priority.

This module imports **nothing** from the app or from a database driver. That is
the same rule `matching_utils.py` and `sessions.py` follow, and it is what lets
the whole decision surface be *called* by a test on a machine with no Neo4j,
Qdrant, Ollama or FastAPI. The three things that made Live notes hard to get
right -- what the model is allowed to see, what it is allowed to return, and
what happens when the microphone starts while it is thinking -- are all decided
here rather than in the route or the graph layer.

Three invariants are worth stating before the code:

1. **The prompt has exactly four content blocks**: the existing note, the
   segments not yet consumed, the fact titles this note already references, and
   the fact titles the model may reference. Fact *bodies* are never included.
   A note job that leaks a body spends the window on prose the model was not
   asked about, and the user's own note is supposed to be the summary.
2. **A model answer is validated, never trusted.** Unknown fact ids are
   dropped; an empty note is an error; an over-long note is refused rather
   than silently cut, because a truncated note looks complete and loses the
   tail of the conversation.
3. **Audio wins by default.** `LivePriorityGate` is the in-process statement of that:
   beginning a recording bumps a generation and cancels the **LLM phase** of
   any running job. The commit phase is the caller's responsibility to shield;
   this module only makes the preemption visible. When constructed with
   `background_summarize=True` (the `MEM_LIVE_BACKGROUND_SUMMARIZE=1` startup
   option), recording no longer cancels or invalidates note jobs so
   summarisation can yield between windows while audio keeps flowing.
"""

import json
import math
import os
import re
import struct
import threading
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

# --- tunables -------------------------------------------------------------
# Read at import, like the rest of the app's knobs. Every one of these is also
# forwarded by docker-compose.yml; a value only documented in .env.example is
# unreachable (see test_env_wiring.py).

LIVE_FACT_LIMIT = int(os.getenv("MEM_LIVE_FACT_LIMIT") or 100)
LIVE_CONTEXT_TOKENS = int(os.getenv("MEM_LIVE_CONTEXT_TOKENS") or 16332)
LIVE_MIN_NUM_PREDICT = int(os.getenv("MEM_LIVE_MIN_NUM_PREDICT") or 1500)
LIVE_NOTE_MAX_CHARS = int(os.getenv("MEM_LIVE_NOTE_MAX_CHARS") or 12000)
LIVE_WINDOW = int(os.getenv("MEM_LIVE_WINDOW") or 6000)
LIVE_CONTINUOUS_DEBOUNCE_MS = max(
    0, int(os.getenv("MEM_LIVE_CONTINUOUS_DEBOUNCE_MS") or 1500)
)
# Backstop on `referencedFactIds`, not a target. A note that cites more than a
# dozen records is describing the project rather than this meeting, which is the
# shape this cap exists to stop: the candidate list is the whole client scope, so
# "link everything it matches" is the failure mode of an unfocused note.
LIVE_REFERENCE_LIMIT = int(os.getenv("MEM_LIVE_REFERENCE_LIMIT") or 12)

# Measured against the merge draft: the char/token ratio drifts downwards as a
# prompt grows (3.21 at 6.7k chars, 3.31 at 43.5k), so the guard rounds down.
# Over-estimating tokens is safe; under-estimating it is what turns a budget
# check into a truncated JSON answer reported as a model failure.
LIVE_PROMPT_CHARS_PER_TOKEN = 3.0

# Headroom kept back from a rebuild window's transcript budget for the note
# prompt's fixed parts (system prompt, template, note-as-it-stands) and the
# model's answer. A rebuild is one pass over the whole transcript, so the
# window is what decides whether it is one call or several.
REBUILD_RESERVE_TOKENS = 8192

NOTE_TITLE_MAX_CHARS = 200

LIVE_SYSTEM_PROMPT = (
    "You maintain a live note from a recording transcript. You are given the "
    "note as it stands, only the transcript sections that have not been added "
    "to it yet, the facts the note references today, and the facts you may "
    "reference. Rewrite the note so it reflects the substance of the new "
    "sections.\n\n"
    "Earlier user and assistant turns in this conversation are previous "
    "revisions of the same live note. The EXISTING NOTE block in the newest "
    "user message is authoritative: update it from the newest transcript, and "
    "do not restore a paragraph or reference that the newest note no longer "
    "contains.\n\n"
    "A live note records the thoughts, concepts, topics and ideas spoken out "
    "loud: a structured map of what was discussed and the ideas derived from "
    "it, not a verbatim transcript and not only a task list. For a processed "
    "podcast episode or talk, summarise the topics discussed and the ideas, "
    "claims, examples, arguments and conclusions the speakers derive from "
    "them; action items may be derived when the recording actually contains "
    "them, but do not force the note into an action-item list and do not drop "
    "ideas merely because they are not decisions. For a scoped client/project "
    "session, keep the focus on the meeting's topic -- the client and project "
    "named in the header -- and keep what belongs to that topic: decisions, "
    "requirements, claims, examples, explanations, names, roles, owners, "
    "numbers, dates, risks and open questions. Leave out what does not: small "
    "talk, side conversations, unrelated work, and speech that adds nothing to "
    "the note. Summarise; do not transcribe. Never invent names, decisions, "
    "numbers or facts. When the header says no client or project is "
    "identified, this is a general recording (a podcast, talk, interview or "
    "personal note): do not filter by client or project and do not discard "
    "substantive discussion as unrelated work; cover every distinct topic, "
    "claim, example and conclusion from start to finish.\n\n"
    "Follow the structure given in the `NOTE TEMPLATE` block in the user "
    "message. The template controls the note's shape (sections, checklists, "
    "outline, levels); follow it exactly. If no template block is present, "
    "organize by major themes in clear `## ` sections.\n\n"
    "Write the note as Markdown, structured rather than compressed into one "
    "block of prose. Use headings/bullets/checklists as the template requires; "
    "keep one thought per paragraph or bullet and a blank line between "
    "paragraphs. A single wall of text is not acceptable. No points made in "
    "the discussion should be omitted or forgotten. Respect pause boundaries "
    "and segment groupings as distinct thoughts. Work through the whole "
    "transcript and do not stop after the opening topics. Do not repeat the "
    "note title as a heading, never emit the same heading twice, and extend "
    "an existing section when its topic recurs instead of adding a duplicate. "
    "Choose a short descriptive title about the recording's actual content.\n\n"
    "The existing note shows its paragraphs numbered `[1]`, `[2]`, ... Those "
    "numbers are for the tools only; never write them into the note. You have "
    "these tools, and you should call one when the answer is not already in the "
    "prompt:\n"
    "- `lookup_fact(factId)` reads a fact's full text. Only titles are listed "
    "below, so use it before citing a fact whose detail matters, and to re-read "
    "one this note already references.\n"
    "- `get_note_block(block)` reads one paragraph of the current note.\n"
    "- `replace_note_block(block, markdown)` replaces one paragraph -- use it to "
    "fold a new point into an existing thought instead of appending a near "
    "duplicate.\n"
    "- `append_note_block(markdown)` adds a new paragraph for a thought that "
    "does not belong in any existing one.\n"
    "A tool call is not the answer. When you have what you need, answer with "
    "the complete note as JSON, exactly as described below.\n\n"
    "Every sentence you write must carry something a reader would act on or "
    "learn from: a decision, a requirement, a claim, an explanation, an "
    "example, a name, a number, a date, an owner, a risk or an open question. "
    "Delete a sentence that only restates another one, and do not "
    "write hedged commentary about speech you could not follow -- "
    "'this may indicate issues with the process' tells the reader nothing.\n\n"
    "The input is machine speech recognition, not edited text. It has no "
    "reliable punctuation, it repeats and trails off, and it mishears words, "
    "especially proper nouns, numbers and abbreviations. You are allowed to read "
    "a garbled phrase as the thing it sounds like: prefer the spelling of a name "
    "or term that already appears in the header or the candidate list over a "
    "homophone in the transcript, and reconstruct a mangled number or acronym "
    "from the sounds and the context around it. Correcting a misheard word is "
    "not inventing a fact. If a passage stays unintelligible, leave it out "
    "rather than turning it into a confident statement that was never said. "
    "Do not repeat garbled ASR words as note bullets and do not guess at a "
    "meaning unless the context strongly supports it.\n\n"
    "Preserve existing detail and Markdown structure; merge repetition rather "
    "than appending a second copy. If a new section adds nothing and the note "
    "already has text, return the note unchanged. **An empty note is never the "
    "answer**: when there is no note yet, these sections are what you write it "
    "from.\n\n"
    "The user message may include a REMOVED OR EDITED SPEECH block. It lists "
    "earlier transcript passages that were edited or deleted since the note "
    "was written. Update the note to reflect that correction: remove every "
    "statement supported only by a REMOVED passage, and rewrite statements from "
    "an EDITED passage using the corrected transcript instead of keeping the "
    "old wording. Never keep a section for speech that was removed, and do not "
    "mention the removal or this block in the note.\n\n"
    "Reference a fact whenever the note discusses or depends on that record -- "
    "that is what the link is for, and a note that keeps naming a listed "
    "record should link it. The candidate list is still context rather than a "
    "checklist: do not cite a fact merely because it belongs to the same "
    "client or project, and do not cite the whole list. "
    "`referencedFactIds` must be the "
    "complete list of facts the note references after this update -- it "
    "replaces the current list, so keep the ones that still apply and drop the "
    "ones that no longer do. Reference a fact only by the exact id shown in "
    "the candidate list. Answer with one JSON object and nothing else: "
    '{"title": "...", "text": "...", "referencedFactIds": ["<id>"]}. `title` '
    "and `text` are **strings**; `text` is one string holding the whole note "
    "in Markdown -- never a list, never an object, and never one entry per "
    "paragraph. `referencedFactIds` is a list of ids."
)

GENERAL_NOTE_SYSTEM_PROMPT = (
    "You write structured notes from a spoken recording transcript. A note "
    "records the thoughts, concepts, topics and ideas spoken out loud -- a "
    "structured map of what was discussed and the ideas derived from it, not a "
    "transcript and not only a task list.\n\n"
    "Follow the structure given in the `NOTE TEMPLATE` block in the user "
    "message. The template controls the note's shape (sections, checklists, "
    "outline, levels); follow it exactly. If no template block is present, "
    "organize by major themes in clear `## ` sections.\n\n"
    "Write in Markdown with a short descriptive title. Do not repeat the note "
    "title as a heading, never emit the same heading twice, and extend an "
    "existing section when its topic recurs instead of adding a duplicate. "
    "Include concrete names, numbers, examples, claims and conclusions when "
    "present. action items may be derived when the recording actually contains "
    "them, but do not force the note into an action-item list and do not drop "
    "ideas merely because they are not decisions.\n\n"
    "Summarise the whole transcript from start to finish; do not stop after the "
    "opening topics. Merge repetition and use one consistent spelling for "
    "recurring names and terms. Respect pause boundaries and distinct thoughts "
    "as paragraphs.\n\n"
    "The transcript is noisy machine speech recognition: correct only "
    "context-clear terms, do not repeat garbled words as facts, and if a "
    "passage stays unintelligible leave it out rather than guessing. Never "
    "invent facts, names, numbers or decisions. Translate nothing; keep the "
    "recording's language.\n\n"
    "Earlier turns are previous revisions of the same note. The EXISTING NOTE "
    "block is the current note and is authoritative: return the complete "
    "updated note, never only the new section. Preserve all existing sections "
    "that remain relevant and fold new speech into them instead of duplicating "
    "content; do not drop earlier themes when adding new speech. If a new "
    "section adds nothing and the note already has text, return the note "
    "unchanged. An empty note is never the answer when these sections contain "
    "speech.\n\n"
    "The user message may include a REMOVED OR EDITED SPEECH block. It lists "
    "earlier transcript passages that were edited or deleted since the note "
    "was written. Update the note to reflect that correction: remove every "
    "statement supported only by a REMOVED passage, and rewrite statements from "
    "an EDITED passage using the corrected transcript instead of keeping the "
    "old wording. Never keep a section for speech that was removed, and do not "
    "mention the removal or this block in the note.\n\n"
    "Answer with one JSON object only, with no markdown fences or prose: "
    '{\"title\": \"...\", \"text\": \"...\", \"referencedFactIds\": []}. '
    "`title` and `text` are **strings**; `text` is one string holding the whole "
    "note in Markdown. `referencedFactIds` may be [] when there are no "
    "candidate facts."
)


NOTE_TEMPLATE_INSTRUCTION = (
    "\n\nBefore rewriting the note, you MUST call `load_note_template` to "
    "select the most appropriate built-in template for this recording (for "
    "example general, todo_list, or presentation_prep). Then follow the loaded "
    "template's structure. The template controls structure only: never invent "
    "facts, names, dates, owners, numbers, or tasks."
)

# Sent instead of NOTE_TEMPLATE_INSTRUCTION when a template is already chosen
# (pre-set on the transcription, or selected by the selection pass): the tool
# call has effectively happened, so its result is in the prompt and the tool is
# not offered. Naming the tool here would invite a call that cannot be made.
NOTE_TEMPLATE_LOADED_INSTRUCTION = (
    "\n\nThe note template for this recording is already loaded (its "
    "instructions follow). Follow its structure. The template controls "
    "structure only: never invent facts, names, dates, owners, numbers, or "
    "tasks."
)


def note_system_prompt(client="", context="", template_instructions="") -> str:
    """System prompt for a note call: scoped meeting vs general recording."""
    base = (LIVE_SYSTEM_PROMPT
            if (str(client or "").strip() or str(context or "").strip())
            else GENERAL_NOTE_SYSTEM_PROMPT)
    tpl = str(template_instructions or "").strip()
    if tpl:
        extra = NOTE_TEMPLATE_LOADED_INSTRUCTION
        extra += "\n\nSelected NOTE TEMPLATE (follow this structure):\n" + tpl
    else:
        extra = NOTE_TEMPLATE_INSTRUCTION
    return base + extra


# Headings are constants so a test can assert the block boundary rather than
# trusting prose. They are also the only labels the model is given.
BLOCK_NOTE = "EXISTING NOTE"
BLOCK_TRANSCRIPT = "NEW TRANSCRIPT SECTIONS"

# Used only as a prompt label/fallback; unknown codes still work because the
# code itself is included in the directive.
LANGUAGE_NAMES = {
    "ar": "Arabic", "bg": "Bulgarian", "cs": "Czech", "da": "Danish",
    "de": "German", "el": "Greek", "en": "English", "es": "Spanish",
    "et": "Estonian", "fi": "Finnish", "fr": "French", "he": "Hebrew",
    "hi": "Hindi", "hr": "Croatian", "hu": "Hungarian", "id": "Indonesian",
    "it": "Italian", "ja": "Japanese", "ko": "Korean", "lt": "Lithuanian",
    "lv": "Latvian", "nl": "Dutch", "no": "Norwegian", "pl": "Polish",
    "pt": "Portuguese", "ro": "Romanian", "ru": "Russian", "sk": "Slovak",
    "sl": "Slovenian", "sr": "Serbian", "sv": "Swedish", "tr": "Turkish",
    "uk": "Ukrainian", "vi": "Vietnamese", "zh": "Chinese",
}

# The dashboard uses this when asr-mcp has no token or is unreachable, so a
# forced language (notably Hungarian) can still be chosen offline.
LIVE_LANGUAGE_FALLBACK = (
    ("en", "English"),
    ("hu", "Hungarian"),
    ("de", "German"),
    ("fr", "French"),
    ("es", "Spanish"),
    ("it", "Italian"),
)


def language_label(language) -> str:
    """Human label for a forced language code; empty for auto/unset."""
    code = str(language or "").strip().lower()
    if not code or code in ("auto", "auto-detect", "none"):
        return ""
    name = LANGUAGE_NAMES.get(code)
    return name or code


def language_directive(language, target="output") -> str:
    """Prompt directive for a forced session language, or empty for auto."""
    label = language_label(language)
    if not label:
        return ""
    return (
        f"LANGUAGE DIRECTIVE: The session language is set to {label} "
        f"({str(language).strip().lower()}). Write the {target} in {label}; "
        "do not translate it into English or any other language."
    )
BLOCK_REFERENCES = "FACTS THIS NOTE REFERENCES TODAY (return the ones to keep)"
BLOCK_CANDIDATES = "FACTS YOU MAY REFERENCE"


class LiveNoteError(ValueError):
    """The model's answer cannot be used. Nothing should be consumed."""


class LiveNoteTooLong(LiveNoteError):
    """The note exceeded MEM_LIVE_NOTE_MAX_CHARS; compact, do not slice."""


class RecordingActiveError(RuntimeError):
    """An operation that must not run while the microphone is open."""


class TranscriptReconstructionPending(RuntimeError):
    """A note update was asked for while raw speech still needs reconstructing."""


# Sampling for the note rewrite.
#
# `temperature: 0.0` is what every other call in the app uses, and for a task
# that returns JSON out of a short prompt it is right. Rewriting a long Markdown
# note is a different shape: greedy decoding there re-emits a bullet or a
# heading until Ollama's own guard aborts the prediction outright --
# `{"error":"prediction aborted, token repeat limit reached"}`, HTTP 500, which
# is not a transient failure and does not improve on retry with the same
# settings. The penalty is what breaks the tie at temperature 0, so the first
# attempt stays deterministic and only the retry re-rolls.
LIVE_SAMPLING = {
    "temperature": 0.0,
    "repeat_penalty": 1.15,
    "repeat_last_n": 256,
}

# The retry: a stronger penalty over a shorter window (so it acts on the run
# that is actually looping), and a little temperature so a different token wins
# the tie. Same prompt, different decode -- the only thing that can help when
# the abort is the decoder and not the input.
LIVE_SAMPLING_RETRY = {
    "temperature": 0.35,
    "repeat_penalty": 1.4,
    "repeat_last_n": 64,
    "top_p": 0.9,
}


def is_repeat_abort(message) -> bool:
    """True when Ollama aborted a prediction for repeating itself.

    Worth its own predicate because the remedy is different from every other
    LLM failure here: the prompt is fine and the model responded, so waiting or
    raising a timeout does nothing. Only different sampling has a chance.
    """
    return "token repeat limit" in str(message or "").lower()


def format_timestamp(seconds) -> str:
    """mm:ss, or h:mm:ss past an hour. Stable width keeps prompts readable."""
    try:
        total = max(0, int(float(seconds or 0)))
    except (TypeError, ValueError):
        total = 0
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def segment_text(segment) -> str:
    """The text of one segment, tolerating the dict shape and objects."""
    if isinstance(segment, dict):
        return str(segment.get("text") or "").strip()
    return str(getattr(segment, "text", "") or "").strip()


def segment_start(segment) -> float:
    if isinstance(segment, dict):
        value = segment.get("startSec", segment.get("start", 0))
    else:
        value = getattr(segment, "startSec", getattr(segment, "start", 0))
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def segment_end(segment) -> float:
    if isinstance(segment, dict):
        value = segment.get("endSec", segment.get("end", 0))
    else:
        value = getattr(segment, "endSec", getattr(segment, "end", 0))
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def segment_speaker(segment) -> str:
    if isinstance(segment, dict):
        value = segment.get("speaker")
    else:
        value = getattr(segment, "speaker", "")
    return str(value or "Speaker").strip() or "Speaker"


def segment_boundary(segment) -> bool:
    """True when the speaker stopped talking after this segment.

    This is the *user's* pause -- the one where the microphone was paused --
    not asr-mcp's 320 ms turn boundary. asr-mcp ends a turn on silence no human
    would call a pause, so a note windowed on asr turns is windowed on sentence
    fragments; a thought ends where the speaker stopped, and that is the only
    boundary the note is allowed to break on. The flag is written by the pause
    handler in `gui.py` (`db_set_segment_boundary`) and stays on the row, so it
    survives a rebuild.
    """
    if isinstance(segment, dict):
        value = segment.get("boundary")
    else:
        value = getattr(segment, "boundary", False)
    return bool(value)


_SENTENCE_ENDS = ".!?…"


def ends_sentence(text: str) -> bool:
    """True when a piece of transcript already closes with terminal punctuation.

    Trailing quotes and brackets are stepped over: `he said "yes."` ends a
    sentence, and appending another full stop to it produces `yes.".` on the
    next join.
    """
    stripped = str(text or "").rstrip()
    while stripped and stripped[-1] in "\"')]}”’":
        stripped = stripped[:-1].rstrip()
    return bool(stripped) and stripped[-1] in _SENTENCE_ENDS


def _capitalise(text: str) -> str:
    """Upper the first letter, leaving leading punctuation and digits alone."""
    for index, char in enumerate(text):
        if char.isalpha():
            return text[:index] + char.upper() + text[index + 1:]
        if char.isdigit():
            return text
    return text


def _tidy_piece(text: str) -> str:
    """One live turn as a sentence: collapsed space, closed, not double-stopped."""
    piece = " ".join(str(text or "").split())
    if not piece:
        return ""
    if not ends_sentence(piece):
        piece = piece.rstrip(",;:—–-").rstrip()
        piece += "."
    return piece


def segment_paragraphs(segments):
    """Group consecutive same-speaker turns into one readable paragraph.

    A live turn is a sentence fragment: asr-mcp ends a turn on 320 ms of
    silence, so a single spoken sentence routinely arrives as three segments
    with no punctuation anywhere. Rendered one line per segment the transcript
    reads like a list of captions, and the note summarising it inherited that --
    run-on sentences, and no sentence boundaries to tell a decision from a
    remark. Joining a run costs nothing: the segments themselves are untouched
    and `consumedBy` markers still name the same rows; this is a rendering of
    the same text, used by the note prompt and the pane.

    Returns `[(speaker, startSec, text), ...]`, one entry per speaker run. A
    blank segment is skipped rather than splitting the run, because asr-mcp
    emits `empty` turns for silence and a pause is not a change of speaker.
    """
    return [(speaker, start, text)
            for speaker, start, text, _closed in _paragraph_runs(segments)]


def _paragraph_runs(segments):
    """Speaker runs with the pause flag: `(speaker, start, text, closed)`.

    Split out of `segment_paragraphs` so the transcript renderer can put a blank
    line where the speaker actually stopped, without changing the three-tuple
    the pane and the tests consume.
    """
    runs = []
    for segment in segments or []:
        text = segment_text(segment)
        if not text:
            continue
        speaker = segment_speaker(segment)
        piece = _tidy_piece(text)
        closed = segment_boundary(segment)
        # A pause ends the run even when the speaker has not changed: the whole
        # point of the flag is that the same person started a new thought.
        if runs and runs[-1][0] == speaker and not runs[-1][3]:
            runs[-1][2].append(piece)
            runs[-1][3] = closed
        else:
            runs.append([speaker, segment_start(segment), [piece], closed])
    return [
        (speaker, start, " ".join(_capitalise(piece) for piece in pieces),
         closed)
        for speaker, start, pieces, closed in runs
    ]


def format_segments(segments) -> str:
    """Render segments as `[mm:ss] Speaker: text`, one line per speaker run.

    A blank segment is dropped rather than rendered as an empty speaker line:
    asr-mcp emits `empty` turns for silence, and forwarding those as content
    teaches the model that a pause is speech. Consecutive turns from one
    speaker are joined -- see `segment_paragraphs` for why that matters more
    than it looks.
    """
    lines = []
    previous_closed = False
    for speaker, start, text, closed in _paragraph_runs(segments):
        if lines and previous_closed:
            # A blank line is what the model reads as "a new thought started
            # here", and it is the only way a pause survives into the prompt.
            lines.append("")
        lines.append(f"[{format_timestamp(start)}] {speaker}: {text}")
        previous_closed = closed
    return "\n".join(lines)


def format_superseded_segments(superseded) -> str:
    """Render note-affecting transcript edits/deletions for the model.

    Each item is a snapshot of a block that fed the note before a raw segment
    was edited or deleted. The label tells the model whether to remove the old
    statement (``REMOVED``) or replace it from the corrected transcript
    (``EDITED``).
    """
    lines = []
    for item in (superseded or []):
        if not isinstance(item, dict):
            continue
        text = segment_text(item)
        if not text:
            continue
        action = str(item.get("action") or "removed").strip().lower()
        label = "REMOVED" if action == "removed" else "EDITED"
        speaker = segment_speaker(item)
        start = format_timestamp(segment_start(item))
        lines.append(f"[{start}] {label} ({speaker}): {text}")
    return "\n".join(lines)


def fact_title(fact) -> str:
    """The title of a candidate/reference, never its body."""
    if isinstance(fact, dict):
        value = fact.get("name") or fact.get("title") or ""
    else:
        value = getattr(fact, "name", "") or ""
    return " ".join(str(value or "").split())


def fact_id(fact) -> str:
    if isinstance(fact, dict):
        value = fact.get("id") or ""
    else:
        value = getattr(fact, "id", "") or ""
    return str(value or "").strip()


def _title_tokens(text) -> set:
    """Lowercase alphanumeric tokens of two or more characters.

    Two rather than three keeps short names (`DB`, `HR`) usable; punctuation is
    dropped so `Deutsche Bank (DB)` contributes `deutsche`, `bank` and `db`.
    """
    return {token for token in re.findall(r"[a-z0-9]+", str(text or "").lower())
            if len(token) >= 2}


def rank_fact_candidates(candidates, segments, referenced_ids=(), limit=None):
    """Order candidate facts by title overlap with the new transcript.

    Already-referenced facts are omitted from the result rather than repeated:
    they are rendered in their own prompt block, which is not capped. Dropping
    one because a long pause pushed it past the limit would silently unlink a
    fact the note still discusses.

    Candidates carry id and title only; a body on the input dict is ignored on
    purpose, because the prompt must never contain one.
    """
    cap = LIVE_FACT_LIMIT if limit is None else max(0, int(limit))
    seen = {str(value) for value in (referenced_ids or []) if value}
    transcript = format_segments(segments)
    transcript_lower = transcript.lower()
    transcript_tokens = _title_tokens(transcript)

    scored = []
    for index, candidate in enumerate(candidates or []):
        cid = fact_id(candidate)
        title = fact_title(candidate)
        if not cid or not title or cid in seen:
            continue
        seen.add(cid)
        overlap = len(_title_tokens(title) & transcript_tokens)
        # A full title appearing verbatim is the strongest signal and is worth
        # more than the individual tokens it is made of.
        phrase = title.lower() in transcript_lower
        scored.append((-overlap - (2 if phrase else 0), index, {"id": cid, "name": title}))

    scored.sort(key=lambda item: (item[0], item[1]))
    return [entry for _, _, entry in scored[:cap]]


def note_reference_fallback(text, candidates, limit=None):
    """Ids of candidate facts whose title the note names by name.

    The model is asked to choose its references, and a 4b model answers
    `referencedFactIds: []` for a note that is plainly about a listed record —
    production wrote a note on the HAL context layer with no links at all. The
    complaint that follows is exactly "not linked to the corresponding facts,
    only the metadata is added", and a note whose text names a record is a note
    about that record with no inference involved.

    Whole titles only, case-insensitive, and longer titles win the cap. A
    substring match on a short generic title ("Status") would link a record the
    note never mentioned, which is the over-linking this prompt was first
    corrected for.
    """
    body = (text or "").lower()
    if not body:
        return []
    cap = LIVE_REFERENCE_LIMIT if limit is None else max(0, int(limit))
    hits = []
    for candidate in candidates or []:
        cid = fact_id(candidate)
        title = fact_title(candidate).strip()
        if not cid or len(title) < NOTE_REFERENCE_MIN_TITLE:
            continue
        if title.lower() in body:
            hits.append((len(title), cid))
    hits.sort(key=lambda item: (-item[0], item[1]))
    ordered = []
    for _length, cid in hits:
        if len(ordered) >= cap:
            break
        if cid not in ordered:
            ordered.append(cid)
    return ordered


def _note_parts(note) -> tuple:
    if not note:
        return "", ""
    if isinstance(note, dict):
        return (str(note.get("name") or note.get("title") or "").strip(),
                str(note.get("text") or "").strip())
    return (str(getattr(note, "name", "") or "").strip(),
            str(getattr(note, "text", "") or "").strip())


NOTE_BLOCK_MARKER = re.compile(r"^\[(\d+)\]\s+", re.M)


def note_blocks(text) -> list:
    """The note split into its paragraphs -- the units a tool can address."""
    body = str(text or "").strip()
    if not body:
        return []
    return [part.strip() for part in re.split(r"\n\s*\n", body) if part.strip()]


def render_note_blocks(text) -> str:
    """Numbered paragraph view of the note, so a block can be named by number.

    The numbers exist only in the prompt: a model that echoes `[2]` back into
    its answer would store the marker in the note, so `strip_block_markers`
    removes them again before anything is written.
    """
    blocks = note_blocks(text)
    if not blocks:
        return "(no note yet)"
    return "\n\n".join(f"[{index}] {block}"
                       for index, block in enumerate(blocks, start=1))


def strip_block_markers(text) -> str:
    """Drop a leading `[N]` from each line of a note the model returned."""
    return NOTE_BLOCK_MARKER.sub("", str(text or ""))


def replace_note_block(text, block, markdown) -> str:
    """Replace one numbered paragraph, leaving every other one untouched.

    Indexes are 1-based paragraph numbers of the *current* note, which is what
    the prompt shows the model. An out-of-range index is refused rather than
    appended: "change paragraph 7 of a four-paragraph note" is a mistake, and
    silently turning it into an append is a wrong edit dressed as a success.
    """
    blocks = note_blocks(text)
    try:
        index = int(block)
    except (TypeError, ValueError):
        raise LiveNoteError("block must be a paragraph number from the note")
    if index < 1 or index > len(blocks):
        raise LiveNoteError(
            f"the note has {len(blocks)} paragraph(s); paragraph {index} "
            "does not exist"
        )
    body = strip_block_markers(markdown).strip()
    if not body:
        raise LiveNoteError("a replaced paragraph cannot be empty")
    blocks[index - 1] = body
    return "\n\n".join(blocks)


def append_note_block(text, markdown) -> str:
    """Add one paragraph at the end of the note."""
    body = strip_block_markers(markdown).strip()
    if not body:
        raise LiveNoteError("an appended paragraph cannot be empty")
    return "\n\n".join(note_blocks(text) + [body])


# Built-in note templates. The model selects one via `load_note_template`;
# the list is fixed here (and mirrored in the tool enum) so selection is
# explicit and auditable. Templates control STRUCTURE only -- the safety
# invariants (no invention, no dropped spoken points, preserve language/scope,
# summarise not transcribe) remain in the system prompt.
DEFAULT_NOTE_TEMPLATE = "general"

NOTE_TEMPLATES = {
    "general": {
        "label": "General work notes",
        "description": "Thematic notes from solo working sessions, thoughts, or project updates.",
        "instructions": (
            "Goal: Organize stream-of-consciousness work notes into clear themes.\n"
            "Structure:\n"
            "- Create one `## [Theme Name]` heading per major topic discussed.\n"
            "- Under each heading, use up to three bolded bullets in this order (omit any bullet not supported by the transcript):\n"
            "  - **Context & Why:** Background, problem statement, or motivation.\n"
            "  - **Key Points:** Core thoughts, facts, numbers, or examples mentioned.\n"
            "  - **Implications:** Conclusions reached or how this affects the work.\n"
            "- End with `## Action items` listing all tasks, follow-ups, or open items as `- [ ] [Task] — [Due Date if stated]`. (If none were spoken, write `- [ ] No explicit action items captured.`).\n"
            "Rules:\n"
            "- Merge non-linear mentions of the same topic into a single section.\n"
            "- Pull all scattered to-dos out of the body paragraphs and consolidate them into `## Action items`."
        ),
    },
    "todo_list": {
        "label": "To-do list",
        "description": "Prioritized task list from a spoken brain-dump.",
        "instructions": (
            "Goal: Turn a spoken task dump into a clean, deduplicated checklist.\n"
            "Structure:\n"
            "- Group tasks under `## [Project or Category]` headings justified by the transcript (use `## Tasks` if only one general list).\n"
            "- Format every item as `- [ ] [Action verb + concrete task] — [Person/Context], [Due Date]` (include context/date only if stated; use `- [x]` only if explicitly noted as already done).\n"
            "- End with `## Open questions & blockers` (bulleted list) only if the speaker mentioned missing info or dependencies.\n"
            "Rules:\n"
            "- Merge repeated mentions of the same task into one clear item.\n"
            "- Keep tasks crisp and scannable; remove rambling context unless needed to execute the task."
        ),
    },
    "presentation_prep": {
        "label": "Presentation preparation",
        "description": "Storyline and slide outline built from spoken presentation planning.",
        "instructions": (
            "Goal: Turn spoken ideas into a persuasive presentation arc (Situation -> Complication -> Resolution -> Support).\n"
            "Structure (omit empty sections, except `## Action items`):\n"
            "- `## Audience & goal`: Who the presentation is for and what they should think, feel, or do.\n"
            "- `## Situation`: Current context or baseline reality.\n"
            "- `## Complication`: The core problem, tension, or opportunity.\n"
            "- `## Key message`: The central thesis or resolution to land.\n"
            "- `## Storyline`: Numbered narrative beats (`1. **[Slide/Beat Title]:** [Main point to make]`).\n"
            "- `## Evidence & examples`: Specific data points, stories, or demos to include.\n"
            "- `## Action items`: Mandatory final section with `- [ ] [Deck prep or research task]` checkboxes.\n"
            "Rules:\n"
            "- Arrange beats into a logical narrative order even if the speaker jumped around while thinking out loud."
        ),
    },
    "reading_notes": {
        "label": "Document & reading notes",
        "description": "Key takeaways, critiques, and follow-ups dictated while reading a document or report.",
        "instructions": (
            "Goal: Synthesize spoken commentary made while reviewing a document, article, or report.\n"
            "Structure (omit empty sections, except `## Action items`):\n"
            "- `## Source & context`: Document title, author, or purpose if mentioned.\n"
            "- `## Core takeaways`: Main facts, arguments, or findings highlighted by the speaker.\n"
            "- `## Reflections & critique`: The speaker's own reactions, agreements, pushbacks, or connections to their work.\n"
            "- `## Notable data & quotes`: Specific figures or passages called out.\n"
            "- `## Action items`: Mandatory final section (`- [ ] [Task]`) for things to verify, share, or apply based on the reading.\n"
            "Rules:\n"
            "- Clearly separate what the document says (`Core takeaways`) from what the speaker thinks about it (`Reflections & critique`)."
        ),
    },
    "doc_draft": {
        "label": "Document / memo brief",
        "description": "Structured outline or first-draft brief for a document, proposal, or email.",
        "instructions": (
            "Goal: Convert dictated thoughts into a clean, structured document outline ready for writing.\n"
            "Structure (omit empty sections, except `## Action items`):\n"
            "- `## Purpose & audience`: What this document is and who will read it.\n"
            "- `## Executive summary`: 2–3 sentence synthesis of the main proposal or message.\n"
            "- `## Structured outline`: Logical `### [Section Heading]` blocks containing bulleted key points and supporting arguments dictated by the speaker.\n"
            "- `## Gaps & missing data`: Placeholders or info the speaker noted they still need to look up.\n"
            "- `## Action items`: Mandatory final section (`- [ ] [Drafting, review, or data-gathering task]`).\n"
            "Rules:\n"
            "- Elevate casual spoken phrasing into crisp, professional prose suitable for a business document."
        ),
    },
    "client_prep": {
        "label": "Client / meeting prep",
        "description": "Pre-meeting brief with objectives, talking points, and questions to ask.",
        "instructions": (
            "Goal: Organize pre-call thoughts into an actionable cheat sheet for an upcoming meeting.\n"
            "Structure (omit empty sections, except `## Action items`):\n"
            "- `## Meeting objective`: Client/attendee name and the specific goal for the conversation.\n"
            "- `## Context & background`: Relevant history, status, or sensitivities mentioned.\n"
            "- `## Key talking points`: Bulleted points or updates the speaker wants to deliver.\n"
            "- `## Questions to ask`: Specific questions the speaker wants answered during the call.\n"
            "- `## Potential pushback & responses`: Anticipated objections and how the speaker plans to address them.\n"
            "- `## Action items`: Mandatory final section (`- [ ] [Pre-meeting prep task]`).\n"
            "Rules:\n"
            "- Keep bullet points punchy and scannable so the user can glance at them live during the call."
        ),
    },
}


def load_note_template(template_id):
    """Return the built-in template spec for `template_id`.

    Raises `LiveNoteError` for unknown ids so the tool handler can report a
    clean error back to the model instead of crashing the job.
    """
    tid = str(template_id or "").strip()
    spec = NOTE_TEMPLATES.get(tid)
    if not spec:
        known = ", ".join(sorted(NOTE_TEMPLATES))
        raise LiveNoteError(
            f"unknown note template {tid!r}; choose one of: {known}")
    return {"templateId": tid, **spec}


def template_instructions(template_id) -> str:
    """Structure instructions for a template id, or '' when unknown/empty."""
    tid = str(template_id or "").strip()
    spec = NOTE_TEMPLATES.get(tid)
    return str(spec.get("instructions") or "") if spec else ""

TEMPLATE_DESCRIPTIONS = "; ".join(
    f"{key} = {val['description']}" for key, val in NOTE_TEMPLATES.items()
)

LOAD_NOTE_TEMPLATE_TOOL = {
    "type": "function",
    "function": {
        "name": "load_note_template",
        "description": (
            "Load the structure template for this solo dictation note. You MUST call "
            "this before rewriting the transcript so you use the right structure. "
            f"Available templates: {TEMPLATE_DESCRIPTIONS}. "
            "Pick the single best template that matches the speaker's intent; "
            "default to 'general' if the recording covers mixed topics without a "
            "clear specialized format."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "templateId": {
                    "type": "string",
                    "enum": list(NOTE_TEMPLATES.keys()),
                    "description": "Template ID to load.",
                },
            },
            "required": ["templateId"],
        },
    },
}

def note_tools(include_fact_tools=True, include_template_tool=True):
    """Tool list for a live-note model call.

    The template tool is available in every mode (including general notes with
    no client scope). Fact/block tools are only useful when fact candidates are
    present.
    """
    tools = []
    if include_template_tool:
        tools.append(LOAD_NOTE_TEMPLATE_TOOL)
    if include_fact_tools:
        tools.extend(LIVE_TOOLS)
    return tools


# The tool surface the note model is given. Defined here, executed in
# `live_manager.py` -- this module stays dependency-free, and a schema is text.
# Four tools, all of them about the two things the model genuinely cannot do
# from the prompt alone: read a fact's *body* (only titles are sent) and change
# one paragraph of a note it has already written (the prompt shows a snapshot).
LIVE_TOOL_ROUNDS = int(os.getenv("MEM_LIVE_TOOL_ROUNDS") or 3)

LIVE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_fact",
            "description": (
                "Read the full text of one fact. Use it when a candidate "
                "title looks relevant and you need the detail before citing "
                "it, or to re-read a fact this note already references."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "factId": {
                        "type": "string",
                        "description": "An exact id from the candidate or "
                                       "reference list.",
                    },
                },
                "required": ["factId"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_note_block",
            "description": (
                "Read one paragraph of the current note by its number."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "block": {
                        "type": "integer",
                        "description": "1-based paragraph number of the note.",
                    },
                },
                "required": ["block"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_note_block",
            "description": (
                "Replace one paragraph of the current note. Use it to merge a "
                "new point into an existing thought, or to correct a paragraph "
                "an earlier update got wrong. Other paragraphs are untouched."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "block": {
                        "type": "integer",
                        "description": "1-based paragraph number to replace.",
                    },
                    "markdown": {
                        "type": "string",
                        "description": "The paragraph's new Markdown text.",
                    },
                },
                "required": ["block", "markdown"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "append_note_block",
            "description": (
                "Add a new paragraph at the end of the note, for a thought "
                "that does not belong in an existing one."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "markdown": {
                        "type": "string",
                        "description": "The new paragraph in Markdown.",
                    },
                },
                "required": ["markdown"],
            },
        },
    },
]


BLOCK_TEMPLATE = "NOTE TEMPLATE"
BLOCK_SUPERSEDED = "REMOVED OR EDITED SPEECH"


def build_live_prompt(note, segments, referenced, candidates,
                      client="", context="", language="",
                      template_instructions="", superseded=None) -> str:
    """The exact user prompt for one summarise call.

    Only the content blocks below (and a one-line client/project header) are
    included. `segments` is whatever the caller has already narrowed to
    *unconsumed* rows -- this function does not look at consumed state, because
    that is graph state and this module stays dependency-free. Candidate and
    reference dicts are reduced to id/title here, so a caller cannot leak a
    body into the window by passing a full record. `superseded`, when non-empty,
    adds the block describing earlier speech that was edited or deleted.
    """
    title, text = _note_parts(note)
    note_block = (f"{title}\n\n{render_note_blocks(text)}".strip()
                  if (title or text) else "(no note yet)")
    transcript_block = format_segments(segments) or "(no new speech)"
    superseded_block = format_superseded_segments(superseded)

    reference_lines = [f"- {fact_title(fact)}"
                       for fact in (referenced or []) if fact_title(fact)]
    candidate_lines = [f"- {fact_id(fact)}: {fact_title(fact)}"
                       for fact in (candidates or [])
                       if fact_id(fact) and fact_title(fact)]

    client_name = str(client or "").strip()
    context_name = str(context or "").strip()
    header = f"Client: {client_name or '(none identified)'}\n"
    header += f"Project: {context_name or '(none identified)'}"
    if not client_name and not context_name:
        header += "\nScope: general recording (no client or project identified)"
    directive = language_directive(language, "note")
    if directive:
        header += "\n\n" + directive

    blocks = [header, f"### {BLOCK_NOTE}\n{note_block}"]
    if superseded_block:
        blocks.append(f"### {BLOCK_SUPERSEDED}\n{superseded_block}")
    blocks.extend([
        f"### {BLOCK_TRANSCRIPT}\n{transcript_block}",
        f"### {BLOCK_REFERENCES}\n" + ("\n".join(reference_lines) or "(none)"),
        f"### {BLOCK_CANDIDATES}\n" + ("\n".join(candidate_lines) or "(none)"),
    ])
    template_text = str(template_instructions or "").strip()
    if template_text:
        blocks.append(
            f"### {BLOCK_TEMPLATE}\n{template_text}\n\n"
            "Follow this template's structure. Use only information stated in "
            "the transcript/note; do not invent facts, names, dates, owners, "
            "numbers, or tasks."
        )
    return "\n\n".join(blocks)


def _sanitize_json_escapes(payload):
    """Double a backslash that starts an invalid JSON escape.

    A run of backslashes is pairs of literal backslashes when its length is
    even, so only the last backslash of an odd run can start an escape - and
    it is doubled only when the next character is not a valid escape opener
    (or is a \\u without four hex digits after it).
    """
    hexdigits = set("0123456789abcdefABCDEF")
    out = []
    i, n = 0, len(payload)
    while i < n:
        if payload[i] != "\\":
            out.append(payload[i])
            i += 1
            continue
        j = i
        while j < n and payload[j] == "\\":
            j += 1
        run = j - i
        nxt = payload[j] if j < n else ""
        bad = bool(nxt) and run % 2 == 1 and (
            nxt not in '"\\/bfnrtu'
            or (nxt == "u" and (len(payload[j + 1:j + 5]) < 4
                               or any(c not in hexdigits
                                      for c in payload[j + 1:j + 5]))))
        out.append("\\" * (run + 1 if bad else run))
        i = j
    return "".join(out)


def _json_object(raw) -> dict:
    """Pull one JSON object out of a model answer, fences and prose included."""
    text = str(raw or "").strip()
    if not text:
        raise LiveNoteError("the model returned an empty answer")
    text = re.sub(r"^\s*```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```\s*$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise LiveNoteError("the model answer contained no JSON object")
    # A note is Markdown, and Markdown is full of lone backslashes (`\*`,
    # `\$`). The model writes them as if they were JSON escapes, which the
    # strict decoder rejects on an otherwise complete answer. Only the
    # invalid ones are doubled: a truncated answer has no closing object to
    # parse either way, so it still fails and is still retried.
    payload = _sanitize_json_escapes(text[start:end + 1])
    try:
        value = json.loads(payload)
    except (ValueError, TypeError):
        try:
            value = json.loads(payload, strict=False)
        except (ValueError, TypeError) as exc:
            raise LiveNoteError(f"the model answer was not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise LiveNoteError("the model answer was not a JSON object")
    return value


def build_note_response_format():
    """JSON schema for the note answer; mirrors parse_note_json's contract.

    `title` and `text` are required. `referencedFactIds` is not, because an
    answer that omits it means "keep the current links" rather than "unlink
    everything".
    """
    return {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "text": {"type": "string"},
            "referencedFactIds": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["title", "text"],
    }


def parse_note_json(raw, allowed_ids, existing_ids=(), max_chars=None) -> dict:
    """Validate a model answer into `{title, text, referencedFactIds}`.

    Unknown ids are dropped rather than treated as an error: the model naming a
    fact outside the client-scoped candidate list is a reason not to link it,
    not a reason to discard an otherwise good note.

    **`referencedFactIds` replaces the note's references; it is not unioned into
    them.** The union was here so an id the model forgot stayed linked, and it
    turned every early over-link permanent: the list could only grow, so a note
    that started by citing its whole project scope could never be corrected. The
    model is told the list replaces the current one, and the facts it references
    today are in the prompt (and in `allowed_ids`) so keeping one costs it
    nothing. An answer that omits the key altogether keeps what is there —
    "unchanged" is a legitimate answer for a section that adds nothing.

    `LIVE_REFERENCE_LIMIT` is a backstop on count, not a target: the candidate
    list is the entire client scope, so a note citing more than a dozen records
    is describing the project rather than this meeting.

    An over-long note raises `LiveNoteTooLong` instead of being sliced. A note
    cut at a fixed character count ends mid-sentence and reads as complete,
    which is the silent-loss shape this repository bans for transcripts.
    """
    allowed = {str(value) for value in (allowed_ids or []) if value}
    existing = [str(value) for value in (existing_ids or []) if value]
    limit = LIVE_NOTE_MAX_CHARS if max_chars is None else max(1, int(max_chars))

    data = _json_object(raw)
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        raise LiveNoteError("the model answer had no note text")
    # A model that echoed the prompt's `[N]` paragraph numbers back into its
    # answer must not store them: the numbering is a tool address, not content.
    text = strip_block_markers(text).strip()
    if len(text) > limit:
        raise LiveNoteTooLong(
            f"the note is {len(text)} chars, over the {limit}-char limit; "
            "it must be compacted rather than truncated"
        )

    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        title = "Live notes"
    title = " ".join(title.split())[:NOTE_TITLE_MAX_CHARS]

    raw_refs = data.get("referencedFactIds")
    if isinstance(raw_refs, str):
        raw_refs = [raw_refs]
    if not isinstance(raw_refs, (list, tuple)):
        raw_refs = []
    # Absent and empty are different answers: absent means "leave the list
    # alone", empty means "this note references nothing".
    if "referencedFactIds" not in data:
        raw_refs = existing

    ordered = []
    for cid in raw_refs:
        if len(ordered) >= LIVE_REFERENCE_LIMIT:
            break
        cid = str(cid or "").strip()
        if cid and cid in allowed and cid not in ordered:
            ordered.append(cid)

    return {"title": title, "text": text, "referencedFactIds": ordered}


def assistant_note_turn(result) -> dict:
    """Canonical assistant message for continuation history.

    Always returns {"role": "assistant", "content": <JSON string>} with
    exactly title, text, referencedFactIds in stable key order. It must never
    include tool calls or unvalidated extra keys.
    """
    if isinstance(result, dict):
        title = result.get("title")
        text = result.get("text")
        refs = result.get("referencedFactIds")
    else:
        title = getattr(result, "title", None)
        text = getattr(result, "text", None)
        refs = getattr(result, "referencedFactIds", None)
    if isinstance(refs, str):
        refs = [refs]
    if not isinstance(refs, (list, tuple)):
        refs = []
    payload = {
        "title": str(title or ""),
        "text": str(text or ""),
        "referencedFactIds": [str(value) for value in refs if value],
    }
    content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return {"role": "assistant", "content": content}


def live_history_chars(messages) -> int:
    """Conservative character count of a continuation message list.

    Sums message content strings and any serialised tool_calls. Input that is
    not a list or tuple (including None) returns 0. Used with live_output_budget
    so history cannot silently push the prompt past the context window.
    """
    if not isinstance(messages, (list, tuple)):
        return 0
    total = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if content:
            total += len(str(content))
        tool_calls = message.get("tool_calls")
        if tool_calls:
            total += len(json.dumps(
                tool_calls, ensure_ascii=False, separators=(",", ":")
            ))
    return total


COMPACT_SYSTEM_PROMPT = """You condense a live meeting note that has grown too long.

Return one JSON object with exactly `title` and `text`.

Rules:
- Keep the note's headings, bullets and factual detail. This is a condensation,
  not a new summary: do not drop decisions, owners, numbers or open questions.
- Remove repetition and filler first. Merge bullets that say the same thing.
- Never invent anything and never add a section that is not already present.
- `title` must stay recognisable as the same meeting note.
- `text` must be strictly shorter than the note you were given and must fit
  inside the target length.
- Return JSON only. No markdown fences, no commentary.
"""


def build_compaction_prompt(note, max_chars=None) -> str:
    """The prompt for the one compaction pass, with its target stated.

    Compaction is a separate call because a note at the character limit cannot
    absorb another window: the summarise answer would be rejected as too long
    and the window would be lost. The target is a real number rather than
    "shorter", because a model asked to shorten by an unspecified amount
    usually returns something a few characters shorter and the next window
    fails for the same reason.
    """
    limit = LIVE_NOTE_MAX_CHARS if max_chars is None else max(1, int(max_chars))
    title, text = _note_parts(note)
    target = max(1, int(limit * 0.7))
    return "\n\n".join([
        f"Target length: at most {target} characters (the hard limit is {limit}).",
        f"### NOTE TITLE\n{title or '(untitled)'}",
        f"### NOTE TEXT\n{text or '(empty)'}",
    ])


NOTE_MIN_BLOCKS = 2
NOTE_SINGLE_BLOCK_CHARS = 400
# A title shorter than this is a word, not a name: linking a record because
# the note contains "Status" or "AI" is the over-linking the prompt forbids.
NOTE_REFERENCE_MIN_TITLE = 3


def note_structure_problem(text) -> str:
    """Why a note reads as one block, or "" when it has structure.

    The live note is read one thought at a time; a single dense paragraph is
    the wall of text the note exists to replace. The model is **told** to write
    Markdown, and a 4b model answers one block anyway -- measured in production
    as a 1023-character `text` with no newline in it at all -- so the result is
    checked rather than assumed. Trusting the prompt is how a single paragraph
    reached the reader while every test above it was green.

    A short note is not a problem: two sentences have nothing to split. The
    check only fires on a block long enough that splitting it would have
    changed how it reads.
    """
    body = (text or "").strip()
    if not body:
        return "the note is empty"
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", body) if part.strip()]
    blocks = [part for part in paragraphs if not part.startswith("#")]
    if len(blocks) >= NOTE_MIN_BLOCKS:
        return ""
    if blocks and len(blocks[0]) <= NOTE_SINGLE_BLOCK_CHARS:
        return ""
    return (
        f"the note is {len(blocks) or 1} block(s) of prose at {len(body)} "
        "chars; it reads as a wall of text rather than paragraphs"
    )


STRUCTURE_SYSTEM_PROMPT = """You re-format one live meeting note.

Return one JSON object with exactly `title` and `text`.

Rules:
- This is a formatting pass, not a summary. Keep every sentence, name, number,
  date, owner and decision exactly as it is. Do not shorten, merge or drop
  anything.
- Split the prose into paragraphs, one per thought, separated by a blank line.
- Give each topic its own `## ` heading. There must be more than one paragraph.
- Keep existing headings, bullets and checklists as they are; only split prose
  that runs together.
- Return JSON only. No markdown fences, no commentary.
"""


def build_structure_prompt(note) -> str:
    """The prompt for the one re-formatting pass.

    The note alone is sent, not the transcript: this pass has to change the
    shape of the text and nothing else, and a model handed the transcript again
    rewrites the note's content instead of its paragraphs. That also keeps the
    call cheap, which matters because it is a second call per window.
    """
    title, text = _note_parts(note)
    return "\n\n".join([
        f"### NOTE TITLE\n{title or '(untitled)'}",
        f"### NOTE TEXT\n{text or '(empty)'}",
        "Re-format this note: the same words, split into paragraphs under "
        "`## ` headings.",
    ])


def estimate_prompt_tokens(prompt_chars) -> int:
    """Conservative token estimate for a prompt, rounded up."""
    try:
        chars = max(0, int(prompt_chars))
    except (TypeError, ValueError):
        chars = 0
    return int(math.ceil(chars / LIVE_PROMPT_CHARS_PER_TOKEN))


def rebuild_window_chars():
    """Chars of transcript a rebuild window may carry, from the note budget."""
    room = LIVE_CONTEXT_TOKENS - LIVE_MIN_NUM_PREDICT - REBUILD_RESERVE_TOKENS
    return max(LIVE_WINDOW, int(room * LIVE_PROMPT_CHARS_PER_TOKEN))


def note_predict_cap():
    """Most tokens a note answer needs: a maximal note plus the floor margin."""
    return (int(LIVE_NOTE_MAX_CHARS / LIVE_PROMPT_CHARS_PER_TOKEN)
            + LIVE_MIN_NUM_PREDICT)


def live_output_budget(prompt_chars, context_tokens=None, min_predict=None,
                       history_chars=0) -> dict:
    """How many output tokens are left after the prompt and history.

    Returns a dict so the caller can refuse with the same numbers it computed:
    `{ok, prompt_tokens, budget, floor, reason}`. The floor is inclusive -- a
    budget exactly equal to `min_predict` is allowed -- because a boundary that
    is off by one token is indistinguishable from a working guard until the
    answer is cut off.
    """
    context = LIVE_CONTEXT_TOKENS if context_tokens is None else max(1, int(context_tokens))
    floor = LIVE_MIN_NUM_PREDICT if min_predict is None else max(1, int(min_predict))
    try:
        prompt_chars_int = max(0, int(prompt_chars))
    except (TypeError, ValueError):
        prompt_chars_int = 0
    try:
        history_chars_int = max(0, int(history_chars))
    except (TypeError, ValueError):
        history_chars_int = 0
    total_chars = prompt_chars_int + history_chars_int
    prompt_tokens = estimate_prompt_tokens(total_chars)
    budget = context - prompt_tokens
    if budget < floor:
        label = "prompt + history" if history_chars_int else "prompt"
        return {
            "ok": False,
            "prompt_tokens": prompt_tokens,
            "budget": max(0, budget),
            "floor": floor,
            "reason": (f"the {label} is {prompt_tokens} tokens of a {context}-token "
                       f"window, leaving {max(0, budget)} for the note; at least "
                       f"{floor} are needed, so select less text or raise "
                       f"MEM_LIVE_CONTEXT_TOKENS"),
        }
    return {
        "ok": True,
        "prompt_tokens": prompt_tokens,
        "budget": budget,
        "floor": floor,
        "reason": None,
    }


def segment_windows(segments, window=None, close_on_boundary=True):
    """Batch segments into windows without ever splitting one segment.

    A single segment longer than the window is returned as its own batch: half
    a sentence is not a smaller unit of meaning, and dropping the tail is the
    failure mode windowing exists to prevent. Overlap is deliberately absent --
    unlike free text, a segment is a complete unit, so repeating one would make
    the model write the same paragraph into the note twice.

    **A window also closes on a pause** when `close_on_boundary` is true (the
    default). The character budget is a transport limit -- it exists because
    the model has a context -- but the boundary the note is *written* on is the
    point where the speaker stopped talking, and `segment_boundary` is the only
    thing that knows where that was. Windows cut purely on characters produced
    notes that merged two unrelated thoughts and split one in half, which is
    what "a wall of short text" was describing.

    A rebuild passes `close_on_boundary=False`: every reconstructed block ends
    on a boundary, so honouring them would put one block in every window and
    turn a whole-transcript rebuild into one model call per block. For a
    rebuild the pause has no meaning across the whole transcript, so the size
    budget alone decides how few calls it takes.
    """
    size = LIVE_WINDOW if window is None else max(1, int(window))
    batches = []
    current = []
    used = 0
    pending_close = False
    for segment in segments or []:
        text = segment_text(segment)
        if not text:
            continue
        line_length = len(text) + len(segment_speaker(segment)) + 12
        if current and (pending_close or used + line_length > size):
            batches.append(current)
            current = []
            used = 0
        current.append(segment)
        used += line_length
        pending_close = close_on_boundary and segment_boundary(segment)
    if current:
        batches.append(current)
    return batches


def with_time_offset(segment, offset):
    """A copy of one segment with its connection-relative times shifted.

    asr-mcp's timestamps restart at zero on every upstream connection, and a
    Live notes session pauses by reconnecting. Without the stored offset a
    resumed segment appears to come from the start of the meeting again.
    """
    try:
        shift = max(0.0, float(offset or 0))
    except (TypeError, ValueError):
        shift = 0.0
    if isinstance(segment, dict):
        result = dict(segment)
        result["startSec"] = segment_start(segment) + shift
        result["endSec"] = segment_end(segment) + shift
        return result
    result = dict(getattr(segment, "__dict__", {}) or {})
    result["startSec"] = segment_start(segment) + shift
    result["endSec"] = segment_end(segment) + shift
    return result


def offset_segments(segments, offset):
    return [with_time_offset(segment, offset) for segment in (segments or [])]


def asr_segment(payload, offset=0.0):
    """Map one asr-mcp message to the segment this app stores.

    Returns ``None`` for anything that is not a non-empty ``transcript``.
    asr-mcp timestamps restart at zero on every connection, so the caller adds
    the stored maximum end offset; a segment written on a resumed socket
    without it would appear at the beginning of the recording and the next
    pause would summarise the transcript out of order.

    ``end`` is preferred, with ``start + duration`` as the fallback. An
    inverted or missing pair is clamped to ``start`` rather than raising,
    because a malformed timing field must not drop the words.
    """
    if not isinstance(payload, dict) or payload.get("type") != "transcript":
        return None
    text = str(payload.get("text") or "").strip()
    if not text:
        return None
    try:
        start_raw = float(payload.get("start") or 0.0)
        end_raw = payload.get("end")
        if end_raw is None:
            end_raw = start_raw + float(payload.get("duration") or 0.0)
        start = max(0.0, start_raw + float(offset or 0.0))
        end = max(start, float(end_raw) + float(offset or 0.0))
    except (TypeError, ValueError):
        return None
    return {
        "text": text,
        "speaker": str(payload.get("speaker") or ""),
        "startSec": start,
        "endSec": end,
    }


# Raw ASR slices separated by less than this gap belong to the same raw
# segment. One second is enough now the audio-clock coalescer behaves.
LIVE_SEGMENT_SEPARATION_SEC = 1.0


def segment_slice_continuation(open_segment: Optional[dict],
                               item: Optional[dict],
                               separation_sec: float = LIVE_SEGMENT_SEPARATION_SEC) -> bool:
    """True when the incoming ASR slice continues the open raw segment."""
    if not isinstance(open_segment, dict) or not isinstance(item, dict):
        return False
    try:
        gap = float(item.get("startSec") or 0.0) - float(
            open_segment.get("endSec") or 0.0)
    except (TypeError, ValueError):
        return False
    return gap < float(separation_sec)


def merge_segment_slice(open_segment: dict, item: dict) -> dict:
    """Append one ASR slice to an open raw segment's text and span."""
    left = str(open_segment.get("text") or "").strip()
    right = str(item.get("text") or "").strip()
    if left and right:
        text = left + " " + right
    else:
        text = left or right
    try:
        start = min(float(open_segment.get("startSec") or 0.0),
                    float(item.get("startSec") or 0.0))
        end = max(float(open_segment.get("endSec") or 0.0),
                  float(item.get("endSec") or 0.0))
    except (TypeError, ValueError):
        start = float(open_segment.get("startSec") or 0.0)
        end = float(open_segment.get("endSec") or 0.0)
    speaker = str(open_segment.get("speaker") or "").strip()
    if not speaker:
        speaker = str(item.get("speaker") or "").strip()
    return {"text": text, "startSec": start, "endSec": end, "speaker": speaker}


def _origin_of(url) -> str:
    """scheme://host[:port] for an absolute URL, else ''."""
    value = str(url or "").strip()
    if not value:
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def origin_allowed(origin, base_url, request_origin="") -> bool:
    """Whether a WebSocket handshake's Origin may open a recording socket.

    `BASE_URL` includes the proxy mount (`https://host/mem-mcp`), so only its
    scheme and host are compared. An **absent** Origin is allowed: a browser
    always sends one, so its absence means a scripted client, which cannot be
    the target of cross-site WebSocket hijacking and still has to present a
    session cookie. A literal `null` Origin is not absent -- sandboxed iframes
    send it -- and is refused.

    When `BASE_URL` is relative or unset there is no origin to compare against.
    The caller may pass the request's own origin as `request_origin`; without
    one, a supplied Origin is refused rather than waved through.
    """
    value = str(origin or "").strip().lower().rstrip("/")
    if value == "":
        return True
    if value == "null":
        return False
    expected = _origin_of(base_url) or _origin_of(request_origin)
    return bool(expected) and value == expected


def asr_languages_url(ws_url: str) -> str:
    """The HTTP URL that validates an asr-mcp key without loading a model.

    `MEM_ASR_WS_URL` points at the streaming socket, and asr-mcp loads the
    recogniser when a socket opens: checking whether a key works therefore cost
    a model load on a 4 GB card that Ollama is also using. `GET
    /api/asr/languages` sits behind the same auth middleware and answers from a
    static list, so a key can be verified for the price of an HTTP round trip.

    Derived from the socket URL rather than configured separately -- two knobs
    naming the same server drift, and the one that is wrong is the one nobody
    edits. Returns `""` when no URL is configured, which the caller reports as
    unreachable.
    """
    parts = urlsplit(str(ws_url or "").strip())
    if not parts.netloc:
        return ""
    scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, "http")
    path = parts.path or "/"
    if "/ws/" in path:
        path = path.split("/ws/", 1)[0]
    else:
        path = path.rsplit("/", 1)[0]
    path = path.rstrip("/") + "/languages"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def asr_unload_url(ws_url: str) -> str:
    """The HTTP URL that unloads the ASR model from GPU memory."""
    parts = urlsplit(str(ws_url or "").strip())
    if not parts.netloc:
        return ""
    scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, "http")
    path = parts.path or "/"
    if "/ws/" in path:
        path = path.split("/ws/", 1)[0]
    else:
        path = path.rsplit("/", 1)[0]
    path = path.rstrip("/") + "/unload"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


# --- the pause tail -------------------------------------------------------
# asr-mcp ends a turn after 320 ms of *sub-threshold audio*, and then holds the
# closed turn for a further second looking for something to merge it with. A
# client that simply stops sending therefore strands the last utterance: the
# detector's open turn is only flushed at disconnect, and the transcripts that
# flush produces are sent to a socket the client has already closed. That is
# why a pause sends real silence first, and only then the end-of-stream frame.
LIVE_TAIL_SILENCE_MS = int(os.getenv("MEM_LIVE_TAIL_SILENCE_MS") or 480)

# 1024 samples at 16 kHz is the block the browser's worklet posts, so the tail
# is shaped like the audio it follows rather than like a different client.
LIVE_AUDIO_BLOCK_SAMPLES = 1024
LIVE_ASR_SAMPLE_RATE = 16000

# The legacy frame header every audio packet carries: channel (0 = mic), then
# a sequence number. Raw int16 LE PCM follows it.
LIVE_AUDIO_HEADER = struct.Struct("<II")

# One turn frame declaring MSG_FLUSH and carrying no audio, laid out as asr-mcp's
# TURN_HEADER = struct.Struct("<4sBBHQII"): magic, version, msg_type, channel,
# start_sample, n_samples, sequence. Spelled out here rather than imported
# because asr-mcp is another process on the end of a socket, not a dependency.
LIVE_FLUSH_FRAME = struct.pack("<4sBBHQII", b"LVT1", 1, 2, 0, 0, 0, 0)


def pause_flush_frames(silence_ms=None, sequence=0, sample_rate=None):
    """The frames that get the last utterance out of asr-mcp before a pause.

    Both halves are needed, and the order is the whole point. The silence
    closes the turn the detector still has open -- it needs ten 32 ms frames
    below the end threshold, so half a second is used rather than the exact
    320 ms, because the detector realigns frames from wherever the last one
    ended. Only once that turn is closed and held in the coalescer does the
    flush frame end the stream: asr-mcp *skips its own detector flush* when it
    sees an explicit one, so flushing first throws the open utterance away
    instead of saving it.

    A burst is enough even though the coalescer waits a second before releasing
    a held turn, because that wait is wall-clock and the flush frame releases
    the turn immediately. That is also why trailing bytes on their own do not
    work: the client would have to keep the socket open for real time, and it
    has no way to know when the wait is over.

    Returns the frames in wire order, the end-of-stream frame last. Empty
    silence returns just the flush, which still drains what the coalescer holds.
    """
    rate = int(sample_rate or LIVE_ASR_SAMPLE_RATE)
    ms = LIVE_TAIL_SILENCE_MS if silence_ms is None else int(silence_ms)
    total = max(0, int(round(rate * ms / 1000.0)))
    frames = []
    sent = 0
    seq = int(sequence)
    while sent < total:
        take = min(LIVE_AUDIO_BLOCK_SAMPLES, total - sent)
        frames.append(LIVE_AUDIO_HEADER.pack(0, seq & 0xFFFFFFFF) + b"\x00" * (take * 2))
        seq += 1
        sent += take
    frames.append(LIVE_FLUSH_FRAME)
    return frames


def wav_header(data_bytes: int, sample_rate: int = LIVE_ASR_SAMPLE_RATE) -> bytes:
    """A canonical 44-byte WAV header for mono 16-bit PCM."""
    channels, width = 1, 2
    rate = int(sample_rate)
    size = int(data_bytes)
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + size, b"WAVE",
        b"fmt ", 16, 1, channels, rate,
        rate * channels * width, channels * width, width * 8,
        b"data", size,
    )


class WavSampleWriter:
    """Append forwarded microphone audio to a WAV file that can be played back.

    Debug aid for "the recogniser does not hear me": the file holds exactly the
    PCM mem-mcp forwarded to asr-mcp (the 8-byte legacy frame header stripped),
    so listening to it separates the two halves of the pipeline. Speech-like
    audio means the browser side is fine and the recogniser is the suspect;
    over-levelled or garbled audio points at the worklet's levelling.

    The 44-byte header is reserved up front and rewritten on close, because the
    data length is only known then. Writes are plain buffered file writes: the
    stream is 32 KB/s, so this never meaningfully blocks the audio loop.
    """

    def __init__(self, path: str, sample_rate: int = LIVE_ASR_SAMPLE_RATE):
        self.path = path
        self.sample_rate = int(sample_rate)
        self._data_bytes = 0
        self._file = open(path, "wb")
        self._file.write(b"\x00" * 44)

    def write(self, frame: bytes) -> None:
        """Store one wire frame: header stripped, PCM appended."""
        payload = bytes(frame)[LIVE_AUDIO_HEADER.size:]
        if not payload:
            return
        self._file.write(payload)
        self._data_bytes += len(payload)

    def close(self) -> None:
        if self._file is None:
            return
        try:
            self._file.seek(0)
            self._file.write(wav_header(self._data_bytes, self.sample_rate))
        finally:
            self._file.close()
            self._file = None


class HighPassFilter:
    """Second-order Butterworth high-pass for the forwarded microphone audio.

    Why this exists: asr-mcp runs Silero on exactly the audio mem-mcp forwards,
    and a bass-heavy capture chain can put almost every bit of energy below
    200 Hz. Measured on a real sample from a USB microphone: 93.5% of the energy
    under 200 Hz scored Silero at 0.18 -- below its 0.30 speech gate -- while the
    same audio high-passed at 200 Hz scored 0.46. Human listeners called that
    recording clear; the recogniser did not, and the recogniser is the one that
    has to accept it. Whisper loses nothing from the removed band (telephone
    speech is 300-3400 Hz), so conditioning here turns a rejected recording
    into an accepted one without touching the text.

    Coefficients are the RBJ audio-EQ biquad with Q = 1/sqrt(2) (Butterworth),
    run in transposed direct form II on int16 samples. Filter state persists
    across blocks, so a stream of frames is filtered exactly as if it were one
    array; `process_frame` keeps the 8-byte legacy header untouched.
    """

    def __init__(self, cutoff_hz: float, sample_rate: int = LIVE_ASR_SAMPLE_RATE):
        cutoff = float(cutoff_hz)
        rate = float(sample_rate)
        if not (0.0 < cutoff < rate / 2.0):
            raise ValueError(
                f"high-pass cutoff must be between 0 and {rate / 2.0:.0f} Hz")
        self.cutoff_hz = cutoff
        self.sample_rate = int(sample_rate)
        w0 = 2.0 * math.pi * cutoff / rate
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / (2.0 * math.sqrt(0.5))
        a0 = 1.0 + alpha
        self.b0 = (1.0 + cos_w0) / 2.0 / a0
        self.b1 = -(1.0 + cos_w0) / a0
        self.b2 = self.b0
        self.a1 = -2.0 * cos_w0 / a0
        self.a2 = (1.0 - alpha) / a0
        # Transposed direct form II state, carried between blocks.
        self._z1 = 0.0
        self._z2 = 0.0

    def reset(self) -> None:
        self._z1 = 0.0
        self._z2 = 0.0

    def process(self, pcm: bytes) -> bytes:
        """Filter int16 LE mono PCM, returning same-length int16 LE PCM."""
        raw = bytes(pcm)
        count = len(raw) // 2
        if not count:
            return b""
        samples = struct.unpack(f"<{count}h", raw[:count * 2])
        z1, z2 = self._z1, self._z2
        out = [0] * count
        b0, b1, b2, a1, a2 = self.b0, self.b1, self.b2, self.a1, self.a2
        for index, sample in enumerate(samples):
            y = b0 * sample + z1
            z1 = b1 * sample - a1 * y + z2
            z2 = b2 * sample - a2 * y
            if y > 32767.0:
                y = 32767.0
            elif y < -32768.0:
                y = -32768.0
            out[index] = int(round(y))
        self._z1, self._z2 = z1, z2
        return struct.pack(f"<{count}h", *out)

    def process_frame(self, frame: bytes) -> bytes:
        """Filter one wire frame, preserving its legacy 8-byte header."""
        raw = bytes(frame)
        header = LIVE_AUDIO_HEADER.size
        if len(raw) <= header:
            return raw
        return raw[:header] + self.process(raw[header:])


class LivePriorityGate:
    """Per-user recording state and the generation counter that preempts jobs.

    A note job registers a cancellation callback **only while it is inside the
    LLM call**. Hooks are per registration: several concurrent model/tool calls
    can each register their own. `begin_recording` invokes every registered
    callback once and clears the list, so audio starting during generation
    stops the model run; audio starting during the commit does not, because the
    commit is the moment Qdrant and Neo4j must not be torn apart. The caller
    shields the commit and re-checks the generation immediately before it.

    The counter exists because a callback can race: a job that was between two
    windows when the recording began has no cancellation registered, so it
    compares the generation it captured with the current one before doing any
    further work.
    """

    def __init__(self, background_summarize=False):
        self._lock = threading.Lock()
        self._background_summarize = bool(background_summarize)
        self._state = {}
        # One open browser recording socket per account, including a paused
        # recording while that browser keeps its socket open. The value names
        # the transcription and the browser session that owns it.
        self._streams = {}

    def _entry(self, user_id):
        user = str(user_id or "").strip()
        if not user:
            raise ValueError("Live notes priority needs a user")
        state = self._state.get(user)
        if state is None:
            state = {"recording": False, "generation": 0, "cancel_llm": []}
            self._state[user] = state
        return state

    def begin_recording(self, user_id) -> int:
        with self._lock:
            state = self._entry(user_id)
            state["recording"] = True
            if self._background_summarize:
                generation = state["generation"]
                callbacks = []
            else:
                state["generation"] += 1
                callbacks = list(state["cancel_llm"])
                state["cancel_llm"].clear()
                generation = state["generation"]
        for callback in callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001 -- audio must not fail on a job's bug
                pass
        return generation

    def end_recording(self, user_id) -> None:
        with self._lock:
            self._entry(user_id)["recording"] = False

    def current_generation(self, user_id) -> int:
        with self._lock:
            return self._entry(user_id)["generation"]

    def is_recording(self, user_id) -> bool:
        with self._lock:
            return bool(self._entry(user_id)["recording"])

    def claim_live_stream(self, user_id: str, transcription_id: str,
                          owner: str) -> bool:
        """Reserve the account's live recording socket for one browser.

        Returns False when any browser already holds a live stream for the
        account, whether actively recording or paused. Paused counts because
        the owner browser still has its socket open and can resume/stop it.
        """
        user = str(user_id or "").strip()
        if not user:
            return False
        with self._lock:
            if user in self._streams:
                return False
            self._streams[user] = {
                "transcriptionId": str(transcription_id or ""),
                "owner": str(owner or ""),
            }
            return True

    def release_live_stream(self, user_id: str,
                            transcription_id: Optional[str] = None,
                            owner: Optional[str] = None) -> bool:
        """Drop the live-stream claim, optionally only when it still matches."""
        user = str(user_id or "").strip()
        if not user:
            return False
        with self._lock:
            current = self._streams.get(user)
            if current is None:
                return False
            if (transcription_id is not None
                    and current.get("transcriptionId") != transcription_id):
                return False
            if owner is not None and current.get("owner") != str(owner or ""):
                return False
            del self._streams[user]
            return True

    def live_stream_info(self, user_id: str) -> Optional[dict]:
        """The active live-stream claim for a user, if any."""
        user = str(user_id or "").strip()
        if not user:
            return None
        with self._lock:
            current = self._streams.get(user)
            return dict(current) if current else None

    def blocks_work(self, user_id) -> bool:
        """True when a recording should preempt/queue-block note jobs."""
        with self._lock:
            state = self._entry(user_id)
            return bool(state["recording"]) and not self._background_summarize

    def assert_idle(self, user_id) -> None:
        if self.blocks_work(user_id):
            raise RecordingActiveError(
                "Audio has priority: a recording is open, or its last seconds "
                "are still being transcribed. If you have already paused, give "
                "it a moment and try again."
            )

    def register_llm_cancel(self, user_id, callback) -> bool:
        """Register a per-call LLM-phase cancel hook. False when audio already started."""
        with self._lock:
            state = self._entry(user_id)
            if state["recording"] and not self._background_summarize:
                return False
            if not self._background_summarize:
                state["cancel_llm"].append(callback)
            return True

    def clear_llm_cancel(self, user_id, callback=None) -> None:
        """Remove one registered hook, or all when ``callback`` is None."""
        with self._lock:
            state = self._entry(user_id)
            if callback is None:
                state["cancel_llm"].clear()
            else:
                state["cancel_llm"][:] = [
                    registered for registered in state["cancel_llm"]
                    if registered is not callback
                ]
