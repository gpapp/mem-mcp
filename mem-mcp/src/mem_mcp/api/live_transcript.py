"""Pure helpers for reconstructing raw ASR segments into faithful speech.

Raw ``:TranscriptionSegment`` rows are ASR batches, not natural speech units:
batches cut sentences mid-thought and preserve spoken self-corrections.  This
module owns everything about turning those batches into structured
reconstructed transcript blocks without touching storage:

* the reconstruction system prompt and user prompt,
* deterministic rendering of blocks into speaker paragraphs,
* strict validation of the model's JSON answer against the input window,
* the adapter that feeds reconstructed blocks into the existing note machinery.

It imports only stdlib plus the two pure helpers from ``live_notes``
(``format_timestamp`` and ``LiveNoteError``), for the same reason
``live_notes.py`` and ``asr_corrections.py`` are dependency-light: these
decisions must be callable from a test on a machine with no Neo4j and no
Ollama.
"""

import json
import math
import re

from live_notes import LiveNoteError, format_timestamp

RECONSTRUCT_OUTPUT_SCHEMA = (
    '{"blocks":[{"speaker":"Speaker 1","startSec":0.0,"endSec":12.5,'
    '"text":"reconstructed speech","sourceSegmentIds":["segment-id"]}]}'
)

RECONSTRUCT_SYSTEM_PROMPT = (
    "You reconstruct faithful continuous speech from raw ASR batch segments "
    "of a live recording.\n"
    "This is reconstruction, not summarising: do not summarise, condense or "
    "drop speech merely because it is informal, repetitive or fragmented. "
    "Preserve every name, number, date, decision, example and detail that "
    "was spoken.\n"
    "Merge fragments cut by ASR batch boundaries and repair sentence "
    "boundaries, punctuation, capitalisation and spacing. Keep speaker turns "
    "and natural timestamps instead of artificial batch cuts; do not split "
    "or merge across a raw pause boundary or a consumed/unconsumed note-state "
    "change.\n"
    "Preserve all content: do not add facts, commentary or invented content, "
    "and do not omit speech.\n"
    "Translate nothing; keep the original language.\n"
    "Honour spoken self-corrections and spoken editing instructions: if a "
    "speaker says \"actually\", \"sorry, I meant...\", \"scratch that\", "
    "\"remove the last sentence\" or similar, rewrite the reconstructed "
    "speech to the corrected final wording or instruction result. Raw ASR "
    "segments remain unchanged.\n"
    "Each output block must supply sourceSegmentIds chosen from the provided "
    "raw segment ids; cover every provided raw segment exactly once and never "
    "reference unknown ids.\n"
    "Return one JSON object only, with no markdown fences or prose, in this "
    "exact schema:\n"
    + RECONSTRUCT_OUTPUT_SCHEMA
)


def _value(record, name, default=None):
    if isinstance(record, dict):
        return record.get(name, default)
    return getattr(record, name, default)


def _number(value, default=0.0):
    if isinstance(value, bool):
        return default
    try:
        result = float(value if value is not None else default)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return max(0.0, result)


def _segment_id(segment):
    return str(_value(segment, "id", "") or "").strip()


def _segment_start(segment):
    if isinstance(segment, dict):
        value = segment.get("startSec", segment.get("start", 0))
    else:
        value = getattr(segment, "startSec", getattr(segment, "start", 0))
    return _number(value, 0.0)


def _segment_end(segment):
    if isinstance(segment, dict):
        value = segment.get("endSec", segment.get("end", 0))
    else:
        value = getattr(segment, "endSec", getattr(segment, "end", 0))
    return _number(value, 0.0)


def _segment_consumed(segment):
    return bool(_value(segment, "consumedBy", None))


def _segment_boundary(segment):
    return bool(_value(segment, "boundary", False))


def _ordered_blocks(blocks):
    """Blocks in transcript order, using ``order`` where present.

    Persisted blocks carry an explicit ``order``, but callers building blocks
    for the first time may only have the list order; falling back to the
    original index keeps both deterministic.
    """
    entries = []
    for index, block in enumerate(blocks or []):
        order = None
        if isinstance(block, dict):
            raw_order = block.get("order")
            if raw_order is not None and not isinstance(raw_order, bool):
                try:
                    order = int(raw_order)
                except (TypeError, ValueError):
                    order = None
        entries.append((index if order is None else order, index, block))
    entries.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in entries]


def _render_block(block):
    if not isinstance(block, dict):
        return ""
    text = str(block.get("text") or "").strip()
    if not text:
        return ""
    speaker = str(block.get("speaker") or "").strip()
    start = _number(block.get("startSec", block.get("start", 0)))
    stamp = format_timestamp(start)
    if speaker:
        return f"[{stamp}] {speaker}: {text}"
    return f"[{stamp}] {text}"


def render_reconstructed_text(blocks):
    """Render transcript blocks as `[mm:ss] Speaker: text` paragraphs.

    Empty-text blocks are skipped and blocks are ordered by ``order`` (falling
    back to list order), so the rendered snapshot is deterministic.  A blank
    line separates blocks: a block is already a coherent speech paragraph, so
    rendering never splits one mid-block or inserts artificial ASR cuts.
    """
    lines = [_render_block(block) for block in _ordered_blocks(blocks)]
    return "\n\n".join(line for line in lines if line)


def context_tail_blocks(blocks, max_chars):
    """The trailing blocks that fit in ``max_chars`` of rendered text.

    Walks blocks backwards from the newest, stopping when the next block would
    exceed the budget.  The last non-empty block is always kept even if it
    alone is over budget: the prompt's continuation context must never be
    empty when there is previous speech.  Returns the chosen blocks in
    chronological order.
    """
    try:
        limit = max(0, int(max_chars or 0))
    except (TypeError, ValueError):
        limit = 0
    rendered = [(_render_block(block), block)
                for block in _ordered_blocks(blocks)]
    rendered = [(line, block) for line, block in rendered if line]
    chosen = []
    used = 0
    for line, block in reversed(rendered):
        cost = len(line) + (2 if chosen else 0)
        if chosen and used + cost > limit:
            break
        chosen.append(block)
        used += cost
    chosen.reverse()
    return chosen


def build_reconstruct_prompt(previous_text, dirty_segments):
    """The exact user prompt for one reconstruction call.

    ``previous_text`` is the read-only rendered transcript tail; the dirty
    segments are the only input the answer may cover, each shown with its id,
    timestamp range, speaker and verbatim text so the model can map blocks back
    to source segments.
    """
    previous = str(previous_text or "").strip() or "(none)"
    segment_lines = []
    for index, segment in enumerate(dirty_segments or [], start=1):
        seg_id = _segment_id(segment)
        start = _segment_start(segment)
        end = max(start, _segment_end(segment))
        speaker = str(_value(segment, "speaker", "") or "").strip() or "Speaker"
        text = str(_value(segment, "text", "") or "").strip()
        segment_lines.append(
            f"{index}. id={seg_id} "
            f"[{format_timestamp(start)}-{format_timestamp(end)}] "
            f"{speaker}: {text}"
        )
    return "\n".join([
        "### PREVIOUS TRANSCRIPT (READ-ONLY CONTEXT)",
        previous,
        "",
        "### RAW ASR SEGMENTS TO RECONSTRUCT",
        "\n".join(segment_lines) or "(none)",
        "",
        "Reconstruct all raw segments above into faithful continuous speech. "
        "Cover every provided source segment id exactly once, honour spoken "
        "self-corrections, and output only the JSON object in this schema:",
        RECONSTRUCT_OUTPUT_SCHEMA,
    ])


def _json_object(raw):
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
    try:
        value = json.loads(text[start:end + 1])
    except (ValueError, TypeError) as exc:
        raise LiveNoteError(
            f"the model answer was not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise LiveNoteError("the model answer was not a JSON object")
    return value


def _block_time(raw_value, label, index):
    if raw_value is None:
        return None
    if isinstance(raw_value, bool) or not isinstance(
            raw_value, (int, float, str)):
        raise LiveNoteError(f"block {index} has an invalid {label}")
    try:
        value = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise LiveNoteError(f"block {index} has an invalid {label}") from exc
    if not math.isfinite(value):
        raise LiveNoteError(f"block {index} has an invalid {label}")
    return value


def parse_reconstruction_json(raw, window_segments):
    """Validate a reconstruction answer into content-only block dicts.

    Every window segment must be covered exactly once by blocks whose source
    ids are known, non-empty, share one ``consumedBy`` truthiness state and do
    not cross a raw pause boundary.  Missing block times are derived from the
    block's source anchors and supplied times are clamped to them.  Only the
    content keys ``speaker``, ``startSec``, ``endSec``, ``text`` and
    ``sourceSegmentIds`` survive; storage fields such as ``id`` are assigned
    later.  Any failure raises ``LiveNoteError`` so nothing is committed.
    """
    data = _json_object(raw)
    raw_blocks = data.get("blocks")
    if not isinstance(raw_blocks, list) or not raw_blocks:
        raise LiveNoteError("the model answer had no reconstruction blocks")

    by_id = {}
    window_ids = []
    for segment in list(window_segments or []):
        sid = _segment_id(segment)
        if not sid:
            raise LiveNoteError("a window segment is missing its id")
        if sid in by_id:
            raise LiveNoteError(
                f"duplicate source segment id '{sid}' in reconstruction window")
        by_id[sid] = segment
        window_ids.append(sid)
    if not window_ids:
        raise LiveNoteError("the reconstruction window had no source segments")

    run_by_id = {}
    run = 0
    for sid in window_ids:
        run_by_id[sid] = run
        if _segment_boundary(by_id[sid]):
            run += 1
    index_by_id = {sid: index for index, sid in enumerate(window_ids)}

    parsed = []
    covered = set()
    for block_index, item in enumerate(raw_blocks, start=1):
        if not isinstance(item, dict):
            raise LiveNoteError(f"block {block_index} was not a JSON object")

        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise LiveNoteError(f"block {block_index} had no text")
        text = text.strip()

        speaker = item.get("speaker")
        if speaker is None:
            speaker = ""
        elif not isinstance(speaker, str):
            raise LiveNoteError(f"block {block_index} speaker must be a string")
        speaker = speaker.strip()

        raw_ids = item.get("sourceSegmentIds")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise LiveNoteError(
                f"block {block_index} had no sourceSegmentIds")
        source_ids = []
        for raw_id in raw_ids:
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise LiveNoteError(
                    f"block {block_index} named an invalid source segment id")
            sid = raw_id.strip()
            if sid not in by_id:
                raise LiveNoteError(
                    f"block {block_index} named unknown source segment id "
                    f"'{sid}'")
            if sid in source_ids:
                continue
            if sid in covered:
                raise LiveNoteError(
                    f"source segment id '{sid}' was used by more than one block")
            source_ids.append(sid)
        if not source_ids:
            raise LiveNoteError(
                f"block {block_index} had no sourceSegmentIds")
        covered.update(source_ids)

        states = {bool(_segment_consumed(by_id[sid])) for sid in source_ids}
        if len(states) > 1:
            raise LiveNoteError(
                f"block {block_index} mixes consumed and unconsumed source "
                "segments")
        if len({run_by_id[sid] for sid in source_ids}) > 1:
            raise LiveNoteError(
                f"block {block_index} crosses a raw pause boundary")

        starts = [_segment_start(by_id[sid]) for sid in source_ids]
        ends = [_segment_end(by_id[sid]) for sid in source_ids]
        min_start = min(starts)
        max_end = max(max(ends), min_start)
        raw_start = _block_time(item.get("startSec"), "startSec", block_index)
        raw_end = _block_time(item.get("endSec"), "endSec", block_index)
        start = min_start if raw_start is None else raw_start
        end = max_end if raw_end is None else raw_end
        start = min(max(start, min_start), max_end)
        end = min(max(end, min_start), max_end)
        if end < start:
            raise LiveNoteError(
                f"block {block_index} endSec was before its startSec")

        parsed.append({
            "speaker": speaker,
            "startSec": start,
            "endSec": end,
            "text": text,
            "sourceSegmentIds": source_ids,
            "_first_index": min(index_by_id[sid] for sid in source_ids),
            "_index": len(parsed),
        })

    missing = [sid for sid in window_ids if sid not in covered]
    if missing:
        raise LiveNoteError(
            "the reconstruction omitted source segment id(s): "
            + ", ".join(missing))

    parsed.sort(key=lambda block: (block["_first_index"], block["_index"]))
    return [
        {key: block[key]
         for key in ("speaker", "startSec", "endSec", "text",
                     "sourceSegmentIds")}
        for block in parsed
    ]


def blocks_to_note_segments(blocks):
    """Adapt reconstructed blocks to the existing note-job segment shape.

    Each block becomes one note segment with ``boundary=True``, so
    ``format_segments`` and ``segment_windows`` break paragraphs and windows at
    block boundaries instead of at artificial ASR batch cuts.  The block id is
    the segment id and the raw source ids travel alongside for consumption
    marker updates.
    """
    segments = []
    for block in _ordered_blocks(blocks):
        if not isinstance(block, dict):
            continue
        block_id = str(block.get("id") or "").strip()
        raw_ids = block.get("sourceSegmentIds") or []
        if not isinstance(raw_ids, (list, tuple)):
            raw_ids = []
        segments.append({
            "id": block_id,
            "blockId": block_id,
            "sourceSegmentIds": [str(sid) for sid in raw_ids if sid],
            "speaker": str(block.get("speaker") or "").strip(),
            "startSec": _number(block.get("startSec", block.get("start", 0))),
            "endSec": _number(block.get("endSec", block.get("end", 0))),
            "text": str(block.get("text") or "").strip(),
            "boundary": True,
        })
    return segments
