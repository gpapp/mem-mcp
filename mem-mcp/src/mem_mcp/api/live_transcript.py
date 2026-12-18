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

import difflib
import json
import math
import re

from live_notes import LiveNoteError, format_timestamp, language_directive

RECONSTRUCT_OUTPUT_SCHEMA = (
    '{"blocks":[{"speaker":"Speaker 1","startSec":0.0,"endSec":12.5,'
    '"text":"reconstructed speech","segmentIndexes":[1]}]}'
)

# Ollama native JSON-schema mode for the reconstruction call.  The small live
# model reliably copies short 1-based segment numbers but not UUIDs, so the
# model-facing contract uses integer indexes; the parser resolves them to raw
# segment ids before validation.  The grammar prevents missing/empty fields
# and truncated JSON; membership and coverage remain the parser's job.  Models
# that reject a format request fall back to plain prompting in
# get_llm_response, so the parser stays the authority on what is committed.
RECONSTRUCT_RESPONSE_FORMAT = {
    "type": "object",
    "properties": {
        "blocks": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "speaker": {"type": "string"},
                    "startSec": {"type": "number"},
                    "endSec": {"type": "number"},
                    "text": {"type": "string", "minLength": 1},
                    "segmentIndexes": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "minItems": 1,
                    },
                    "priorBlockIndexes": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                    },
                },
                "required": [
                    "speaker", "startSec", "endSec", "text",
                    "segmentIndexes",
                ],
            },
        },
        "droppedPriorBlockIndexes": {
            "type": "array",
            "items": {"type": "integer", "minimum": 1},
        },
    },
    "required": ["blocks"],
}

def build_reconstruct_response_format(segment_count, prior_count=0):
    """Copy the structured-output schema bounded to one call's index ranges.

    Ollama's grammar enforces ``minimum``/``maximum``, so the model cannot
    invent an out-of-range raw segment or prior-block index.  Prior-block
    fields are omitted entirely when the call has no editable priors.
    """
    schema = json.loads(json.dumps(RECONSTRUCT_RESPONSE_FORMAT))
    block_props = schema["properties"]["blocks"]["items"]["properties"]
    try:
        segment_max = max(1, int(segment_count or 0))
    except (TypeError, ValueError):
        segment_max = 1
    block_props["segmentIndexes"]["items"]["maximum"] = segment_max
    try:
        prior_max = max(0, int(prior_count or 0))
    except (TypeError, ValueError):
        prior_max = 0
    if prior_max > 0:
        block_props["priorBlockIndexes"]["items"]["maximum"] = prior_max
        schema["properties"]["droppedPriorBlockIndexes"]["items"][
            "maximum"] = prior_max
    else:
        block_props.pop("priorBlockIndexes", None)
        schema["properties"].pop("droppedPriorBlockIndexes", None)
    return schema


RECONSTRUCT_SYSTEM_PROMPT = (
    "You reconstruct faithful continuous speech from raw ASR batch segments "
    "of a live recording by editing them into clean, grammatically correct "
    "prose in the original language.\n"
    "This is reconstruction, not summarising: do not summarise, condense or "
    "omit substantive content. Preserve every name, number, date, decision, "
    "example and detail that was spoken, correcting misheard spellings where "
    "context makes the intended word clear.\n"
    "You MUST edit the transcript; never return the raw ASR unchanged.\n"
    "Correct grammar, spelling and inflection; repair sentence boundaries, "
    "punctuation, capitalisation and spacing. Merge fragments cut by ASR "
    "batch boundaries. Keep speaker turns and natural timestamps instead of "
    "artificial batch cuts; do not split or merge across a raw pause boundary "
    "or a consumed/unconsumed note-state change.\n"
    "Allow light text styling (normal punctuation, capitalisation and "
    "paragraph breaks) to remove spoken-language artefacts:\n"
    "- delete filler sounds and hesitation noises such as \"ööö\", \"öhm\", "
    "\"hmm\" and \"izé\", false starts, abandoned fragments, hesitations, "
    "repeated words and restarted phrases; collapse self-repetitions into one "
    "clean phrase;\n"
    "- do not copy broken spoken fragments or fillers verbatim.\n"
    "Removing these spoken-language artefacts is required and is not omitting "
    "speech; keep the speaker's meaning, voice and every substantive detail. "
    "Do not add markdown decorations.\n"
    "Correct likely ASR mishearings using the surrounding context: fix "
    "misheard names, numbers, technical terms and foreign words to their "
    "intended written form when context makes them clear; never invent facts "
    "or change what was said. Raw ASR segments remain unchanged.\n"
    "Preserve all content: do not add facts, commentary or invented content, "
    "and do not omit substantive speech.\n"
    "Translate nothing; keep the original language.\n"
    "Honour spoken self-corrections and spoken editing instructions: if a "
    "speaker says \"actually\", \"sorry, I meant...\", \"scratch that\", "
    "\"remove the last sentence\" or similar, rewrite the reconstructed "
    "speech to the corrected final wording or instruction result. Raw ASR "
    "segments remain unchanged.\n"
    "Each output block must supply segmentIndexes chosen from the numbered "
    "raw segments (1..N); cover every provided raw segment number exactly "
    "once and never use a number outside 1..N.\n"
    "Return one JSON object only, with no markdown fences or prose, in this "
    "exact schema:\n"
    + RECONSTRUCT_OUTPUT_SCHEMA
)

RECONSTRUCT_SYSTEM_PROMPT_HU = (
    "Magyar nyelvű nyers ASR szöveget alakítasz tiszta, folyékony, "
    "nyelvtanilag helyes beszéddé. Ez nem összefoglalás: minden tartalmat "
    "őrizz meg (nevek, számok, dátumok, döntések, példák, részletek), és ne "
    "találj ki tényeket. A szöveget MINDIG szerkeszd, soha ne másold szó "
    "szerint a nyers ASR-t. Javítsd a nyelvtant, helyesírást, ragozást, "
    "mondathatárokat, központozást, kis- és nagybetűket és a szóközöket. "
    "Vond össze az ASR-kötegek által elvágott töredékeket; tartsd meg a "
    "beszélőváltásokat és a természetes időbélyegeket; ne válaszd szét vagy "
    "vond össze a szöveget nyers szünethatáron vagy a megjegyzés-fogyasztás "
    "állapotváltozásán. Távolítsd el a beszélt nyelvi zajokat: a "
    "töltelékszavakat és hezitálást (ööö, öhm, hmm, izé), a félbehagyott "
    "kezdéseket, elakadásokat, ismételt szavakat és újrakezdett mondatokat; "
    "a dadogást simítsd egy tiszta mondattá. Ez kötelező, és nem számít "
    "kihagyásnak; ne használj markdown díszítést. A szövegkörnyezet alapján "
    "javítsd a nyilvánvaló félrehallásokat: a neveket, számokat, szakszavakat "
    "és idegen szavakat a szándékolt írásmódra írd, de ne találj ki tényeket "
    "és ne változtasd meg a mondanivalót; a nyers ASR szegmensek változatlanok "
    "maradnak. Tartsd tiszteletben a beszélt önjavításokat és szerkesztési "
    "utasításokat (például „bocsánat, úgy értettem…”, „töröld az utolsó "
    "mondatot”): a szöveget a javított végleges változatra írd át. A nyelvet "
    "ne változtasd meg. Minden kimeneti blokkhoz add meg a segmentIndexes "
    "listát a számozott nyers szegmensek közül (1..N); minden megadott "
    "szegmensszámot pontosan egyszer fedj le, és ne használj 1..N-en kívüli "
    "számot. Csak egy JSON objektumot adj vissza, markdown kerítés és próza "
    "nélkül, pontosan ebben a sémában:\n"
    + RECONSTRUCT_OUTPUT_SCHEMA
)


def reconstruct_system_prompt(language="") -> str:
    """Pick the reconstruction system prompt for the recording language.

    The small live model follows the Hungarian cleanup wording much better on
    Hungarian speech than the English instructions; everything else keeps the
    English prompt.
    """
    code = str(language or "").strip().lower().replace("_", "-")
    code = code.split("-", 1)[0]
    if code in ("hu", "hungarian", "magyar"):
        return RECONSTRUCT_SYSTEM_PROMPT_HU
    return RECONSTRUCT_SYSTEM_PROMPT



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


def _prior_block_label(block, index):
    modified = int(block.get("modifiedRevision") or 0)
    noted = int(block.get("notedRevision") or 0)
    state = "settled" if modified > 0 and noted == modified else "unnoted"
    return f"{index}. ({state}) {_render_block(block)}"


def build_reconstruct_prompt(previous_text, dirty_segments, prior_blocks=None,
                             language=""):
    """The exact user prompt for one reconstruction call.

    ``previous_text`` is the read-only rendered transcript tail; the dirty
    segments are the required input the answer must cover, each shown with its
    1-based number, timestamp range, speaker and verbatim text.  ``prior_blocks``
    are the earlier blocks the answer may revise, merge or explicitly drop when
    the new speech gives a spoken correction/editing instruction; blocks omitted
    from that editable set remain read-only context.
    """
    previous = str(previous_text or "").strip() or "(none)"
    segment_lines = []
    for index, segment in enumerate(dirty_segments or [], start=1):
        start = _segment_start(segment)
        end = max(start, _segment_end(segment))
        speaker = str(_value(segment, "speaker", "") or "").strip() or "Speaker"
        text = str(_value(segment, "text", "") or "").strip()
        segment_lines.append(
            f"{index}. [{format_timestamp(start)}-{format_timestamp(end)}] "
            f"{speaker}: {text}"
        )
    prior = [item for item in (prior_blocks or []) if isinstance(item, dict)]
    prior_lines = [
        _prior_block_label(item, index)
        for index, item in enumerate(prior, start=1)
    ]
    parts = []
    directive = language_directive(language, "reconstructed transcript")
    if directive:
        parts.extend([directive, ""])
    parts.extend([
        "### PREVIOUS TRANSCRIPT (READ-ONLY CONTEXT)",
        previous,
        "",
    ])
    if prior:
        parts.extend([
            "### PRIOR BLOCKS (EDITABLE ONLY FOR CONTINUATION, MERGE OR "
            "EXPLICIT SPOKEN CORRECTION/EDITING)",
            "\n".join(prior_lines),
            "",
        ])
    parts.extend([
        "### RAW ASR SEGMENTS TO RECONSTRUCT (numbered "
        f"1..{len(dirty_segments or [])})",
        "\n".join(segment_lines) or "(none)",
        "",
        "You MUST rewrite all numbered raw segments above into clean, "
        "faithful continuous speech (never copy the raw ASR verbatim). "
        "Correct grammar and punctuation, remove filler sounds, false starts, "
        "hesitations, repeated words and restarted phrases, and fix "
        "context-obvious ASR mishearings without summarising. Cover every "
        "provided segment number exactly once using segmentIndexes, honour "
        "spoken self-corrections, and output only the JSON object in this "
        "schema:",
        RECONSTRUCT_OUTPUT_SCHEMA,
    ])
    if prior:
        parts.append(
            f"PRIOR BLOCKS are numbered 1..{len(prior)}. Keep each unchanged "
            "unless new speech merges with it or the speaker explicitly "
            "corrects/edits it. To revise or merge prior block number K, "
            "include K in that output block's priorBlockIndexes array. If a "
            "spoken editing instruction removes prior block number K, list K "
            "in the top-level droppedPriorBlockIndexes array; never drop a "
            "prior block silently.")
    return "\n".join(parts)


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


def _normalise_for_copy_check(text):
    return re.sub(r"\s+", " ", str(text or "").lower()).strip()


def _copied_fragment(candidate, source, min_chars=32):
    """A long verbatim fragment shared by candidate and source, if any."""
    left = _normalise_for_copy_check(candidate)
    right = _normalise_for_copy_check(source)
    if len(left) < min_chars or len(right) < min_chars:
        return ""
    match = difflib.SequenceMatcher(
        None, left, right, autojunk=False).find_longest_match(
            0, len(left), 0, len(right))
    if match.size < min_chars:
        return ""
    return left[match.a:match.a + match.size]


def _check_hallucination_guards(block_index, text, source_ids, window_segments,
                                prior_by_id, prior_sources):
    """Reject obvious context leaks and unsupported output expansion.

    The small live model has been observed to append an earlier transcript
    sentence into a brand-new block (and even to merge a prior block without
    naming it).  A block's text must be grounded in its source segments plus
    any prior block it explicitly references; a long verbatim fragment from an
    unreferenced prior block, or text far longer than its sources, is rejected
    so the caller retries without prior context.
    """
    source_by_id = {}
    for segment in window_segments or []:
        sid = _segment_id(segment)
        if sid:
            source_by_id[sid] = str(_value(segment, "text", "") or "")
    for block_id, item in prior_by_id.items():
        prior_text = str(item.get("text") or "")
        for sid in prior_sources.get(block_id) or []:
            source_by_id[sid] = prior_text
    allowed_text = " ".join(source_by_id.get(sid, "") for sid in source_ids)
    allowed_norm = _normalise_for_copy_check(allowed_text)
    for block_id, item in prior_by_id.items():
        prior_ids = set(prior_sources.get(block_id) or [])
        if prior_ids & set(source_ids):
            continue
        fragment = _copied_fragment(text, item.get("text") or "")
        if fragment and fragment not in allowed_norm:
            raise LiveNoteError(
                f"block {block_index} repeated text from an earlier block "
                "without referencing it")
    if len(str(text)) > int(len(allowed_text) * 2.5) + 60:
        raise LiveNoteError(
            f"block {block_index} expanded beyond its source speech "
            "(unsupported text expansion)")


def parse_reconstruction_result(raw, window_segments, prior_blocks=None):
    """Validate a reconstruction answer, including optional prior-block edits.

    The required dirty window segments must all be covered exactly once unless
    they belong to an explicitly dropped prior block (a spoken editing
    instruction such as "remove the last sentence").  The model-facing form
    uses 1-based ``segmentIndexes`` / ``priorBlockIndexes`` and top-level
    ``droppedPriorBlockIndexes``; legacy answers naming ``sourceSegmentIds`` /
    ``droppedBlockIds`` are also accepted.  Prior blocks may be revised or
    merged by including their prior index (or source ids); omitting a prior
    block entirely requires dropping it explicitly so no context is lost
    silently.  Returns the content-only blocks plus the prior block ids that
    were revised or explicitly dropped.
    """
    data = _json_object(raw)
    raw_blocks = data.get("blocks")
    if not isinstance(raw_blocks, list) or not raw_blocks:
        raise LiveNoteError("the model answer had no reconstruction blocks")

    prior_list = [item for item in (prior_blocks or [])
                  if isinstance(item, dict)]
    prior_by_id = {}
    prior_order = []
    prior_sources = {}
    prior_source_blocks = {}
    for item in prior_list:
        block_id = str(item.get("id") or "").strip()
        if not block_id:
            continue
        if block_id in prior_by_id:
            raise LiveNoteError(
                f"duplicate prior block id '{block_id}' in reconstruction")
        prior_by_id[block_id] = item
        prior_order.append(block_id)
        ids = [str(sid).strip()
               for sid in (item.get("sourceSegmentIds") or [])
               if str(sid).strip()]
        prior_sources[block_id] = ids
        for sid in ids:
            prior_source_blocks.setdefault(sid, []).append(block_id)

    raw_dropped = data.get("droppedBlockIds")
    dropped_ids = []
    if raw_dropped is not None:
        if not isinstance(raw_dropped, list):
            raise LiveNoteError("droppedBlockIds must be a list of block ids")
        for raw_id in raw_dropped:
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise LiveNoteError("droppedBlockIds named an invalid block id")
            block_id = raw_id.strip()
            if block_id not in prior_by_id:
                raise LiveNoteError(
                    f"droppedBlockIds named unknown prior block id "
                    f"'{block_id}'")
            if block_id in dropped_ids:
                raise LiveNoteError(
                    f"droppedBlockIds repeated prior block id '{block_id}'")
            dropped_ids.append(block_id)
    raw_dropped_indexes = data.get("droppedPriorBlockIndexes")
    if raw_dropped_indexes is not None:
        if not isinstance(raw_dropped_indexes, list):
            raise LiveNoteError(
                "droppedPriorBlockIndexes must be a list of prior block indexes")
        for raw_index in raw_dropped_indexes:
            if isinstance(raw_index, bool) or not isinstance(raw_index, int):
                raise LiveNoteError(
                    "droppedPriorBlockIndexes named an invalid prior block index")
            if raw_index < 1 or raw_index > len(prior_order):
                raise LiveNoteError(
                    "droppedPriorBlockIndexes named unknown prior block index "
                    f"{raw_index}")
            block_id = prior_order[raw_index - 1]
            if block_id in dropped_ids:
                raise LiveNoteError(
                    "droppedPriorBlockIndexes repeated prior block index "
                    f"{raw_index}")
            dropped_ids.append(block_id)
    dropped_sources = set()
    for block_id in dropped_ids:
        dropped_sources.update(prior_sources.get(block_id) or [])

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

    prior_anchors = {}
    for block_id, item in prior_by_id.items():
        for sid in prior_sources.get(block_id) or []:
            if sid in by_id:
                continue
            anchor = prior_anchors.get(sid)
            if anchor is None:
                anchor = {
                    "id": sid,
                    "startSec": item.get("startSec", 0),
                    "endSec": item.get("endSec", 0),
                    "speaker": item.get("speaker") or "",
                    "text": "",
                    "consumedBy": None,
                    "boundary": False,
                }
                prior_anchors[sid] = anchor
            by_id[sid] = anchor

    # Translate the model-facing integer references into actual raw segment
    # ids before the strict validator runs.  Legacy string ``sourceSegmentIds``
    # answers remain accepted for parser callers and fallback prompts.
    for block_index, item in enumerate(raw_blocks, start=1):
        if not isinstance(item, dict):
            continue
        has_segment_indexes = "segmentIndexes" in item
        has_prior_indexes = "priorBlockIndexes" in item
        if not has_segment_indexes and not has_prior_indexes:
            continue
        combined = []
        legacy_ids = item.get("sourceSegmentIds")
        if isinstance(legacy_ids, list):
            combined.extend(legacy_ids)
        raw_segments = item.get("segmentIndexes")
        if raw_segments is not None:
            if not isinstance(raw_segments, list):
                raise LiveNoteError(
                    f"block {block_index} segmentIndexes must be a list")
            for raw_index in raw_segments:
                if isinstance(raw_index, bool) or not isinstance(raw_index, int):
                    raise LiveNoteError(
                        f"block {block_index} named an invalid source segment index")
                if raw_index < 1 or raw_index > len(window_ids):
                    raise LiveNoteError(
                        f"block {block_index} named unknown source segment index "
                        f"{raw_index}")
                combined.append(window_ids[raw_index - 1])
        raw_prior = item.get("priorBlockIndexes")
        if raw_prior is not None:
            if not isinstance(raw_prior, list):
                raise LiveNoteError(
                    f"block {block_index} priorBlockIndexes must be a list")
            for raw_index in raw_prior:
                if isinstance(raw_index, bool) or not isinstance(raw_index, int):
                    raise LiveNoteError(
                        f"block {block_index} named an invalid prior block index")
                if raw_index < 1 or raw_index > len(prior_order):
                    raise LiveNoteError(
                        f"block {block_index} named unknown prior block index "
                        f"{raw_index}")
                prior_block_id = prior_order[raw_index - 1]
                combined.extend(prior_sources.get(prior_block_id) or [])
        item["sourceSegmentIds"] = combined

    run_by_id = {}
    run = 0
    for sid in window_ids:
        run_by_id[sid] = run
        if _segment_boundary(by_id[sid]):
            run += 1
    index_by_id = {sid: index for index, sid in enumerate(window_ids)}
    for sid in prior_anchors:
        run_by_id[sid] = run
        index_by_id[sid] = len(index_by_id)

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
        _check_hallucination_guards(
            block_index, text, source_ids, window_segments,
            prior_by_id, prior_sources)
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

    covered_prior_sources = covered & set(prior_source_blocks)
    for block_id in dropped_ids:
        overlap = covered_prior_sources.intersection(
            prior_sources.get(block_id) or [])
        if overlap:
            raise LiveNoteError(
                f"prior block '{block_id}' was both dropped and revised")

    missing = [sid for sid in window_ids
               if sid not in covered and sid not in dropped_sources]
    if missing:
        raise LiveNoteError(
            "the reconstruction omitted source segment id(s): "
            + ", ".join(missing))

    parsed.sort(key=lambda block: (block["_first_index"], block["_index"]))
    content = [
        {key: block[key]
         for key in ("speaker", "startSec", "endSec", "text",
                     "sourceSegmentIds")}
        for block in parsed
    ]

    edited_block_ids = []
    for block_id, item in prior_by_id.items():
        if block_id in dropped_ids:
            continue
        source_ids = prior_sources.get(block_id) or []
        touching = [
            block for block in content
            if set(block["sourceSegmentIds"]) & set(source_ids)
        ]
        if not touching:
            continue
        unchanged = (
            len(touching) == 1
            and set(touching[0]["sourceSegmentIds"]) == set(source_ids)
            and str(touching[0].get("text") or "").strip()
            == str(item.get("text") or "").strip()
            and str(touching[0].get("speaker") or "").strip()
            == str(item.get("speaker") or "").strip()
        )
        if not unchanged:
            edited_block_ids.append(block_id)

    return {
        "blocks": content,
        "editedBlockIds": edited_block_ids,
        "droppedBlockIds": dropped_ids,
    }


def parse_reconstruction_json(raw, window_segments, prior_blocks=None):
    """Validate a reconstruction answer into content-only block dicts.

    Every window segment must be covered exactly once by blocks whose source
    ids are known, non-empty, share one ``consumedBy`` truthiness state and do
    not cross a raw pause boundary, unless a prior block is explicitly dropped.
    Missing block times are derived from the block's source anchors and
    supplied times are clamped to them.  Only the content keys ``speaker``,
    ``startSec``, ``endSec``, ``text`` and ``sourceSegmentIds`` survive;
    storage fields such as ``id`` are assigned later.  Any failure raises
    ``LiveNoteError`` so nothing is committed.
    """
    return parse_reconstruction_result(
        raw, window_segments, prior_blocks=prior_blocks)["blocks"]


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
