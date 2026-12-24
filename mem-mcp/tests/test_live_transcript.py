"""Tests for the dependency-light live transcript reconstruction helpers.

`live_transcript.py` imports only stdlib and the two pure helpers from
`live_notes.py`, so these tests **call** the shipping functions directly rather
than lifting them out of a module with database dependencies. Every property
pinned here is behavioural: the exact rendered paragraph format, what the
reconstruction prompt demands of the model, and which malformed block answers
the parser refuses instead of committing as speech.
"""

import asyncio
import copy
import json
from pathlib import Path
import re
import sys
import types
import unittest
from unittest import mock
import uuid

import brief_jobs as bj
import live_notes as ln
import live_transcript as lt
import source_lookup
from test_live_notes import (
    _FakeDriver,
    _FakeResult,
    _lift_manager_function,
    gui_functions,
    harness_call_class,
)
from asr_corrections import apply_corrections


_LIFT_SOURCES = (
    "src/mem_mcp/api/live_manager.py",
    "src/mem_mcp/api/live_jobs.py",
    "src/mem_mcp/api/live_storage.py",
    "src/mem_mcp/api/live_corrections.py",
    "src/mem_mcp/api/live_pipeline.py",
)


def _lift_manager_functions(names, **extra_globals):
    """Exec several top-level functions out of the live_manager sources.

    `live_manager` cannot be imported here (no web/DB dependencies), so the
    shipping bodies are lifted with `ast` into one namespace and **called**.
    Lifting them together lets helpers such as block JSON parsing resolve.
    Sources are scanned in order; the first defining a name wins.
    """
    import ast
    import builtins
    from pathlib import Path

    base = Path(__file__).resolve().parent.parent
    trees = []
    for relpath in _LIFT_SOURCES:
        path = base / relpath
        if not path.is_file():
            raise AssertionError(f"lift source does not exist: {relpath}")
        trees.append((relpath, path, ast.parse(path.read_text(encoding="utf-8"))))
    wanted_names = set(names)
    found = set()

    def _lift_import(name, globals=None, locals=None, fromlist=(), level=0):
        # Spawn sites import the job runners from their owning module; resolve
        # them from this lifted namespace instead of importing the real module.
        if name == "live_pipeline" and globals is not None:
            return types.SimpleNamespace(**{
                attr: globals[attr] for attr in fromlist
            })
        return builtins.__import__(name, globals, locals, fromlist, level)

    namespace = {
        "__builtins__": {**vars(builtins), "__import__": _lift_import},
    }
    namespace.update(extra_globals)
    for relpath, path, tree in trees:
        nodes = [node for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name in wanted_names
                 and node.name not in found]
        for node in nodes:
            found.add(node.name)
        if nodes:
            module = ast.Module(body=nodes, type_ignores=[])
            ast.fix_missing_locations(module)
            exec(compile(module, str(path), "exec"), namespace)
    missing = wanted_names - found
    if missing:
        raise AssertionError(
            f"no top-level {sorted(missing)} in {list(_LIFT_SOURCES)}")
    return namespace


def transcript_snapshot(blocks, revision=0, throughSeq=0, text="",
                        updatedAt="2026-12-18T10:00:00+00:00"):
    return {
        "text": text,
        "revision": revision,
        "throughSeq": throughSeq,
        "blocks": blocks,
        "updatedAt": updatedAt,
    }


def raw(seg_id, start, text, speaker="Ana", end=None,
        consumedBy=None, boundary=False):
    return {
        "id": seg_id,
        "startSec": start,
        "endSec": start + 5 if end is None else end,
        "speaker": speaker,
        "text": text,
        "consumedBy": consumedBy,
        "boundary": boundary,
    }


def block(block_id, order, start, text, speaker="Ana", end=None,
          source_ids=None, notedRevision=1, modifiedRevision=2):
    return {
        "id": block_id,
        "order": order,
        "speaker": speaker,
        "startSec": start,
        "endSec": start + 5 if end is None else end,
        "text": text,
        "sourceSegmentIds": list(source_ids or []),
        "modifiedRevision": modifiedRevision,
        "notedRevision": notedRevision,
    }


class RenderTextTests(unittest.TestCase):
    def test_render_reconstructed_text_uses_speaker_paragraphs_and_natural_timestamps(self):
        blocks = [
            block("b2", 2, 75, "Second paragraph.", speaker="Bo"),
            block("b1", 1, 0, "First paragraph.", speaker="Ana"),
            block("b0", 0, 10, "   ", speaker="Ana"),
            block("b3", 3, 130, "Speakerless.", speaker=""),
        ]
        self.assertEqual(
            lt.render_reconstructed_text(blocks),
            "[00:00] Ana: First paragraph.\n\n"
            "[01:15] Bo: Second paragraph.\n\n"
            "[02:10] Speakerless.",
        )

    def test_render_reconstructed_text_is_empty_without_non_empty_blocks(self):
        self.assertEqual(lt.render_reconstructed_text([]), "")
        self.assertEqual(
            lt.render_reconstructed_text([block("b1", 1, 0, "  ")]), "")


class ContextTailTests(unittest.TestCase):
    def test_context_tail_blocks_keeps_last_block_even_when_over_budget(self):
        blocks = [
            block("b1", 1, 0, "first " + "x" * 50),
            block("b2", 2, 10, "second " + "y" * 50),
            block("b3", 3, 20, "last " + "z" * 50),
        ]
        tail = lt.context_tail_blocks(blocks, max_chars=5)
        self.assertEqual([item["id"] for item in tail], ["b3"])
        self.assertEqual(tail, [blocks[2]])

    def test_context_tail_blocks_keeps_trailing_blocks_that_fit_in_original_order(self):
        blocks = [
            block("b1", 1, 0, "first paragraph"),
            block("b2", 2, 10, "second paragraph"),
            block("b3", 3, 20, "third paragraph"),
        ]
        budget = len(lt.render_reconstructed_text(blocks[1:]))
        tail = lt.context_tail_blocks(blocks, max_chars=budget)
        self.assertEqual([item["id"] for item in tail], ["b2", "b3"])
        smaller = lt.context_tail_blocks(blocks, max_chars=budget - 1)
        self.assertEqual([item["id"] for item in smaller], ["b3"])

    def test_context_tail_blocks_ignores_empty_blocks_when_picking_the_last(self):
        blocks = [
            block("b1", 1, 0, "real speech"),
            block("b2", 2, 10, "   "),
        ]
        self.assertEqual([item["id"] for item in lt.context_tail_blocks(blocks, 100)],
                         ["b1"])


class ReconstructPromptTests(unittest.TestCase):
    def test_reconstruct_prompt_requires_faithful_speech_not_summary(self):
        prompt = lt.RECONSTRUCT_SYSTEM_PROMPT
        self.assertIn("faithful continuous speech", prompt)
        self.assertIn("not summarising", prompt)
        self.assertIn("do not summarise", prompt)
        self.assertIn("Preserve every name, number", prompt)
        self.assertIn("do not add facts", prompt)
        self.assertIn("invented content", prompt)
        self.assertIn("Translate nothing", prompt)
        self.assertIn("original language", prompt)

    def test_reconstruct_prompt_includes_batch_repair_and_spoken_corrections(self):
        prompt = lt.RECONSTRUCT_SYSTEM_PROMPT
        self.assertIn("Merge fragments cut by ASR batch boundaries", prompt)
        self.assertIn("repair sentence boundaries", prompt)
        self.assertIn("speaker turns", prompt)
        self.assertIn("natural timestamps", prompt)
        self.assertIn("spoken self-corrections", prompt)
        self.assertIn("spoken editing instructions", prompt)
        self.assertIn("sorry, I meant", prompt)
        self.assertIn("remove the last sentence", prompt)
        self.assertIn("segmentIndexes", prompt)
        self.assertIn("numbered raw segments", prompt)
        self.assertIn('"blocks"', prompt)
        for key in ('"speaker"', '"startSec"', '"endSec"',
                    '"text"', '"segmentIndexes"'):
            self.assertIn(key, prompt)

    def test_reconstruct_prompt_requests_grammar_and_light_styling_cleanup(self):
        prompt = lt.RECONSTRUCT_SYSTEM_PROMPT
        self.assertIn("Correct grammar", prompt)
        self.assertIn("light text styling", prompt)
        self.assertIn("spoken-language artefacts", prompt)
        self.assertIn("filler sounds", prompt)
        self.assertIn("false starts", prompt)
        self.assertIn("do not summarise", prompt)

    def test_reconstruct_prompt_requests_context_aware_mishearing_correction(self):
        prompt = lt.RECONSTRUCT_SYSTEM_PROMPT
        self.assertIn("Correct likely ASR mishearings", prompt)
        self.assertIn("surrounding context", prompt)
        self.assertIn("names", prompt)
        self.assertIn("numbers", prompt)
        self.assertIn("technical terms", prompt)
        self.assertIn("Raw ASR segments remain unchanged", prompt)

    def test_reconstruct_prompt_requires_cleanup_without_quoting_ephemeral_text(self):
        prompt = lt.RECONSTRUCT_SYSTEM_PROMPT
        self.assertIn("Removing these spoken-language artefacts is required", prompt)
        self.assertIn("abandoned fragments", prompt)
        self.assertIn("restarted phrases", prompt)
        self.assertIn("not omitting speech", prompt)
        self.assertIn("You MUST edit the transcript", prompt)
        self.assertIn("never return the raw ASR unchanged", prompt)
        self.assertNotIn("E. G", prompt)
        self.assertNotIn("ország területét", prompt)
        self.assertNotIn("Ezt a, tudod", prompt)

    def test_reconstruct_prompt_encourages_punctuation_and_paragraphs(self):
        prompt = lt.RECONSTRUCT_SYSTEM_PROMPT
        self.assertIn("proper punctuation", prompt)
        self.assertIn("paragraph breaks", prompt)
        self.assertIn("new thoughts", prompt)
        self.assertIn("topic shifts", prompt)

    def test_build_prompt_includes_previous_context_and_raw_segment_lines(self):
        segments = [
            raw("seg-1", 5, "we meet Tuesday", speaker="Ana", end=12),
            raw("seg-2", 70, "sorry, Wednesday", speaker="Bo", end=75),
        ]
        prompt = lt.build_reconstruct_prompt("Earlier transcript text.", segments)
        self.assertIn("Earlier transcript text.", prompt)
        self.assertIn("1. [00:05-00:12] Ana: we meet Tuesday", prompt)
        self.assertIn("2. [01:10-01:15] Bo: sorry, Wednesday", prompt)
        self.assertIn('"blocks"', prompt)
        self.assertIn('"segmentIndexes"', prompt)
        self.assertNotIn("seg-1", prompt)
        self.assertNotIn("seg-2", prompt)

    def test_build_prompt_marks_missing_previous_transcript_as_none(self):
        prompt = lt.build_reconstruct_prompt("   ", [raw("seg-1", 0, "hello")])
        self.assertIn("(none)", prompt)
        self.assertIn("1. [00:00-00:05] Ana: hello", prompt)
        self.assertNotIn("seg-1", prompt)

    def test_reconstruct_prompt_includes_forced_language_directive_when_set(self):
        segments = [raw("seg-1", 0, "hello")]
        prompt = lt.build_reconstruct_prompt(
            "", segments, language="hu")
        self.assertIn("LANGUAGE DIRECTIVE", prompt)
        self.assertIn("Hungarian", prompt)
        self.assertIn("reconstructed transcript", prompt)
        for value in ("", "auto", None):
            self.assertNotIn(
                "LANGUAGE DIRECTIVE",
                lt.build_reconstruct_prompt("", segments, language=value))

    def test_structured_output_schema_requires_blocks_and_segment_indexes(self):
        schema = lt.RECONSTRUCT_RESPONSE_FORMAT
        self.assertEqual(schema["type"], "object")
        self.assertIn("blocks", schema["required"])
        blocks = schema["properties"]["blocks"]
        self.assertEqual(blocks["type"], "array")
        block_schema = blocks["items"]
        self.assertEqual(
            set(block_schema["required"]),
            {"speaker", "startSec", "endSec", "text", "segmentIndexes"},
        )
        self.assertGreaterEqual(
            int(block_schema["properties"]["text"].get("minLength") or 0), 1)
        indexes = block_schema["properties"]["segmentIndexes"]
        self.assertEqual(indexes["type"], "array")
        self.assertEqual(indexes["items"]["type"], "integer")
        self.assertGreaterEqual(int(indexes["items"].get("minimum") or 0), 1)
        self.assertGreaterEqual(int(indexes.get("minItems") or 0), 1)
        prior_indexes = block_schema["properties"]["priorBlockIndexes"]
        self.assertEqual(prior_indexes["type"], "array")
        self.assertEqual(prior_indexes["items"]["type"], "integer")
        dropped = schema["properties"]["droppedPriorBlockIndexes"]
        self.assertEqual(dropped["type"], "array")
        self.assertEqual(dropped["items"]["type"], "integer")


    def test_structured_output_schema_bounds_indexes_to_current_counts(self):
        schema = lt.build_reconstruct_response_format(3, 2)
        props = schema["properties"]["blocks"]["items"]["properties"]
        self.assertEqual(
            props["segmentIndexes"]["items"]["maximum"], 3)
        self.assertEqual(
            props["priorBlockIndexes"]["items"]["maximum"], 2)
        self.assertEqual(
            schema["properties"]["droppedPriorBlockIndexes"]["items"]["maximum"], 2)
        bare = lt.build_reconstruct_response_format(2, 0)
        bare_props = bare["properties"]["blocks"]["items"]["properties"]
        self.assertNotIn("priorBlockIndexes", bare_props)
        self.assertNotIn("droppedPriorBlockIndexes", bare["properties"])
        self.assertEqual(
            bare_props["segmentIndexes"]["items"]["maximum"], 2)


class ParseReconstructionTests(unittest.TestCase):
    def window(self):
        return [
            raw("s1", 0, "meet Tuesday", end=5),
            raw("s2", 10, "sorry Wednesday", end=15),
        ]

    def parse(self, blocks, window=None):
        payload = json.dumps({"blocks": blocks})
        return lt.parse_reconstruction_json(
            payload, self.window() if window is None else window)

    def test_parse_reconstruction_json_returns_validated_blocks(self):
        raw_answer = (
            '```json\n{"blocks":['
            '{"speaker":"Ana","startSec":-4,"endSec":99,'
            '"text":" Meet Tuesday. ","sourceSegmentIds":["s1"],'
            '"id":"invented","order":7},'
            '{"speaker":"Ana","text":"Sorry, Wednesday.",'
            '"sourceSegmentIds":["s2"]}'
            ']}\n```'
        )
        blocks = lt.parse_reconstruction_json(raw_answer, self.window())
        self.assertEqual(
            blocks,
            [
                {"speaker": "Ana", "startSec": 0.0, "endSec": 5.0,
                 "text": "Meet Tuesday.", "sourceSegmentIds": ["s1"]},
                {"speaker": "Ana", "startSec": 10.0, "endSec": 15.0,
                 "text": "Sorry, Wednesday.", "sourceSegmentIds": ["s2"]},
            ],
        )
        self.assertEqual(
            set(blocks[0]),
            {"speaker", "startSec", "endSec", "text", "sourceSegmentIds"},
        )

    def test_parse_reconstruction_json_accepts_prose_around_the_object(self):
        blocks = lt.parse_reconstruction_json(
            'Here you go:\n{"blocks":[{"speaker":"Ana","text":"Hi.",'
            '"sourceSegmentIds":["s1","s2"]}]}\nDone',
            self.window(),
        )
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["sourceSegmentIds"], ["s1", "s2"])

    def test_parse_reconstruction_json_rejects_unknown_source_ids(self):
        with self.assertRaises(ln.LiveNoteError) as caught:
            self.parse([
                {"speaker": "Ana", "text": "Speech.",
                 "sourceSegmentIds": ["s1", "ghost"]},
                {"speaker": "Ana", "text": "More.",
                 "sourceSegmentIds": ["s2"]},
            ])
        self.assertIn("ghost", str(caught.exception))

    def test_parse_reconstruction_json_rejects_missing_source_coverage(self):
        with self.assertRaises(ln.LiveNoteError) as caught:
            self.parse([
                {"speaker": "Ana", "text": "Only the first.",
                 "sourceSegmentIds": ["s1"]},
            ])
        self.assertIn("s2", str(caught.exception))

    def test_parse_reconstruction_json_rejects_empty_text_or_blocks(self):
        with self.assertRaises(ln.LiveNoteError):
            lt.parse_reconstruction_json('{"blocks":[]}', self.window())
        with self.assertRaises(ln.LiveNoteError):
            lt.parse_reconstruction_json("{}", self.window())
        with self.assertRaises(ln.LiveNoteError):
            self.parse([
                {"speaker": "Ana", "text": "   ",
                 "sourceSegmentIds": ["s1", "s2"]},
            ])
        with self.assertRaises(ln.LiveNoteError):
            self.parse([
                {"speaker": "Ana", "text": "ok",
                 "sourceSegmentIds": ["s1"]},
                {"speaker": "Ana", "text": "",
                 "sourceSegmentIds": ["s2"]},
            ])
        with self.assertRaises(ln.LiveNoteError):
            lt.parse_reconstruction_json("not json", self.window())

    def test_parse_reconstruction_json_rejects_block_mixing_consumed_states(self):
        window = [
            raw("s1", 0, "old speech", consumedBy="note-1"),
            raw("s2", 10, "new speech", consumedBy=None),
        ]
        with self.assertRaises(ln.LiveNoteError) as caught:
            self.parse([
                {"speaker": "Ana", "text": "Old speech and new speech.",
                 "sourceSegmentIds": ["s1", "s2"]},
            ], window)
        self.assertIn("consumed", str(caught.exception).lower())

    def test_parse_reconstruction_json_rejects_block_crossing_raw_boundary(self):
        window = [
            raw("s1", 0, "first thought", end=5, boundary=True),
            raw("s2", 10, "second thought", end=15),
        ]
        with self.assertRaises(ln.LiveNoteError) as caught:
            self.parse([
                {"speaker": "Ana",
                 "text": "First thought. Second thought.",
                 "sourceSegmentIds": ["s1", "s2"]},
            ], window)
        self.assertIn("boundary", str(caught.exception).lower())

    def test_parse_reconstruction_json_allows_blocks_separated_at_boundary(self):
        window = [
            raw("s1", 0, "first thought", end=5, boundary=True),
            raw("s2", 10, "second thought", end=15),
        ]
        blocks = self.parse([
            {"speaker": "Ana", "text": "First thought.",
             "sourceSegmentIds": ["s1"]},
            {"speaker": "Ana", "text": "Second thought.",
             "sourceSegmentIds": ["s2"]},
        ], window)
        self.assertEqual(len(blocks), 2)

    def test_parse_reconstruction_json_rejects_invalid_times(self):
        with self.assertRaises(ln.LiveNoteError):
            self.parse([
                {"speaker": "Ana", "text": "Bad span.",
                 "startSec": 8, "endSec": 2,
                 "sourceSegmentIds": ["s1", "s2"]},
            ])
        with self.assertRaises(ln.LiveNoteError):
            self.parse([
                {"speaker": "Ana", "text": "Bad type.",
                 "startSec": "soon",
                 "sourceSegmentIds": ["s1", "s2"]},
            ])

    def test_parse_reconstruction_json_rejects_a_segment_used_by_two_blocks(self):
        with self.assertRaises(ln.LiveNoteError):
            self.parse([
                {"speaker": "Ana", "text": "One.",
                 "sourceSegmentIds": ["s1", "s2"]},
                {"speaker": "Ana", "text": "Two.",
                 "sourceSegmentIds": ["s2"]},
            ])


    def test_prior_blocks_can_be_revised_merged_or_explicitly_dropped(self):
        prior = [
            {**block("b1", 1, 0, "Settled.", source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b2", 2, 5, "Unnoted.", source_ids=["s2"]),
             "modifiedRevision": 2, "notedRevision": 0},
        ]
        window = [raw("s3", 10, "actually corrected")]
        result = lt.parse_reconstruction_result(
            json.dumps({"blocks": [
                {"speaker": "Ana", "text": "Settled corrected.",
                 "sourceSegmentIds": ["s1", "s3"]},
            ], "droppedBlockIds": ["b2"]}),
            window, prior_blocks=prior)
        self.assertEqual(len(result["blocks"]), 1)
        self.assertEqual(result["blocks"][0]["sourceSegmentIds"],
                         ["s1", "s3"])
        self.assertIn("b1", result["editedBlockIds"])
        self.assertEqual(result["droppedBlockIds"], ["b2"])

        unchanged = lt.parse_reconstruction_result(
            json.dumps({"blocks": [
                {"speaker": "Ana", "text": "New.", "sourceSegmentIds": ["s3"]},
            ]}),
            window, prior_blocks=prior)
        self.assertEqual(unchanged["blocks"][0]["text"], "New.")
        self.assertEqual(unchanged["editedBlockIds"], [])
        self.assertEqual(unchanged["droppedBlockIds"], [])

    def test_prior_block_drop_validation_rejects_unknown_and_double_use(self):
        prior = [{**block("b1", 1, 0, "Settled.", source_ids=["s1"]),
                  "modifiedRevision": 2, "notedRevision": 2}]
        window = [raw("s3", 10, "new")]
        with self.assertRaisesRegex(ln.LiveNoteError, "unknown prior block"):
            lt.parse_reconstruction_result(
                json.dumps({"blocks": [
                    {"speaker": "Ana", "text": "New.",
                     "sourceSegmentIds": ["s3"]},
                ], "droppedBlockIds": ["nope"]}),
                window, prior_blocks=prior)
        with self.assertRaisesRegex(ln.LiveNoteError, "both dropped and revised"):
            lt.parse_reconstruction_result(
                json.dumps({"blocks": [
                    {"speaker": "Ana", "text": "New.",
                     "sourceSegmentIds": ["s1", "s3"]},
                ], "droppedBlockIds": ["b1"]}),
                window, prior_blocks=prior)

    def test_parse_rejects_copying_prior_block_without_referencing_it(self):
        prior = [{**block("b1", 1, 0, "De azóta felment a látogatottságunk is, "
                          "meg a hallgatottságunk is kijavult.",
                          source_ids=["s1"]),
                  "modifiedRevision": 2, "notedRevision": 2}]
        window = [raw("s2", 130, "Én láttam a múltkor egy műsort,", end=135)]
        with self.assertRaisesRegex(
                ln.LiveNoteError,
                "earlier block|expanded|length|repeated"):
            lt.parse_reconstruction_result(
                json.dumps({"blocks": [{
                    "speaker": "Ana",
                    "text": "Én láttam a múltkor egy műsort, de azóta "
                            "felment a látogatottságunk is, meg a "
                            "hallgatottságunk is kijavult.",
                    "sourceSegmentIds": ["s2"],
                }]}),
                window, prior_blocks=prior)

    def test_parse_rejects_unsupported_text_expansion(self):
        window = [raw("s2", 130, "Én láttam a múltkor egy műsort,", end=135)]
        with self.assertRaisesRegex(ln.LiveNoteError, "expanded|length"):
            lt.parse_reconstruction_result(
                json.dumps({"blocks": [{
                    "speaker": "Ana",
                    "text": "Én láttam a múltkor egy műsort, és ez egy "
                            "nagyon hosszú, teljesen kitalált történet "
                            "amit a modell hozzáadott a semmiből, hogy "
                            "megtöltse a helyet sok-sok felesleges szóval.",
                    "sourceSegmentIds": ["s2"],
                }]}),
                window)

    def test_prompt_marks_prior_blocks_editable_and_drop_schema(self):
        prior = [{**block("b1", 1, 0, "Settled.", source_ids=["s1"]),
                  "modifiedRevision": 2, "notedRevision": 2}]
        prompt = lt.build_reconstruct_prompt(
            "Settled.", [raw("s2", 5, "actually changed")],
            prior_blocks=prior)
        self.assertIn("PRIOR BLOCKS", prompt)
        self.assertIn("1. (settled)", prompt)
        self.assertIn("priorBlockIndexes", prompt)
        self.assertIn("droppedPriorBlockIndexes", prompt)
        self.assertNotIn("b1", prompt)
        self.assertNotIn("s1", prompt)

    def test_parse_maps_indexed_window_and_prior_references_to_segment_ids(self):
        prior = [{**block("b1", 1, 0, "Meet Tuesday.",
                          source_ids=["s1"]),
                  "modifiedRevision": 2, "notedRevision": 2}]
        window = [raw("s2", 5, "actually Wednesday", end=8),
                  raw("s3", 10, "and notes", end=12)]
        result = lt.parse_reconstruction_result(
            json.dumps({"blocks": [
                {"speaker": "Ana", "text": "Meet Wednesday.",
                 "segmentIndexes": [1], "priorBlockIndexes": [1]},
                {"speaker": "Ana", "text": "And notes.",
                 "segmentIndexes": [2]},
            ]}),
            window, prior_blocks=prior)
        self.assertEqual(len(result["blocks"]), 2)
        self.assertEqual(
            sorted(result["blocks"][0]["sourceSegmentIds"]), ["s1", "s2"])
        self.assertEqual(result["blocks"][1]["sourceSegmentIds"], ["s3"])
        self.assertEqual(result["editedBlockIds"], ["b1"])
        self.assertEqual(result["droppedBlockIds"], [])

    def test_parse_maps_dropped_prior_block_indexes(self):
        prior = [{**block("b1", 1, 0, "Delete this.",
                          source_ids=["s1"]),
                  "modifiedRevision": 2, "notedRevision": 2}]
        window = [raw("s2", 5, "new speech", end=8)]
        result = lt.parse_reconstruction_result(
            json.dumps({"blocks": [
                {"speaker": "Ana", "text": "New speech.",
                 "segmentIndexes": [1]},
            ], "droppedPriorBlockIndexes": [1]}),
            window, prior_blocks=prior)
        self.assertEqual(result["blocks"][0]["sourceSegmentIds"], ["s2"])
        self.assertEqual(result["droppedBlockIds"], ["b1"])
        self.assertEqual(result["editedBlockIds"], [])

    def test_parse_rejects_out_of_range_index_references(self):
        window = [raw("s1", 0, "hello", end=5)]
        with self.assertRaisesRegex(ln.LiveNoteError,
                                    "unknown source segment index"):
            lt.parse_reconstruction_result(
                json.dumps({"blocks": [{
                    "speaker": "Ana", "text": "Hello.",
                    "segmentIndexes": [2]}]}),
                window)
        with self.assertRaisesRegex(ln.LiveNoteError,
                                    "unknown prior block index"):
            lt.parse_reconstruction_result(
                json.dumps({"blocks": [{
                    "speaker": "Ana", "text": "Hello.",
                    "segmentIndexes": [1], "priorBlockIndexes": [1]}]}),
                window)


class BlocksToNoteSegmentsTests(unittest.TestCase):
    def test_blocks_to_note_segments_marks_each_block_as_paragraph_boundary(self):
        blocks = [
            block("b2", 2, 20, "Second paragraph.", speaker="Bo", end=30,
                  source_ids=["s3"]),
            block("b1", 1, 5, "First paragraph.", speaker="Ana", end=10,
                  source_ids=["s1", "s2"]),
        ]
        segments = lt.blocks_to_note_segments(blocks)
        self.assertEqual(
            segments,
            [
                {"id": "b1", "blockId": "b1",
                 "sourceSegmentIds": ["s1", "s2"], "speaker": "Ana",
                 "startSec": 5.0, "endSec": 10.0,
                 "text": "First paragraph.", "boundary": True},
                {"id": "b2", "blockId": "b2",
                 "sourceSegmentIds": ["s3"], "speaker": "Bo",
                 "startSec": 20.0, "endSec": 30.0,
                 "text": "Second paragraph.", "boundary": True},
            ],
        )
        windows = ln.segment_windows(segments, window=10000)
        self.assertEqual(windows, [[segments[0]], [segments[1]]],
                         msg="each reconstructed block closes its note window")
        self.assertIn("\n\n", ln.format_segments(segments),
                      msg="each reconstructed block is a paragraph boundary")


class TranscriptStorageTests(unittest.TestCase):
    """Persistence helpers for reconstructed transcript blocks.

    These run the real `live_manager.py` bodies against a fake Neo4j driver:
    the behaviours that matter are what the Cypher is scoped/wired to write
    and what the read paths parse back out of stored JSON.
    """

    def _get_transcript(self, driver):
        namespace = _lift_manager_functions(
            ("db_get_transcript", "_transcript_dict",
             "_parse_transcript_blocks", "_stamp"),
            _require_driver=lambda: driver,
            json=json,
            Optional=object,
        )
        return namespace["db_get_transcript"]

    def test_get_transcript_absent_fields_default_to_empty_values(self):
        driver = _FakeDriver(lambda query, params: _FakeResult(single={
            "text": None, "revision": None, "throughSeq": None,
            "blocks": None,
            "updatedAt": "2026-12-18T10:00:00+00:00",
        }))
        result = self._get_transcript(driver)("tr-1", "alice")
        self.assertEqual(result, {
            "text": "", "revision": 0, "throughSeq": 0, "blocks": [],
            "updatedAt": "2026-12-18T10:00:00+00:00",
        })
        query, params = driver.sessions[0].queries[0]
        for alias in ("t.reconstructedText AS text",
                      "t.reconstructedRevision AS revision",
                      "t.reconstructedThroughSeq AS throughSeq",
                      "t.reconstructedBlocks AS blocks"):
            self.assertIn(alias, query)
        self.assertEqual(params, {"id": "tr-1", "userId": "alice"})

    def test_get_transcript_returns_none_when_transcription_missing(self):
        driver = _FakeDriver(lambda query, params: _FakeResult(single=None))
        self.assertIsNone(self._get_transcript(driver)("tr-missing", "alice"))

    def test_get_transcript_parses_blocks_and_degrades_malformed_json(self):
        blocks = [block("b1", 1, 0, "Hello.")]
        base = {"text": "[00:00] Ana: Hello.", "revision": 4,
                "throughSeq": 9, "updatedAt": "stamp"}
        good = _FakeDriver(lambda query, params: _FakeResult(single={
            **base, "blocks": json.dumps(blocks)}))
        result = self._get_transcript(good)("tr-1", "alice")
        self.assertEqual(result["blocks"], blocks)
        self.assertEqual(result["revision"], 4)
        self.assertEqual(result["throughSeq"], 9)
        self.assertEqual(result["text"], "[00:00] Ana: Hello.")
        self.assertEqual(result["updatedAt"], "stamp")

        for raw in ("{not json", '{"blocks": []}', "null", "", None):
            with self.subTest(blocks=raw):
                driver = _FakeDriver(
                    lambda query, params, raw=raw: _FakeResult(
                        single={**base, "blocks": raw}))
                self.assertEqual(
                    self._get_transcript(driver)("tr-1", "alice")["blocks"],
                    [])

    def test_list_transcript_blocks_filters_only_unnoted_blocks(self):
        blocks = [
            {**block("b1", 1, 0, "Noted."),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b2", 2, 5, "New."),
             "modifiedRevision": 3, "notedRevision": 0},
            {**block("b3", 3, 10, "Revised."),
             "modifiedRevision": 4, "notedRevision": 2},
        ]
        fn = _lift_manager_function(
            "db_list_transcript_blocks",
            db_get_transcript=lambda tid, uid: transcript_snapshot(
                blocks, revision=4, throughSeq=3),
        )
        self.assertEqual(fn("tr-1", "alice"), blocks)
        self.assertEqual(
            fn("tr-1", "alice", only_unnoted=True),
            [blocks[1], blocks[2]],
        )
        missing = _lift_manager_function(
            "db_list_transcript_blocks",
            db_get_transcript=lambda tid, uid: None,
        )
        self.assertEqual(missing("tr-1", "alice"), [])

    def test_list_reconstructable_segments_selects_null_or_zero_revision(self):
        seg1 = {"id": "s1", "transcriptionId": "tr-1", "seq": 1,
                "startSec": 0.0, "endSec": 2.0, "speaker": "Ana",
                "text": "One"}
        seg2 = {"id": "s2", "transcriptionId": "tr-1", "seq": 2,
                "startSec": 2.0, "endSec": 4.0, "speaker": "Bo",
                "text": "Two", "reconstructedRevision": 0}
        driver = _FakeDriver(lambda query, params: _FakeResult(rows=[
            {"seg": seg1}, {"seg": seg2}]))
        namespace = _lift_manager_functions(
            ("db_list_reconstructable_segments", "_segment_dict", "_stamp"),
            _require_driver=lambda: driver,
            Optional=object,
        )
        result = namespace["db_list_reconstructable_segments"](
            "tr-1", "alice")
        self.assertEqual([item["id"] for item in result], ["s1", "s2"])
        self.assertEqual([item["reconstructedRevision"] for item in result],
                         [0, 0])
        self.assertEqual(result[0]["text"], "One")
        self.assertEqual(result[0]["seq"], 1)
        query, params = driver.sessions[0].queries[0]
        self.assertIn("seg.reconstructedRevision IS NULL", query)
        self.assertIn("seg.reconstructedRevision = 0", query)
        self.assertIn("ORDER BY seg.seq ASC", query)
        self.assertEqual(params, {"id": "tr-1", "userId": "alice"})

    def test_list_reconstructable_segments_skips_blank_text(self):
        silent = {"id": "s1", "transcriptionId": "tr-1", "seq": 1,
                  "startSec": 0.0, "endSec": 2.0, "speaker": "Ana",
                  "text": "   "}
        empty = {"id": "s2", "transcriptionId": "tr-1", "seq": 2,
                 "startSec": 2.0, "endSec": 4.0, "speaker": "Ana",
                 "text": ""}
        spoken = {"id": "s3", "transcriptionId": "tr-1", "seq": 3,
                  "startSec": 4.0, "endSec": 6.0, "speaker": "Bo",
                  "text": "Real speech."}
        driver = _FakeDriver(lambda query, params: _FakeResult(rows=[
            {"seg": silent}, {"seg": empty}, {"seg": spoken}]))
        namespace = _lift_manager_functions(
            ("db_list_reconstructable_segments", "_segment_dict", "_stamp"),
            _require_driver=lambda: driver,
            Optional=object,
        )
        result = namespace["db_list_reconstructable_segments"](
            "tr-1", "alice")
        self.assertEqual([item["id"] for item in result], ["s3"])
        query, _params = driver.sessions[0].queries[0]
        self.assertIn("trim(coalesce(seg.text", query)

    def test_segment_dict_exposes_only_pending_suffix_after_snapshot(self):
        fn = _lift_manager_functions(
            ("_segment_dict", "_stamp"))["_segment_dict"]
        base = {
            "id": "s1", "transcriptionId": "tr-1", "seq": 1,
            "startSec": 1.0, "endSec": 5.0, "speaker": "Ana",
            "reconstructedRevision": 0,
            "reconstructedSourceText": "first words",
        }
        growing = fn({**base, "text": "first words added content"})
        self.assertEqual(growing["pendingText"], "added content")
        self.assertFalse(growing["reconstructed"])

        clean = fn({**base, "text": "first words",
                    "reconstructedRevision": 2})
        self.assertEqual(clean["pendingText"], "")
        self.assertTrue(clean["reconstructed"])

        fresh = fn({**base, "text": "brand new", "reconstructedSourceText": None})
        self.assertEqual(fresh["pendingText"], "brand new")

        rewritten = fn({**base, "text": "changed prefix entirely"})
        self.assertEqual(rewritten["pendingText"], "changed prefix entirely")

    def test_clear_transcript_segment_consumption_removes_note_markers(self):
        driver = _FakeDriver(
            lambda query, params: _FakeResult(single={"cleared": 2}))
        namespace = _lift_manager_functions(
            ("db_clear_transcript_segment_consumption",),
            _require_driver=lambda: driver,
            Optional=object,
        )
        cleared = namespace["db_clear_transcript_segment_consumption"](
            "tr-1", "alice", ["s1", "s2", "", None])
        self.assertEqual(cleared, 2)
        query, params = driver.sessions[0].queries[0]
        self.assertIn("REMOVE seg.consumedBy, seg.consumedAt", query)
        self.assertIn("seg.id IN $segmentIds", query)
        self.assertNotIn("seg.text", query)
        self.assertNotIn("seg.reconstructedRevision", query)
        self.assertEqual(params, {
            "id": "tr-1", "userId": "alice",
            "segmentIds": ["s1", "s2"],
        })

        empty_driver = _FakeDriver(
            lambda query, params: _FakeResult(single={"cleared": 0}))
        empty_namespace = _lift_manager_functions(
            ("db_clear_transcript_segment_consumption",),
            _require_driver=lambda: empty_driver,
            Optional=object,
        )
        self.assertEqual(
            empty_namespace["db_clear_transcript_segment_consumption"](
                "tr-1", "alice", []),
            0,
        )
        self.assertEqual(empty_driver.queries, [])

    def _commit_fn(self, driver):
        namespace = _lift_manager_functions(
            ("db_commit_transcript_revision", "_transcript_dict",
             "_parse_transcript_blocks", "_stamp"),
            _require_driver=lambda: driver,
            render_reconstructed_text=lt.render_reconstructed_text,
            json=json,
            Optional=object,
        )
        return namespace["db_commit_transcript_revision"]

    def test_commit_transcript_revision_increments_and_marks_segments(self):
        blocks = [
            block("b1", 1, 0, "First.", speaker="Ana", source_ids=["s1"]),
            block("b2", 2, 5, "Second.", speaker="Bo", source_ids=["s2"]),
        ]

        def handler(query, params):
            if "UNWIND $marked AS mark" in query:
                return _FakeResult(
                    single={"marked": len(params["marked"])})
            if "reconstructedRevision = newRevision" in query:
                return _FakeResult(single={
                    "text": params["text"],
                    "revision": params["baseRevision"] + 1,
                    "throughSeq": max(7, params["throughSeq"]),
                    "blocks": params["blocks"],
                    "updatedAt": "stamped",
                })
            raise AssertionError(query)

        driver = _FakeDriver(handler)
        result = self._commit_fn(driver)(
            "tr-1", "alice", blocks, ["s1", "s2"],
            through_seq=5, base_revision=2,
            source_texts={"s1": "raw one", "s2": "raw two"})
        expected_text = lt.render_reconstructed_text(blocks)
        self.assertEqual(result, {
            "text": expected_text,
            "revision": 3,
            "throughSeq": 7,
            "blocks": blocks,
            "updatedAt": "stamped",
        })
        queries = driver.sessions[0].queries
        update_query, update_params = queries[0]
        self.assertIn(
            "WHERE coalesce(t.reconstructedRevision, 0) = $baseRevision",
            update_query)
        self.assertIn("+ 1 AS newRevision", update_query)
        self.assertIn("WHEN $throughSeq > existingThroughSeq", update_query)
        self.assertIn("t.reconstructedBlocks = $blocks", update_query)
        self.assertIn("t.reconstructedText = $text", update_query)
        self.assertEqual(update_params["baseRevision"], 2)
        self.assertEqual(update_params["throughSeq"], 5)
        self.assertEqual(update_params["text"], expected_text)
        self.assertEqual(json.loads(update_params["blocks"]), blocks)

        mark_query, mark_params = queries[1]
        self.assertIn("UNWIND $marked AS mark", mark_query)
        self.assertIn("seg.reconstructedSourceText", mark_query)
        self.assertIn("WHEN seg.text = coalesce(mark.text, seg.text)",
                      mark_query)
        self.assertIn("THEN $revision", mark_query)
        self.assertIn("ELSE 0 END", mark_query)
        self.assertEqual(mark_params, {
            "id": "tr-1", "userId": "alice",
            "marked": [
                {"id": "s1", "text": "raw one"},
                {"id": "s2", "text": "raw two"},
            ],
            "revision": 3,
        })
        self.assertNotIn("seg.speaker", update_query + mark_query)

    def test_commit_transcript_revision_rejects_stale_base_revision(self):
        def handler(query, params):
            if "SET seg.reconstructedRevision = $revision" in query:
                raise AssertionError("markers must not be written on mismatch")
            return _FakeResult(single=None)

        driver = _FakeDriver(handler)
        result = self._commit_fn(driver)(
            "tr-1", "alice", [block("b1", 1, 0, "New.")], ["s1"],
            through_seq=1, base_revision=1)
        self.assertIsNone(result)
        self.assertEqual(len(driver.queries), 1)
        self.assertIn("coalesce(t.reconstructedRevision, 0) = $baseRevision",
                      driver.queries[0])

    def test_commit_without_included_segments_skips_marker_query(self):
        driver = _FakeDriver(lambda query, params: _FakeResult(single={
            "text": "", "revision": 5, "throughSeq": 2,
            "blocks": "[]", "updatedAt": "t",
        }))
        result = self._commit_fn(driver)(
            "tr-1", "alice", [], [], through_seq=0, base_revision=4)
        self.assertEqual(result["revision"], 5)
        self.assertEqual(len(driver.queries), 1)

    def _mark_fn(self, driver):
        namespace = _lift_manager_functions(
            ("db_mark_transcript_blocks_noted",
             "_cas_rewrite_transcript_blocks",
             "db_get_transcript", "_transcript_dict", "_stamp",
             "_parse_transcript_blocks"),
            _require_driver=lambda: driver,
            json=json,
            Optional=object,
        )
        return namespace["db_mark_transcript_blocks_noted"]

    def _snapshot_row(self, blocks):
        return _FakeResult(single={
            "text": lt.render_reconstructed_text(blocks),
            "revision": 3, "throughSeq": 3,
            "blocks": json.dumps(blocks),
            "updatedAt": "stamped",
        })

    def test_mark_transcript_blocks_noted_updates_only_matching_revisions(self):
        stored = [
            {**block("b1", 1, 0, "A"),
             "modifiedRevision": 2, "notedRevision": 0},
            {**block("b2", 2, 5, "B"),
             "modifiedRevision": 2, "notedRevision": 1},
            {**block("b3", 3, 10, "C"),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b4", 4, 15, "D"),
             "modifiedRevision": 3, "notedRevision": 0},
            {**block("b5", 5, 20, "E"),
             "modifiedRevision": 3, "notedRevision": 1},
        ]
        writes = []

        def handler(query, params):
            if "RETURN t.reconstructedText AS text" in query:
                return _FakeResult(single={
                    "text": lt.render_reconstructed_text(stored),
                    "revision": 3, "throughSeq": 3,
                    "blocks": json.dumps(stored),
                    "updatedAt": "stamped",
                })
            if "RETURN count(t) AS written" in query:
                self.assertEqual(params["baseRevision"], 3)
                self.assertEqual(params["expectedBlocks"],
                                 json.dumps(stored, ensure_ascii=False))
                writes.append(params)
                return _FakeResult(single={"written": 1})
            raise AssertionError(query)

        driver = _FakeDriver(handler)
        changed = self._mark_fn(driver)(
            "tr-1", "alice",
            {"b1": 2, "b2": 2, "b3": 2, "b4": 2, "b5": 2, "missing": 2})
        self.assertEqual(changed, 2)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["id"], "tr-1")
        self.assertEqual(writes[0]["userId"], "alice")
        saved = json.loads(writes[0]["blocks"])
        by_id = {item["id"]: item for item in saved}
        self.assertEqual(by_id["b1"]["notedRevision"], 2)
        self.assertEqual(by_id["b2"]["notedRevision"], 2)
        self.assertEqual(by_id["b3"]["notedRevision"], 2)
        self.assertEqual(by_id["b4"]["notedRevision"], 0)
        self.assertEqual(by_id["b5"]["notedRevision"], 1)
        write_query, _write_params = next(
            (query, params) for session in driver.sessions
            for query, params in session.queries
            if "SET t.reconstructedBlocks = $blocks" in query)
        self.assertIn("SET t.reconstructedBlocks = $blocks", write_query)
        self.assertIn("coalesce(t.reconstructedRevision, 0) = $baseRevision",
                      write_query)
        self.assertIn("coalesce(t.reconstructedBlocks, '[]') = $expectedBlocks",
                      write_query)
        self.assertNotIn("t.reconstructedText =", write_query)
        self.assertNotIn("t.reconstructedRevision =", write_query)

    def test_mark_transcript_blocks_noted_is_an_idempotent_noop(self):
        stored = [
            {**block("b1", 1, 0, "A"),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b2", 2, 5, "B"),
             "modifiedRevision": 3, "notedRevision": 0},
            {**block("b3", 3, 10, "C"),
             "modifiedRevision": 2, "notedRevision": 3},
        ]
        writes = []

        def handler(query, params):
            if "RETURN t.reconstructedText AS text" in query:
                return _FakeResult(single={
                    "text": lt.render_reconstructed_text(stored),
                    "revision": 3, "throughSeq": 3,
                    "blocks": json.dumps(stored),
                    "updatedAt": "stamped",
                })
            if "RETURN count(t) AS written" in query:
                writes.append(params)
                return _FakeResult(single={"written": 1})
            raise AssertionError(query)

        driver = _FakeDriver(handler)
        changed = self._mark_fn(driver)(
            "tr-1", "alice", {"b1": 2, "b2": 2, "b3": 2})
        self.assertEqual(changed, 0)
        self.assertEqual(writes, [])
        self.assertEqual(len(driver.queries), 1)

        missing_driver = _FakeDriver(
            lambda query, params: _FakeResult(single=None))
        self.assertEqual(
            self._mark_fn(missing_driver)("tr-x", "alice", {"b1": 2}), 0)
        self.assertEqual(len(missing_driver.queries), 1)

    def test_release_note_segments_clears_block_noted_markers_for_linked(self):
        blocks = [
            {**block("b1", 1, 0, "First."),
             "modifiedRevision": 3, "notedRevision": 3},
            {**block("b2", 2, 5, "Second."),
             "modifiedRevision": 4, "notedRevision": 0},
        ]
        linked_rows = [{"id": "tr-1"}]
        histories = []

        def handler(query, params):
            if "REMOVE seg.consumedBy, seg.consumedAt" in query:
                return _FakeResult(single={"released": 2})
            if "REMOVE t.noteId" in query:
                return _FakeResult(rows=linked_rows)
            if "RETURN t.reconstructedText AS text" in query:
                return _FakeResult(single={
                    "text": lt.render_reconstructed_text(blocks),
                    "revision": 3, "throughSeq": 3,
                    "blocks": json.dumps(blocks),
                    "updatedAt": "stamped",
                })
            if "SET t.reconstructedBlocks = $blocks" in query:
                return _FakeResult(single={"written": 1})
            raise AssertionError(query)

        driver = _FakeDriver(handler)
        namespace = _lift_manager_functions(
            ("release_note_segments", "_parse_transcript_blocks",
             "_cas_rewrite_transcript_blocks", "db_get_transcript",
             "_transcript_dict", "_stamp"),
            _require_driver=lambda: driver,
            json=json,
            Optional=object,
        )
        fake_live_jobs = types.SimpleNamespace(
            clear_note_history=lambda tid: histories.append(tid))
        with mock.patch.dict(sys.modules, {"live_jobs": fake_live_jobs}):
            released = namespace["release_note_segments"]("note-1", "alice")
        self.assertEqual(released, 2)
        self.assertEqual(histories, ["tr-1"])

        queries = [
            pair for session in driver.sessions for pair in session.queries
        ]
        linked_index = next(
            index for index, (query, _) in enumerate(queries)
            if "REMOVE t.noteId" in query)
        update_index = next(
            index for index, (query, _) in enumerate(queries)
            if "SET t.reconstructedBlocks = $blocks" in query)
        self.assertLess(linked_index, update_index,
                        msg="blocks must be cleared after collecting links")
        linked_query = queries[linked_index][0]
        self.assertIn("RETURN t.id AS id", linked_query)
        self.assertIn("t.reconstructedNoteChanges = '[]'", linked_query)
        self.assertNotIn("reconstructedBlocks", linked_query)
        update_query, update_params = queries[update_index]
        self.assertIn("coalesce(t.reconstructedRevision, 0) = $baseRevision",
                      update_query)
        self.assertIn("coalesce(t.reconstructedBlocks, '[]') = $expectedBlocks",
                      update_query)
        self.assertEqual(update_params["id"], "tr-1")
        self.assertEqual(update_params["userId"], "alice")
        saved = json.loads(update_params["blocks"])
        self.assertEqual([item["notedRevision"] for item in saved], [0, 0])
        joined = "\n".join(query for query, _ in queries)
        self.assertNotIn(":Fact", joined)

    def test_release_note_segments_tolerates_malformed_block_json(self):
        histories = []
        linked_rows = [{"id": "tr-1"}]

        def handler(query, params):
            if "REMOVE seg.consumedBy, seg.consumedAt" in query:
                return _FakeResult(single={"released": 1})
            if "REMOVE t.noteId" in query:
                return _FakeResult(rows=linked_rows)
            if "RETURN t.reconstructedText AS text" in query:
                return _FakeResult(single={
                    "text": "", "revision": 0, "throughSeq": 0,
                    "blocks": "{not json", "updatedAt": "stamped",
                })
            if "SET t.reconstructedBlocks = $blocks" in query:
                raise AssertionError("malformed blocks should not be rewritten")
            raise AssertionError(query)

        driver = _FakeDriver(handler)
        namespace = _lift_manager_functions(
            ("release_note_segments", "_parse_transcript_blocks",
             "_cas_rewrite_transcript_blocks", "db_get_transcript",
             "_transcript_dict", "_stamp"),
            _require_driver=lambda: driver,
            json=json,
            Optional=object,
        )
        fake_live_jobs = types.SimpleNamespace(
            clear_note_history=lambda tid: histories.append(tid))
        with mock.patch.dict(sys.modules, {"live_jobs": fake_live_jobs}):
            self.assertEqual(
                namespace["release_note_segments"]("note-1", "alice"), 1)
        self.assertEqual(histories, ["tr-1"])

    def test_mark_noted_retries_and_cannot_settle_reopened_block(self):
        initial = [{**block("b1", 1, 0, "A"),
                    "modifiedRevision": 2, "notedRevision": 0}]
        newer = [{**block("b1", 1, 0, "A edited"),
                  "modifiedRevision": 3, "notedRevision": 0}]
        state = {"transcript": transcript_snapshot(
            initial, revision=2, throughSeq=1)}
        attempts = []

        def handler(query, params):
            if "RETURN t.reconstructedText AS text" in query:
                snap = state["transcript"]
                return _FakeResult(single={
                    "text": snap["text"], "revision": snap["revision"],
                    "throughSeq": snap["throughSeq"],
                    "blocks": json.dumps(snap["blocks"]),
                    "updatedAt": "stamped",
                })
            if "RETURN count(t) AS written" in query:
                attempts.append(params)
                state["transcript"] = transcript_snapshot(
                    newer, revision=3, throughSeq=1)
                return _FakeResult(single={"written": 0})
            raise AssertionError(query)

        driver = _FakeDriver(handler)
        changed = self._mark_fn(driver)("tr-1", "alice", {"b1": 2})
        self.assertEqual(changed, 0)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["baseRevision"], 2)
        self.assertEqual(attempts[0]["expectedBlocks"],
                         json.dumps(initial, ensure_ascii=False))
        self.assertEqual(state["transcript"]["revision"], 3)
        self.assertEqual(state["transcript"]["blocks"][0]["notedRevision"], 0)

    def test_release_note_retries_and_preserves_newer_transcript_commit(self):
        initial = [{**block("b1", 1, 0, "A"),
                    "modifiedRevision": 2, "notedRevision": 2}]
        newer = [
            {**block("b1", 1, 0, "A revised"),
             "modifiedRevision": 3, "notedRevision": 3},
            {**block("b2", 2, 5, "B new"),
             "modifiedRevision": 3, "notedRevision": 3},
        ]
        state = {"transcript": transcript_snapshot(
            initial, revision=2, throughSeq=2)}
        attempts = []
        histories = []

        def handler(query, params):
            if "REMOVE seg.consumedBy, seg.consumedAt" in query:
                return _FakeResult(single={"released": 1})
            if "REMOVE t.noteId" in query:
                return _FakeResult(rows=[{"id": "tr-1"}])
            if "RETURN t.reconstructedText AS text" in query:
                snap = state["transcript"]
                return _FakeResult(single={
                    "text": snap["text"], "revision": snap["revision"],
                    "throughSeq": snap["throughSeq"],
                    "blocks": json.dumps(snap["blocks"]),
                    "updatedAt": "stamped",
                })
            if "RETURN count(t) AS written" in query:
                attempts.append(params)
                if len(attempts) == 1:
                    state["transcript"] = transcript_snapshot(
                        newer, revision=3, throughSeq=2)
                    return _FakeResult(single={"written": 0})
                return _FakeResult(single={"written": 1})
            raise AssertionError(query)

        driver = _FakeDriver(handler)
        namespace = _lift_manager_functions(
            ("release_note_segments", "_parse_transcript_blocks",
             "_cas_rewrite_transcript_blocks", "db_get_transcript",
             "_transcript_dict", "_stamp"),
            _require_driver=lambda: driver,
            json=json, Optional=object,
        )
        fake_live_jobs = types.SimpleNamespace(
            clear_note_history=lambda tid: histories.append(tid))
        with mock.patch.dict(sys.modules, {"live_jobs": fake_live_jobs}):
            self.assertEqual(
                namespace["release_note_segments"]("note-1", "alice"), 1)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["baseRevision"], 2)
        self.assertEqual(attempts[1]["baseRevision"], 3)
        self.assertEqual(attempts[1]["expectedBlocks"],
                         json.dumps(newer, ensure_ascii=False))
        saved = json.loads(attempts[1]["blocks"])
        self.assertEqual([item["id"] for item in saved], ["b1", "b2"])
        self.assertEqual([item["text"] for item in saved],
                         ["A revised", "B new"])
        self.assertEqual([item["notedRevision"] for item in saved], [0, 0])
        self.assertEqual(histories, ["tr-1"])


class TranscriptInvalidationTests(unittest.TestCase):
    """Raw segment edits/deletes reopen the blocks that referenced them."""

    def _driver(self, existing, order=("s1", "s2", "s3"), events=None):
        def handler(query, params):
            if "SET seg.reconstructedRevision = 0" in query:
                if events is not None:
                    events.append(("reset", list(params["segmentIds"])))
                wanted = set(params["segmentIds"])
                rows = [{"id": sid} for sid in order
                        if sid in wanted and sid in existing]
                return _FakeResult(rows=rows)
            raise AssertionError(query)

        return _FakeDriver(handler)

    def _invalidate(self, driver, transcript, commit=None,
                    events=None, use_default=False, capture_changes=False):
        calls = []
        self.last_change_calls = []
        if use_default:
            commit = None

        def fake_commit(transcription_id, user_id, blocks,
                        included_segment_ids, through_seq, base_revision):
            call = {
                "transcription_id": transcription_id,
                "user_id": user_id,
                "blocks": blocks,
                "included_segment_ids": included_segment_ids,
                "through_seq": through_seq,
                "base_revision": base_revision,
            }
            calls.append(call)
            if events is not None:
                events.append(("commit", call))
            if commit is not None:
                return commit
            return transcript_snapshot(
                [dict(item) for item in blocks],
                revision=base_revision + 1,
                throughSeq=through_seq,
                text=lt.render_reconstructed_text(blocks),
            )

        values = {
            "_require_driver": lambda: driver,
            "db_get_transcript": lambda tid, uid: transcript,
            "db_commit_transcript_revision": fake_commit,
            "json": json,
            "Optional": object,
        }
        if capture_changes:
            def fake_append(transcription_id, user_id, changes):
                recorded = (transcription_id, user_id, copy.deepcopy(changes))
                self.last_change_calls.append(recorded)
                if events is not None:
                    events.append(("note_changes", recorded))
                return copy.deepcopy(changes)

            values["db_append_transcript_note_changes"] = fake_append
        namespace = _lift_manager_functions(
            ("db_invalidate_transcript_segments",), **values)
        return namespace["db_invalidate_transcript_segments"], calls

    def test_edit_invalidation_resets_all_sources_and_strips_edited_id(self):
        blocks = [
            {**block("b1", 1, 0, "One two.", source_ids=["s1", "s2"]),
             "modifiedRevision": 4, "notedRevision": 4},
            {**block("b2", 2, 10, "Other.", source_ids=["s3"]),
             "modifiedRevision": 4, "notedRevision": 4},
        ]
        transcript = transcript_snapshot(
            blocks, revision=4, throughSeq=2)
        events = []
        driver = self._driver({"s1", "s2", "s3"}, events=events)
        invalidate, calls = self._invalidate(
            driver, transcript, events=events)

        result = invalidate("tr-1", "alice", ["s1"])
        self.assertEqual(result["dirtySegmentIds"], ["s1", "s2"])
        self.assertEqual(result["removedBlockIds"], [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["base_revision"], 4)
        self.assertEqual(calls[0]["included_segment_ids"], [])
        self.assertEqual(result["transcript"]["revision"], 5)
        self.assertEqual(
            calls[0]["blocks"][0]["sourceSegmentIds"], ["s2"])
        self.assertEqual(calls[0]["blocks"][0]["modifiedRevision"], 5)
        self.assertEqual(calls[0]["blocks"][0]["notedRevision"], 0)
        self.assertEqual(
            calls[0]["blocks"][0]["sourceSegmentIds"], ["s2"])
        self.assertEqual(
            calls[0]["blocks"][1]["sourceSegmentIds"], ["s3"])

        reset_query, reset_params = driver.sessions[0].queries[0]
        self.assertIn("SET seg.reconstructedRevision = 0", reset_query)
        self.assertIn("REMOVE seg.consumedBy, seg.consumedAt", reset_query)
        self.assertIn("WHERE seg.id IN $segmentIds", reset_query)
        self.assertNotIn("seg.text", reset_query)
        self.assertNotIn("seg.speaker", reset_query)
        self.assertEqual(reset_params["segmentIds"], ["s1", "s2"])
        self.assertEqual(reset_params["id"], "tr-1")
        self.assertEqual(reset_params["userId"], "alice")

    def test_deleting_all_sources_of_a_block_drops_it_and_commits(self):
        blocks = [
            {**block("b1", 1, 0, "Gone.", source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b2", 2, 10, "Stay.", source_ids=["s2"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            blocks, revision=2, throughSeq=1)
        committed = transcript_snapshot(
            [blocks[1]], revision=3, throughSeq=1,
            text="[00:10] Ana: Stay.")
        events = []
        driver = self._driver({"s2"}, events=events)
        invalidate, calls = self._invalidate(
            driver, transcript, commit=committed, events=events)

        result = invalidate("tr-1", "alice", ["s1"])
        self.assertEqual(result["removedBlockIds"], ["b1"])
        self.assertEqual(result["dirtySegmentIds"], [])
        self.assertEqual(result["transcript"], committed)
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["transcription_id"], "tr-1")
        self.assertEqual(call["user_id"], "alice")
        self.assertEqual([item["id"] for item in call["blocks"]], ["b2"])
        self.assertEqual(call["included_segment_ids"], [])
        self.assertEqual(call["through_seq"], 1)
        self.assertEqual(call["base_revision"], 2)
        self.assertEqual([event[0] for event in events],
                         ["reset", "commit"],
                         msg="deleted speech must be committed after reset")

    def test_deleting_one_of_two_sources_returns_remaining_source_dirty(self):
        blocks = [
            {**block("b1", 1, 0, "Gone and kept.",
                     source_ids=["s1", "s2"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            blocks, revision=2, throughSeq=2)
        events = []
        driver = self._driver({"s2"}, events=events)
        invalidate, calls = self._invalidate(
            driver, transcript, events=events)

        result = invalidate("tr-1", "alice", ["s1"])
        self.assertEqual(result["dirtySegmentIds"], ["s2"])
        self.assertEqual(result["removedBlockIds"], [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            result["transcript"]["blocks"][0]["sourceSegmentIds"], ["s2"])
        self.assertEqual(
            result["transcript"]["blocks"][0]["modifiedRevision"], 3)
        self.assertEqual(result["transcript"]["blocks"][0]["notedRevision"], 0)
        self.assertEqual(
            calls[0]["blocks"][0]["sourceSegmentIds"], ["s2"])
        self.assertEqual([event[0] for event in events],
                         ["reset", "commit"])

    def test_editing_a_sole_source_drops_block_but_keeps_source_dirty(self):
        blocks = [
            {**block("b1", 1, 0, "Edited.", source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            blocks, revision=2, throughSeq=1)
        committed = transcript_snapshot([], revision=3, throughSeq=1)
        driver = self._driver({"s1"})
        invalidate, calls = self._invalidate(
            driver, transcript, commit=committed)

        result = invalidate("tr-1", "alice", ["s1"])
        self.assertEqual(result["dirtySegmentIds"], ["s1"])
        self.assertEqual(result["removedBlockIds"], ["b1"])
        self.assertEqual(result["transcript"], committed)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["blocks"], [])

    def test_missing_transcript_or_unaffected_input_is_a_safe_noop(self):
        driver = self._driver({"s1"})
        invalidate, calls = self._invalidate(driver, None)
        self.assertEqual(invalidate("tr-1", "alice", ["s1"]), {
            "dirtySegmentIds": [], "removedBlockIds": [],
            "transcript": None,
        })
        self.assertEqual(driver.queries, [])
        self.assertEqual(calls, [])

        blocks = [
            {**block("b1", 1, 0, "Other.", source_ids=["s2"]),
             "modifiedRevision": 1, "notedRevision": 1},
        ]
        transcript = transcript_snapshot(
            blocks, revision=1, throughSeq=1)
        driver = self._driver({"s1", "s2"})
        invalidate, calls = self._invalidate(driver, transcript)
        result = invalidate("tr-1", "alice", ["s1"])
        self.assertEqual(result, {
            "dirtySegmentIds": [], "removedBlockIds": [],
            "transcript": transcript,
        })
        self.assertEqual(driver.queries, [])
        self.assertEqual(calls, [])

    def test_slice_invalidation_keeps_processed_block_for_gray_delta(self):
        blocks = [
            {**block("b1", 1, 0, "Processed prefix.",
                     source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b2", 2, 10, "Other.", source_ids=["s2"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            blocks, revision=2, throughSeq=2)
        events = []
        driver = self._driver({"s1", "s2"}, events=events)
        invalidate, calls = self._invalidate(
            driver, transcript, events=events)

        result = invalidate("tr-1", "alice", ["s1"], keep_blocks=True)
        self.assertEqual(result["dirtySegmentIds"], ["s1"])
        self.assertEqual(result["removedBlockIds"], [])
        self.assertEqual(result["transcript"], transcript)
        self.assertEqual(calls, [], msg="processed text must stay untouched")
        self.assertEqual([event[0] for event in events], ["reset"])
        self.assertEqual(
            driver.sessions[0].queries[0][1]["segmentIds"], ["s1"])

    def test_invalidation_retries_after_commit_conflict(self):
        blocks = [
            {**block("b1", 1, 0, "One two.", source_ids=["s1", "s2"]),
             "modifiedRevision": 4, "notedRevision": 4},
        ]
        state = {"transcript": transcript_snapshot(
            blocks, revision=4, throughSeq=2)}
        attempts = []

        def fake_commit(transcription_id, user_id, blocks,
                        included_segment_ids, through_seq, base_revision):
            attempts.append((base_revision, blocks))
            if len(attempts) == 1:
                return None
            committed = transcript_snapshot(
                [dict(item) for item in blocks],
                revision=base_revision + 1,
                throughSeq=through_seq,
                text=lt.render_reconstructed_text(blocks),
            )
            state["transcript"] = committed
            return committed

        driver = self._driver({"s1", "s2"})
        namespace = _lift_manager_functions(
            ("db_invalidate_transcript_segments",),
            _require_driver=lambda: driver,
            db_get_transcript=lambda tid, uid: state["transcript"],
            db_commit_transcript_revision=fake_commit,
            json=json, Optional=object,
        )
        result = namespace["db_invalidate_transcript_segments"](
            "tr-1", "alice", ["s1"])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(result["dirtySegmentIds"], ["s1", "s2"])
        self.assertEqual(result["removedBlockIds"], [])
        self.assertEqual(result["transcript"]["revision"], 5)
        self.assertEqual(
            result["transcript"]["blocks"][0]["sourceSegmentIds"], ["s2"])
        self.assertEqual(
            result["transcript"]["blocks"][0]["modifiedRevision"], 5)
        self.assertEqual(
            result["transcript"]["blocks"][0]["notedRevision"], 0)

    def test_invalidation_persistent_conflict_raises_not_stale_success(self):
        blocks = [
            {**block("b1", 1, 0, "Edited.", source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(blocks, revision=2, throughSeq=1)
        driver = self._driver({"s1"})
        calls = []

        def fake_commit(*args, **kwargs):
            calls.append(args)
            return None

        namespace = _lift_manager_functions(
            ("db_invalidate_transcript_segments",),
            _require_driver=lambda: driver,
            db_get_transcript=lambda tid, uid: transcript,
            db_commit_transcript_revision=fake_commit,
            json=json, Optional=object,
        )
        with self.assertRaisesRegex(RuntimeError, "transcript changed"):
            namespace["db_invalidate_transcript_segments"](
                "tr-1", "alice", ["s1"])
        self.assertEqual(len(calls), 5)
        self.assertTrue(driver.sessions)

    def test_noted_edit_and_delete_record_superseded_note_changes(self):
        blocks = [
            {**block("b1", 1, 0, "Meet Tuesday.", source_ids=["s1", "s2"]),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b2", 2, 10, "Cancelled demo.", source_ids=["s3"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            blocks, revision=2, throughSeq=3)
        driver = self._driver({"s1", "s2"})
        invalidate, _calls = self._invalidate(
            driver, transcript, capture_changes=True)

        invalidate("tr-1", "alice", ["s1", "s3"])
        self.assertEqual(len(self.last_change_calls), 1)
        tid, uid, changes = self.last_change_calls[0]
        self.assertEqual((tid, uid), ("tr-1", "alice"))
        by_block = {item["blockId"]: item for item in changes}
        self.assertEqual(set(by_block), {"b1", "b2"})
        self.assertEqual(by_block["b1"]["action"], "edited")
        self.assertEqual(by_block["b1"]["text"], "Meet Tuesday.")
        self.assertEqual(by_block["b2"]["action"], "removed")
        self.assertEqual(by_block["b2"]["text"], "Cancelled demo.")

    def test_unnoted_block_invalidation_records_no_note_change(self):
        blocks = [
            {**block("b1", 1, 0, "Draft speech.", source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 0},
        ]
        transcript = transcript_snapshot(
            blocks, revision=2, throughSeq=1)
        committed = transcript_snapshot([], revision=3, throughSeq=1)
        driver = self._driver({"s1"})
        invalidate, _calls = self._invalidate(
            driver, transcript, commit=committed, capture_changes=True)
        result = invalidate("tr-1", "alice", ["s1"])
        self.assertEqual(result["removedBlockIds"], ["b1"])
        self.assertEqual(self.last_change_calls, [])


def reconstruct_reply(prompt, texts=None):
    """A valid indexed reconstruction answer covering every numbered segment."""
    raw_section = prompt.split("### RAW ASR SEGMENTS TO RECONSTRUCT", 1)[-1]
    indexes = [int(num) for num in re.findall(r"^(\d+)\. \[", raw_section, re.M)]
    blocks = []
    for index in indexes:
        blocks.append({
            "speaker": "Ana",
            "text": (texts or {}).get(str(index),
                                      f"Corrected segment {index}."),
            "segmentIndexes": [index],
        })
    return json.dumps({"blocks": blocks})


class _TranscriptJobHarness:
    """In-memory graph, gate, LLM and event bus for the lifted job bodies."""

    def __init__(self, segments, *, transcript=None, llm_reply=None,
                 background=True, transcription_exists=True, language=""):
        self.language = language
        self.segments = []
        for index, segment in enumerate(segments, start=1):
            item = dict(segment)
            item.setdefault("seq", index)
            item.setdefault("reconstructedRevision", 0)
            item.setdefault("speaker", "Ana")
            item.setdefault("boundary", False)
            item.setdefault("consumedBy", None)
            self.segments.append(item)
        self.transcript = copy.deepcopy(
            transcript if transcript is not None
            else transcript_snapshot([], revision=0, throughSeq=0, text="")
        )
        self.background = background
        self.transcription_exists = transcription_exists
        self.gate = ln.LivePriorityGate(background_summarize=background)
        self.events = []
        self.commits = []
        self.llm_calls = []
        self.errors = []
        self.warnings = []
        self.logs = []
        self.scheduled = []
        self.consumption_cleared = []
        self.note_starts = []
        self.note_hook = None
        self.llm_reply = llm_reply
        self.tick = 0
        self.NoteJobDeferred = type("NoteJobDeferred", (RuntimeError,), {})

    def now(self):
        self.tick += 1
        return f"2026-12-18T11:00:{self.tick:02d}+00:00"

    def _log(self, level, *args):
        if len(args) > 1:
            try:
                message = str(args[0]) % args[1:]
            except Exception:  # noqa: BLE001 -- log formatting is not under test
                message = " ".join(str(arg) for arg in args)
        else:
            message = str(args[0]) if args else ""
        self.logs.append((level, message))
        if level == "error":
            self.errors.append(message)
        elif level == "warning":
            self.warnings.append(message)

    def logger(self):
        return types.SimpleNamespace(
            info=lambda *a, **k: self._log("info", *a),
            warning=lambda *a, **k: self._log("warning", *a),
            error=lambda *a, **k: self._log("error", *a),
        )

    def get_transcription(self, transcription_id, user_id):
        if not self.transcription_exists:
            return None
        return {
            "id": transcription_id,
            "userId": user_id,
            "status": "paused",
            "noteId": "note-1",
            "language": self.language,
        }

    def get_transcript(self, transcription_id, user_id):
        return copy.deepcopy(self.transcript)

    def list_reconstructable(self, transcription_id, user_id):
        dirty = [
            copy.deepcopy(segment) for segment in self.segments
            if not int(segment.get("reconstructedRevision") or 0)
            and str(segment.get("text") or "").strip()
        ]
        dirty.sort(key=lambda item: int(item.get("seq") or 0))
        return dirty

    def list_segments(self, transcription_id, user_id):
        return copy.deepcopy(self.segments)

    def clear_consumption(self, transcription_id, user_id, segment_ids):
        ids = [str(sid) for sid in (segment_ids or []) if sid]
        self.consumption_cleared.append(ids)
        wanted = set(ids)
        cleared = 0
        for segment in self.segments:
            if segment["id"] in wanted:
                if segment.get("consumedBy") is not None \
                        or segment.get("consumedAt") is not None:
                    cleared += 1
                segment["consumedBy"] = None
                segment["consumedAt"] = None
        return cleared

    def commit(self, transcription_id, user_id, blocks,
               included_segment_ids, through_seq, base_revision,
               source_texts=None):
        self.commits.append({
            "transcription_id": transcription_id,
            "user_id": user_id,
            "blocks": copy.deepcopy(list(blocks or [])),
            "included_segment_ids": list(included_segment_ids or []),
            "through_seq": through_seq,
            "base_revision": base_revision,
            "source_texts": copy.deepcopy(source_texts or {}),
        })
        current_revision = int(self.transcript.get("revision") or 0)
        if base_revision != current_revision:
            return None
        new_revision = current_revision + 1
        stored = copy.deepcopy(list(blocks or []))
        self.transcript = {
            "text": lt.render_reconstructed_text(stored),
            "revision": new_revision,
            "throughSeq": max(
                int(self.transcript.get("throughSeq") or 0),
                int(through_seq or 0),
            ),
            "blocks": stored,
            "updatedAt": self.now(),
        }
        wanted = set(included_segment_ids or [])
        texts = source_texts or {}
        for segment in self.segments:
            if segment["id"] in wanted:
                snapshot = texts.get(segment["id"], segment.get("text"))
                segment["reconstructedSourceText"] = snapshot
                if str(segment.get("text") or "") == str(snapshot or ""):
                    segment["reconstructedRevision"] = new_revision
                else:
                    segment["reconstructedRevision"] = 0
        return copy.deepcopy(self.transcript)

    async def publish(self, user_id, event_type, payload):
        self.events.append(
            (user_id, event_type, copy.deepcopy(payload)))

    def schedule(self, transcription_id, user_id):
        self.scheduled.append((transcription_id, user_id))

    def list_blocks(self, transcription_id, user_id, only_unnoted=False):
        blocks = copy.deepcopy(self.transcript.get("blocks") or [])
        if not only_unnoted:
            return blocks
        return [
            item for item in blocks
            if int(item.get("notedRevision") or 0)
            != int(item.get("modifiedRevision") or 0)
        ]

    def start_note(self, transcription_id, user_id, mode="unconsumed"):
        self.note_starts.append({
            "transcription_id": transcription_id,
            "user_id": user_id,
            "mode": mode,
            "commits": len(self.commits),
            "dirty": len(self.list_reconstructable(
                transcription_id, user_id)),
            "blocks": copy.deepcopy(
                self.transcript.get("blocks") or []),
        })
        if self.note_hook is not None:
            return self.note_hook(transcription_id, user_id, mode)
        # Emulate a successful incremental note commit: settled blocks are no
        # longer pending note work on the next pause pass.
        for item in self.transcript.get("blocks") or []:
            if int(item.get("notedRevision") or 0) \
                    != int(item.get("modifiedRevision") or 0):
                item["notedRevision"] = int(
                    item.get("modifiedRevision") or 0)
        return {
            "transcriptionId": transcription_id,
            "userId": user_id,
            "mode": mode,
            "status": "queued",
        }

    async def fake_llm(self, prompt, system="", model="", num_predict=0,
                       timeout=0.0, options=None, tools=None, history=None,
                       return_message=False, label="", format=None, **kwargs):
        self.llm_calls.append({
            "prompt": prompt,
            "system": system,
            "model": model,
            "num_predict": num_predict,
            "options": options,
            "history": copy.deepcopy(history),
            "label": label,
            "format": copy.deepcopy(format),
        })
        if self.llm_reply is not None:
            reply = self.llm_reply(self.llm_calls[-1], self)
            if asyncio.iscoroutine(reply):
                reply = await reply
            if isinstance(reply, BaseException):
                raise reply
            content = reply
        else:
            content = reconstruct_reply(prompt)
        if return_message:
            return {"role": "assistant", "content": content,
                    "tool_calls": []}
        return content

    def namespace(self, extra=None):
        import threading

        names = (
            "start_transcript_job",
            "transcript_job_status",
            "transcript_job_active",
            "clear_transcript_job_state",
            "_transcript_job_public",
            "_run_transcript_job",
            "_refresh_transcript",
            "_publish_transcript_job_event",
            "_announce_transcript",
            "_still_current",
            "_user_lock",
            "_call_live_llm",
            "schedule_pause_pipeline",
            "schedule_note_pipeline",
            "_run_pause_pipeline",
            "_dirty_reconstructable_segments",
        )
        values = {
            "asyncio": asyncio,
            "json": json,
            "uuid": uuid,
            "threading": threading,
            "Optional": object,
            "LIVE_GATE": self.gate,
            "LIVE_BACKGROUND_SUMMARIZE": self.background,
            "LIVE_WINDOW": 6000,
            "LARGE_MODEL": "test-model", "LARGE_LLM_URL": "http://ollama:11434",
            "SMALL_MODEL": "test-small-model", "TINY_MODEL": "test-tiny-model",
            "SMALL_LLM_URL": "http://ollama:11434",
            "LIVE_SAMPLING": dict(ln.LIVE_SAMPLING),
            "LIVE_SAMPLING_RETRY": dict(ln.LIVE_SAMPLING_RETRY),
            "LIVE_CONTEXT_TOKENS": ln.LIVE_CONTEXT_TOKENS,
            "LIVE_TOOL_ROUNDS": 0,
            "LIVE_CONTINUOUS_DEBOUNCE_MS": 0,
            "is_repeat_abort": ln.is_repeat_abort,
            "LiveNoteError": ln.LiveNoteError,
            "LiveNoteTooLong": ln.LiveNoteTooLong,
            "TranscriptCommitConflict": type(
                "TranscriptCommitConflict", (ln.LiveNoteError,), {}),
            "TranscriptReconstructionPending":
                ln.TranscriptReconstructionPending,
            "NoteJobDeferred": self.NoteJobDeferred,
            "RecordingActiveError": ln.RecordingActiveError,
            "get_llm_response": self.fake_llm,
            # `_call_live_llm` drives the model through the conversation
            # harness now; the bound class keeps this fake as its transport
            # while the other lifted functions still call get_llm_response.
            "LLMCall": harness_call_class(self.fake_llm),
            "vault_sessions": types.SimpleNamespace(
                get_asr_token=lambda user_id: None),
            "ASR_WS_URL": "",
            "asr_unload_url": ln.asr_unload_url,
            "httpx": types.SimpleNamespace(),
            "logger": self.logger(),
            "publish_db_event": self.publish,
            "db_get_transcription": self.get_transcription,
            "db_get_transcript": self.get_transcript,
            "db_list_reconstructable_segments": self.list_reconstructable,
            "db_list_segments": self.list_segments,
            "db_list_transcript_blocks": self.list_blocks,
            "db_commit_transcript_revision": self.commit,
            "db_clear_transcript_segment_consumption": self.clear_consumption,
            "RECONSTRUCT_SYSTEM_PROMPT": lt.RECONSTRUCT_SYSTEM_PROMPT,
            "RECONSTRUCT_RESPONSE_FORMAT": lt.RECONSTRUCT_RESPONSE_FORMAT,
            "build_reconstruct_response_format":
                lt.build_reconstruct_response_format,
            "render_reconstructed_text": lt.render_reconstructed_text,
            "context_tail_blocks": lt.context_tail_blocks,
            "build_reconstruct_prompt": lt.build_reconstruct_prompt,
            "parse_reconstruction_json": lt.parse_reconstruction_json,
            "parse_reconstruction_result": lt.parse_reconstruction_result,
            "segment_windows": ln.segment_windows,
            "live_output_budget": ln.live_output_budget,
            "_JOB_LOCK": threading.Lock(),
            "_TRANSCRIPT_JOBS": {},
            "_NOTE_JOBS": {},
            "_NOTE_HISTORY": {},
            "_HISTORY_LOCK": threading.Lock(),
            "_PAUSE_PIPELINES": {},
            "_PAUSE_PIPELINES_LOCK": threading.Lock(),
            "start_note_job": self.start_note,
            "_CONTINUOUS": {},
            "_CONTINUOUS_LOCK": threading.Lock(),
            "_NOTE_USER_LOCKS": {},
            "_NOTE_LOCKS_GUARD": threading.Lock(),
            "_TERMINAL_JOB_STATUSES": ("done", "error", "deferred"),
            "_now": self.now,
            "_schedule_continuous_if_dirty": self.schedule,
        }
        if extra:
            values.update(extra)
        return _lift_manager_functions(names, **values)


class TranscriptJobTests(unittest.TestCase):
    """The serialized reconstruction job drives the shipping job bodies."""

    def _run_job(self, namespace, transcription_id="tr-1",
                 user_id="alice"):
        async def scenario():
            namespace["start_transcript_job"](transcription_id, user_id)
            job = namespace["_TRANSCRIPT_JOBS"][transcription_id]
            task = job.get("task")
            await task
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return job

        return asyncio.run(scenario())

    def test_start_transcript_job_requires_dirty_segments(self):
        empty = _TranscriptJobHarness([])
        namespace = empty.namespace()
        with self.assertRaisesRegex(
                ValueError, "There is no speech to reconstruct yet."):
            namespace["start_transcript_job"]("tr-1", "alice")
        self.assertEqual(namespace["_TRANSCRIPT_JOBS"], {})
        self.assertEqual(empty.events, [])

        for existing_status in ("queued", "running"):
            with self.subTest(status=existing_status):
                harness = _TranscriptJobHarness([raw("s1", 0, "hello")])
                namespace = harness.namespace()
                existing = {
                    "transcriptionId": "tr-1",
                    "userId": "alice",
                    "status": existing_status,
                    "phase": "queued",
                    "revision": 4,
                    "error": None,
                    "startedAt": None,
                    "finishedAt": None,
                }
                namespace["_TRANSCRIPT_JOBS"]["tr-1"] = existing
                result = namespace["start_transcript_job"](
                    "tr-1", "alice")
                self.assertEqual(result,
                                 namespace["_transcript_job_public"](existing))
                self.assertIs(namespace["_TRANSCRIPT_JOBS"]["tr-1"], existing)
                self.assertEqual(harness.commits, [])
                self.assertEqual(harness.events, [])

    def test_transcript_job_status_and_active_reflect_job_state(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "hello")],
            transcript=transcript_snapshot(
                [], revision=3, throughSeq=2, text="[00:00] Ana: hi"),
        )
        namespace = harness.namespace()
        self.assertFalse(namespace["transcript_job_active"]("tr-1", "alice"))
        self.assertEqual(
            namespace["transcript_job_status"]("tr-1", "alice"),
            {
                "transcriptionId": "tr-1",
                "status": "idle",
                "phase": None,
                "revision": 3,
                "error": None,
                "startedAt": None,
                "finishedAt": None,
            },
        )
        job = {
            "transcriptionId": "tr-1",
            "userId": "alice",
            "status": "running",
            "phase": "reconstructing",
            "revision": 3,
            "error": None,
            "startedAt": "start",
            "finishedAt": None,
        }
        namespace["_TRANSCRIPT_JOBS"]["tr-1"] = job
        self.assertTrue(namespace["transcript_job_active"]("tr-1", "alice"))
        self.assertFalse(namespace["transcript_job_active"]("tr-1", "bo"))
        public = namespace["_transcript_job_public"](job)
        self.assertEqual(
            set(public),
            {"transcriptionId", "status", "phase", "revision", "error",
             "startedAt", "finishedAt"},
        )
        self.assertEqual(
            namespace["transcript_job_status"]("tr-1", "alice"), public)

        harness.transcription_exists = False
        self.assertIsNone(namespace["transcript_job_status"]("tr-x", "alice"))

    def test_transcript_job_requests_structured_json_format_for_every_window(self):
        harness = _TranscriptJobHarness([
            {**raw("s1", 0, "meet Tuesday", end=5, boundary=True), "seq": 1},
            {**raw("s2", 5, "sorry", end=10), "seq": 2},
            {**raw("s3", 10, "Wednesday", end=15), "seq": 3},
        ])
        namespace = harness.namespace()
        self._run_job(namespace)

        self.assertEqual(len(harness.llm_calls), 2)
        self.assertEqual(
            harness.llm_calls[0]["format"],
            lt.build_reconstruct_response_format(1, 0),
        )
        self.assertEqual(
            harness.llm_calls[1]["format"],
            lt.build_reconstruct_response_format(2, 1),
        )

    def test_transcript_job_commits_windows_and_publishes_updates(self):
        harness = _TranscriptJobHarness([
            {**raw("s1", 0, "meet Tuesday", end=5, boundary=True), "seq": 1},
            {**raw("s2", 5, "sorry", end=10), "seq": 2},
            {**raw("s3", 10, "Wednesday", end=15), "seq": 3},
        ])
        namespace = harness.namespace()
        job = self._run_job(namespace)

        self.assertEqual(len(harness.llm_calls), 2)
        first_prompt = harness.llm_calls[0]["prompt"]
        second_prompt = harness.llm_calls[1]["prompt"]
        self.assertIn("(none)", first_prompt)
        self.assertIn("1. [00:00-00:05] Ana: meet Tuesday", first_prompt)
        self.assertNotIn("sorry", first_prompt)
        self.assertIn("1. [00:05-00:10] Ana: sorry", second_prompt)
        self.assertIn("2. [00:10-00:15] Ana: Wednesday", second_prompt)
        self.assertNotIn("meet Tuesday", second_prompt)
        self.assertIn("[00:00] Ana: Corrected segment 1.", second_prompt)
        self.assertEqual(
            [call["label"] for call in harness.llm_calls],
            ["live_transcript tr-1 w1/2", "live_transcript tr-1 w2/2"],
        )
        for call in harness.llm_calls:
            self.assertEqual(
                call["history"][0],
                {"role": "system",
                 "content": lt.RECONSTRUCT_SYSTEM_PROMPT},
            )

        self.assertEqual(len(harness.commits), 2)
        self.assertEqual(harness.commits[0]["base_revision"], 0)
        self.assertEqual(harness.commits[0]["included_segment_ids"], ["s1"])
        self.assertEqual(harness.commits[0]["through_seq"], 1)
        self.assertEqual(harness.commits[1]["base_revision"], 1)
        self.assertEqual(
            harness.commits[1]["included_segment_ids"], ["s2", "s3"])
        self.assertEqual(harness.commits[1]["through_seq"], 3)

        self.assertEqual(harness.transcript["revision"], 2)
        self.assertEqual(
            [segment["reconstructedRevision"]
             for segment in harness.segments],
            [1, 2, 2],
        )
        self.assertEqual(
            [segment["text"] for segment in harness.segments],
            ["meet Tuesday", "sorry", "Wednesday"],
            msg="reconstruction must never rewrite raw segment text",
        )
        blocks = harness.transcript["blocks"]
        self.assertEqual(
            sorted(sid for item in blocks
                   for sid in item["sourceSegmentIds"]),
            ["s1", "s2", "s3"],
        )
        self.assertEqual(
            [item["modifiedRevision"] for item in blocks], [1, 2, 2])
        self.assertEqual(
            [item["notedRevision"] for item in blocks], [0, 0, 0])

        self.assertEqual(job["status"], "done")
        self.assertEqual(job["phase"], "done")
        self.assertEqual(job["revision"], 2)
        self.assertIsNone(job["error"])
        self.assertIsNotNone(job["finishedAt"])
        self.assertFalse(namespace["transcript_job_active"]("tr-1", "alice"))

        job_events = [
            (user_id, payload) for user_id, event_type, payload
            in harness.events if event_type == "live_transcript_job"
        ]
        self.assertEqual(
            [payload["status"] for _, payload in job_events],
            ["queued", "running", "done"],
        )
        self.assertEqual(
            {payload["transcriptionId"] for _, payload in job_events},
            {"tr-1"},
        )
        for user_id, payload in job_events:
            self.assertEqual(user_id, "alice")
            self.assertEqual(
                set(payload),
                {"transcriptionId", "status", "phase", "revision", "error",
                 "startedAt", "finishedAt"},
            )
        self.assertEqual(job_events[-1][1]["revision"], 2)

        updates = [
            (user_id, payload) for user_id, event_type, payload
            in harness.events if event_type == "live_transcript_updated"
        ]
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[0][0], "alice")
        self.assertEqual(
            set(updates[0][1]),
            {"transcriptionId", "transcript", "reconstructedSegmentIds"})
        self.assertEqual(updates[0][1]["transcriptionId"], "tr-1")
        first_transcript = updates[0][1]["transcript"]
        self.assertEqual(
            set(first_transcript),
            {"text", "revision", "updatedAt", "throughSeq"},
        )
        self.assertEqual(first_transcript["revision"], 1)
        self.assertEqual(first_transcript["throughSeq"], 1)
        self.assertEqual(
            first_transcript["text"], "[00:00] Ana: Corrected segment 1.")
        self.assertEqual(
            updates[1][1]["transcript"]["revision"], 2)
        self.assertEqual(
            updates[1][1]["transcript"]["throughSeq"], 3)
        self.assertEqual(
            updates[1][1]["transcript"]["text"],
            "[00:00] Ana: Corrected segment 1.\n\n"
            "[00:05] Ana: Corrected segment 1.\n\n"
            "[00:10] Ana: Corrected segment 2.",
        )

    def test_first_reconstruction_preserves_existing_consumed_note(self):
        consumed = _TranscriptJobHarness([
            raw("s1", 0, "old one", consumedBy="note-1"),
            raw("s2", 5, "old two", consumedBy="note-1"),
        ])
        namespace = consumed.namespace()
        self._run_job(namespace)
        self.assertEqual(len(consumed.llm_calls), 1)
        for item in consumed.transcript["blocks"]:
            self.assertEqual(item["modifiedRevision"], 1)
            self.assertEqual(
                item["notedRevision"], item["modifiedRevision"],
                msg="already-consumed speech must not be re-summarised",
            )

        mixed = _TranscriptJobHarness([
            {**raw("s1", 0, "old", end=5, consumedBy="note-1"), "seq": 1},
            {**raw("s2", 5, "new", end=10, consumedBy=None), "seq": 2},
        ])
        namespace = mixed.namespace()
        self._run_job(namespace)
        self.assertEqual(
            len(mixed.llm_calls), 2,
            msg="windows must not merge different consumed states",
        )
        self.assertIn("1. [00:00-00:05] Ana: old",
                      mixed.llm_calls[0]["prompt"])
        self.assertNotIn("new", mixed.llm_calls[0]["prompt"])
        self.assertIn("1. [00:05-00:10] Ana: new",
                      mixed.llm_calls[1]["prompt"])
        self.assertNotIn("old", mixed.llm_calls[1]["prompt"])
        blocks = mixed.transcript["blocks"]
        first = next(item for item in blocks
                     if "s1" in item["sourceSegmentIds"])
        second = next(item for item in blocks
                      if "s2" in item["sourceSegmentIds"])
        self.assertEqual(first["modifiedRevision"], 1)
        self.assertEqual(first["notedRevision"], 1)
        self.assertEqual(second["modifiedRevision"], 2)
        self.assertEqual(second["notedRevision"], 0)

        with self.assertRaises(ln.LiveNoteError) as caught:
            lt.parse_reconstruction_json(
                json.dumps({"blocks": [{
                    "speaker": "Ana",
                    "text": "Merged.",
                    "sourceSegmentIds": ["s1", "s2"],
                }]}),
                mixed.segments,
            )
        self.assertIn("consumed", str(caught.exception).lower())

    def test_spoken_correction_reopens_settled_block(self):
        old_blocks = [
            {**block("b1", 1, 0, "Unchanged settled.",
                     source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b2", 2, 10, "Meeting Tuesday.",
                     source_ids=["s2"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            old_blocks, revision=2, throughSeq=2,
            text=lt.render_reconstructed_text(old_blocks),
            updatedAt="2026-12-18T10:00:00+00:00",
        )
        harness = _TranscriptJobHarness(
            [
                {**raw("s1", 0, "old raw", end=5,
                       consumedBy="note-1"),
                 "seq": 1, "reconstructedRevision": 2},
                {**raw("s2", 10, "meet Tuesday... sorry Wednesday",
                       end=15, consumedBy="note-1"),
                 "seq": 2, "reconstructedRevision": 0},
            ],
            transcript=transcript,
            llm_reply=lambda call, _h: json.dumps({"blocks": [{
                "speaker": "Ana",
                "text": "Let's meet Wednesday.",
                "sourceSegmentIds": ["s2"],
            }]}),
        )
        namespace = harness.namespace()
        self._run_job(namespace)

        self.assertEqual(len(harness.commits), 1)
        self.assertEqual(harness.commits[0]["base_revision"], 2)
        self.assertEqual(
            harness.commits[0]["included_segment_ids"], ["s2"])
        self.assertEqual(harness.transcript["revision"], 3)
        blocks = harness.transcript["blocks"]
        kept = next(item for item in blocks
                    if "s1" in item["sourceSegmentIds"])
        self.assertEqual(kept, old_blocks[0])
        revised = next(item for item in blocks
                       if "s2" in item["sourceSegmentIds"])
        self.assertEqual(revised["order"], 2)
        self.assertEqual(revised["text"], "Let's meet Wednesday.")
        self.assertEqual(revised["modifiedRevision"], 3)
        self.assertLess(revised["notedRevision"], revised["modifiedRevision"])
        self.assertEqual(
            revised["sourceSegmentIds"], ["s2"])
        self.assertEqual(
            [segment["text"] for segment in harness.segments],
            ["old raw", "meet Tuesday... sorry Wednesday"],
        )
        self.assertIsNone(
            harness.segments[1]["consumedBy"],
            msg="reopening a settled block must clear raw note markers",
        )
        self.assertEqual(harness.consumption_cleared, [["s2"]])

        # Sole-source invalidation: Task 2 drops the block and clears the raw
        # marker; the re-derived block must still be pending for the next note.
        invalidated_blocks = [old_blocks[0]]
        invalidated_transcript = transcript_snapshot(
            invalidated_blocks, revision=3, throughSeq=2,
            text=lt.render_reconstructed_text(invalidated_blocks),
            updatedAt="2026-12-18T10:05:00+00:00",
        )
        sole = _TranscriptJobHarness(
            [
                {**raw("s1", 0, "old raw", end=5,
                       consumedBy="note-1"),
                 "seq": 1, "reconstructedRevision": 2},
                {**raw("s2", 10, "meet Tuesday... sorry Wednesday",
                       end=15, consumedBy=None),
                 "seq": 2, "reconstructedRevision": 0},
            ],
            transcript=invalidated_transcript,
            llm_reply=lambda call, _h: json.dumps({"blocks": [{
                "speaker": "Ana",
                "text": "Let's meet Wednesday.",
                "sourceSegmentIds": ["s2"],
            }]}),
        )
        sole_namespace = sole.namespace()
        self._run_job(sole_namespace)
        self.assertEqual(sole.transcript["revision"], 4)
        sole_blocks = sole.transcript["blocks"]
        self.assertEqual(
            next(item for item in sole_blocks
                 if "s1" in item["sourceSegmentIds"]),
            old_blocks[0],
        )
        rederived = next(item for item in sole_blocks
                         if "s2" in item["sourceSegmentIds"])
        self.assertEqual(rederived["text"], "Let's meet Wednesday.")
        self.assertEqual(rederived["modifiedRevision"], 4)
        self.assertEqual(
            rederived["notedRevision"], 0,
            msg="edited sole-source speech must be picked up by the next note",
        )
        self.assertEqual(sole.segments[1]["reconstructedRevision"], 4)
        self.assertIsNone(sole.segments[1]["consumedBy"])

    def test_transcript_job_passes_forced_language_to_reconstruction_prompt(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "jó napot", end=5)], language="hu")
        namespace = harness.namespace()
        self._run_job(namespace)
        prompt = harness.llm_calls[0]["prompt"]
        self.assertIn("LANGUAGE DIRECTIVE", prompt)
        self.assertIn("Hungarian", prompt)
        self.assertIn("reconstructed transcript", prompt)

    def test_editable_prior_blocks_are_bounded_to_recent_tail(self):
        old_blocks = [
            {**block("b1", 1, 0, "Old one.", source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b2", 2, 10, "Old two.", source_ids=["s2"]),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b3", 3, 20, "Old three.", source_ids=["s3"]),
             "modifiedRevision": 3, "notedRevision": 0},
        ]
        transcript = transcript_snapshot(
            old_blocks, revision=3, throughSeq=3,
            text=lt.render_reconstructed_text(old_blocks),
            updatedAt="2026-12-18T10:00:00+00:00",
        )
        harness = _TranscriptJobHarness(
            [
                {**raw("s1", 0, "old one", end=5),
                 "seq": 1, "reconstructedRevision": 2},
                {**raw("s2", 10, "old two", end=15),
                 "seq": 2, "reconstructedRevision": 2},
                {**raw("s3", 20, "old three", end=25),
                 "seq": 3, "reconstructedRevision": 3},
                {**raw("s4", 30, "new speech", end=35),
                 "seq": 4, "reconstructedRevision": 0},
            ],
            transcript=transcript,
            llm_reply=lambda call, _h: json.dumps({"blocks": [{
                "speaker": "Ana",
                "text": "New speech.",
                "segmentIndexes": [1],
            }]}),
        )
        namespace = harness.namespace()
        self._run_job(namespace)
        prompt = harness.llm_calls[0]["prompt"]
        prior_section = prompt.split("### PRIOR BLOCKS", 1)[1].split(
            "### RAW ASR SEGMENTS", 1)[0]
        self.assertNotIn("Old one.", prompt)
        self.assertIn("Old two.", prior_section)
        self.assertIn("Old three.", prior_section)
        self.assertIn("1. (settled)", prior_section)
        self.assertIn("2. (unnoted)", prior_section)

    def test_failed_prior_aware_answer_falls_back_to_raw_only_reconstruction(self):
        old_blocks = [
            {**block("b1", 1, 0, "Meet Tuesday.",
                     source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            old_blocks, revision=2, throughSeq=1,
            text=lt.render_reconstructed_text(old_blocks),
            updatedAt="2026-12-18T10:00:00+00:00",
        )

        def reply(call, _harness):
            if "PRIOR BLOCKS" in call["prompt"]:
                return "not json"
            return reconstruct_reply(
                call["prompt"], texts={"1": "Recovered new speech."})

        harness = _TranscriptJobHarness(
            [
                {**raw("s1", 0, "meet tuesday", end=5,
                       consumedBy="note-1"),
                 "seq": 1, "reconstructedRevision": 2},
                {**raw("s2", 5, "actually wednesday", end=10),
                 "seq": 2, "reconstructedRevision": 0},
            ],
            transcript=transcript,
            llm_reply=reply,
        )
        namespace = harness.namespace()
        job = self._run_job(namespace)
        self.assertEqual(job["status"], "done")
        # Two small attempts, then one escalation to LARGE_MODEL (still
        # prior-aware, also unusable here), then the raw-only small fallback.
        self.assertEqual(len(harness.llm_calls), 4)
        self.assertIn("PRIOR BLOCKS", harness.llm_calls[0]["prompt"])
        self.assertEqual(harness.llm_calls[2]["model"], "test-model")
        self.assertIn("PRIOR BLOCKS", harness.llm_calls[2]["prompt"])
        self.assertNotIn("PRIOR BLOCKS", harness.llm_calls[3]["prompt"])
        self.assertEqual(harness.llm_calls[3]["model"], "test-small-model")
        self.assertEqual(
            harness.llm_calls[3]["format"],
            lt.build_reconstruct_response_format(1, 0),
        )
        self.assertEqual(
            harness.commits[0]["included_segment_ids"], ["s2"])
        blocks = harness.transcript["blocks"]
        self.assertEqual(len(blocks), 2)
        self.assertEqual(
            next(item for item in blocks
                 if "s1" in item["sourceSegmentIds"]),
            old_blocks[0],
        )
        self.assertEqual(
            next(item for item in blocks
                 if "s2" in item["sourceSegmentIds"])["text"],
            "Recovered new speech.",
        )
        self.assertTrue(
            any("raw-only" in message for message in harness.warnings),
            msg=harness.logs,
        )

    def test_new_batch_merges_unnoted_prior_block_and_keeps_raw_unchanged(self):
        old_blocks = [
            {**block("b1", 1, 0, "We should meet.",
                     source_ids=["s1"]),
             "modifiedRevision": 1, "notedRevision": 0},
        ]
        transcript = transcript_snapshot(
            old_blocks, revision=1, throughSeq=1,
            text=lt.render_reconstructed_text(old_blocks),
            updatedAt="2026-12-18T10:00:00+00:00",
        )
        harness = _TranscriptJobHarness(
            [
                {**raw("s1", 0, "we should meet", end=5),
                 "seq": 1, "reconstructedRevision": 1},
                {**raw("s2", 5, "on tuesday", end=10),
                 "seq": 2, "reconstructedRevision": 0},
            ],
            transcript=transcript,
            llm_reply=lambda call, _h: json.dumps({"blocks": [{
                "speaker": "Ana",
                "text": "We should meet on Tuesday.",
                "sourceSegmentIds": ["s1", "s2"],
            }]}),
        )
        namespace = harness.namespace()
        self._run_job(namespace)
        prompt = harness.llm_calls[0]["prompt"]
        self.assertIn("PRIOR BLOCKS", prompt)
        self.assertIn("1. (unnoted)", prompt)
        self.assertNotIn("b1", prompt)
        self.assertNotIn("s1", prompt)
        self.assertEqual(
            prompt.count("We should meet."), 1,
            msg="editable prior blocks must not be duplicated as read-only context",
        )
        self.assertEqual(len(harness.commits), 1)
        self.assertEqual(harness.commits[0]["base_revision"], 1)
        self.assertEqual(harness.commits[0]["included_segment_ids"], ["s2"])
        blocks = harness.transcript["blocks"]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["text"], "We should meet on Tuesday.")
        self.assertEqual(blocks[0]["sourceSegmentIds"], ["s1", "s2"])
        self.assertEqual(blocks[0]["modifiedRevision"], 2)
        self.assertEqual(blocks[0]["notedRevision"], 0)
        self.assertEqual(
            [segment["text"] for segment in harness.segments],
            ["we should meet", "on tuesday"])

    def test_new_batch_spoken_correction_rewrites_settled_block(self):
        old_blocks = [
            {**block("b1", 1, 0, "Meet Tuesday.",
                     source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            old_blocks, revision=2, throughSeq=1,
            text=lt.render_reconstructed_text(old_blocks),
            updatedAt="2026-12-18T10:00:00+00:00",
        )
        harness = _TranscriptJobHarness(
            [
                {**raw("s1", 0, "meet tuesday", end=5,
                       consumedBy="note-1"),
                 "seq": 1, "reconstructedRevision": 2},
                {**raw("s2", 5, "actually wednesday", end=10),
                 "seq": 2, "reconstructedRevision": 0},
            ],
            transcript=transcript,
            llm_reply=lambda call, _h: json.dumps({"blocks": [{
                "speaker": "Ana",
                "text": "Meet Wednesday.",
                "sourceSegmentIds": ["s1", "s2"],
            }]}),
        )
        namespace = harness.namespace()
        self._run_job(namespace)
        self.assertIn("1. (settled)", harness.llm_calls[0]["prompt"])
        self.assertEqual(len(harness.commits), 1)
        self.assertEqual(harness.commits[0]["base_revision"], 2)
        blocks = harness.transcript["blocks"]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["text"], "Meet Wednesday.")
        self.assertEqual(blocks[0]["sourceSegmentIds"], ["s1", "s2"])
        self.assertEqual(blocks[0]["modifiedRevision"], 3)
        self.assertEqual(blocks[0]["notedRevision"], 0)
        self.assertEqual(harness.consumption_cleared, [["s1"]])
        self.assertEqual([segment["text"] for segment in harness.segments],
                         ["meet tuesday", "actually wednesday"])

    def test_new_batch_explicit_drop_removes_prior_block(self):
        old_blocks = [
            {**block("b1", 1, 0, "Delete this sentence.",
                     source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            old_blocks, revision=2, throughSeq=1,
            text=lt.render_reconstructed_text(old_blocks),
        )
        harness = _TranscriptJobHarness(
            [
                {**raw("s1", 0, "delete this sentence", end=5,
                       consumedBy="note-1"),
                 "seq": 1, "reconstructedRevision": 2},
                {**raw("s2", 5, "remove the last sentence", end=10),
                 "seq": 2, "reconstructedRevision": 0},
            ],
            transcript=transcript,
            llm_reply=lambda call, _h: json.dumps({
                "blocks": [{
                    "speaker": "Ana",
                    "text": "Okay.",
                    "sourceSegmentIds": ["s2"],
                }],
                "droppedBlockIds": ["b1"],
            }),
        )
        namespace = harness.namespace()
        self._run_job(namespace)
        self.assertEqual(len(harness.commits), 1)
        blocks = harness.transcript["blocks"]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["text"], "Okay.")
        self.assertEqual(blocks[0]["sourceSegmentIds"], ["s2"])
        self.assertEqual(harness.consumption_cleared, [["s1"]])

    def test_post_commit_marker_clear_failure_does_not_flip_job_to_error(self):
        old_blocks = [
            {**block("b1", 1, 0, "Old.",
                     source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            old_blocks, revision=2, throughSeq=1,
            text=lt.render_reconstructed_text(old_blocks),
        )
        harness = _TranscriptJobHarness(
            [{**raw("s1", 0, "corrected raw", end=5,
                    consumedBy="note-1"),
              "seq": 1, "reconstructedRevision": 0}],
            transcript=transcript,
            llm_reply=lambda call, _h: json.dumps({"blocks": [{
                "speaker": "Ana", "text": "Corrected raw.",
                "sourceSegmentIds": ["s1"],
            }]}),
        )

        def fail_clear(*args):
            raise RuntimeError("transient consumption marker failure")

        harness.clear_consumption = fail_clear
        namespace = harness.namespace()
        job = self._run_job(namespace)
        self.assertEqual(job["status"], "done")
        self.assertEqual(harness.commits and len(harness.commits), 1)
        self.assertEqual(harness.transcript["revision"], 3)
        self.assertEqual(harness.transcript["blocks"][0]["text"],
                         "Corrected raw.")
        self.assertTrue(any(
            "could not clear note consumption" in message
            for message in harness.warnings), msg=harness.logs)
        self.assertEqual(harness.errors, [])

    def test_transcript_job_failure_leaves_previous_transcript_intact(self):
        old_blocks = [
            {**block("b1", 0, 0, "Existing.", source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            old_blocks, revision=2, throughSeq=1,
            text=lt.render_reconstructed_text(old_blocks),
            updatedAt="2026-12-18T10:00:00+00:00",
        )
        cases = {
            "parse": lambda call, _h: "not json",
            "llm": lambda call, _h: RuntimeError("model offline"),
        }
        for label, reply in cases.items():
            with self.subTest(failure=label):
                harness = _TranscriptJobHarness(
                    [{**raw("s2", 5, "new speech", end=10),
                      "seq": 2, "reconstructedRevision": 0}],
                    transcript=transcript,
                    llm_reply=reply,
                )
                namespace = harness.namespace()
                job = self._run_job(namespace)

                self.assertEqual(harness.commits, [])
                self.assertEqual(harness.transcript, transcript)
                self.assertEqual(
                    harness.segments[0]["reconstructedRevision"], 0)
                self.assertEqual(
                    harness.segments[0]["text"], "new speech")
                self.assertTrue(
                    any("transcript job failed" in message
                        and "tr-1" in message
                        for message in harness.errors),
                    msg=f"expected an ERROR log, got {harness.logs}",
                )
                self.assertEqual(job["status"], "error")
                self.assertEqual(job["phase"], "error")
                self.assertTrue(job["error"])
                self.assertEqual(
                    [payload["status"]
                     for _uid, event_type, payload in harness.events
                     if event_type == "live_transcript_job"],
                    ["queued", "running", "error"],
                )
                self.assertEqual(
                    [event_type for _uid, event_type, _payload
                     in harness.events
                     if event_type == "live_transcript_updated"],
                    [],
                )

    def test_segment_growing_during_llm_commits_snapshot_and_stays_pending(self):
        def reply(call, _harness):
            # A new ASR slice rewrites the open segment while the model is
            # answering the older snapshot.
            seg = next(x for x in _harness.segments if x["id"] == "s2")
            seg["text"] = "older words plus newer slice"
            seg["endSec"] = 8
            seg["reconstructedRevision"] = 0
            return reconstruct_reply(call["prompt"])

        harness = _TranscriptJobHarness([
            {**raw("s1", 0, "first words", end=5), "seq": 1},
            {**raw("s2", 5, "older words", end=8), "seq": 2},
        ], llm_reply=reply)
        namespace = harness.namespace()
        job = self._run_job(namespace)

        self.assertEqual(job["status"], "done")
        self.assertEqual(harness.errors, [])
        self.assertEqual(harness.commits[-1]["included_segment_ids"], ["s1", "s2"])
        self.assertEqual(harness.commits[-1]["through_seq"], 1)
        self.assertEqual(harness.segments[0]["reconstructedRevision"], 1)
        self.assertEqual(harness.segments[1]["reconstructedRevision"], 0)
        self.assertEqual(harness.segments[1]["reconstructedSourceText"],
                         "older words")
        self.assertEqual(harness.segments[1]["text"],
                         "older words plus newer slice")
        self.assertIn("Corrected segment 2.", harness.transcript["text"])
        self.assertEqual(
            [seg["id"] for seg in harness.list_reconstructable("tr-1", "alice")],
            ["s2"],
        )
        updates = [payload for _uid, event_type, payload in harness.events
                   if event_type == "live_transcript_updated"]
        self.assertEqual(updates[-1]["reconstructedSegmentIds"], ["s1"])

    def test_growing_segment_replaces_block_with_snapshot_and_stays_dirty(self):
        old_blocks = [
            {**block("b1", 1, 0, "Processed prefix.",
                     source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
        ]
        transcript = transcript_snapshot(
            old_blocks, revision=2, throughSeq=1,
            text=lt.render_reconstructed_text(old_blocks),
            updatedAt="2026-12-18T10:00:00+00:00",
        )

        def reply(call, _harness):
            seg = _harness.segments[0]
            seg["text"] = "first words added content"
            seg["endSec"] = 8
            return reconstruct_reply(call["prompt"])

        harness = _TranscriptJobHarness(
            [{**raw("s1", 0, "first words", end=5), "seq": 1,
              "reconstructedRevision": 1,
              "reconstructedSourceText": "first words"}],
            transcript=transcript,
            llm_reply=reply,
        )
        harness.segments[0]["reconstructedRevision"] = 0
        namespace = harness.namespace()
        job = self._run_job(namespace)

        self.assertEqual(job["status"], "done")
        self.assertEqual(harness.errors, [])
        self.assertEqual(len(harness.commits), 1)
        self.assertEqual(harness.commits[0]["included_segment_ids"], ["s1"])
        self.assertEqual(harness.commits[0]["source_texts"],
                         {"s1": "first words"})
        self.assertEqual(harness.transcript["revision"], 3)
        self.assertEqual(harness.segments[0]["reconstructedRevision"], 0)
        self.assertEqual(harness.segments[0]["reconstructedSourceText"],
                         "first words")
        self.assertIn("Corrected segment 1.", harness.transcript["text"])
        self.assertEqual(
            [seg["id"] for seg in harness.list_reconstructable("tr-1", "alice")],
            ["s1"],
        )

    def test_new_segment_arriving_during_llm_call_stays_unprocessed(self):
        state = {"added": False}

        def reply(call, _harness):
            if not state["added"]:
                state["added"] = True
                _harness.segments.append({
                    **raw("s2", 5, "brand new segment", end=9),
                    "seq": 2, "reconstructedRevision": 0,
                    "speaker": "Ana", "boundary": False, "consumedBy": None,
                })
            return reconstruct_reply(call["prompt"])

        harness = _TranscriptJobHarness(
            [{**raw("s1", 0, "first words", end=5), "seq": 1}],
            llm_reply=reply,
        )
        namespace = harness.namespace()
        job = self._run_job(namespace)

        self.assertEqual(job["status"], "done")
        self.assertEqual(harness.errors, [])
        self.assertEqual(harness.commits[-1]["included_segment_ids"], ["s1"])
        self.assertEqual(harness.segments[0]["reconstructedRevision"], 1)
        self.assertEqual(harness.segments[1]["reconstructedRevision"], 0)
        self.assertEqual(
            [seg["id"] for seg in harness.list_reconstructable("tr-1", "alice")],
            ["s2"],
        )
        self.assertIn("Corrected segment 1.", harness.transcript["text"])
        self.assertNotIn("brand new segment", harness.transcript["text"])

    def test_commit_conflict_retries_instead_of_failing_the_job(self):
        state = {"bumped": False}

        def reply(call, _harness):
            if not state["bumped"]:
                # Simulate an ASR slice invalidating the old block while the
                # model was answering: the revision moves under the commit.
                state["bumped"] = True
                _harness.transcript["revision"] = 1
            return reconstruct_reply(call["prompt"])

        harness = _TranscriptJobHarness(
            [raw("s1", 0, "hello", end=5)],
            llm_reply=reply,
        )
        namespace = harness.namespace()
        job = self._run_job(namespace)

        self.assertEqual(len(harness.llm_calls), 2)
        self.assertEqual([c["base_revision"] for c in harness.commits], [0, 1])
        self.assertEqual(harness.errors, [])
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["phase"], "done")
        self.assertTrue(job["error"] is None)
        self.assertEqual(harness.transcript["revision"], 2)
        self.assertEqual(harness.segments[0]["reconstructedRevision"], 2)
        self.assertEqual(
            [payload["status"]
             for _uid, event_type, payload in harness.events
             if event_type == "live_transcript_job"],
            ["queued", "running", "done"],
        )

    def test_dirty_segments_retry_after_restart_or_failed_job(self):
        state = {"fail": True}

        def reply(call, _harness):
            if state["fail"]:
                return "not json"
            return reconstruct_reply(call["prompt"])

        harness = _TranscriptJobHarness(
            [raw("s1", 0, "hello", end=5)],
            llm_reply=reply,
        )
        namespace = harness.namespace()
        first_job = self._run_job(namespace)
        self.assertEqual(first_job["status"], "error")
        namespace["clear_transcript_job_state"]("tr-1")
        self.assertNotIn("tr-1", namespace["_TRANSCRIPT_JOBS"])
        self.assertEqual(
            [segment["id"]
             for segment in harness.list_reconstructable("tr-1", "alice")],
            ["s1"],
        )

        state["fail"] = False
        restarted = harness.namespace()
        second_job = self._run_job(restarted)
        self.assertEqual(second_job["status"], "done")
        self.assertEqual(harness.segments[0]["reconstructedRevision"], 1)
        self.assertEqual(
            harness.list_reconstructable("tr-1", "alice"), [])
        list_blocks = _lift_manager_function(
            "db_list_transcript_blocks",
            db_get_transcript=harness.get_transcript,
        )
        unconsumed = list_blocks("tr-1", "alice", only_unnoted=True)
        self.assertEqual(len(unconsumed), 1)
        self.assertEqual(unconsumed[0]["sourceSegmentIds"], ["s1"])
        self.assertEqual(unconsumed[0]["notedRevision"], 0)

    def test_default_mode_recording_cancels_transcript_job_to_deferred(self):
        harness = _TranscriptJobHarness(
            [
                {**raw("s1", 0, "first", end=5, boundary=True), "seq": 1},
                {**raw("s2", 5, "second", end=10), "seq": 2},
            ],
            background=False,
        )

        async def reply(call, state):
            if len(state.llm_calls) == 1:
                return reconstruct_reply(call["prompt"])
            state.gate.begin_recording("alice")
            await asyncio.sleep(0.05)
            raise AssertionError(
                "a cancelled reconstruction call must not continue")

        harness.llm_reply = reply
        namespace = harness.namespace()

        async def scenario():
            namespace["start_transcript_job"]("tr-1", "alice")
            job = namespace["_TRANSCRIPT_JOBS"]["tr-1"]
            task = job["task"]
            await task
            harness.gate.end_recording("alice")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return job

        job = asyncio.run(scenario())
        self.assertEqual(len(harness.llm_calls), 2)
        self.assertEqual(len(harness.commits), 1)
        self.assertEqual(harness.transcript["revision"], 1)
        self.assertEqual(
            [item["sourceSegmentIds"]
             for item in harness.transcript["blocks"]],
            [["s1"]],
        )
        self.assertEqual(
            [segment["reconstructedRevision"]
             for segment in harness.segments],
            [1, 0],
        )
        self.assertEqual(
            [segment["id"]
             for segment in harness.list_reconstructable("tr-1", "alice")],
            ["s2"],
            msg="the cancelled window must remain dirty for the next pause",
        )
        self.assertEqual(job["status"], "deferred")
        self.assertEqual(job["phase"], "deferred")
        self.assertEqual(
            [payload["status"]
             for _uid, event_type, payload in harness.events
             if event_type == "live_transcript_job"],
            ["queued", "running", "deferred"],
        )
        self.assertEqual(
            [payload["transcript"]["revision"]
             for _uid, event_type, payload in harness.events
             if event_type == "live_transcript_updated"],
            [1],
        )
        self.assertEqual(
            [segment["text"] for segment in harness.segments],
            ["first", "second"],
        )

    def test_blank_dirty_segment_is_not_treated_as_speech(self):
        harness = _TranscriptJobHarness([raw("s1", 0, "   ")])
        namespace = harness.namespace()

        async def scenario():
            with self.assertRaisesRegex(
                    ValueError, "There is no speech to reconstruct yet."):
                namespace["start_transcript_job"]("tr-1", "alice")
            self.assertEqual(namespace["_TRANSCRIPT_JOBS"], {})

        asyncio.run(scenario())

    def test_terminal_transcript_jobs_are_capped(self):
        harness = _TranscriptJobHarness([raw("s1", 0, "hello")])
        namespace = harness.namespace()
        for index in range(60):
            job_id = f"old-{index:02d}"
            namespace["_TRANSCRIPT_JOBS"][job_id] = {
                "transcriptionId": job_id,
                "userId": "alice",
                "status": "done",
                "phase": "done",
                "revision": 1,
                "error": None,
                "startedAt": "2026-12-18T09:00:00+00:00",
                "finishedAt": f"2026-12-18T09:00:{index:02d}+00:00",
                "task": None,
            }
        self._run_job(namespace)
        jobs = namespace["_TRANSCRIPT_JOBS"]
        self.assertIn("tr-1", jobs)
        self.assertNotIn("old-00", jobs)
        self.assertLessEqual(len(jobs), 51)

    def test_clearing_active_job_suppresses_stale_deferred_event(self):
        harness = _TranscriptJobHarness([raw("s1", 0, "hello")])
        started = asyncio.Event()
        release = asyncio.Event()

        async def reply(call, state):
            started.set()
            await release.wait()
            return reconstruct_reply(call["prompt"])

        harness.llm_reply = reply
        namespace = harness.namespace()

        async def scenario():
            namespace["start_transcript_job"]("tr-1", "alice")
            job = namespace["_TRANSCRIPT_JOBS"]["tr-1"]
            task = job["task"]
            await started.wait()
            namespace["clear_transcript_job_state"]("tr-1")
            try:
                await task
            except asyncio.CancelledError:
                pass
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        asyncio.run(scenario())
        self.assertNotIn("tr-1", namespace["_TRANSCRIPT_JOBS"])
        self.assertEqual(harness.commits, [])
        self.assertEqual(
            [payload["status"]
             for _uid, event_type, payload in harness.events
             if event_type == "live_transcript_job"],
            ["queued", "running"],
            msg="a cleared job must not announce a deferred state",
        )
        self.assertFalse(
            any("deferred by recording" in message
                for _level, message in harness.logs),
            msg=f"cleared job should not log deferred: {harness.logs}",
        )

    def test_clear_transcript_job_state_cancels_job_and_timer(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "hello", end=5)], background=True)
        namespace = harness.namespace()

        async def scenario():
            task = asyncio.create_task(asyncio.sleep(60))
            timer = asyncio.create_task(asyncio.sleep(60))
            namespace["_TRANSCRIPT_JOBS"]["tr-1"] = {
                "transcriptionId": "tr-1",
                "userId": "alice",
                "status": "running",
                "phase": "reconstructing",
                "revision": 0,
                "error": None,
                "startedAt": None,
                "finishedAt": None,
                "task": task,
            }
            namespace["_CONTINUOUS"]["tr-1"] = {
                "userId": "alice",
                "dirty": True,
                "timer": timer,
            }
            namespace["clear_transcript_job_state"]("tr-1")
            self.assertNotIn("tr-1", namespace["_TRANSCRIPT_JOBS"])
            self.assertNotIn("tr-1", namespace["_CONTINUOUS"])
            for pending in (task, timer):
                try:
                    await pending
                except asyncio.CancelledError:
                    pass
            self.assertTrue(task.cancelled())
            self.assertTrue(timer.cancelled())
            namespace["clear_transcript_job_state"]("tr-missing")

        asyncio.run(scenario())


class LiveCallContextTests(unittest.TestCase):
    """Live model calls send no num_ctx: the serving server owns the window.

    `live_output_budget` sizes the answer against `LIVE_CONTEXT_TOKENS`, a
    planning estimate kept at or below the server's configured context. The
    request must not carry a num_ctx override, so a 128K server and a 64K one
    each get their own window without a client-side preset.
    """

    def test_note_call_leaves_the_context_to_the_server(self):
        harness = _TranscriptJobHarness([raw("s1", 0, "hello")])
        namespace = harness.namespace()

        asyncio.run(namespace["_call_live_llm"](
            {"userId": "alice"}, "prompt", "system", 100))

        self.assertNotIn("num_ctx", harness.llm_calls[0]["options"])


class LiveToolLoggingTests(unittest.TestCase):
    """A tool round leaves a log line naming the tool and its response.

    The llm_stats line only counts tool calls; when a note job misbehaves the
    next question is always *which* tool it asked and what came back, and the
    response body is not visible anywhere else.
    """

    def _namespace(self, harness, replies):
        async def fake_llm(*args, **kwargs):
            harness.llm_calls.append({"history": copy.deepcopy(
                kwargs.get("history"))})
            return replies.pop(0)

        return harness.namespace(extra={
            "get_llm_response": fake_llm,
            "LLMCall": harness_call_class(fake_llm),
            "LIVE_TOOL_ROUNDS": 1,
        })

    def test_tool_call_and_response_are_logged(self):
        harness = _TranscriptJobHarness([raw("s1", 0, "hello")])
        replies = [
            {"role": "assistant", "content": "", "tool_calls": [{
                "function": {"name": "lookup_fact",
                             "arguments": '{"id": "f1"}'}}]},
            {"role": "assistant", "content": "done", "tool_calls": []},
        ]

        async def run_tool(name, args):
            self.assertEqual((name, args), ("lookup_fact", {"id": "f1"}))
            return "R" * 700

        namespace = self._namespace(harness, replies)
        # The harness logs its tool rounds on its own logger now (`mem.llm`),
        # not through the logger injected into live_manager's namespace.
        with self.assertLogs("mem.llm", "INFO") as captured:
            answer = asyncio.run(namespace["_call_live_llm"](
                {"userId": "alice"}, "prompt", "system", 100,
                tools=[{"type": "function",
                        "function": {"name": "lookup_fact"}}],
                run_tool=run_tool))

        self.assertEqual(answer, "done")
        tool_lines = [line for line in captured.output
                      if "tool lookup_fact" in line]
        self.assertEqual(len(tool_lines), 1)
        self.assertIn('args={"id": "f1"}', tool_lines[0])
        self.assertIn("response=700 chars", tool_lines[0])
        self.assertIn("conversation=", tool_lines[0],
                      msg="the migrated path must carry the correlation id")
        self.assertIn("R" * 100, tool_lines[0])
        self.assertNotIn("R" * 700, tool_lines[0])
        # Only the log is trimmed: the model still gets the whole answer.
        tool_messages = [item for item in harness.llm_calls[1]["history"]
                         if item.get("role") == "tool"]
        self.assertEqual(tool_messages[0]["content"], "R" * 700)

    def test_failed_tool_logs_its_error_response(self):
        harness = _TranscriptJobHarness([raw("s1", 0, "hello")])
        replies = [
            {"role": "assistant", "content": "", "tool_calls": [{
                "function": {"name": "lookup_fact", "arguments": "{}"}}]},
            {"role": "assistant", "content": "done", "tool_calls": []},
        ]

        async def run_tool(name, args):
            raise ValueError("boom")

        namespace = self._namespace(harness, replies)
        with self.assertLogs("mem.llm", "INFO") as captured:
            asyncio.run(namespace["_call_live_llm"](
                {"userId": "alice"}, "prompt", "system", 100,
                tools=[{"type": "function",
                        "function": {"name": "lookup_fact"}}],
                run_tool=run_tool))

        tool_lines = [line for line in captured.output
                      if line.startswith("INFO:") and "tool lookup_fact" in line]
        self.assertEqual(len(tool_lines), 1)
        self.assertIn("lookup_fact failed: boom", tool_lines[0])
        self.assertIn("response=", tool_lines[0])

    def test_the_tool_progress_callback_reaches_the_llm_call(self):
        # The call-site test runs through a fake _call_live_llm; this one is
        # the only pin that the real function hands on_tool to the harness.
        harness = _TranscriptJobHarness([raw("s1", 0, "hello")])
        recorded = {}

        class _RecordingCall:
            def __init__(self, *args, **kwargs):
                recorded.update(kwargs)

            async def run(self, sampling=None):
                return "done"

            def reset(self):
                pass

        def on_tool(name, args, result):
            pass

        namespace = harness.namespace(extra={
            "get_llm_response": lambda *a, **k: None,
            "LLMCall": _RecordingCall,
            "LIVE_TOOL_ROUNDS": 1,
        })
        asyncio.run(namespace["_call_live_llm"](
            {"userId": "alice"}, "prompt", "system", 100, on_tool=on_tool))
        self.assertIs(recorded.get("on_tool"), on_tool)


class NoteToolProgressTests(unittest.TestCase):
    """The tool fields the note job payload carries for the banner.

    `live_manager` cannot be imported here, so the shipping bodies are
    lifted and called with a fake announcer.
    """

    def _namespace(self):
        announced = []
        namespace = _lift_manager_functions(
            ("_job_public", "_note_tool_call", "_clear_tool_progress"),
            json=json,
            TOOL_ARGS_CHARS=80,
            _announce=announced.append,
        )
        return namespace, announced

    def test_the_job_payload_carries_the_latest_tool_and_count(self):
        namespace, _ = self._namespace()
        payload = namespace["_job_public"]({
            "transcriptionId": "t1", "status": "running",
            "tool": "load_note_template {}", "toolCalls": 3,
        })
        self.assertEqual(payload["tool"], "load_note_template {}")
        self.assertEqual(payload["toolCalls"], 3)

    def test_the_job_payload_defaults_the_tool_fields(self):
        namespace, _ = self._namespace()
        payload = namespace["_job_public"](
            {"transcriptionId": "t1", "status": "running"})
        self.assertIsNone(payload["tool"])
        self.assertEqual(payload["toolCalls"], 0)

    def test_the_tool_callback_updates_the_job_and_announces(self):
        namespace, announced = self._namespace()
        job = {"tool": None, "toolCalls": 0}
        namespace["_note_tool_call"](job, "load_note_template", {}, "done")
        self.assertEqual(job["tool"], "load_note_template")
        self.assertEqual(job["toolCalls"], 1)
        self.assertEqual(announced, [job])

    def test_the_tool_detail_is_compact_and_bounded(self):
        namespace, _ = self._namespace()
        job = {}
        namespace["_note_tool_call"](job, "lookup_fact", {"query": "x" * 200}, "ok")
        self.assertTrue(job["tool"].startswith('lookup_fact {"query":"'))
        self.assertTrue(job["tool"].endswith("…"))
        self.assertLessEqual(len(job["tool"]), len("lookup_fact ") + 80 + 1)

    def test_advancing_to_the_next_window_clears_the_tool(self):
        namespace, _ = self._namespace()
        job = {"tool": "lookup_fact {}", "toolCalls": 2}
        namespace["_clear_tool_progress"](job)
        self.assertIsNone(job["tool"])
        self.assertEqual(job["toolCalls"], 2)


class _HttpError(Exception):
    def __init__(self, status_code=500, detail=None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class _JsonResponse:
    def __init__(self, status_code=200, content=None):
        self.status_code = status_code
        self.content = content


def _gui_route_namespace(mem, **extra):
    import asyncio

    # Functions lifted out of routes_admin.py and routes_live.py carry
    # @router.* decorators; the stubs below just hand the function back.
    routes = types.SimpleNamespace(
        get=lambda *a, **k: (lambda fn: fn),
        post=lambda *a, **k: (lambda fn: fn),
        patch=lambda *a, **k: (lambda fn: fn),
        delete=lambda *a, **k: (lambda fn: fn),
    )
    namespace = {
        "web_app": routes,
        "router": routes,
        "mem": mem,
        "asyncio": asyncio,
        "HTTPException": _HttpError,
        "JSONResponse": _JsonResponse,
        "_require_user": lambda request: "alice",
        "_conflict": lambda exc: _HttpError(409, str(exc)),
        "_service_unavailable": lambda exc: _HttpError(503, str(exc)),
    }
    namespace.update(extra)
    gui_functions({
        "_live_owner_token",
        "_live_stream_info",
        "_decorate_live_control",
        "_live_control_conflict",
    }, namespace, path="src/mem_mcp/api/routes_live.py")
    return namespace


def _lift_common_function(name, namespace):
    import ast

    path = (Path(__file__).resolve().parent.parent
            / "src/mem_mcp/core/common.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    node = next(n for n in tree.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and n.name == name)
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), "exec"), namespace)
    return namespace[name]


class LiveApiRouteTests(unittest.TestCase):
    """API/SSE contract for reconstructed transcripts and route guards."""

    ROOT = Path(__file__).resolve().parent.parent

    def _read(self, relative):
        return (self.ROOT / relative).read_text(encoding="utf-8")

    def test_transcription_lifecycle_routes_publish_sse_changes(self):
        events = []

        async def publish(user_id, event_type, payload):
            events.append((user_id, event_type, payload))

        async def fake_delete(transcription_id, user_id, delete_note=False):
            return {"deleted": True, "noteId": None, "noteDeleted": False}

        mem = types.SimpleNamespace(
            db_create_transcription=lambda uid, name, language, cid, ctx, note_template=None: {
                "id": "tr-new", "name": name, "language": language, "noteTemplate": note_template},
            db_update_transcription=lambda tid, uid, name, language, status: True,
            db_get_transcription=lambda tid, uid: {
                "id": tid, "name": "Old"} if uid == "alice" else None,
            db_delete_transcription=fake_delete,
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda uid: False),
            transcript_job_active=lambda tid, uid: False,
            note_job_status=lambda tid, uid: {"status": "idle"},
            publish_db_event=publish,
        )
        ns = _gui_route_namespace(mem)
        ns["_live_detail"] = lambda tid, uid: {
            "transcription": {"id": tid, "name": "Renamed"}}
        gui_functions({
            "api_create_live_transcription",
            "api_update_live_transcription",
            "api_delete_live_transcription",
        }, ns, path="src/mem_mcp/api/routes_live.py")
        request = types.SimpleNamespace()

        created = asyncio.run(ns["api_create_live_transcription"](
            request,
            types.SimpleNamespace(name="New", language="hu",
                                  clientId=None, contextId=None)))
        self.assertEqual(created.status_code, 201)

        update_body = types.SimpleNamespace(
            model_dump=lambda exclude_unset=True: {"name": "Renamed"},
            dict=lambda exclude_unset=True: {"name": "Renamed"})
        asyncio.run(ns["api_update_live_transcription"](
            request, "tr-new", update_body))

        asyncio.run(ns["api_delete_live_transcription"](request, "tr-new"))

        self.assertEqual(events, [
            ("alice", "live_transcriptions_changed",
             {"action": "create", "transcriptionId": "tr-new"}),
            ("alice", "live_transcriptions_changed",
             {"action": "update", "transcriptionId": "tr-new"}),
            ("alice", "live_transcriptions_changed",
             {"action": "delete", "transcriptionId": "tr-new"}),
        ])

    def test_live_detail_includes_transcript_and_transcript_job_without_blocks(self):
        job = {
            "transcriptionId": "tr-1",
            "status": "running",
            "phase": "reconstructing",
            "revision": 3,
            "error": None,
            "startedAt": "s",
            "finishedAt": None,
        }
        mem = types.SimpleNamespace(
            LIVE_BACKGROUND_SUMMARIZE=False,
            repair_stale_recording_status=lambda record, user_id: record,
            db_get_transcription=lambda tid, uid: (
                {"id": tid} if uid == "alice" else None),
            db_get_note_for_transcription=lambda tid, uid: None,
            db_list_segments=lambda tid, uid: [{"id": "s1", "text": "hi"}],
            note_job_status=lambda tid, uid: {"status": "idle"},
            db_get_transcript=lambda tid, uid: {
                "text": "Hello.",
                "revision": 3,
                "throughSeq": 7,
                "updatedAt": "2026-12-18T10:00:00+00:00",
                "blocks": [{"id": "b1"}],
            },
            transcript_job_status=lambda tid, uid: dict(job),
        )
        ns = {"mem": mem}
        gui_functions({"_live_detail"}, ns,
                      path="src/mem_mcp/api/routes_live.py")
        detail = ns["_live_detail"]("tr-1", "alice")
        self.assertEqual(
            detail["transcript"],
            {"text": "Hello.", "revision": 3,
             "updatedAt": "2026-12-18T10:00:00+00:00", "throughSeq": 7},
        )
        self.assertNotIn("blocks", detail["transcript"])
        self.assertEqual(detail["transcriptJob"], job)
        self.assertEqual(detail["segments"], [{"id": "s1", "text": "hi"}])
        self.assertIsNone(ns["_live_detail"]("tr-1", "bo"))

    def test_note_routes_refuse_while_recording_with_clear_409(self):
        called = []
        mem = types.SimpleNamespace(
            RecordingActiveError=ln.RecordingActiveError,
            TranscriptReconstructionPending=ln.TranscriptReconstructionPending,
            LiveNoteTooLong=ln.LiveNoteTooLong,
            LIVE_BACKGROUND_SUMMARIZE=False,
            start_note_job=lambda *a, **k: (_ for _ in ()).throw(
                ln.RecordingActiveError("Note updates run when the recording is paused.")),
            transcript_job_active=lambda tid, uid: False,
            schedule_note_pipeline=lambda *a: called.append(a),
        )
        ns = _gui_route_namespace(mem)
        gui_functions({"api_summarize_live_transcription",
                       "api_reprocess_live_transcription"}, ns,
                      path="src/mem_mcp/api/routes_live.py")
        request = types.SimpleNamespace()
        with self.assertRaises(_HttpError) as caught:
            asyncio.run(ns["api_summarize_live_transcription"](request, "tr-1"))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("paused", caught.exception.detail)
        with self.assertRaises(_HttpError) as caught:
            asyncio.run(ns["api_reprocess_live_transcription"](
                request, "tr-1", types.SimpleNamespace(mode="all", force=False)))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(called, [])

    def test_note_routes_refuse_or_queue_while_transcript_pending(self):
        scheduled = []

        def make_mem(active):
            def start(*a, **k):
                raise ln.TranscriptReconstructionPending(
                    "Transcript reconstruction is still pending.")
            return types.SimpleNamespace(
                RecordingActiveError=ln.RecordingActiveError,
                TranscriptReconstructionPending=ln.TranscriptReconstructionPending,
                LiveNoteTooLong=ln.LiveNoteTooLong,
                LIVE_BACKGROUND_SUMMARIZE=False,
                start_note_job=start,
                transcript_job_active=lambda tid, uid: active,
                schedule_note_pipeline=lambda tid, uid, mode: scheduled.append(
                    (tid, uid, mode)),
            )

        gui_functions({"api_summarize_live_transcription",
                       "api_reprocess_live_transcription"},
                      _gui_route_namespace(make_mem(True)),
                      path="src/mem_mcp/api/routes_live.py")
        # Lift again for each namespace because exec writes functions there.
        active_ns = _gui_route_namespace(make_mem(True))
        gui_functions({"api_summarize_live_transcription",
                       "api_reprocess_live_transcription"}, active_ns,
                      path="src/mem_mcp/api/routes_live.py")
        request = types.SimpleNamespace()
        with self.assertRaises(_HttpError) as caught:
            asyncio.run(active_ns["api_summarize_live_transcription"](
                request, "tr-1"))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(
            caught.exception.detail,
            "A transcript reconstruction is running. Wait for it to finish.",
        )
        self.assertEqual(scheduled, [])

        queued_ns = _gui_route_namespace(make_mem(False))
        gui_functions({"api_summarize_live_transcription",
                       "api_reprocess_live_transcription"}, queued_ns,
                      path="src/mem_mcp/api/routes_live.py")
        response = asyncio.run(queued_ns["api_summarize_live_transcription"](
            request, "tr-1"))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.content["job"], {
            "transcriptionId": "tr-1", "mode": "unconsumed",
            "status": "queued", "phase": "queued", "consumedSegments": 0,
            "changed": False, "error": None, "noteId": None,
            "startedAt": None, "finishedAt": None, "recording": False,
        })
        response = asyncio.run(queued_ns["api_reprocess_live_transcription"](
            request, "tr-1", types.SimpleNamespace(mode="all", force=False)))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.content["job"]["mode"], "all")
        self.assertEqual(response.content["job"]["status"], "queued")
        self.assertEqual(scheduled, [
            ("tr-1", "alice", "unconsumed"), ("tr-1", "alice", "all")])

    def test_reprocess_route_forwards_force_and_answers_200_when_up_to_date(self):
        starts = []
        jobs = {
            False: {"status": "queued", "mode": "all"},
            True: {"status": "up_to_date", "mode": "all", "noteId": "note-1"},
        }

        def start(tid, uid, mode, force=False):
            starts.append((tid, uid, mode, force))
            return dict(jobs[force])

        mem = types.SimpleNamespace(
            RecordingActiveError=ln.RecordingActiveError,
            TranscriptReconstructionPending=ln.TranscriptReconstructionPending,
            LiveNoteTooLong=ln.LiveNoteTooLong,
            LIVE_BACKGROUND_SUMMARIZE=False,
            start_note_job=start,
            transcript_job_active=lambda tid, uid: False,
            schedule_note_pipeline=lambda *a: None,
        )
        namespace = _gui_route_namespace(mem)
        gui_functions({"api_reprocess_live_transcription"}, namespace,
                      path="src/mem_mcp/api/routes_live.py")
        request = types.SimpleNamespace()
        response = asyncio.run(namespace["api_reprocess_live_transcription"](
            request, "tr-1", types.SimpleNamespace(mode="all", force=False)))
        self.assertEqual(response.status_code, 202)
        response = asyncio.run(namespace["api_reprocess_live_transcription"](
            request, "tr-1", types.SimpleNamespace(mode="all", force=True)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content["job"]["status"], "up_to_date")
        self.assertEqual(starts, [
            ("tr-1", "alice", "all", False),
            ("tr-1", "alice", "all", True),
        ])

    def test_raw_segment_edit_delete_refuse_while_transcript_job_active(self):
        mutations = []
        invalidations = []
        scheduled = []
        notified = []

        class Gate:
            recording = True
            def is_recording(self, user_id):
                return self.recording

        gate = Gate()
        state = {"active": True, "background": False, "status": "paused"}
        mem = types.SimpleNamespace(
            LIVE_GATE=gate,
            LIVE_BACKGROUND_SUMMARIZE=False,
            transcript_job_active=lambda tid, uid: state["active"],
            db_update_segment=lambda *a: (
                mutations.append(("update", a)) or {"id": a[1], "text": a[3]}),
            db_delete_segment=lambda *a: (
                mutations.append(("delete", a)) or True),
            db_invalidate_transcript_segments=lambda tid, uid, ids: (
                invalidations.append((tid, uid, list(ids))) or {
                    "dirtySegmentIds": list(ids), "removedBlockIds": [],
                    "transcript": {}}),
            db_get_transcription=lambda tid, uid: {"id": tid, "status": state["status"]},
            schedule_note_pipeline=lambda *a: scheduled.append(a),
            notify_live_segments_stored=lambda *a: _async_record(notified, a),
        )
        ns = _gui_route_namespace(mem)
        gui_functions({"api_update_live_segment", "api_delete_live_segment"}, ns,
                      path="src/mem_mcp/api/routes_live.py")
        request = types.SimpleNamespace()
        body = types.SimpleNamespace(text="new", speaker="Ana")

        for route, args in (
            ("api_update_live_segment", (request, "tr-1", "s1", body)),
            ("api_delete_live_segment", (request, "tr-1", "s1")),
        ):
            with self.subTest(refused=route):
                with self.assertRaises(_HttpError) as caught:
                    asyncio.run(ns[route](*args))
                self.assertEqual(caught.exception.status_code, 409)
                self.assertIn("reconstruction is running",
                              caught.exception.detail)
        self.assertEqual(mutations, [])

        # Paused edit: invalidates even for a speaker-only change and schedules
        # the note pipeline immediately (the reconstruction job chains first).
        state.update(active=False, status="paused")
        gate.recording = False
        result = asyncio.run(ns["api_update_live_segment"](
            request, "tr-1", "s1", types.SimpleNamespace(text="same", speaker="Bo")))
        self.assertEqual(result, {"segment": {"id": "s1", "text": "same"}})
        self.assertEqual(invalidations, [("tr-1", "alice", ["s1"])])
        self.assertEqual(scheduled, [("tr-1", "alice", "unconsumed")])
        self.assertEqual(notified, [])

        # Paused delete: removes the segment, invalidates and schedules note.
        invalidations.clear()
        scheduled.clear()
        result = asyncio.run(ns["api_delete_live_segment"](
            request, "tr-1", "s1"))
        self.assertEqual(result, {"deleted": True})
        self.assertEqual(invalidations, [("tr-1", "alice", ["s1"])])
        self.assertEqual(scheduled, [("tr-1", "alice", "unconsumed")])

        # Recording in background mode: notify the continuous debounce, never
        # schedule the paused note pipeline.
        state.update(status="recording")
        gate.recording = True
        mem.LIVE_BACKGROUND_SUMMARIZE = True
        invalidations.clear()
        scheduled.clear()
        notified.clear()
        asyncio.run(ns["api_update_live_segment"](
            request, "tr-1", "s1", body))
        self.assertEqual(invalidations, [("tr-1", "alice", ["s1"])])
        self.assertEqual(notified, [("tr-1", "alice")])
        self.assertEqual(scheduled, [])

        # Recording with background mode off: dirty markers persist, no work.
        mem.LIVE_BACKGROUND_SUMMARIZE = False
        notified.clear()
        scheduled.clear()
        invalidations.clear()
        asyncio.run(ns["api_delete_live_segment"](request, "tr-1", "s1"))
        self.assertEqual(invalidations, [("tr-1", "alice", ["s1"])])
        self.assertEqual(notified, [])
        self.assertEqual(scheduled, [])

        # No affected block: nothing to schedule or notify.
        mem.db_invalidate_transcript_segments = lambda tid, uid, ids: (
            invalidations.append((tid, uid, list(ids))) or {
                "dirtySegmentIds": [], "removedBlockIds": [], "transcript": {}})
        state.update(status="paused")
        gate.recording = False
        invalidations.clear()
        scheduled.clear()
        notified.clear()
        asyncio.run(ns["api_update_live_segment"](request, "tr-1", "s1", body))
        self.assertEqual(scheduled, [])
        self.assertEqual(notified, [])

    def test_raw_segment_mutation_refuses_note_or_pause_job_conflict(self):
        mutations = []
        mem = types.SimpleNamespace(
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda uid: False),
            LIVE_BACKGROUND_SUMMARIZE=False,
            transcription_mutation_busy=lambda tid, uid: (
                "A note update is running. Wait for it to finish before editing segments."),
            db_update_segment=lambda *a: mutations.append(a) or {},
            db_delete_segment=lambda *a: mutations.append(a) or True,
            db_invalidate_transcript_segments=lambda *a: {"dirtySegmentIds": [],
                                                          "removedBlockIds": []},
            db_get_transcription=lambda tid, uid: {"id": tid, "status": "paused"},
            schedule_note_pipeline=lambda *a: None,
        )
        ns = _gui_route_namespace(mem)
        gui_functions({"api_update_live_segment", "api_delete_live_segment"}, ns,
                      path="src/mem_mcp/api/routes_live.py")
        request = types.SimpleNamespace()
        body = types.SimpleNamespace(text="changed", speaker="Ana")
        for route, args in (
            ("api_update_live_segment", (request, "tr-1", "s1", body)),
            ("api_delete_live_segment", (request, "tr-1", "s1")),
        ):
            with self.subTest(route=route):
                with self.assertRaises(_HttpError) as caught:
                    asyncio.run(ns[route](*args))
                self.assertEqual(caught.exception.status_code, 409)
                self.assertIn("note update is running",
                              caught.exception.detail.lower())
        self.assertEqual(mutations, [])

    def test_correction_apply_offloads_active_check_and_refuses_note_job(self):
        import ast
        source = source_lookup.read("src/mem_mcp/api/routes_live.py")
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "api_apply_corrections")
        route_body = ast.get_source_segment(source, node)
        self.assertIn(
            "await asyncio.to_thread(\n            mem.transcript_jobs_active_for_client",
            route_body)

        applied = []
        async def fake_apply(uid, cid):
            applied.append((uid, cid))
            return {"ok": True}

        mem = types.SimpleNamespace(
            claim_maintenance=lambda uid, reason: True,
            release_maintenance=lambda uid: None,
            transcript_jobs_active_for_client=lambda uid, cid: False,
            live_work_busy_for_client=lambda uid, cid: (
                "A note update is running for this client."),
            db_apply_corrections_to_client=fake_apply,
        )
        ns = _gui_route_namespace(mem)
        gui_functions({"api_apply_corrections"}, ns,
                      path="src/mem_mcp/api/routes_live.py")
        request = types.SimpleNamespace()
        body = types.SimpleNamespace(clientId="c1")
        with self.assertRaises(_HttpError) as caught:
            asyncio.run(ns["api_apply_corrections"](request, body))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(applied, [])

    def test_correction_sweep_isolates_failures_and_only_schedules_dirty_paused(self):
        writes = []
        invalidations = []
        scheduled = []
        notified = []

        def sweep_handler(query, params):
            if "SET s.text" in query:
                writes.append((params["id"], params["text"]))
                return _FakeResult()
            raise AssertionError(f"unexpected query: {query}")

        class Gate:
            recording = False
            def is_recording(self, user_id):
                return self.recording

        gate = Gate()
        statuses = {"tr-1": "paused", "tr-2": "paused", "tr-3": "processing"}

        def invalidate(tid, uid, ids):
            invalidations.append((tid, uid, list(ids)))
            if tid == "tr-1":
                raise RuntimeError("transient graph failure")
            if tid == "tr-3":
                return {"dirtySegmentIds": [], "removedBlockIds": [],
                        "transcript": {}}
            return {"dirtySegmentIds": list(ids), "removedBlockIds": [],
                    "transcript": {}}

        async def fake_notify(tid, uid):
            notified.append((tid, uid))
            return True

        async def noop_update(*a, **k):
            return True

        namespace = _lift_manager_functions(
            ["db_apply_corrections_to_client"],
            _require_driver=lambda: _FakeDriver(sweep_handler),
            _correction_target=lambda uid, cid: {"id": cid, "name": "Client"},
            db_client_correction_rules=lambda uid, cid: [
                {"wrong": "1dp", "right": "OneDP"}],
            _correction_candidates=lambda uid, cid: (
                [
                    {"id": "s1", "text": "the 1dp", "transcriptionId": "tr-1"},
                    {"id": "s2", "text": "again 1dp", "transcriptionId": "tr-2"},
                    {"id": "s3", "text": "still 1dp", "transcriptionId": "tr-3"},
                ],
                [], [],
            ),
            apply_corrections=apply_corrections,
            logger=types.SimpleNamespace(
                info=lambda *a: None, warning=lambda *a: None),
            db_invalidate_transcript_segments=invalidate,
            db_get_transcription=lambda tid, uid: {
                "id": tid, "status": statuses[tid]},
            schedule_note_pipeline=lambda *a: scheduled.append(a),
            notify_live_segments_stored=fake_notify,
            LIVE_GATE=gate,
            LIVE_BACKGROUND_SUMMARIZE=False,
            asyncio=asyncio,
        )
        fake_live_jobs = types.SimpleNamespace(
            LIVE_GATE=gate,
            schedule_note_pipeline=lambda *a: scheduled.append(a),
            notify_live_segments_stored=fake_notify,
        )
        with mock.patch.dict(sys.modules, {"live_jobs": fake_live_jobs}):
            result = asyncio.run(namespace["db_apply_corrections_to_client"](
                "alice", "c1", update_diary=noop_update,
                update_memory=noop_update))
        self.assertEqual(invalidations, [
            ("tr-1", "alice", ["s1"]), ("tr-2", "alice", ["s2"]),
            ("tr-3", "alice", ["s3"])])
        self.assertEqual(scheduled, [("tr-2", "alice", "unconsumed")])
        self.assertEqual(result["transcripts"], {
            "scanned": 3, "invalidated": 2, "scheduled": 1, "errors": 1})
        self.assertEqual(notified, [])

        # Background recording notifies only when invalidation dirtied blocks.
        scheduled.clear()
        notified.clear()
        gate.recording = True
        namespace["LIVE_BACKGROUND_SUMMARIZE"] = True
        with mock.patch.dict(sys.modules, {"live_jobs": fake_live_jobs}):
            asyncio.run(namespace["db_apply_corrections_to_client"](
                "alice", "c1", update_diary=noop_update,
                update_memory=noop_update))
        self.assertEqual(notified, [("tr-2", "alice")])
        self.assertEqual(scheduled, [])

    def test_other_browser_cannot_delete_or_update_an_active_recording(self):
        deleted = []
        state = {"info": {
            "transcriptionId": "tr-1", "owner": "mobile-session"}}

        async def fake_delete(transcription_id, user_id, delete_note=False):
            deleted.append((transcription_id, user_id, delete_note))
            return {"deleted": True}

        async def fake_publish(user_id, event_type, payload):
            pass

        mem = types.SimpleNamespace(
            LIVE_GATE=types.SimpleNamespace(
                is_recording=lambda uid: False,
                live_stream_info=lambda uid: state["info"]),
            note_job_status=lambda tid, uid: {"status": "idle"},
            transcript_job_active=lambda tid, uid: False,
            db_delete_transcription=fake_delete,
            db_get_transcription=lambda tid, uid: {
                "id": tid, "name": "Old", "clientId": "c1"},
            db_update_transcription=lambda *a: True,
            publish_db_event=fake_publish,
        )
        ns = _gui_route_namespace(mem)
        ns["_live_owner_token"] = lambda target: target.session.session_id
        ns["_live_detail"] = lambda tid, uid: {
            "transcription": {"id": tid}}
        gui_functions({
            "api_delete_live_transcription",
            "api_update_live_transcription",
        }, ns, path="src/mem_mcp/api/routes_live.py")
        request = types.SimpleNamespace(
            session=types.SimpleNamespace(session_id="desktop-session"))
        with self.assertRaises(_HttpError) as caught:
            asyncio.run(ns["api_delete_live_transcription"](
                request, "tr-1", delete_note=True))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("another browser", caught.exception.detail.lower())
        self.assertEqual(deleted, [])

        body = types.SimpleNamespace(
            model_dump=lambda exclude_unset=True: {"name": "Renamed"},
            dict=lambda exclude_unset=True: {"name": "Renamed"})
        with self.assertRaises(_HttpError) as caught:
            asyncio.run(ns["api_update_live_transcription"](
                request, "tr-1", body))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("another browser", caught.exception.detail.lower())

        # The owner browser keeps control.
        owner = types.SimpleNamespace(
            session=types.SimpleNamespace(session_id="mobile-session"))
        asyncio.run(ns["api_update_live_transcription"](
            owner, "tr-1", body))
        self.assertEqual(deleted, [])

    def test_detail_and_list_report_control_of_another_browsers_live_stream(self):
        mem = types.SimpleNamespace(
            LIVE_BACKGROUND_SUMMARIZE=False,
            LIVE_GATE=types.SimpleNamespace(
                is_recording=lambda uid: False,
                live_stream_info=lambda uid: {
                    "transcriptionId": "tr-1",
                    "owner": "mobile-session"}),
            repair_stale_recording_status=lambda rows, uid: rows,
            db_list_transcriptions=lambda uid: [
                {"id": "tr-1", "name": "Mine"},
                {"id": "tr-2", "name": "Other"},
            ],
            db_get_transcription=lambda tid, uid: {"id": tid, "name": "Mine"},
            db_get_note_for_transcription=lambda tid, uid: None,
            db_list_segments=lambda tid, uid: [],
            note_job_status=lambda tid, uid: {"status": "idle"},
            db_get_transcript=lambda tid, uid: {},
            transcript_job_status=lambda tid, uid: {"status": "idle"},
        )
        ns = _gui_route_namespace(mem)
        ns["_live_owner_token"] = lambda target: target.session.session_id
        gui_functions({
            "_live_detail",
            "api_list_live_transcriptions",
            "api_get_live_transcription",
        }, ns, path="src/mem_mcp/api/routes_live.py")
        req = types.SimpleNamespace(
            session=types.SimpleNamespace(session_id="desktop-session"))
        listing = asyncio.run(ns["api_list_live_transcriptions"](req))
        rows = {row["id"]: row for row in listing["transcriptions"]}
        self.assertTrue(rows["tr-1"]["liveActive"])
        self.assertTrue(rows["tr-1"]["controlledElsewhere"])
        self.assertFalse(rows["tr-2"]["controlledElsewhere"])
        detail = asyncio.run(
            ns["api_get_live_transcription"](req, "tr-1"))
        self.assertTrue(detail["transcription"]["controlledElsewhere"])
        owner_req = types.SimpleNamespace(
            session=types.SimpleNamespace(session_id="mobile-session"))
        detail = asyncio.run(
            ns["api_get_live_transcription"](owner_req, "tr-1"))
        self.assertTrue(detail["transcription"]["liveActive"])
        self.assertFalse(detail["transcription"]["controlledElsewhere"])

    def test_delete_transcription_refuses_while_transcript_job_active(self):
        deleted = []
        published = []
        state = {"active": True}
        mem = types.SimpleNamespace(
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda uid: False),
            note_job_status=lambda tid, uid: {"status": "idle"},
            transcript_job_active=lambda tid, uid: state["active"],
        )
        async def fake_delete(transcription_id, user_id, delete_note=False):
            deleted.append((transcription_id, user_id, delete_note))
            return {"deleted": True, "noteId": "n1", "noteDeleted": False}
        async def fake_publish(user_id, event_type, payload):
            published.append((user_id, event_type, payload))
        mem.db_delete_transcription = fake_delete
        mem.publish_db_event = fake_publish
        ns = _gui_route_namespace(mem)
        gui_functions({"api_delete_live_transcription"}, ns,
                      path="src/mem_mcp/api/routes_live.py")
        request = types.SimpleNamespace()
        with self.assertRaises(_HttpError) as caught:
            asyncio.run(ns["api_delete_live_transcription"](request, "tr-1"))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("reconstruction is running", caught.exception.detail)
        self.assertEqual(deleted, [])

        state["active"] = False
        result = asyncio.run(ns["api_delete_live_transcription"](
            request, "tr-1", delete_note=True))
        self.assertEqual(result, {"deleted": True, "noteId": "n1",
                                  "noteDeleted": False})
        self.assertEqual(deleted, [("tr-1", "alice", True)])
        self.assertEqual(published, [
            ("alice", "live_transcriptions_changed",
             {"action": "delete", "transcriptionId": "tr-1"})])

        # The graph delete itself clears the in-memory transcript job/continuous
        # state before removing the nodes.
        import ast
        source = self._read("src/mem_mcp/api/live_storage.py")
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "db_delete_transcription")
        body = ast.get_source_segment(source, node)
        for call in ("clear_transcript_job_state(transcription_id)",
                     "clear_continuous_state(transcription_id)"):
            self.assertIn(call, body)
        self.assertLess(
            body.index("clear_transcript_job_state(transcription_id)"),
            body.index("DETACH DELETE t"),
        )

    def test_transcript_commit_publishes_live_transcript_updated_and_job_events(self):
        import ast
        harness = _TranscriptJobHarness([
            {**raw("s1", 0, "meet Tuesday", end=5), "seq": 1},
        ])
        namespace = harness.namespace()

        async def scenario():
            namespace["start_transcript_job"]("tr-1", "alice")
            await namespace["_TRANSCRIPT_JOBS"]["tr-1"]["task"]
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        asyncio.run(scenario())
        self.assertTrue(harness.events)
        self.assertEqual({uid for uid, _t, _p in harness.events}, {"alice"})
        job_events = [payload for _u, event_type, payload in harness.events
                      if event_type == "live_transcript_job"]
        self.assertEqual(
            [payload["status"] for payload in job_events],
            ["queued", "running", "done"],
        )
        for payload in job_events:
            self.assertEqual(
                set(payload),
                {"transcriptionId", "status", "phase", "revision", "error",
                 "startedAt", "finishedAt"},
            )
        updates = [payload for _u, event_type, payload in harness.events
                   if event_type == "live_transcript_updated"]
        self.assertEqual(len(updates), 1)
        update = updates[0]
        self.assertEqual(set(update), {
            "transcriptionId", "transcript", "reconstructedSegmentIds"})
        self.assertEqual(update["transcriptionId"], "tr-1")
        self.assertEqual(update["reconstructedSegmentIds"], ["s1"])
        transcript = update["transcript"]
        self.assertEqual(
            set(transcript), {"text", "revision", "updatedAt", "throughSeq"})
        self.assertEqual(transcript["revision"], 1)
        self.assertEqual(transcript["throughSeq"], 1)
        self.assertEqual(transcript["text"], harness.transcript["text"])
        self.assertEqual(transcript["updatedAt"], harness.transcript["updatedAt"])

        # Publish happens only after the graph commit, never before it.
        source = self._read("src/mem_mcp/api/live_pipeline.py")
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "_refresh_transcript")
        body = ast.get_source_segment(source, node)
        self.assertLess(
            body.index("db_commit_transcript_revision("),
            body.index("live_transcript_updated"),
        )

    def test_transcript_events_are_user_scoped(self):
        from datetime import datetime

        subscribers = []
        published = []

        async def publish(user_id, event_type, payload):
            published.append((user_id, event_type, payload))
            event = {"user_id": user_id, "event_type": event_type,
                     "payload": payload, "timestamp": datetime.now().isoformat()}
            for queue in subscribers:
                await queue.put(event)

        mem = types.SimpleNamespace(
            db_subscribers=subscribers,
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda uid: False),
            logger=types.SimpleNamespace(
                error=lambda *a: None, info=lambda *a: None),
        )
        ns = _gui_route_namespace(mem, json=json)
        ns["_require_user"] = lambda request: request.user
        ns["EventSourceResponse"] = lambda gen: types.SimpleNamespace(gen=gen)
        gui_functions({"sse_events"}, ns,
                      path="src/mem_mcp/api/routes_admin.py")

        class Request:
            def __init__(self, user):
                self.user = user
                self.disconnected = False
            async def is_disconnected(self):
                return self.disconnected

        async def scenario():
            alice_request, bob_request = Request("alice"), Request("bob")
            alice = await ns["sse_events"](alice_request)
            bob = await ns["sse_events"](bob_request)
            # Bob's event is delivered first, so Alice's generator has to skip
            # a foreign event before yielding her own; Bob reads his directly.
            await publish("bob", "live_transcript_job",
                          {"transcriptionId": "tr-bob"})
            await publish("alice", "live_transcript_updated",
                          {"transcriptionId": "tr-1",
                           "transcript": {"text": "x", "revision": 1,
                                          "updatedAt": None, "throughSeq": 1}})
            alice_initial = await alice.gen.__anext__()
            bob_initial = await bob.gen.__anext__()
            self.assertEqual(alice_initial["event"], "live_gate_state")
            self.assertEqual(bob_initial["event"], "live_gate_state")
            alice_event = await alice.gen.__anext__()
            bob_event = await bob.gen.__anext__()
            self.assertEqual(alice_event["event"], "live_transcript_updated")
            self.assertEqual(
                json.loads(alice_event["data"])["transcriptionId"], "tr-1")
            self.assertNotIn("tr-bob", alice_event["data"])
            self.assertEqual(bob_event["event"], "live_transcript_job")
            self.assertEqual(
                json.loads(bob_event["data"])["transcriptionId"], "tr-bob")
            self.assertNotIn("tr-1", bob_event["data"])
            self.assertEqual([(uid, etype) for uid, etype, _p in published],
                             [("bob", "live_transcript_job"),
                              ("alice", "live_transcript_updated")])
            await alice.gen.aclose()
            await bob.gen.aclose()
            self.assertEqual(mem.db_subscribers, [])

        asyncio.run(scenario())

        # Transcript job status and detail are only visible to their owner.
        harness = _TranscriptJobHarness([raw("s1", 0, "hi")])
        namespace = harness.namespace()

        async def seed_job():
            namespace["start_transcript_job"]("tr-1", "alice")
            await namespace["_TRANSCRIPT_JOBS"]["tr-1"]["task"]
            await asyncio.sleep(0)

        asyncio.run(seed_job())
        self.assertTrue(all(uid == "alice"
                            for uid, _t, _p in harness.events))

    def test_correction_sweep_refuses_active_transcript_job_and_invalidates_changed_segments(self):
        import threading

        # Route guard: checked after maintenance is claimed, before apply, and
        # maintenance is released on refusal.
        releases = []
        applied = []
        active = {"value": True}

        async def fake_apply(user_id, client_id):
            applied.append((user_id, client_id))
            return {"clientId": client_id, "ruleCount": 1}

        mem = types.SimpleNamespace(
            claim_maintenance=lambda uid, reason: True,
            release_maintenance=lambda uid: releases.append(uid),
            transcript_jobs_active_for_client=lambda uid, cid: active["value"],
            db_apply_corrections_to_client=fake_apply,
        )
        ns = _gui_route_namespace(mem)
        gui_functions({"api_apply_corrections"}, ns,
                      path="src/mem_mcp/api/routes_live.py")
        request = types.SimpleNamespace()
        body = types.SimpleNamespace(clientId="c1")
        with self.assertRaises(_HttpError) as caught:
            asyncio.run(ns["api_apply_corrections"](request, body))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("reconstruction is running", caught.exception.detail)
        self.assertEqual(applied, [])
        self.assertEqual(releases, ["alice"])

        active["value"] = False
        result = asyncio.run(ns["api_apply_corrections"](request, body))
        self.assertEqual(result, {"clientId": "c1", "ruleCount": 1})
        self.assertEqual(applied, [("alice", "c1")])
        self.assertEqual(releases, ["alice", "alice"])

        import ast
        source = source_lookup.read("src/mem_mcp/api/routes_live.py")
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "api_apply_corrections")
        route_body = ast.get_source_segment(source, node)
        self.assertLess(
            route_body.index("claim_maintenance"),
            route_body.index("transcript_jobs_active_for_client"),
        )
        self.assertLess(
            route_body.index("transcript_jobs_active_for_client"),
            route_body.index("db_apply_corrections_to_client"),
        )
        self.assertIn("finally:", route_body)
        self.assertIn("release_maintenance", route_body)

        # Helper: only an active job belonging to this user and one of this
        # client's transcriptions blocks the sweep.
        def handler(query, params):
            if "Transcription" in query and "clientId" in query:
                return _FakeResult(rows=[{"id": "tr-1"}])
            raise AssertionError(f"unexpected query: {query}")

        driver = _FakeDriver(handler)
        jobs = {}
        helper_ns = _lift_manager_functions(
            ["transcript_jobs_active_for_client"],
            _TRANSCRIPT_JOBS=jobs,
            _JOB_LOCK=threading.Lock(),
            _require_driver=lambda: driver,
        )
        active_for_client = helper_ns["transcript_jobs_active_for_client"]
        self.assertFalse(active_for_client("alice", "c1"))
        jobs["tr-1"] = {"transcriptionId": "tr-1", "userId": "alice",
                        "status": "queued"}
        self.assertTrue(active_for_client("alice", "c1"))
        self.assertFalse(active_for_client("bob", "c1"))
        jobs["tr-1"]["status"] = "done"
        self.assertFalse(active_for_client("alice", "c1"))

        # Sweep: changed segments invalidate their transcription blocks and
        # trigger reconstruction/note work according to recording state.
        writes = []
        invalidations = []
        scheduled = []
        notified = []

        def sweep_handler(query, params):
            if "SET s.text" in query:
                writes.append((params["id"], params["text"]))
                return _FakeResult()
            raise AssertionError(f"unexpected query: {query}")

        class Gate:
            recording = False
            def is_recording(self, user_id):
                return self.recording

        gate = Gate()

        async def fake_notify(tid, uid):
            notified.append((tid, uid))
            return True

        sweep_ns = _lift_manager_functions(
            ["db_apply_corrections_to_client"],
            _require_driver=lambda: _FakeDriver(sweep_handler),
            _correction_target=lambda uid, cid: {"id": cid, "name": "Client"},
            db_client_correction_rules=lambda uid, cid: [
                {"wrong": "1dp", "right": "OneDP"}],
            _correction_candidates=lambda uid, cid: (
                [
                    {"id": "s1", "text": "the 1dp team",
                     "transcriptionId": "tr-1"},
                    {"id": "s2", "text": "nothing here",
                     "transcriptionId": "tr-1"},
                    {"id": "s3", "text": "1dp again",
                     "transcriptionId": "tr-2"},
                ],
                [],
                [],
            ),
            apply_corrections=apply_corrections,
            logger=types.SimpleNamespace(
                info=lambda *a: None, warning=lambda *a: None),
            db_invalidate_transcript_segments=lambda tid, uid, ids: (
                invalidations.append((tid, uid, list(ids))) or {
                    "dirtySegmentIds": list(ids), "removedBlockIds": [],
                    "transcript": {}}),
            db_get_transcription=lambda tid, uid: {
                "id": tid, "status": "paused"},
            schedule_note_pipeline=lambda *a: scheduled.append(a),
            notify_live_segments_stored=fake_notify,
            LIVE_GATE=gate,
            LIVE_BACKGROUND_SUMMARIZE=False,
            asyncio=asyncio,
        )
        apply_fn = sweep_ns["db_apply_corrections_to_client"]
        fake_live_jobs = types.SimpleNamespace(
            LIVE_GATE=gate,
            schedule_note_pipeline=lambda *a: scheduled.append(a),
            notify_live_segments_stored=fake_notify,
        )

        async def noop_update(*a, **k):
            return True

        with mock.patch.dict(sys.modules, {"live_jobs": fake_live_jobs}):
            result = asyncio.run(apply_fn("alice", "c1",
                                          update_diary=noop_update,
                                          update_memory=noop_update))
        self.assertEqual(writes, [("s1", "the OneDP team"),
                                  ("s3", "OneDP again")])
        self.assertEqual(invalidations, [
            ("tr-1", "alice", ["s1"]), ("tr-2", "alice", ["s3"])])
        self.assertEqual(scheduled, [
            ("tr-1", "alice", "unconsumed"), ("tr-2", "alice", "unconsumed")])
        self.assertEqual(notified, [])
        self.assertEqual(result["segments"]["changed"], 2)
        self.assertEqual(set(result), {
            "clientId", "clientName", "ruleCount",
            "segments", "entries", "facts", "transcripts"})
        self.assertEqual(result["transcripts"], {
            "scanned": 2, "invalidated": 2, "scheduled": 2, "errors": 0})

        # Recording in background mode notifies the continuous debounce rather
        # than running the paused note pipeline.
        writes.clear()
        invalidations.clear()
        scheduled.clear()
        notified.clear()
        gate.recording = True
        sweep_ns["LIVE_BACKGROUND_SUMMARIZE"] = True
        with mock.patch.dict(sys.modules, {"live_jobs": fake_live_jobs}):
            asyncio.run(apply_fn("alice", "c1", update_diary=noop_update,
                                 update_memory=noop_update))
        self.assertEqual(invalidations, [
            ("tr-1", "alice", ["s1"]), ("tr-2", "alice", ["s3"])])
        self.assertEqual(notified, [("tr-1", "alice"), ("tr-2", "alice")])
        self.assertEqual(scheduled, [])

        # Recording with background mode off leaves dirty markers for pause.
        notified.clear()
        invalidations.clear()
        sweep_ns["LIVE_BACKGROUND_SUMMARIZE"] = False
        with mock.patch.dict(sys.modules, {"live_jobs": fake_live_jobs}):
            asyncio.run(apply_fn("alice", "c1", update_diary=noop_update,
                                 update_memory=noop_update))
        self.assertEqual(invalidations, [
            ("tr-1", "alice", ["s1"]), ("tr-2", "alice", ["s3"])])
        self.assertEqual(notified, [])
        self.assertEqual(scheduled, [])


async def _async_record(target, item):
    target.append(item)
    return True


class MemoryReexportTests(unittest.TestCase):
    """The GUI reaches the pause pipeline through ``domain/memory.py``.

    ``memory.py`` is the facade ``gui.py`` imports as ``mem``. A symbol used
    as ``mem.schedule_pause_pipeline(...)`` that the facade forgets to import
    raises AttributeError only at the pause/stop socket teardown, where the
    warning is easy to miss and the automatic note path silently stops working.
    This is a source/AST pin so the dependency-light suite needs no DB driver.
    """

    ROOT = Path(__file__).resolve().parent.parent

    def _read(self, relative):
        return (self.ROOT / relative).read_text(encoding="utf-8")

    def test_pause_pipeline_entry_points_are_reexported_through_memory(self):
        import ast

        live_manager = ast.parse(
            self._read("src/mem_mcp/api/live_manager.py"))
        manager_functions = {
            node.name for node in live_manager.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        manager_functions |= {
            alias.asname or alias.name
            for node in live_manager.body
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        memory = ast.parse(self._read("src/mem_mcp/domain/memory.py"))
        from_live_manager = set()
        for node in memory.body:
            if isinstance(node, ast.ImportFrom) \
                    and node.module == "live_manager":
                for alias in node.names:
                    from_live_manager.add(alias.asname or alias.name)

        gui = ast.parse(source_lookup.read("src/mem_mcp/api/routes_live.py"))
        gui_uses = {
            node.attr for node in ast.walk(gui)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "mem"
            and node.attr in ("schedule_pause_pipeline",
                              "schedule_note_pipeline")
        }
        self.assertIn("schedule_pause_pipeline", gui_uses,
                      msg="gui live_stream must schedule the pause pipeline")
        for name in ("schedule_pause_pipeline", "schedule_note_pipeline"):
            self.assertIn(name, manager_functions)
            self.assertIn(
                name, from_live_manager,
                msg=f"domain/memory.py does not re-export {name} from "
                    f"live_manager; mem.{name} raises AttributeError",
            )
        self.assertEqual(sorted(gui_uses - from_live_manager), [])

    def test_transcript_route_helpers_are_reexported_through_memory(self):
        import ast

        memory = ast.parse(self._read("src/mem_mcp/domain/memory.py"))
        from_live_manager = set()
        for node in memory.body:
            if isinstance(node, ast.ImportFrom) \
                    and node.module == "live_manager":
                for alias in node.names:
                    from_live_manager.add(alias.asname or alias.name)
        for name in ("db_get_transcript", "transcript_job_status",
                     "transcript_job_active",
                     "db_invalidate_transcript_segments",
                     "transcript_jobs_active_for_client"):
            self.assertIn(name, from_live_manager,
                          msg=f"domain/memory.py does not re-export {name}")


class PausePipelineTests(unittest.TestCase):
    """Server-side pause pipeline: reconstruct first, then note from blocks."""

    def _schedule_and_await(self, namespace, tid="tr-1"):
        namespace["schedule_pause_pipeline"](tid, "alice")
        task = namespace["_PAUSE_PIPELINES"][tid]["task"]
        return task

    def test_pause_reconstructs_then_runs_incremental_note_in_order(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "meet Tuesday")], background=False)
        namespace = harness.namespace()

        async def scenario():
            task = self._schedule_and_await(namespace)
            await task
            self.assertNotIn("tr-1", namespace["_PAUSE_PIPELINES"])
            self.assertEqual(len(harness.commits), 1)
            self.assertEqual(len(harness.note_starts), 1)
            start = harness.note_starts[0]
            self.assertEqual(
                (start["transcription_id"], start["user_id"], start["mode"]),
                ("tr-1", "alice", "unconsumed"),
            )
            self.assertEqual(
                start["commits"], 1,
                msg="the transcript job must commit before the note starts")
            self.assertEqual(start["dirty"], 0)
            self.assertEqual(
                [item["text"] for item in start["blocks"]],
                ["Corrected segment 1."],
            )

            # Second pause with nothing new: no reconstruction and no note job.
            second = self._schedule_and_await(namespace)
            await second
            self.assertEqual(len(harness.note_starts), 1)
            self.assertEqual(len(harness.llm_calls), 1)

        asyncio.run(scenario())

    def test_failed_reconstruction_skips_note_stage(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "broken")], background=False,
            llm_reply=lambda call, _h: "not json",
        )
        namespace = harness.namespace()

        async def scenario():
            task = self._schedule_and_await(namespace)
            await task

        asyncio.run(scenario())
        self.assertEqual(harness.commits, [])
        self.assertEqual(harness.note_starts, [])
        job = namespace["_TRANSCRIPT_JOBS"]["tr-1"]
        self.assertEqual(job["status"], "error")
        self.assertTrue(
            any("pause pipeline" in message or "skipped note" in message
                for message in harness.warnings),
            msg=f"expected a warning explaining the skipped note: {harness.logs}",
        )

    def test_pause_pipeline_runs_reconstruction_when_background_flag_off(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "new speech")], background=False)
        namespace = harness.namespace()
        harness.gate.begin_recording("alice")
        self.assertEqual(harness.llm_calls, [],
                         msg="no LLM work may run while the socket is open")
        self.assertEqual(harness.commits, [])
        harness.gate.end_recording("alice")

        async def scenario():
            task = self._schedule_and_await(namespace)
            await task

        asyncio.run(scenario())
        self.assertEqual(len(harness.llm_calls), 1)
        self.assertEqual(len(harness.commits), 1)
        self.assertEqual(len(harness.note_starts), 1)
        start = harness.note_starts[0]
        self.assertEqual(start["commits"], 1)
        self.assertEqual(start["blocks"][0]["text"], "Corrected segment 1.")
        self.assertEqual(
            harness.llm_calls[0]["history"][0]["content"],
            lt.RECONSTRUCT_SYSTEM_PROMPT,
        )

    def test_pause_pipeline_refuses_llm_work_while_recording_open_with_background_off(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "new speech")], background=False)
        namespace = harness.namespace()
        harness.gate.begin_recording("alice")

        async def scenario():
            try:
                task = self._schedule_and_await(namespace)
                await asyncio.wait_for(task, timeout=2)
            finally:
                harness.gate.end_recording("alice")
            self.assertEqual(namespace["_PAUSE_PIPELINES"], {})

        asyncio.run(scenario())
        self.assertEqual(harness.llm_calls, [],
                         msg="default audio-first mode must not start an LLM "
                             "call while the recording socket is open")
        self.assertEqual(harness.commits, [])
        self.assertEqual(harness.note_starts, [])
        self.assertEqual(
            [item["id"] for item in harness.list_reconstructable(
                "tr-1", "alice")],
            ["s1"],
            msg="the refused segment must stay dirty for the next pause",
        )
        self.assertTrue(
            any("pause pipeline" in message
                for message in harness.warnings),
            msg=f"expected a warning for the audio-first refusal: {harness.logs}",
        )

    def test_cancelling_pause_pipeline_does_not_cancel_in_flight_transcript_job(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "hello")], background=False)
        started = asyncio.Event()
        release = asyncio.Event()

        async def reply(call, state):
            started.set()
            await release.wait()
            return reconstruct_reply(call["prompt"])

        harness.llm_reply = reply
        namespace = harness.namespace()

        async def scenario():
            pipeline = self._schedule_and_await(namespace)
            await started.wait()
            child = namespace["_TRANSCRIPT_JOBS"]["tr-1"]["task"]
            pipeline.cancel()
            try:
                await pipeline
            except asyncio.CancelledError:
                pass
            release.set()
            await asyncio.wait_for(child, timeout=2)
            await asyncio.sleep(0)
            return child

        child = asyncio.run(scenario())
        self.assertEqual(namespace["_TRANSCRIPT_JOBS"]["tr-1"]["status"],
                         "done",
                         msg="cancelling the pipeline must not cancel the "
                             "in-flight reconstruction job")
        self.assertFalse(child.cancelled())
        self.assertEqual(len(harness.commits), 1)
        self.assertEqual(harness.note_starts, [],
                         msg="a cancelled pipeline must not run the note stage")

    def test_repeated_pause_requests_coalesce_and_noop_when_no_new_speech(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "hello")], background=False)
        started = asyncio.Event()
        release = asyncio.Event()

        async def reply(call, state):
            started.set()
            await release.wait()
            return reconstruct_reply(call["prompt"])

        harness.llm_reply = reply
        namespace = harness.namespace()

        async def scenario():
            task = self._schedule_and_await(namespace)
            await started.wait()
            namespace["schedule_pause_pipeline"]("tr-1", "alice")
            namespace["schedule_pause_pipeline"]("tr-1", "alice")
            self.assertIs(
                namespace["_PAUSE_PIPELINES"]["tr-1"]["task"], task,
                msg="duplicate schedules must share the active pipeline",
            )
            release.set()
            await task
            self.assertEqual(
                len(harness.note_starts), 1,
                msg="coalesced pause requests must not run concurrent notes")
            self.assertEqual(harness.note_starts[0]["commits"], 1)
            self.assertEqual(namespace["_PAUSE_PIPELINES"], {})

            # A later pause with no unnoted blocks is a complete no-op.
            second = self._schedule_and_await(namespace)
            await second
            self.assertEqual(len(harness.note_starts), 1)
            self.assertEqual(len(harness.llm_calls), 1)

        asyncio.run(scenario())

    def test_default_mode_resume_cancels_reconstruction_and_aborts_note_stage(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "hello")], background=False)

        async def reply(call, state):
            state.gate.begin_recording("alice")
            await asyncio.sleep(0.05)
            return reconstruct_reply(call["prompt"])

        harness.llm_reply = reply
        namespace = harness.namespace()

        async def scenario():
            try:
                task = self._schedule_and_await(namespace)
                await asyncio.wait_for(task, timeout=2)
            finally:
                harness.gate.end_recording("alice")

        asyncio.run(scenario())
        self.assertEqual(harness.commits, [])
        self.assertEqual(harness.note_starts, [])
        job = namespace["_TRANSCRIPT_JOBS"]["tr-1"]
        self.assertEqual(job["status"], "deferred")
        self.assertEqual(
            [item["id"] for item in harness.list_reconstructable(
                "tr-1", "alice")],
            ["s1"],
            msg="a cancelled window must leave its raw segment dirty",
        )

    def test_background_mode_allows_pause_note_job_to_continue_after_resume(self):
        settled = {
            **block("b1", 1, 0, "settled speech.", source_ids=["s1"]),
            "modifiedRevision": 1, "notedRevision": 0,
        }
        harness = _TranscriptJobHarness(
            [],
            transcript=transcript_snapshot(
                [settled], revision=1, throughSeq=1,
                text="[00:00] Ana: settled speech."),
            background=True,
        )
        namespace = harness.namespace()
        note_started = asyncio.Event()
        release = asyncio.Event()
        saw_recording = []
        cancelled = []

        def start_note(tid, uid, mode="unconsumed"):
            harness.note_starts.append({
                "transcription_id": tid, "user_id": uid, "mode": mode})

            async def body():
                current = asyncio.current_task()
                harness.gate.register_llm_cancel(uid, current.cancel)
                try:
                    note_started.set()
                    await release.wait()
                    saw_recording.append(harness.gate.is_recording(uid))
                except asyncio.CancelledError:
                    cancelled.append(True)
                    raise
                finally:
                    harness.gate.clear_llm_cancel(uid)

            note_job = {
                "transcriptionId": tid, "userId": uid,
                "status": "running", "phase": "summarising",
                "mode": mode, "task": None,
            }
            namespace["_NOTE_JOBS"][tid] = note_job
            note_job["task"] = asyncio.create_task(body())
            return {"transcriptionId": tid, "status": "queued"}

        namespace["start_note_job"] = start_note

        async def scenario():
            try:
                task = self._schedule_and_await(namespace)
                await note_started.wait()
                harness.gate.begin_recording("alice")
                release.set()
                await asyncio.wait_for(task, timeout=2)
            finally:
                harness.gate.end_recording("alice")

        asyncio.run(scenario())
        self.assertEqual(cancelled, [])
        self.assertEqual(saw_recording, [True],
                         msg="a note job already running may finish in "
                             "background mode after resume")
        self.assertEqual(len(harness.note_starts), 1)

    def test_manual_note_job_refuses_while_recording(self):
        for background in (False, True):
            with self.subTest(background=background):
                harness = _NoteJobHarness(
                    [{**block("b1", 1, 0, "Speech.", source_ids=["s1"]),
                      "modifiedRevision": 2, "notedRevision": 0}],
                    background=background,
                )
                namespace = harness.namespace()
                harness.gate.begin_recording("alice")
                with self.assertRaisesRegex(
                        ln.RecordingActiveError,
                        "Note updates run when the recording is paused."):
                    namespace["start_note_job"]("tr-1", "alice", "unconsumed")
                self.assertEqual(namespace["_NOTE_JOBS"], {})

    def test_start_note_job_refuses_pending_transcript_reconstruction(self):
        harness = _NoteJobHarness(
            [{**block("b1", 1, 0, "Speech.", source_ids=["s1"]),
              "modifiedRevision": 2, "notedRevision": 0}],
            segments=[raw("s1", 0, "still dirty")],
        )
        namespace = harness.namespace()
        with self.assertRaises(ln.TranscriptReconstructionPending):
            namespace["start_note_job"]("tr-1", "alice", "unconsumed")
        self.assertEqual(namespace["_NOTE_JOBS"], {})

    def test_schedule_note_pipeline_passes_rebuild_mode_through(self):
        settled = {
            **block("b1", 1, 0, "Settled speech.", source_ids=["s1"]),
            "modifiedRevision": 1, "notedRevision": 1,
        }
        harness = _TranscriptJobHarness(
            [],
            transcript=transcript_snapshot(
                [settled], revision=1, throughSeq=1,
                text="[00:00] Ana: Settled speech."),
            background=False,
        )
        namespace = harness.namespace()

        async def scenario():
            namespace["schedule_note_pipeline"]("tr-1", "alice", "all")
            task = namespace["_PAUSE_PIPELINES"]["tr-1"]["task"]
            await task

        asyncio.run(scenario())
        self.assertEqual(len(harness.note_starts), 1)
        self.assertEqual(harness.note_starts[0]["mode"], "all")
        self.assertEqual(len(harness.note_starts[0]["blocks"]), 1)

    def test_schedule_pause_pipeline_without_a_loop_is_a_noop(self):
        namespace = _TranscriptJobHarness([]).namespace()
        self.assertIsNone(
            namespace["schedule_pause_pipeline"]("tr-1", "alice"))

    def test_pause_pipeline_chains_after_an_active_transcript_job(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "hello")], background=False)
        started = asyncio.Event()
        release = asyncio.Event()

        async def reply(call, state):
            started.set()
            await release.wait()
            return reconstruct_reply(call["prompt"])

        harness.llm_reply = reply
        namespace = harness.namespace()

        async def scenario():
            namespace["start_transcript_job"]("tr-1", "alice")
            active_job = namespace["_TRANSCRIPT_JOBS"]["tr-1"]
            active_task = active_job["task"]
            await started.wait()
            namespace["schedule_pause_pipeline"]("tr-1", "alice")
            pipeline_task = namespace["_PAUSE_PIPELINES"]["tr-1"]["task"]
            release.set()
            await active_task
            await pipeline_task
            return active_job

        job = asyncio.run(scenario())
        self.assertEqual(job["status"], "done")
        self.assertEqual(len(harness.commits), 1)
        self.assertEqual(len(harness.note_starts), 1)
        self.assertEqual(harness.note_starts[0]["commits"], 1)
        self.assertEqual(harness.note_starts[0]["dirty"], 0)

    def test_pause_pipeline_clears_continuous_dirty_before_starting_job(self):
        harness = _TranscriptJobHarness(
            [raw("s1", 0, "new speech")], background=True)
        namespace = harness.namespace()
        namespace["_CONTINUOUS"]["tr-1"] = {
            "userId": "alice", "dirty": True, "timer": None,
        }

        async def scenario():
            await self._schedule_and_await(namespace)

        asyncio.run(scenario())
        self.assertEqual(len(harness.commits), 1)
        self.assertEqual(len(harness.note_starts), 1)
        self.assertFalse(namespace["_CONTINUOUS"]["tr-1"]["dirty"])
        self.assertFalse(any("continuous transcript job skipped" in message
                             for message in harness.warnings),
                         msg=harness.logs)
        self.assertFalse(any("There is no speech to reconstruct" in message
                             for _level, message in harness.logs),
                         msg=harness.logs)


class _NoteJobHarness:
    """In-memory note-job graph, LLM and events for lifted manager bodies."""

    def __init__(self, blocks, *, segments=None, note=None, references=None,
                 background=False, transcription_status="paused",
                 llm_reply=None, fail_note_write=False, language=""):
        self.language = language
        self.note_template = "general"
        self.template_tool_calls = 0
        self.simulate_template_selection = None
        self.simulate_tool_progress = False
        self.blocks = copy.deepcopy(blocks)
        self.segments = copy.deepcopy(segments or [])
        self.note = copy.deepcopy(note) if note is not None else None
        self.references = copy.deepcopy(references or [])
        self.background = background
        self.transcription_status = transcription_status
        self.llm_reply = llm_reply
        self.fail_note_write = fail_note_write
        self.gate = ln.LivePriorityGate(background_summarize=background)
        self.events = []
        self.prompts = []
        self.llm_calls = []
        self.warnings = []
        self.errors = []
        self.logs = []
        self.mark_calls = []
        self.mark_block_calls = []
        self.release_calls = []
        self.cleared_history = []
        self.reformats = []
        self.order = []
        self.consumed = set()
        self.job_events = []
        self.list_block_calls = []
        self.candidate_calls = []
        self.note_changes = []
        self.clear_changes_calls = []
        self.tick = 0
        self.transcription_exists = True
        self.NoteJobDeferred = type("NoteJobDeferred", (RuntimeError,), {})

    @property
    def calls(self):
        """The recorded live-LLM calls, under the name the plan's tests use."""
        return self.llm_calls

    def now(self):
        self.tick += 1
        return f"2026-12-18T12:00:{self.tick:02d}+00:00"

    def _log(self, level, *args):
        if len(args) > 1:
            try:
                message = str(args[0]) % args[1:]
            except Exception:  # noqa: BLE001
                message = " ".join(str(arg) for arg in args)
        else:
            message = str(args[0]) if args else ""
        self.logs.append((level, message))
        if level == "error":
            self.errors.append(message)
        elif level == "warning":
            self.warnings.append(message)

    def logger(self):
        return types.SimpleNamespace(
            debug=lambda *a, **k: self._log("debug", *a),
            info=lambda *a, **k: self._log("info", *a),
            warning=lambda *a, **k: self._log("warning", *a),
            error=lambda *a, **k: self._log("error", *a),
        )

    def get_transcription(self, transcription_id, user_id):
        if not self.transcription_exists:
            return None
        return {
            "id": transcription_id,
            "userId": user_id,
            "status": self.transcription_status,
            "clientId": None,
            "clientName": "Client",
            "contextId": None,
            "contextName": "Project",
            "noteId": self.note["id"] if self.note else None,
            "language": self.language,
            "noteTemplate": self.note_template,
        }

    def get_note(self, transcription_id, user_id):
        return copy.deepcopy(self.note) if self.note else None

    def get_references(self, note_id, user_id):
        return copy.deepcopy(self.references)

    def get_note_changes(self, transcription_id, user_id):
        return copy.deepcopy(self.note_changes)

    def clear_note_changes(self, transcription_id, user_id):
        self.clear_changes_calls.append((transcription_id, user_id))
        self.note_changes = []
        return 1

    def list_reconstructable(self, transcription_id, user_id):
        return copy.deepcopy([
            item for item in self.segments
            if not int(item.get("reconstructedRevision") or 0)
            and str(item.get("text") or "").strip()
        ])

    def list_blocks(self, transcription_id, user_id, only_unnoted=False):
        self.list_block_calls.append(
            (transcription_id, user_id, bool(only_unnoted)))
        items = copy.deepcopy(self.blocks)
        if not only_unnoted:
            return items
        return [
            item for item in items
            if int(item.get("notedRevision") or 0)
            != int(item.get("modifiedRevision") or 0)
        ]

    def fact_candidates(self, transcription_id, user_id, limit=None,
                        segments=None, referenced_ids=()):
        self.candidate_calls.append(list(segments or []))
        return []

    def mark_segments_consumed(self, transcription_id, segment_ids, note_id,
                               user_id):
        ids = [str(sid) for sid in (segment_ids or [])]
        self.mark_calls.append((transcription_id, ids, note_id))
        self.events.append(("consumed", transcription_id, list(ids), note_id))
        self.consumed.update(ids)
        return len(ids)

    def mark_blocks_noted(self, transcription_id, user_id, block_revisions):
        requested = {
            str(key): int(value or 0)
            for key, value in (block_revisions or {}).items()
        }
        self.mark_block_calls.append(requested)
        self.events.append(("blocks_noted", transcription_id, dict(requested)))
        changed = 0
        for item in self.blocks:
            block_id = str(item.get("id") or "")
            if block_id not in requested:
                continue
            revision = requested[block_id]
            if int(item.get("modifiedRevision") or 0) != revision:
                continue
            current = int(item.get("notedRevision") or 0)
            if current < revision:
                item["notedRevision"] = revision
                changed += 1
        return changed

    def release_note_segments(self, note_id, user_id):
        self.release_calls.append((note_id, user_id))
        self.events.append(("release", note_id, user_id))
        cleared = len(self.consumed)
        self.consumed.clear()
        for item in self.blocks:
            item["notedRevision"] = 0
        return cleared

    def set_note_template(self, transcription_id, user_id, template_id):
        self.note_template = template_id
        return True

    def set_note_references(self, note_id, fact_ids, user_id):
        self.events.append(("refs", note_id, list(fact_ids)))
        self.references = [{"id": fid, "name": ""} for fid in fact_ids]
        return len(fact_ids)

    def set_note_transcription(self, note_id, transcription_id, user_id):
        self.events.append(("note_transcription", note_id, transcription_id))
        return True

    async def publish(self, user_id, event_type, payload):
        self.events.append(("publish", event_type, copy.deepcopy(payload)))

    def fake_fact_manager(self):
        harness = self

        async def update_memory(note_id, title, text, category, user_id,
                                metadata=None, **kwargs):
            harness.events.append((
                "update", note_id, title, text, copy.deepcopy(metadata)))
            if harness.fail_note_write:
                raise RuntimeError("note write failed")
            harness.note = {"id": note_id, "name": title, "text": text}
            return True

        async def add_memory(text, category, user_id, metadata=None, name=None,
                             client_id=None, context_id=None, **kwargs):
            harness.events.append((
                "add", name, text, copy.deepcopy(metadata)))
            if harness.fail_note_write:
                raise RuntimeError("note write failed")
            harness.note = {"id": "note-new", "name": name, "text": text}
            return "note-new"

        module = types.ModuleType("fact_manager")
        module.db_update_memory = update_memory
        module.db_add_memory = add_memory
        return module

    async def call_live_llm(self, job, prompt, system, num_predict, parse=None,
                            tools=None, run_tool=None, refresh_prompt=None,
                            history_seed=None, label="", subject="note",
                            response_format=None, model=None, base_url=None,
                            on_tool=None):
        index = len(self.llm_calls) + 1
        self.order.append(("llm", index))
        self.prompts.append(prompt)
        self.llm_calls.append({
            "prompt": prompt, "system": system, "num_predict": num_predict,
            "label": label, "subject": subject, "tools": tools,
            "model": model, "base_url": base_url,
            "history_seed": copy.deepcopy(history_seed),
            "response_format": copy.deepcopy(response_format),
            "on_tool": on_tool,
        })
        # Simulate a model that selects a template via tool before answering.
        # Runs whenever the call offers the tool and a selection is requested:
        # the pre-loop pass and the window calls are both exercised this way.
        if (self.simulate_template_selection and run_tool and tools):
            names = [((t or {}).get("function") or {}).get("name") for t in tools]
            if "load_note_template" in names:
                self.template_tool_calls += 1
                await run_tool("load_note_template", {"templateId": self.simulate_template_selection})
        # Simulate a tool round in the first note window so a test can watch
        # the progress land on the job and be cleared by the next window.
        if on_tool and self.simulate_tool_progress and subject == "note":
            self.simulate_tool_progress = False
            on_tool("lookup_fact", {"q": "x"}, "ok")
        if callable(self.llm_reply):
            reply = self.llm_reply(index, prompt, self)
        else:
            reply = self.llm_reply
        if reply is None:
            reply = json.dumps({
                "title": "Kickoff",
                "text": "## Points\n\nReconstructed meeting point.",
                "referencedFactIds": [],
            })
        if isinstance(reply, BaseException):
            raise reply
        if parse is not None:
            return parse(reply)
        return reply

    def namespace(self):
        import threading

        names = (
            "start_note_job",
            "_job_public",
            "_prune_jobs",
            "_set_job",
            "_note_tool_call",
            "_clear_tool_progress",
            "_run_note_job",
            "_refresh_note",
            "_commit_note_window",
            "_note_update_payload",
            "_preflight_prompt",
            "_still_current",
            "_user_lock",
            "_dirty_reconstructable_segments",
        )
        namespace = _lift_manager_functions(
            names,
            asyncio=asyncio,
            json=json,
            TOOL_ARGS_CHARS=80,
            copy=copy,
            threading=threading,
            LIVE_GATE=self.gate,
            LIVE_BACKGROUND_SUMMARIZE=self.background,
            LARGE_MODEL="test-model",
            LARGE_LLM_URL="http://ollama:11434",
            LIVE_SYSTEM_PROMPT=ln.LIVE_SYSTEM_PROMPT,
            GENERAL_NOTE_SYSTEM_PROMPT=ln.GENERAL_NOTE_SYSTEM_PROMPT,
            note_system_prompt=ln.note_system_prompt,
            LIVE_NOTE_MAX_CHARS=ln.LIVE_NOTE_MAX_CHARS,
            LIVE_TOOLS=ln.LIVE_TOOLS,
            DEFAULT_NOTE_TEMPLATE=ln.DEFAULT_NOTE_TEMPLATE,
            note_tools=ln.note_tools,
            load_note_template=ln.load_note_template,
            note_template_instructions=ln.template_instructions,
            NOTE_CATEGORY="Notes",
            LiveNoteError=ln.LiveNoteError,
            LiveNoteTooLong=ln.LiveNoteTooLong,
            RecordingActiveError=ln.RecordingActiveError,
            TranscriptReconstructionPending=
                ln.TranscriptReconstructionPending,
            NoteJobDeferred=self.NoteJobDeferred,
            build_live_prompt=ln.build_live_prompt,
            live_output_budget=ln.live_output_budget,
            live_history_chars=ln.live_history_chars,
            parse_note_json=ln.parse_note_json,
            note_structure_problem=ln.note_structure_problem,
            note_reference_fallback=ln.note_reference_fallback,
            assistant_note_turn=ln.assistant_note_turn,
            replace_note_block=ln.replace_note_block,
            append_note_block=ln.append_note_block,
            strip_block_markers=ln.strip_block_markers,
            note_blocks=ln.note_blocks,
            blocks_to_note_segments=lt.blocks_to_note_segments,
            segment_windows=ln.segment_windows,
            rebuild_window_chars=ln.rebuild_window_chars,
            note_predict_cap=ln.note_predict_cap,
            build_note_response_format=ln.build_note_response_format,
            logger=self.logger(),
            publish_db_event=self.publish,
            db_get_transcription=self.get_transcription,
            db_get_note_for_transcription=self.get_note,
            db_get_note_references=self.get_references,
            db_get_transcript_note_changes=self.get_note_changes,
            db_clear_transcript_note_changes=self.clear_note_changes,
            db_set_note_transcription=self.set_note_transcription,
            db_set_note_references=self.set_note_references,
            db_set_transcription_note_template=self.set_note_template,
            db_mark_segments_consumed=self.mark_segments_consumed,
            db_mark_transcript_blocks_noted=self.mark_blocks_noted,
            db_list_reconstructable_segments=self.list_reconstructable,
            db_list_transcript_blocks=self.list_blocks,
            db_note_fact_candidates=self.fact_candidates,
            db_get_fact_body=lambda fact_id, user_id: None,
            release_note_segments=self.release_note_segments,
            _call_live_llm=self.call_live_llm,
            _announce=lambda job: None,
            _safe_transcription_status=lambda *args: None,
            _schedule_continuous_if_dirty=lambda *args: None,
            _history_messages_for_job=lambda *args, **kwargs: [],
            _remember_note_history=lambda *args, **kwargs: None,
            clear_note_history=self.clear_note_history,
            _reformat_note=self.reformat_note,
            _compact_note=self._unexpected_compact,
            _now=self.now,
            _JOB_LOCK=threading.Lock(),
            _NOTE_JOBS={},
            _NOTE_USER_LOCKS={},
            _NOTE_LOCKS_GUARD=threading.Lock(),
            _TERMINAL_JOB_STATUSES=("done", "error", "deferred"),
        )
        # `_announce` resolves its name in this same globals dict at call time,
        # so wiring it after the lift records exactly the payload the shipping
        # `_announce` would publish.
        namespace["_announce"] = (
            lambda job: self.job_events.append(namespace["_job_public"](job)))
        return namespace

    REFORMAT_MARKER = "REFORMATTED-BY-FAKE"

    async def reformat_note(self, job, note, allowed_ids):
        self.reformats.append(copy.deepcopy(note))
        return {**note, "text": "## Points\n\n" + self.REFORMAT_MARKER}

    def clear_note_history(self, transcription_id):
        self.cleared_history.append(transcription_id)
        self.order.append(("clear", transcription_id))

    async def _unexpected_compact(self, *args, **kwargs):
        return args[1]

    def run_job(self, namespace, mode="unconsumed", force=False,
                tid="tr-1", uid="alice"):
        """Start a note job and await its task, returning `start_note_job`'s result.

        An up-to-date rebuild returns before a job exists, so the internal
        record is only awaited when there is one; callers that need it read
        ``namespace["_NOTE_JOBS"][tid]``.
        """
        import sys

        harness = self

        async def scenario():
            public = namespace["start_note_job"](tid, uid, mode, force=force)
            internal = namespace["_NOTE_JOBS"].get(tid)
            task = internal.get("task") if internal else None
            if task is not None:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            return public

        saved = sys.modules.get("fact_manager")
        sys.modules["fact_manager"] = self.fake_fact_manager()
        try:
            return asyncio.run(scenario())
        finally:
            if saved is None:
                sys.modules.pop("fact_manager", None)
            else:
                sys.modules["fact_manager"] = saved


class NoteFromTranscriptTests(unittest.TestCase):
    """Incremental and rebuild note jobs consume reconstructed blocks only."""

    def test_note_window_call_passes_response_format(self):
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"])],
            note={"id": "note-1", "name": "Live notes", "text": ""})
        harness.run_job(harness.namespace())
        self.assertEqual(harness.calls[0]["response_format"],
                         ln.build_note_response_format())

    def test_note_job_passes_forced_language_to_note_prompt(self):
        blocks = [
            {**block("b1", 1, 0, "Jó napot kívánok.",
                     source_ids=["s1"]),
             "modifiedRevision": 1, "notedRevision": 0},
        ]
        harness = _NoteJobHarness(
            blocks,
            segments=[{**raw("s1", 0, "jó napot"),
                       "reconstructedRevision": 1}],
            note={"id": "note-1", "name": "Live notes", "text": ""},
            language="hu",
        )
        namespace = harness.namespace()
        harness.run_job(namespace)
        self.assertTrue(harness.prompts)
        for prompt in harness.prompts:
            self.assertIn("LANGUAGE DIRECTIVE", prompt)
            self.assertIn("Hungarian", prompt)
            self.assertIn("Write the note in Hungarian", prompt)

    def test_incremental_note_uses_only_unnoted_or_reopened_blocks(self):
        blocks = [
            {**block("b1", 1, 0, "We will meet Wednesday.",
                     source_ids=["s1", "s2"]),
             "modifiedRevision": 2, "notedRevision": 0},
            {**block("b2", 2, 10, "Already covered point.",
                     source_ids=["s3"]),
             "modifiedRevision": 1, "notedRevision": 1},
            {**block("b3", 3, 20, "Corrected pricing is fixed.",
                     source_ids=["s4"]),
             "modifiedRevision": 3, "notedRevision": 2},
        ]
        harness = _NoteJobHarness(
            blocks,
            segments=[
                {**raw("s1", 0, "meet Tuesday"),
                 "reconstructedRevision": 2},
                {**raw("s2", 5, "sorry Wednesday"),
                 "reconstructedRevision": 2},
                {**raw("s3", 10, "old covered fragment"),
                 "reconstructedRevision": 1},
                {**raw("s4", 20, "fixed pricing"), "reconstructedRevision": 3},
            ],
            note={"id": "note-1", "name": "Live notes",
                  "text": "## Old\n\nOld body."},
        )
        namespace = harness.namespace()
        public = harness.run_job(namespace)
        internal = namespace["_NOTE_JOBS"]["tr-1"]

        self.assertEqual(public["status"], "queued")
        self.assertEqual(internal["status"], "done")
        self.assertTrue(harness.list_block_calls)
        self.assertEqual(
            set(harness.list_block_calls),
            {("tr-1", "alice", True)},
            msg="incremental mode must ask storage for unnoted blocks",
        )
        self.assertEqual(len(harness.prompts), 2)
        joined = "\n".join(harness.prompts)
        self.assertIn("We will meet Wednesday.", joined)
        self.assertIn("Corrected pricing is fixed.", joined)
        self.assertNotIn("Already covered point.", joined)
        self.assertNotIn("meet Tuesday", joined,
                         msg="the note prompt must use reconstructed speech, "
                             "not raw ASR batch fragments")
        self.assertNotIn("sorry Wednesday", joined)
        self.assertEqual(
            harness.mark_calls,
            [
                ("tr-1", ["s1", "s2"], "note-1"),
                ("tr-1", ["s4"], "note-1"),
            ],
        )
        self.assertEqual(
            harness.mark_block_calls,
            [{"b1": 2}, {"b3": 3}],
        )
        self.assertEqual(
            {(item["id"], item["notedRevision"]) for item in harness.blocks},
            {("b1", 2), ("b2", 1), ("b3", 3)},
            msg="the untouched already-noted block must stay untouched",
        )
        self.assertEqual(harness.consumed, {"s1", "s2", "s4"})
        self.assertEqual(internal["consumedSegments"], 3,
                         msg="consumedSegments counts raw source segment ids")
        self.assertEqual(internal["consumedIds"], ["s1", "s2", "s4"])

        live_payloads = [
            item[2] for item in harness.events
            if item[0] == "publish" and item[1] == "live_note_updated"
        ]
        self.assertEqual(
            [payload["segmentIds"] for payload in live_payloads],
            [["s1", "s2"], ["s4"]],
        )
        updates = [item for item in harness.events
                   if item[0] == "update"]
        self.assertEqual(
            updates[-1][4]["segmentIds"], ["s1", "s2", "s4"])

    def test_rebuild_note_uses_all_blocks_and_resets_noted_markers(self):
        blocks = [
            {**block("b1", 1, 0, "Settled one.", source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 2},
            {**block("b2", 2, 10, "Pending two.", source_ids=["s2"]),
             "modifiedRevision": 3, "notedRevision": 0},
        ]
        harness = _NoteJobHarness(
            blocks,
            segments=[
                {**raw("s1", 0, "settled", consumedBy="note-1"),
                 "reconstructedRevision": 2},
                {**raw("s2", 10, "pending", consumedBy="note-1"),
                 "reconstructedRevision": 3},
            ],
            note={"id": "note-1", "name": "Live notes",
                  "text": "## Old\n\nOld body."},
            references=[{"id": "f1", "name": "Fact"}],
        )
        harness.consumed.update({"s1", "s2"})
        namespace = harness.namespace()
        public = harness.run_job(namespace, mode="all")
        internal = namespace["_NOTE_JOBS"]["tr-1"]

        self.assertEqual(public["status"], "queued")
        self.assertEqual(internal["status"], "done")
        self.assertEqual(harness.release_calls, [("note-1", "alice")])
        self.assertTrue(harness.list_block_calls)
        self.assertEqual(
            set(harness.list_block_calls),
            {("tr-1", "alice", False)},
            msg="rebuild mode must include every reconstructed block",
        )
        joined = "\n".join(harness.prompts)
        self.assertIn("Settled one.", joined)
        self.assertIn("Pending two.", joined)
        self.assertEqual(len(harness.prompts), 1,
                         msg="a rebuild packs every block into one window when "
                             "the transcript fits, ignoring block boundaries")
        self.assertEqual(
            harness.mark_block_calls,
            [{"b1": 2, "b2": 3}],
        )
        self.assertEqual(
            {(item["id"], item["notedRevision"]) for item in harness.blocks},
            {("b1", 2), ("b2", 3)},
        )
        self.assertEqual(
            [event[0] for event in harness.events[:2]],
            ["release", "update"],
            msg="rebuild releases old note markers before writing",
        )
        self.assertEqual(harness.references, [])

    def test_rebuild_window_uses_the_budget_derived_cap(self):
        blocks = [
            {**block("b1", 1, 0, "x" * 50, source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 0},
            {**block("b2", 2, 10, "y" * 50, source_ids=["s2"]),
             "modifiedRevision": 3, "notedRevision": 0},
        ]
        harness = _NoteJobHarness(
            blocks,
            note={"id": "note-1", "name": "Live notes", "text": ""},
        )
        namespace = harness.namespace()
        # Two 50-char blocks cannot share a 40-char window. If the call site
        # dropped `window=rebuild_window_chars()`, the 6000-char default would
        # pack both into one call.
        namespace["rebuild_window_chars"] = lambda: 40
        public = harness.run_job(namespace, mode="all")
        internal = namespace["_NOTE_JOBS"]["tr-1"]

        self.assertEqual(public["status"], "queued")
        self.assertEqual(internal["status"], "done")
        self.assertEqual(len(harness.prompts), 2,
                         msg="a rebuild must window at the budget-derived cap")
        self.assertEqual(
            harness.mark_block_calls,
            [{"b1": 2}, {"b2": 3}],
        )

    def test_rebuild_windows_hide_the_template_tool_once_loaded(self):
        # Once a template is known its instructions are in the prompt, so the
        # tool is not offered; every window still carries the same tools.
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"])],
            note={"id": "note-1", "name": "Live notes", "text": ""})
        harness.run_job(harness.namespace(), mode="all")
        self.assertTrue(harness.calls)
        names = [((t or {}).get("function") or {}).get("name")
                 for t in (harness.calls[0]["tools"] or [])]
        self.assertNotIn("load_note_template", names)
        self.assertTrue(all(call["tools"] == harness.calls[0]["tools"]
                            for call in harness.calls))

    def test_rebuild_window_uses_the_preset_template(self):
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"])],
            note={"id": "note-1", "name": "Live notes", "text": ""})
        # A template is already selected, so the pre-loop selection pass does
        # not run and its instructions travel with the window prompt.
        harness.run_job(harness.namespace(), mode="all")
        self.assertEqual(harness.note_template, "general")
        self.assertIn("Context & Why", harness.prompts[0])

    def test_incremental_windows_keep_tools(self):
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"])],
            note={"id": "note-1", "name": "Live notes", "text": ""})
        harness.run_job(harness.namespace())
        self.assertTrue(harness.calls[0]["tools"])

    def test_rebuild_window_answer_is_capped(self):
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"])],
            note={"id": "note-1", "name": "Live notes", "text": ""})
        namespace = harness.namespace()
        namespace["note_predict_cap"] = lambda: 1234
        harness.run_job(namespace, mode="all")
        self.assertEqual(harness.calls[0]["num_predict"], 1234)

    def test_incremental_window_answer_keeps_the_context_budget(self):
        # The cap belongs to rebuilds only: an incremental window must still be
        # allowed the whole context-derived budget, not the note-size cap.
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"])],
            note={"id": "note-1", "name": "Live notes", "text": ""})
        namespace = harness.namespace()
        namespace["note_predict_cap"] = lambda: 1234
        namespace["live_output_budget"] = lambda *args, **kwargs: {
            "ok": True, "prompt_tokens": 0, "budget": 4321,
            "floor": 1500, "reason": None,
        }
        harness.run_job(namespace)
        self.assertEqual(harness.calls[0]["num_predict"], 4321)

    def _two_window_blocks(self, unnoted=False):
        """Two blocks that cannot share one pinned rebuild window.

        Callers pin `rebuild_window_chars` to 12000: one 10000-char block
        fits, two do not, so a rebuild runs exactly two windows.
        """
        noted = 0 if unnoted else 1
        modified = 2 if unnoted else 1
        return [
            {**block("b1", 1, 0, "x" * 10000, source_ids=["s1"]),
             "modifiedRevision": modified, "notedRevision": noted},
            {**block("b2", 2, 10, "y" * 10000, source_ids=["s2"]),
             "modifiedRevision": modified, "notedRevision": noted},
        ]

    def test_rebuild_windows_share_one_prefix(self):
        harness = _NoteJobHarness(
            self._two_window_blocks(),
            note={"id": "note-1", "name": "Live notes", "text": ""})
        namespace = harness.namespace()
        namespace["rebuild_window_chars"] = lambda: 12000
        # _two_window_blocks() is already noted, so only a forced rebuild
        # reaches the window loop these tests pin.
        harness.run_job(namespace, mode="all", force=True)
        self.assertGreaterEqual(len(harness.calls), 2)
        first, second = harness.calls[0], harness.calls[1]
        self.assertEqual(first["system"], second["system"])
        self.assertEqual(first["tools"], second["tools"])

    def test_job_public_carries_window_progress(self):
        namespace = _NoteJobHarness([]).namespace()
        public = namespace["_job_public"]({"window": 2, "windows": 3})
        self.assertEqual((public["window"], public["windows"]), (2, 3))

    def test_job_public_defaults_window_progress_to_zero(self):
        namespace = _NoteJobHarness([]).namespace()
        public = namespace["_job_public"]({})
        self.assertEqual((public["window"], public["windows"]), (0, 0))

    def test_rebuild_announces_each_window(self):
        harness = _NoteJobHarness(
            self._two_window_blocks(),
            note={"id": "note-1", "name": "Live notes", "text": ""})
        namespace = harness.namespace()
        namespace["rebuild_window_chars"] = lambda: 12000
        # _two_window_blocks() is already noted, so only a forced rebuild
        # reaches the window loop these tests pin.
        harness.run_job(namespace, mode="all", force=True)
        announced = [(e.get("window"), e.get("windows"))
                     for e in harness.job_events if e.get("window")]
        self.assertIn((1, 2), announced)
        self.assertIn((2, 2), announced)

    def test_rebuild_windows_report_tool_progress_onto_the_job(self):
        # A tool call is the slowest, least legible part of a window. The
        # callback must reach the job (count and detail), and the next window
        # must clear the detail so the banner never shows a stale tool.
        harness = _NoteJobHarness(
            self._two_window_blocks(),
            note={"id": "note-1", "name": "Live notes", "text": ""})
        namespace = harness.namespace()
        namespace["rebuild_window_chars"] = lambda: 12000
        harness.simulate_tool_progress = True
        harness.run_job(namespace, mode="all", force=True)
        window_calls = [c for c in harness.llm_calls
                        if c.get("subject") == "note"]
        self.assertEqual(len(window_calls), 2,
                         msg=[(c.get("subject"), c.get("label"))
                              for c in harness.llm_calls])
        self.assertTrue(all(callable(call["on_tool"]) for call in window_calls))
        events = [(e.get("window"), e.get("tool"), e.get("toolCalls"))
                  for e in harness.job_events]
        self.assertIn((1, 'lookup_fact {"q":"x"}', 1), events)
        # The next window clears the detail and keeps the count.
        self.assertIn((2, None, 1), events)

    @staticmethod
    def _wall_reply():
        """A note answer that is one long block of prose (a structure problem)."""
        return json.dumps({
            "title": "Kickoff",
            "text": "The layer will generate " * 40,
            "referencedFactIds": [],
        })

    def test_rebuild_does_not_carry_window_turns(self):
        # two size-packed windows; the harness records history_seed per call
        harness = _NoteJobHarness(
            self._two_window_blocks(),
            note={"id": "note-1", "name": "Live notes", "text": ""},
            llm_reply=self._wall_reply())
        namespace = harness.namespace()
        namespace["rebuild_window_chars"] = lambda: 12000
        # _two_window_blocks() is already noted, so only a forced rebuild
        # reaches the window loop these tests pin.
        harness.run_job(namespace, mode="all", force=True)
        self.assertGreaterEqual(len(harness.calls), 2)
        self.assertEqual(harness.calls[1]["history_seed"], [])

    def test_rebuild_clears_the_continuation_cache(self):
        harness = _NoteJobHarness(
            self._two_window_blocks(),
            note={"id": "note-1", "name": "Live notes", "text": ""},
            llm_reply=self._wall_reply())
        namespace = harness.namespace()
        namespace["rebuild_window_chars"] = lambda: 12000
        # _two_window_blocks() is already noted, so only a forced rebuild
        # reaches the window loop these tests pin.
        harness.run_job(namespace, mode="all", force=True)
        self.assertEqual(harness.cleared_history, ["tr-1"])
        # the cache is dropped before the first window turn, not after it
        self.assertEqual(harness.order[0], ("clear", "tr-1"))
        self.assertLess(
            harness.order.index(("clear", "tr-1")),
            harness.order.index(("llm", 1)))

    def test_rebuild_reformats_once_after_the_last_window(self):
        harness = _NoteJobHarness(
            self._two_window_blocks(),
            note={"id": "note-1", "name": "Live notes", "text": ""},
            llm_reply=self._wall_reply())
        namespace = harness.namespace()
        namespace["rebuild_window_chars"] = lambda: 12000
        # _two_window_blocks() is already noted, so only a forced rebuild
        # reaches the window loop these tests pin.
        harness.run_job(namespace, mode="all", force=True)
        self.assertEqual(len(harness.reformats), 1)
        # the repaired text has to reach the committed note: a repair whose
        # result is thrown away still satisfies the count above
        self.assertIn(_NoteJobHarness.REFORMAT_MARKER, harness.note["text"])

    def test_rebuild_skips_when_every_block_is_noted(self):
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"],
                   notedRevision=2, modifiedRevision=2)],
            note={"id": "note-1", "name": "Live notes", "text": "Old"})
        job = harness.run_job(harness.namespace(), mode="all")
        self.assertEqual(job["status"], "up_to_date")
        self.assertEqual(job["noteId"], "note-1")
        self.assertFalse(job["changed"])
        self.assertEqual(harness.calls, [])

    def test_forced_rebuild_still_runs(self):
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"],
                   notedRevision=2, modifiedRevision=2)],
            note={"id": "note-1", "name": "Live notes", "text": "Old"})
        harness.run_job(harness.namespace(), mode="all", force=True)
        self.assertTrue(harness.calls)

    def test_rebuild_with_a_pending_block_runs(self):
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"])],
            note={"id": "note-1", "name": "Live notes", "text": ""})
        harness.run_job(harness.namespace(), mode="all")
        self.assertTrue(harness.calls)

    def test_rebuild_without_a_note_does_not_skip(self):
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"],
                   notedRevision=2, modifiedRevision=2)],
            note=None)
        harness.run_job(harness.namespace(), mode="all")
        self.assertTrue(harness.calls)

    def test_rebuild_with_an_empty_note_text_does_not_skip(self):
        # A note row can exist with no text (a half-written creation); every
        # block noted must not make that empty note count as up to date.
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "hello", source_ids=["s1"],
                   notedRevision=2, modifiedRevision=2)],
            note={"id": "note-1", "name": "Live notes", "text": ""})
        job = harness.run_job(harness.namespace(), mode="all")
        self.assertNotEqual(job["status"], "up_to_date",
                            msg="an empty note is not up to date")
        self.assertTrue(harness.calls)

    def test_rebuild_with_unrevisioned_legacy_blocks_runs(self):
        # Both revisions absent reads as 0 == 0; a block that was never noted
        # must not count as up to date.
        for noted, modified in ((0, 0), (None, None)):
            with self.subTest(notedRevision=noted, modifiedRevision=modified):
                harness = _NoteJobHarness(
                    [{**block("b1", 1, 0, "hello", source_ids=["s1"]),
                      "notedRevision": noted,
                      "modifiedRevision": modified}],
                    note={"id": "note-1", "name": "Live notes",
                          "text": "Old"})
                job = harness.run_job(harness.namespace(), mode="all")
                self.assertNotEqual(job["status"], "up_to_date",
                                    msg="a never-noted block is not up to date")
                self.assertTrue(harness.calls)

    def test_a_second_rebuild_sees_up_to_date_instead_of_colliding(self):
        harness = _NoteJobHarness(
            [{**block("b1", 1, 0, "hello", source_ids=["s1"]),
              "notedRevision": 0, "modifiedRevision": 2}],
            note={"id": "note-1", "name": "Live notes", "text": ""})
        namespace = harness.namespace()
        first = harness.run_job(namespace, mode="all")
        self.assertEqual(first["status"], "queued")
        calls_after_first = len(harness.calls)
        self.assertTrue(calls_after_first)
        second = harness.run_job(namespace, mode="all")
        self.assertEqual(second["status"], "up_to_date")
        self.assertEqual(len(harness.calls), calls_after_first,
                         msg="the second click must not call the model again")

    def test_an_up_to_date_rebuild_still_refuses_while_recording(self):
        harness = _NoteJobHarness(
            [block("b1", 1, 0, "Speech.", source_ids=["s1"],
                   notedRevision=2, modifiedRevision=2)],
            note={"id": "note-1", "name": "Live notes", "text": "Old"})
        namespace = harness.namespace()
        harness.gate.begin_recording("alice")
        with self.assertRaises(ln.RecordingActiveError):
            namespace["start_note_job"]("tr-1", "alice", "all")
        self.assertEqual(namespace["_NOTE_JOBS"], {})

    def test_incremental_still_carries_history_and_reformats_per_window(self):
        harness = _NoteJobHarness(
            self._two_window_blocks(unnoted=True),
            llm_reply=self._wall_reply())
        harness.run_job(harness.namespace(), mode="unconsumed")
        self.assertGreaterEqual(len(harness.calls), 2)
        self.assertTrue(harness.calls[1]["history_seed"])
        self.assertEqual(len(harness.reformats), 2)

    def test_note_commit_marks_block_revision_only_on_success(self):
        blocks = [
            {**block("b1", 1, 0, "Fresh speech.", source_ids=["s1", "s2"]),
             "modifiedRevision": 4, "notedRevision": 0},
        ]
        harness = _NoteJobHarness(
            blocks,
            note={"id": "note-1", "name": "Live notes",
                  "text": "## Old\n\nOld body."},
        )
        namespace = harness.namespace()
        public = harness.run_job(namespace)
        internal = namespace["_NOTE_JOBS"]["tr-1"]
        self.assertEqual(public["status"], "queued")
        self.assertEqual(internal["status"], "done")
        self.assertEqual(harness.mark_block_calls, [{"b1": 4}])
        self.assertEqual(harness.blocks[0]["notedRevision"], 4)
        consumed_at = next(
            i for i, event in enumerate(harness.events)
            if event[0] == "consumed")
        blocks_at = next(
            i for i, event in enumerate(harness.events)
            if event[0] == "blocks_noted")
        publish_at = next(
            i for i, event in enumerate(harness.events)
            if event[0] == "publish")
        self.assertLess(consumed_at, blocks_at)
        self.assertLess(blocks_at, publish_at,
                        msg="block markers must be stored before the SSE "
                            "snapshot is published")

        # A failed note write must not mark the block revision.
        failed = _NoteJobHarness(
            blocks,
            note={"id": "note-1", "name": "Live notes",
                  "text": "## Old\n\nOld body."},
            fail_note_write=True,
        )
        failed_namespace = failed.namespace()
        public = failed.run_job(failed_namespace)
        internal = failed_namespace["_NOTE_JOBS"]["tr-1"]
        self.assertEqual(public["status"], "queued")
        self.assertEqual(internal["status"], "error")
        self.assertEqual(failed.mark_calls, [])
        self.assertEqual(failed.mark_block_calls, [])
        self.assertEqual(failed.blocks[0]["notedRevision"], 0)

    def test_partial_window_failure_leaves_later_blocks_unnoted(self):
        blocks = [
            {**block("b1", 1, 0, "First block.", source_ids=["s1"]),
             "modifiedRevision": 2, "notedRevision": 0},
            {**block("b2", 2, 10, "Second block.", source_ids=["s2"]),
             "modifiedRevision": 2, "notedRevision": 0},
        ]

        def reply(index, prompt, _harness):
            if index == 1:
                return json.dumps({
                    "title": "Kickoff",
                    "text": "## Points\n\nFirst committed point.",
                    "referencedFactIds": [],
                })
            return "not json"

        harness = _NoteJobHarness(
            blocks,
            note={"id": "note-1", "name": "Live notes",
                  "text": "## Old\n\nOld body."},
            llm_reply=reply,
        )
        namespace = harness.namespace()
        public = harness.run_job(namespace)
        internal = namespace["_NOTE_JOBS"]["tr-1"]
        self.assertEqual(public["status"], "queued")
        self.assertEqual(internal["status"], "error")
        self.assertEqual(harness.mark_block_calls, [{"b1": 2}])
        self.assertEqual(
            {(item["id"], item["notedRevision"]) for item in harness.blocks},
            {("b1", 2), ("b2", 0)},
        )
        self.assertEqual(harness.consumed, {"s1"})

    def test_prompt_renders_superseded_removed_and_edited_speech(self):
        prompt = ln.build_live_prompt(
            {"name": "Kickoff", "text": "## Old\n\nOld body."},
            [],
            [],
            [],
            superseded=[
                {"speaker": "Ana", "startSec": 5, "text": "Pricing is 10.",
                 "action": "edited"},
                {"speaker": "Bo", "startSec": 20, "text": "Demo is Friday.",
                 "action": "removed"},
            ],
        )
        self.assertIn("### REMOVED OR EDITED SPEECH", prompt)
        self.assertIn("[00:05] EDITED (Ana): Pricing is 10.", prompt)
        self.assertIn("[00:20] REMOVED (Bo): Demo is Friday.", prompt)
        self.assertIn("NEW TRANSCRIPT SECTIONS", prompt)
        self.assertLess(prompt.index("REMOVED OR EDITED SPEECH"),
                        prompt.index("NEW TRANSCRIPT SECTIONS"))

    def test_correction_only_note_job_runs_without_unnoted_blocks(self):
        removal = {
            "blockId": "b-gone",
            "speaker": "Bo",
            "startSec": 20,
            "endSec": 30,
            "text": "Demo is Friday.",
            "sourceSegmentIds": ["s9"],
            "action": "removed",
        }
        harness = _NoteJobHarness(
            [],
            note={"id": "note-1", "name": "Kickoff",
                  "text": "## Old\n\nDemo is Friday."},
        )
        harness.note_changes = [removal]
        namespace = harness.namespace()
        public = harness.run_job(namespace)
        internal = namespace["_NOTE_JOBS"]["tr-1"]

        self.assertEqual(public["status"], "queued")
        self.assertEqual(internal["status"], "done")
        self.assertEqual(len(harness.prompts), 1)
        prompt = harness.prompts[0]
        self.assertIn("### REMOVED OR EDITED SPEECH", prompt)
        self.assertIn("REMOVED (Bo): Demo is Friday.", prompt)
        self.assertEqual(harness.clear_changes_calls, [("tr-1", "alice")])
        self.assertEqual(harness.note_changes, [])
        self.assertTrue(any(event[0] == "update" for event in harness.events))

    def test_failed_correction_note_job_keeps_pending_changes(self):
        harness = _NoteJobHarness(
            [],
            note={"id": "note-1", "name": "Kickoff",
                  "text": "## Old\n\nDemo is Friday."},
            fail_note_write=True,
        )
        harness.note_changes = [{
            "blockId": "b-gone", "speaker": "Bo", "startSec": 20,
            "endSec": 30, "text": "Demo is Friday.",
            "sourceSegmentIds": ["s9"], "action": "removed",
        }]
        namespace = harness.namespace()
        _public = harness.run_job(namespace)
        internal = namespace["_NOTE_JOBS"]["tr-1"]
        self.assertEqual(internal["status"], "error")
        self.assertEqual(harness.clear_changes_calls, [])
        self.assertEqual(len(harness.note_changes), 1)

    def test_pause_pipeline_starts_note_for_pending_correction_only(self):
        harness = _TranscriptJobHarness([], background=False)
        namespace = harness.namespace(extra={
            "db_get_transcript_note_changes": lambda tid, uid: [{
                "blockId": "b-gone", "speaker": "Bo", "startSec": 20,
                "endSec": 30, "text": "Demo is Friday.",
                "sourceSegmentIds": ["s9"], "action": "removed",
            }],
        })

        async def scenario():
            task = PausePipelineTests()._schedule_and_await(namespace)
            await task

        asyncio.run(scenario())
        self.assertEqual(harness.commits, [])
        self.assertEqual(len(harness.note_starts), 1)
        self.assertEqual(harness.note_starts[0]["mode"], "unconsumed")


class LiveTranscriptPanelTests(unittest.TestCase):
    """The dashboard shows reconstructed speech as the primary transcript."""

    @classmethod
    def setUpClass(cls):
        import shutil

        cls.node = shutil.which("node")
        if not cls.node:
            raise unittest.SkipTest("node is required to execute the dashboard JS")
        # The page sections moved into partials and the stylesheet into
        # dashboard.css; the JS is split between js/*.js and the entry
        # template's inline remainder. dashboard_source() is the whole front
        # end, so a function lookup no longer depends on which file it is in.
        cls.page = source_lookup.dashboard_source()
        cls.source = cls.page
        cls.css = (Path(__file__).resolve().parent.parent
                   / "templates" / "dashboard.css").read_text(encoding="utf-8")

    def _body(self, name):
        marker = f"function {name}("
        start = self.source.find(marker)
        self.assertTrue(start > 0, msg=f"{name} is not defined in dashboard.html")
        index = self.source.index("{", start)
        begin, depth = index, 0
        while index < len(self.source):
            if self.source[index] == "{":
                depth += 1
            elif self.source[index] == "}":
                depth -= 1
                if depth == 0:
                    return self.source[start:index + 1]
            index += 1
        self.fail(f"unbalanced braces in {name}")

    def _run(self, cases):
        import os
        import subprocess
        import tempfile
        import test_share_endpoints

        payload = "".join(
            f"  try {{ out[{name!r}] = ({expr}); }} "
            f"catch (e) {{ out[{name!r}] = 'THREW: ' + e.message; }}\n"
            for name, expr in cases
        )
        harness = test_share_endpoints._NODE_HARNESS.replace(
            "__APP_JS__", source_lookup.dashboard_js()
        ).replace("__CASES__", payload)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "live-transcript-panel.js")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(harness)
            proc = subprocess.run([self.node, path], capture_output=True,
                                  text=True, timeout=120)
        if proc.returncode != 0:
            self.fail("the dashboard script did not load under the fake DOM: "
                      + proc.stderr.strip()[:400])
        # Print the node output in the failure message if JSON was truncated
        # by an exception.
        return json.loads(proc.stdout)

    def test_transcription_pane_renders_reconstructed_primary_and_collapsible_raw_segments(self):
        pane = self.page.index('id="live-pane-transcription"')
        primary = self.page.index('id="live-reconstructed-transcript"', pane)
        state = self.page.index('id="live-transcript-state"', primary)
        details = self.page.index('<details id="live-raw-segments"', state)
        summary = self.page.index("<summary>", details)
        count = self.page.index('id="live-raw-count"', summary)
        segments = self.page.index('id="live-segments"', count)
        close = self.page.index("</details>", segments)
        self.assertLess(primary, details)
        self.assertLess(state, details)
        self.assertLess(details, count)
        self.assertLess(count, segments)
        self.assertLess(segments, close)
        self.assertIn('<div class="empty">No reconstructed speech yet.</div>',
                      self.page[primary:state])
        css_start = self.css.index(".live-reconstructed-transcript {")
        css_end = self.css.index("}", css_start)
        css = self.css[css_start:css_end]
        self.assertIn("white-space: pre-wrap", css)
        self.assertIn("overflow-wrap: anywhere", css)
        self.assertIn("font-size: .9rem", css)
        self.assertIn(".live-pending-raw", self.css)
        pending_css = self.css[
            self.css.index(".live-pending-raw"):
            self.css.index("}", self.css.index(".live-pending-raw"))]
        self.assertIn("color:", pending_css)

        result = self._run([("render", """
(() => {
  liveDetail = {
    transcription: { id: 't1' },
    transcript: { text: 'Hello <b>world</b> & "friends"', revision: 2 },
    segments: [
      { id: 's1', text: 'first raw', speaker: 'Ana', startSec: 0, endSec: 2 },
      { id: 's2', text: 'second raw', speaker: 'Ana', startSec: 3, endSec: 5 },
    ],
  };
  renderLiveTranscript();
  renderLiveSegments();
  const primaryEl = document.getElementById('live-reconstructed-transcript');
  const renderedText = primaryEl.textContent;
  const renderedHtml = primaryEl.innerHTML;
  const rawCountBefore = document.getElementById('live-raw-count').textContent;
  const segmentsHtml = document.getElementById('live-segments').innerHTML;
  liveDetail.transcript = { text: '', revision: 0 };
  renderLiveTranscript();
  const emptyHtml = primaryEl.innerHTML;
  const emptyText = primaryEl.textContent;
  liveDetail.segments = [];
  renderLiveSegments();
  const rawCountAfter = document.getElementById('live-raw-count').textContent;
  return {
    renderedText: renderedText,
    renderedHtml: renderedHtml,
    rawCountBefore: rawCountBefore,
    rawCountAfter: rawCountAfter,
    segmentsHtml: segmentsHtml,
    emptyHtml: emptyHtml,
    emptyText: emptyText,
  };
})()
""")])["render"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["renderedText"],
                         'Hello <b>world</b> & "friends"')
        self.assertNotIn("<b>world</b>", result["renderedHtml"])
        self.assertEqual(result["rawCountBefore"], "2")
        self.assertEqual(result["rawCountAfter"], "0")
        self.assertIn("first raw", result["segmentsHtml"])
        self.assertIn("No reconstructed speech yet.", result["emptyHtml"])
        self.assertEqual(result["emptyText"], "")

    def test_live_language_select_loads_asr_languages_and_keeps_hu_selection(self):
        result = self._run([("lang", """
(async () => {
  liveLanguagesLoaded = false;
  liveDetail = { transcription: { id: 't1', language: 'hu' } };
  const originalGet = api.get;
  const calls = [];
  api.get = async function (url) {
    calls.push(String(url));
    return {
      source: 'asr', backend: 'whisper', supports_auto: true,
      languages: [
        { code: 'en', name: 'English' },
        { code: 'hu', name: 'Hungarian' },
        { code: 'de', name: 'German' },
      ],
    };
  };
  try {
    await loadLiveLanguages();
    const sel = document.getElementById('live-language');
    return { calls: calls, html: sel.innerHTML, value: sel.value };
  } finally {
    api.get = originalGet;
  }
})()
""")])["lang"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["calls"], ["live/languages"])
        self.assertIn('<option value="auto">Auto language</option>',
                      result["html"])
        self.assertIn('<option value="hu">Hungarian</option>',
                      result["html"])
        self.assertIn('value="de">German', result["html"])
        self.assertEqual(result["value"], "hu")

    def test_live_controls_are_disabled_when_another_browser_owns_the_recording(self):
        body = self._body("renderLiveControls")
        self.assertIn("controlledElsewhere", body)
        start = body.index("if (start) start.disabled")
        end = body.index(";", start)
        self.assertIn("elsewhere", body[start:end])
        for name in ("pause", "resume", "stop", "del"):
            line = f"if ({name}) {name}.disabled"
            at = body.index(line)
            self.assertIn("elsewhere",
                          body[at:body.index(";", at)],
                          msg=f"{name} stays clickable for another browser's recording")
        start_fn = self._body("startLiveRecording")
        self.assertIn("controlledElsewhere", start_fn)
        del_fn = self._body("deleteLiveTranscription")
        self.assertIn("controlledElsewhere", del_fn)

    def test_dashboard_subscribes_to_live_transcriptions_changed_sse_event(self):
        body = self._body("initSSE")
        self.assertIn("'live_transcriptions_changed'", body)
        result = self._run([("sse", """
(() => {
  const listeners = [];
  const originalEventSource = global.EventSource;
  const originalLog = console.log;
  global.EventSource = function (url) {
    this.url = url;
    this.readyState = 1;
    this.addEventListener = function (name, fn) { listeners.push(name); };
  };
  console.log = function () {};
  try {
    initSSE();
    return { listeners: listeners };
  } finally {
    console.log = originalLog;
    global.EventSource = originalEventSource;
  }
})()
""")])["sse"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertIn("live_transcriptions_changed", result["listeners"])

    def test_live_transcriptions_changed_reloads_the_session_list(self):
        result = self._run([("reload", """
(() => {
  const calls = [];
  loadLive = (opts) => { calls.push(opts || {}); return Promise.resolve(); };
  onLiveTranscriptionsChanged({ action: 'create', transcriptionId: 'tr-new' });
  return { calls: calls };
})()
""")])["reload"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["calls"], [{"force": True}])

    def test_dashboard_subscribes_to_raw_segment_sse_event(self):
        body = self._body("initSSE")
        self.assertIn("'live_segment_added'", body)

    def test_raw_segment_sse_appends_dedupes_sorts_and_ignores_other_recordings(self):
        result = self._run([("seg", """
(() => {
  activeLiveTranscriptionId = 't1';
  liveRecording = true;
  liveDetail = {
    transcription: { id: 't1', status: 'recording', segmentCount: 0 },
    segments: [],
  };
  onLiveSegmentAdded({
    transcriptionId: 't1',
    segment: { id: 's1', seq: 1, text: 'first raw', startSec: 1, endSec: 2 },
  });
  onLiveSegmentAdded({
    transcriptionId: 't1',
    segment: { id: 's1', seq: 1, text: 'first raw', startSec: 1, endSec: 2 },
  });
  onLiveSegmentAdded({
    transcriptionId: 't1',
    segment: { id: 's0', seq: 0, text: 'earlier raw', startSec: 0, endSec: 1 },
  });
  onLiveSegmentAdded({
    transcriptionId: 'other',
    segment: { id: 's9', seq: 9, text: 'wrong recording', startSec: 9, endSec: 10 },
  });
  return {
    ids: liveDetail.segments.map(s => s.id),
    count: liveDetail.transcription.segmentCount,
    html: document.getElementById('live-segments').innerHTML,
    rawCount: document.getElementById('live-raw-count').textContent,
  };
})()
""")])["seg"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["ids"], ["s0", "s1"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["rawCount"], "2")
        self.assertIn("earlier raw", result["html"])
        self.assertIn("first raw", result["html"])
        self.assertNotIn("wrong recording", result["html"])

    def test_dashboard_subscribes_to_raw_segment_update_sse_event(self):
        body = self._body("initSSE")
        self.assertIn("'live_segment_updated'", body)

    def test_raw_segment_sse_update_replaces_text_in_place_and_rerenders_progress(self):
        result = self._run([("seg", """
(() => {
  activeLiveTranscriptionId = 't1';
  liveRecording = true;
  liveDetail = {
    transcription: { id: 't1', status: 'recording', segmentCount: 1 },
    transcript: { text: '[00:00] You: processed earlier', revision: 1 },
    segments: [{ id: 's1', seq: 1, text: 'first slice', startSec: 1,
                 endSec: 2, speaker: 'You', reconstructed: true }],
  };
  onLiveSegmentUpdated({
    transcriptionId: 't1',
    segment: { id: 's1', seq: 1, text: 'first slice second slice',
               startSec: 1, endSec: 5, speaker: 'You',
               reconstructed: false },
  });
  return {
    ids: liveDetail.segments.map(s => s.id),
    text: liveDetail.segments[0].text,
    count: liveDetail.transcription.segmentCount,
    raw: document.getElementById('live-segments').innerHTML,
    transcript: document.getElementById('live-reconstructed-transcript').textContent,
    transcriptHtml: document.getElementById('live-reconstructed-transcript').innerHTML,
  };
})()
""")])["seg"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["ids"], ["s1"])
        self.assertEqual(result["text"], "first slice second slice")
        self.assertEqual(result["count"], 1)
        self.assertIn("first slice second slice", result["raw"])
        self.assertIn("processed earlier", result["transcriptHtml"])
        self.assertIn("first slice second slice", result["transcriptHtml"])
        self.assertIn('class="live-pending-raw"', result["transcriptHtml"])

    def test_pending_raw_shows_only_added_suffix_not_whole_segment(self):
        result = self._run([("delta", """
(() => {
  activeLiveTranscriptionId = 't1';
  liveRecording = true;
  liveDetail = {
    transcription: { id: 't1', status: 'recording', segmentCount: 1 },
    transcript: { text: '[00:00] You: Processed prefix.', revision: 2 },
    segments: [
      { id: 's1', seq: 1, text: 'first words added content',
        pendingText: 'added content', startSec: 0, endSec: 5,
        speaker: 'You', reconstructed: false },
    ],
  };
  renderLiveTranscript();
  const el = document.getElementById('live-reconstructed-transcript');
  return { html: el.innerHTML };
})()
""")])["delta"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertIn("Processed prefix.", result["html"])
        self.assertIn('<span class="live-pending-raw">', result["html"])
        pending_html = result["html"].split('class="live-pending-raw"', 1)[1]
        self.assertIn("added content", pending_html)
        self.assertNotIn("first words", pending_html)

    def test_pending_gray_is_appended_inline_to_processed_text(self):
        result = self._run([("inline", """
(() => {
  activeLiveTranscriptionId = 't1';
  liveRecording = true;
  liveDetail = {
    transcription: { id: 't1', status: 'recording', segmentCount: 1 },
    transcript: { text: '[00:00] You: Processed prefix.', revision: 2 },
    segments: [
      { id: 's1', seq: 1, text: 'Processed prefix. added content',
        pendingText: 'added content', startSec: 0, endSec: 5,
        speaker: 'You', reconstructed: false },
    ],
  };
  renderLiveTranscript();
  const el = document.getElementById('live-reconstructed-transcript');
  return { html: el.innerHTML };
})()
""")])["inline"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertIn('Processed prefix. <span class="live-pending-raw">'
                      'added content</span>', result["html"])
        self.assertNotIn("\n\n<span", result["html"])
        self.assertNotIn("[00:00]", result["html"].split(
            'class="live-pending-raw"', 1)[1])

    def test_new_segment_arriving_during_llm_update_stays_appended_in_gray(self):
        result = self._run([("pending", """
(() => {
  activeLiveTranscriptionId = 't1';
  liveRecording = true;
  liveDetail = {
    transcription: { id: 't1', status: 'recording', segmentCount: 2 },
    transcript: { text: '[00:00] You: processed earlier', revision: 2 },
    segments: [
      { id: 's1', seq: 1, text: 'first', startSec: 0, endSec: 2,
        speaker: 'You', reconstructed: true },
      { id: 's2', seq: 2, text: 'brand new words', startSec: 3, endSec: 5,
        speaker: 'You', reconstructed: false },
    ],
  };
  onLiveTranscriptUpdated({
    transcriptionId: 't1',
    transcript: { text: '[00:00] You: LLM result', revision: 3,
                  updatedAt: null, throughSeq: 1 },
    reconstructedSegmentIds: ['s1'],
  });
  const el = document.getElementById('live-reconstructed-transcript');
  return {
    html: el.innerHTML,
    s1: liveDetail.segments[0].reconstructed,
    s2: liveDetail.segments[1].reconstructed,
  };
})()
""")])["pending"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertTrue(result["s1"])
        self.assertFalse(result["s2"])
        self.assertIn("LLM result", result["html"])
        self.assertIn('<span class="live-pending-raw">', result["html"])
        self.assertLess(result["html"].index("LLM result"),
                        result["html"].index("brand new words"))
        self.assertGreater(result["html"].index("brand new words"),
                           result["html"].index("live-pending-raw"))

    def test_pending_raw_segment_is_appended_then_overwritten_by_llm_update(self):
        result = self._run([("overwrite", """
(() => {
  activeLiveTranscriptionId = 't1';
  liveRecording = true;
  liveDetail = {
    transcription: { id: 't1', status: 'recording', segmentCount: 1 },
    transcript: { text: '[00:00] You: processed earlier', revision: 2 },
    segments: [{ id: 's1', seq: 1, text: 'pending raw words', startSec: 1,
                 endSec: 2, speaker: 'You', reconstructed: false }],
  };
  renderLiveTranscript();
  const before = document.getElementById('live-reconstructed-transcript').innerHTML;
  onLiveTranscriptUpdated({
    transcriptionId: 't1',
    transcript: { text: '[00:01] You: LLM overwrite', revision: 3,
                  updatedAt: null, throughSeq: 1 },
    reconstructedSegmentIds: ['s1'],
  });
  const after = document.getElementById('live-reconstructed-transcript').textContent;
  return { before: before, after: after,
           reconstructed: liveDetail.segments[0].reconstructed };
})()
""")])["overwrite"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertIn("processed earlier", result["before"])
        self.assertIn("pending raw words", result["before"])
        self.assertIn('class="live-pending-raw"', result["before"])
        self.assertEqual(result["after"], "[00:01] You: LLM overwrite")
        self.assertNotIn("pending raw words", result["after"])
        self.assertTrue(result["reconstructed"])

    def test_live_ws_transcript_message_does_not_create_local_temp_segment(self):
        body = self._body("startLiveRecording")
        self.assertNotIn("live-tmp-", body)
        self.assertNotIn("temp: true", body)
        self.assertNotIn("liveDetail.segments.push", body)

    def test_dashboard_subscribes_to_transcript_sse_events(self):
        body = self._body("initSSE")
        self.assertIn("'live_transcript_updated'", body)
        self.assertIn("'live_transcript_job'", body)
        result = self._run([("sse", """
(() => {
  const listeners = [];
  const originalEventSource = global.EventSource;
  const originalLog = console.log;
  global.EventSource = function (url) {
    this.url = url;
    this.readyState = 1;
    this.addEventListener = function (name, fn) { listeners.push(name); };
  };
  console.log = function () {};
  try {
    initSSE();
    return { listeners: listeners };
  } finally {
    console.log = originalLog;
    global.EventSource = originalEventSource;
  }
})()
""")])["sse"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertIn("live_transcript_updated", result["listeners"])
        self.assertIn("live_transcript_job", result["listeners"])

    def test_open_live_transcription_initializes_transcript_and_job_from_detail(self):
        result = self._run([("open", """
(async () => {
  const originalGet = api.get;
  const calls = [];
  try {
    liveRecording = false;
    livePaused = false;
    liveGatePending = false;
    liveBackgroundSummarize = false;
    liveJob = null;
    liveTranscriptJob = null;
    liveDetail = null;
    activeLiveTranscriptionId = null;
    api.get = async function (url) {
      calls.push(String(url));
      if (String(url).indexOf('t1') !== -1) {
        return {
          transcription: { id: 't1', name: 'Kickoff', status: 'paused', segmentCount: 1 },
          segments: [],
          transcript: { text: 'reconstructed words', revision: 4, updatedAt: null, throughSeq: 2 },
          transcriptJob: { transcriptionId: 't1', status: 'running', phase: 'reconstructing',
                           revision: 4, error: null, startedAt: null, finishedAt: null },
          note: null, job: null, backgroundSummarize: false,
        };
      }
      return {
        transcription: { id: 't2', name: 'Second', status: 'paused', segmentCount: 0 },
        segments: [], note: null, job: null, backgroundSummarize: false,
      };
    };
    await openLiveTranscription('t1');
    const loaded = {
      transcript: liveDetail.transcript,
      transcriptText: document.getElementById('live-reconstructed-transcript').textContent,
      job: liveTranscriptJob,
      state: document.getElementById('live-transcript-state').textContent,
      updateDisabled: document.getElementById('live-update-btn').disabled,
      rebuildDisabled: document.getElementById('live-rebuild-btn').disabled,
    };
    await openLiveTranscription('t2', { force: true });
    const defaults = {
      transcript: liveDetail.transcript,
      job: liveTranscriptJob,
      updateDisabled: document.getElementById('live-update-btn').disabled,
      rebuildDisabled: document.getElementById('live-rebuild-btn').disabled,
      calls: calls,
    };
    return { loaded: loaded, defaults: defaults };
  } finally {
    api.get = originalGet;
  }
})()
""")])["open"]
        self.assertNotIsInstance(result, str, msg=result)
        loaded = result["loaded"]
        self.assertEqual(loaded["transcript"]["text"], "reconstructed words")
        self.assertEqual(loaded["transcript"]["revision"], 4)
        self.assertEqual(loaded["transcriptText"], "reconstructed words")
        self.assertEqual(loaded["job"]["status"], "running")
        self.assertIn("Reconstructing speech", loaded["state"])
        self.assertTrue(loaded["updateDisabled"])
        self.assertTrue(loaded["rebuildDisabled"])
        defaults = result["defaults"]
        self.assertEqual(defaults["transcript"], {
            "text": "", "revision": 0, "updatedAt": None, "throughSeq": 0,
        })
        self.assertIsNone(defaults["job"])
        self.assertFalse(defaults["updateDisabled"])
        self.assertFalse(defaults["rebuildDisabled"])
        self.assertEqual(defaults["calls"], ["live/transcriptions/t1", "live/transcriptions/t2"])

    def test_note_actions_refuse_while_recording_or_reconstructing(self):
        result = self._run([("guards", """
(async () => {
  const originalPost = api.post;
  const originalConfirm = global.confirm;
  const originalToast = toast;
  const toasts = [];
  const posts = [];
  let confirms = 0;
  try {
    api.post = async function (url) {
      posts.push(String(url));
      return { job: null };
    };
    global.confirm = function () { confirms += 1; return false; };
    toast = function (msg) { toasts.push(String(msg)); };
    liveDetail = {
      transcription: { id: 't1', name: 'Kickoff', status: 'paused', segmentCount: 1 },
      transcript: { text: '', revision: 0 },
      note: null,
    };
    liveJob = null;
    liveTranscriptJob = null;
    liveRecording = true;
    livePaused = false;
    liveGatePending = false;
    liveBackgroundSummarize = false;
    await summarizeLive();
    const updateRecording = { posts: posts.length, toasts: toasts.slice() };

    livePaused = true;
    toasts.length = 0;
    await summarizeLive();
    const updatePausedRecording = { posts: posts.length, toasts: toasts.slice() };

    liveRecording = false;
    livePaused = false;
    liveTranscriptJob = { transcriptionId: 't1', status: 'running', phase: 'reconstructing' };
    toasts.length = 0;
    await summarizeLive();
    const updateReconstructing = { posts: posts.length, toasts: toasts.slice() };

    liveRecording = true;
    liveTranscriptJob = null;
    toasts.length = 0;
    await rebuildLiveNote();
    const rebuildRecording = { posts: posts.length, toasts: toasts.slice(), confirms: confirms };

    liveRecording = false;
    liveTranscriptJob = { transcriptionId: 't1', status: 'queued', phase: 'pending' };
    toasts.length = 0;
    await rebuildLiveNote();
    const rebuildReconstructing = { posts: posts.length, toasts: toasts.slice(), confirms: confirms };

    liveTranscriptJob = { transcriptionId: 't1', status: 'done', phase: 'done' };
    toasts.length = 0;
    await summarizeLive();
    const allowedUpdate = { posts: posts.slice() };

    return {
      updateRecording: updateRecording,
      updatePausedRecording: updatePausedRecording,
      updateReconstructing: updateReconstructing,
      rebuildRecording: rebuildRecording,
      rebuildReconstructing: rebuildReconstructing,
      allowedUpdate: allowedUpdate,
    };
  } finally {
    api.post = originalPost;
    global.confirm = originalConfirm;
    toast = originalToast;
  }
})()
""")])["guards"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["updateRecording"]["posts"], 0)
        self.assertIn("Stop the recording first",
                      result["updateRecording"]["toasts"][0])
        self.assertEqual(result["updatePausedRecording"]["posts"], 0)
        self.assertIn("Stop the recording first",
                      result["updatePausedRecording"]["toasts"][0])
        self.assertEqual(result["updateReconstructing"]["posts"], 0)
        self.assertIn("Reconstructing the transcript",
                      result["updateReconstructing"]["toasts"][0])
        self.assertEqual(result["rebuildRecording"]["posts"], 0)
        self.assertIn("Stop the recording",
                      result["rebuildRecording"]["toasts"][0])
        self.assertEqual(result["rebuildRecording"]["confirms"], 0)
        self.assertEqual(result["rebuildReconstructing"]["posts"], 0)
        self.assertIn("Reconstructing the transcript",
                      result["rebuildReconstructing"]["toasts"][0])
        self.assertEqual(result["rebuildReconstructing"]["confirms"], 0)
        self.assertEqual(result["allowedUpdate"]["posts"], [
            "live/transcriptions/t1/summarize",
        ])

    def test_rebuild_reposts_with_force_after_an_up_to_date_answer(self):
        result = self._run([("force", """
(async () => {
  const originalPost = api.post;
  const originalConfirm = global.confirm;
  const originalToast = toast;
  const posts = [];
  const toasts = [];
  let confirms = 0;
  try {
    api.post = async function (url, body) {
      posts.push([String(url), body]);
      // The first request of every rebuild is up to date; a forced re-post runs.
      const first = posts.length % 2 === 1;
      return { job: { status: first ? 'up_to_date' : 'queued' } };
    };
    toast = function (msg) { toasts.push(String(msg)); };
    liveDetail = {
      transcription: { id: 't1', name: 'Kickoff', status: 'paused', segmentCount: 1 },
      transcript: { text: 'words', revision: 1 },
      note: { id: 'n1', name: 'Kickoff', text: 'note' },
    };
    liveJob = null;
    liveTranscriptJob = null;
    liveRecording = false;
    livePaused = true;
    liveGatePending = false;
    liveBackgroundSummarize = false;
    global.confirm = function () { confirms += 1; return true; };
    await rebuildLiveNote();
    const accepted = { posts: posts.slice(), confirms: confirms };
    posts.length = 0;
    confirms = 0;
    // Accept the rebuild itself, decline the "already up to date" question.
    global.confirm = function () { confirms += 1; return confirms === 1; };
    await rebuildLiveNote();
    const declined = { posts: posts.slice(), confirms: confirms };
    return { accepted: accepted, declined: declined };
  } finally {
    api.post = originalPost;
    global.confirm = originalConfirm;
    toast = originalToast;
  }
})()
""")])["force"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["accepted"]["posts"], [
            ["live/transcriptions/t1/reprocess", {"mode": "all"}],
            ["live/transcriptions/t1/reprocess", {"mode": "all", "force": True}],
        ])
        self.assertEqual(result["accepted"]["confirms"], 2)
        self.assertEqual(result["declined"]["posts"], [
            ["live/transcriptions/t1/reprocess", {"mode": "all"}],
        ])
        self.assertEqual(result["declined"]["confirms"], 2)

    def test_transcript_update_replaces_only_matching_active_detail_and_ignores_stale_revision(self):
        result = self._run([("update", """
(() => {
  const gets = [];
  const originalGet = api.get;
  api.get = async (url) => { gets.push(String(url)); return {}; };
  try {
    activeLiveTranscriptionId = 't1';
    liveDetail = {
      transcription: { id: 't1' },
      transcript: { text: 'old words', revision: 2, throughSeq: 1 },
    };
    renderLiveTranscript();
    onLiveTranscriptUpdated({ transcriptionId: 't2', transcript: { text: 'other', revision: 9, throughSeq: 9 } });
    const afterOther = {
      transcript: liveDetail.transcript,
      rendered: document.getElementById('live-reconstructed-transcript').textContent,
    };
    onLiveTranscriptUpdated({ transcriptionId: 't1', transcript: { text: 'stale', revision: 1, throughSeq: 1 } });
    const afterStale = {
      transcript: liveDetail.transcript,
      rendered: document.getElementById('live-reconstructed-transcript').textContent,
    };
    onLiveTranscriptUpdated({ transcriptionId: 't1', transcript: { text: 'fresh words', revision: 3, throughSeq: 4 } });
    return {
      afterOther: afterOther,
      afterStale: afterStale,
      live: liveDetail.transcript,
      rendered: document.getElementById('live-reconstructed-transcript').textContent,
      gets: gets,
    };
  } finally {
    api.get = originalGet;
  }
})()
""")])["update"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["afterOther"]["transcript"]["text"], "old words")
        self.assertEqual(result["afterOther"]["rendered"], "old words")
        self.assertEqual(result["afterStale"]["transcript"]["text"], "old words")
        self.assertEqual(result["afterStale"]["rendered"], "old words")
        self.assertEqual(result["live"]["text"], "fresh words")
        self.assertEqual(result["live"]["revision"], 3)
        self.assertEqual(result["rendered"], "fresh words")
        self.assertEqual(result["gets"], [])

    def test_transcript_job_event_updates_transcript_state_and_refresh_controls(self):
        result = self._run([("job", """
(() => {
  activeLiveTranscriptionId = 't1';
  liveRecording = false;
  livePaused = false;
  liveGatePending = false;
  liveBackgroundSummarize = false;
  liveJob = null;
  liveTranscriptJob = null;
  liveDetail = {
    transcription: { id: 't1', status: 'paused', segmentCount: 1 },
    transcript: { text: '', revision: 0 },
  };
  const updateBtn = document.getElementById('live-update-btn');
  const rebuildBtn = document.getElementById('live-rebuild-btn');
  const stateEl = document.getElementById('live-transcript-state');
  const active = {
    queued: liveTranscriptJobActive({ status: 'queued' }),
    running: liveTranscriptJobActive({ status: 'running' }),
    done: liveTranscriptJobActive({ status: 'done' }),
    error: liveTranscriptJobActive({ status: 'error' }),
    none: liveTranscriptJobActive(null),
  };
  onLiveTranscriptJob({ transcriptionId: 't2', status: 'running', phase: 'reconstructing' });
  const ignored = liveTranscriptJob;
  onLiveTranscriptJob({ transcriptionId: 't1', status: 'running', phase: 'reconstructing', revision: 1, error: null });
  const running = { state: stateEl.textContent, updateDisabled: updateBtn.disabled, rebuildDisabled: rebuildBtn.disabled };
  onLiveTranscriptJob({ transcriptionId: 't1', status: 'error', phase: 'error', revision: 1, error: 'model offline' });
  const failed = { state: stateEl.textContent, updateDisabled: updateBtn.disabled, rebuildDisabled: rebuildBtn.disabled };
  onLiveTranscriptJob({ transcriptionId: 't1', status: 'deferred', phase: 'deferred', revision: 1, error: 'recording still active' });
  const deferred = { state: stateEl.textContent, updateDisabled: updateBtn.disabled, rebuildDisabled: rebuildBtn.disabled };
  onLiveTranscriptJob({ transcriptionId: 't1', status: 'done', phase: 'done', revision: 2, error: null });
  const done = { state: stateEl.textContent, updateDisabled: updateBtn.disabled, rebuildDisabled: rebuildBtn.disabled, job: liveTranscriptJob };
  return { active: active, ignored: ignored, running: running, failed: failed, deferred: deferred, done: done };
})()
""")])["job"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["active"], {
            "queued": True, "running": True, "done": False,
            "error": False, "none": False,
        })
        self.assertIsNone(result["ignored"])
        self.assertIn("Reconstructing speech", result["running"]["state"])
        self.assertTrue(result["running"]["updateDisabled"])
        self.assertTrue(result["running"]["rebuildDisabled"])
        self.assertIn("model offline", result["failed"]["state"])
        self.assertFalse(result["failed"]["updateDisabled"])
        self.assertIn("Transcript reconstruction deferred",
                      result["deferred"]["state"])
        self.assertIn("recording still active", result["deferred"]["state"])
        self.assertEqual(result["done"]["state"], "")
        self.assertFalse(result["done"]["updateDisabled"])
        self.assertFalse(result["done"]["rebuildDisabled"])
        self.assertEqual(result["done"]["job"]["status"], "done")

    def test_paused_ws_ack_does_not_call_summarize_live(self):
        body = self._body("startLiveRecording")
        ack = body[body.index("else if (payload.type === 'paused')"):
                   body.index("else if (payload.type === 'resumed')")]
        self.assertNotIn("summarizeLive", ack,
                         msg="the server pipeline owns the note on pause")
        result = self._run([("ack", """
(async () => {
  const originalStart = LiveCapture.start;
  const originalPost = api.post;
  let captured = null;
  const posts = [];
  try {
    LiveCapture.start = async function (id, handlers) { captured = handlers; return 777; };
    api.post = async function (url) { posts.push(String(url)); return {}; };
    activeLiveTranscriptionId = 't1';
    liveDetail = {
      transcription: { id: 't1', name: 'Kickoff', status: 'paused', segmentCount: 1,
                       clientId: null, contextId: null, language: 'auto' },
      segments: [],
      transcript: { text: '', revision: 0 },
      note: null,
      job: null,
    };
    liveRecording = false;
    livePaused = false;
    liveGatePending = true;
    liveTranscriptJob = null;
    liveJob = null;
    liveSessions = [liveDetail.transcription];
    asrTokenSet = true;
    await startLiveRecording();
    if (!captured) return { fatal: 'startLiveRecording did not start capture' };
    captured.message({ type: 'paused' });
    return {
      posts: posts,
      pending: liveGatePending,
      paused: livePaused,
      recording: liveRecording,
      pauseDisabled: document.getElementById('live-pause-btn').disabled,
      resumeDisabled: document.getElementById('live-resume-btn').disabled,
      state: document.getElementById('live-state').textContent,
    };
  } finally {
    LiveCapture.start = originalStart;
    api.post = originalPost;
  }
})()
""")])["ack"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["posts"], [])
        self.assertFalse(result["pending"])
        self.assertTrue(result["paused"])
        self.assertTrue(result["recording"])
        self.assertTrue(result["pauseDisabled"])
        self.assertFalse(result["resumeDisabled"])

    def test_asr_rejected_turn_says_so_instead_of_looking_idle(self):
        # asr-mcp's speech gate answers `empty` when Silero rejects a turn.
        # Dropping that message leaves a moving meter and no transcript with
        # no explanation, which is exactly the report this pins.
        result = self._run([("empty", """
(async () => {
  const originalStart = LiveCapture.start;
  let captured = null;
  try {
    LiveCapture.start = async function (id, handlers) { captured = handlers; return 777; };
    activeLiveTranscriptionId = 't1';
    liveDetail = {
      transcription: { id: 't1', name: 'Kickoff', status: 'paused', segmentCount: 1,
                       clientId: null, contextId: null, language: 'auto' },
      segments: [],
      transcript: { text: '', revision: 0 },
      note: null,
      job: null,
    };
    liveRecording = false;
    livePaused = false;
    liveGatePending = false;
    liveTranscriptJob = null;
    liveJob = null;
    liveSessions = [liveDetail.transcription];
    asrTokenSet = true;
    await startLiveRecording();
    if (!captured) return { fatal: 'startLiveRecording did not start capture' };
    captured.message({ type: 'empty', skipped: 'no_speech_low_prob', speech_score: 0.04,
                       start: 1, end: 2, duration: 1 });
    const scored = document.getElementById('live-state').textContent;
    captured.message({ type: 'empty', skipped: 'no_speech_low_ratio' });
    const unscored = document.getElementById('live-state').textContent;
    return { scored: scored, unscored: unscored, recording: liveRecording };
  } finally {
    LiveCapture.start = originalStart;
  }
})()
""")])["empty"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertIn("no speech detected", result["scored"].lower())
        self.assertIn("4%", result["scored"])
        self.assertIn("no speech detected", result["unscored"].lower())
        self.assertNotIn("%", result["unscored"])
        self.assertTrue(result["recording"],
                        msg="a rejected turn must not stop the recording")

    def test_note_actions_disabled_while_recording_in_both_background_modes(self):
        result = self._run([("controls", """
(() => {
  const updateBtn = document.getElementById('live-update-btn');
  const rebuildBtn = document.getElementById('live-rebuild-btn');
  const deleteBtn = document.getElementById('live-delete-btn');
  const stateEl = document.getElementById('live-state');
  const record = { id: 't1', status: 'recording', segmentCount: 3 };
  const paused = { id: 't1', status: 'paused', segmentCount: 3 };
  const snap = () => ({
    update: updateBtn.disabled,
    rebuild: rebuildBtn.disabled,
    delete: deleteBtn.disabled,
    state: stateEl.textContent,
  });
  liveDetail = { transcription: record };
  liveJob = null;
  liveTranscriptJob = null;
  liveRecording = true;
  livePaused = false;
  liveGatePending = false;
  liveBackgroundSummarize = false;
  renderLiveControls(record);
  const recordingDefault = snap();
  liveBackgroundSummarize = true;
  renderLiveControls(record);
  const recordingBackground = snap();
  livePaused = true;
  renderLiveControls(record);
  const recordingPaused = snap();
  liveRecording = false;
  livePaused = false;
  liveBackgroundSummarize = false;
  liveDetail = { transcription: paused };
  liveTranscriptJob = { transcriptionId: 't1', status: 'done', phase: 'done' };
  renderLiveControls(paused);
  const pausedIdle = snap();
  liveTranscriptJob = { transcriptionId: 't1', status: 'running', phase: 'reconstructing' };
  renderLiveControls(paused);
  const pausedReconstructing = snap();
  liveTranscriptJob = { transcriptionId: 't1', status: 'done', phase: 'done' };
  liveGatePending = true;
  renderLiveControls(paused);
  const pausedGate = snap();
  return {
    recordingDefault: recordingDefault,
    recordingBackground: recordingBackground,
    recordingPaused: recordingPaused,
    pausedIdle: pausedIdle,
    pausedReconstructing: pausedReconstructing,
    pausedGate: pausedGate,
  };
})()
""")])["controls"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertTrue(result["recordingDefault"]["update"])
        self.assertTrue(result["recordingDefault"]["rebuild"])
        self.assertTrue(result["recordingBackground"]["update"])
        self.assertTrue(result["recordingBackground"]["rebuild"])
        self.assertTrue(result["recordingPaused"]["update"])
        self.assertTrue(result["recordingPaused"]["rebuild"])
        self.assertFalse(result["pausedIdle"]["update"])
        self.assertFalse(result["pausedIdle"]["rebuild"])
        self.assertFalse(result["pausedIdle"]["delete"])
        self.assertTrue(result["pausedReconstructing"]["update"])
        self.assertTrue(result["pausedReconstructing"]["rebuild"])
        self.assertTrue(result["pausedReconstructing"]["delete"])
        self.assertTrue(result["pausedGate"]["update"])
        self.assertTrue(result["pausedGate"]["rebuild"])

    def test_sse_reconnect_resyncs_active_transcript_job(self):
        result = self._run([("resync", """
(async () => {
  let instance = null;
  const gets = [];
  const OriginalEventSource = global.EventSource;
  const originalLog = console.log;
  const originalGet = api.get;
  global.EventSource = function (url) {
    this.url = url;
    this.readyState = 1;
    instance = this;
    this.addEventListener = function () {};
  };
  console.log = function () {};
  api.get = async function (url) {
    gets.push(String(url));
    return {
      transcription: { id: 't1', status: 'paused', segmentCount: 1 },
      segments: [],
      transcript: { text: 'fresh words', revision: 1, throughSeq: 1 },
      transcriptJob: { transcriptionId: 't1', status: 'done', phase: 'done',
                       revision: 1, error: null },
      note: null, job: null, backgroundSummarize: false,
    };
  };
  try {
    activeLiveTranscriptionId = 't1';
    liveRecording = false;
    livePaused = true;
    liveGatePending = false;
    liveBackgroundSummarize = false;
    liveJob = null;
    liveTranscriptJob = { transcriptionId: 't1', status: 'running',
                          phase: 'reconstructing', revision: 0 };
    liveDetail = {
      transcription: { id: 't1', status: 'paused', segmentCount: 1 },
      transcript: { text: '', revision: 0 },
      transcriptJob: liveTranscriptJob,
    };
    initSSE();
    instance.onopen();
    await new Promise(resolve => setTimeout(resolve, 0));
    return {
      gets: gets,
      job: liveTranscriptJob,
      state: document.getElementById('live-transcript-state').textContent,
      updateDisabled: document.getElementById('live-update-btn').disabled,
    };
  } finally {
    api.get = originalGet;
    global.EventSource = OriginalEventSource;
    console.log = originalLog;
  }
})()
""")])["resync"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertIn("live/transcriptions/t1", result["gets"])
        self.assertEqual(result["job"]["status"], "done")
        self.assertEqual(result["state"], "")
        self.assertFalse(result["updateDisabled"])

    def test_stale_detail_and_job_events_do_not_override_newer_sse(self):
        result = self._run([("stale", """
(async () => {
  const originalGet = api.get;
  let resolveFetch;
  api.get = function () {
    return new Promise(resolve => { resolveFetch = resolve; });
  };
  try {
    activeLiveTranscriptionId = 't1';
    liveRecording = false;
    livePaused = true;
    liveGatePending = false;
    liveBackgroundSummarize = false;
    liveJob = null;
    liveDetail = {
      transcription: { id: 't1', status: 'paused', segmentCount: 1 },
      transcript: { text: 'old words', revision: 3, throughSeq: 3 },
    };
    liveTranscriptJob = { transcriptionId: 't1', status: 'running',
                          phase: 'reconstructing', revision: 2 };
    renderLive();
    const pending = openLiveTranscription('t1', {
      force: true, silent: true, background: true,
    });
    onLiveTranscriptUpdated({
      transcriptionId: 't1',
      transcript: { text: 'newer sse', revision: 4, throughSeq: 4 },
    });
    onLiveTranscriptJob({
      transcriptionId: 't1', status: 'done', phase: 'done',
      revision: 4, error: null, finishedAt: '2026-12-18T11:00:00+00:00',
    });
    resolveFetch({
      transcription: { id: 't1', status: 'paused', segmentCount: 1 },
      segments: [],
      transcript: { text: 'stale detail', revision: 3, throughSeq: 3 },
      transcriptJob: { transcriptionId: 't1', status: 'running',
                       phase: 'reconstructing', revision: 3 },
      note: null, job: null, backgroundSummarize: false,
    });
    await pending;
    const afterDetail = {
      transcript: liveDetail.transcript,
      job: liveTranscriptJob,
      rendered: document.getElementById('live-reconstructed-transcript').textContent,
    };
    onLiveTranscriptJob({
      transcriptionId: 't1', status: 'queued', phase: 'queued',
      revision: 3,
    });
    onLiveTranscriptJob({
      transcriptionId: 't1', status: 'running', phase: 'reconstructing',
      revision: 3,
    });
    return {
      afterDetail: afterDetail,
      afterStaleEvents: liveTranscriptJob,
    };
  } finally {
    api.get = originalGet;
  }
})()
""")])["stale"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["afterDetail"]["transcript"]["revision"], 4)
        self.assertEqual(result["afterDetail"]["transcript"]["text"],
                         "newer sse")
        self.assertEqual(result["afterDetail"]["rendered"], "newer sse")
        self.assertEqual(result["afterDetail"]["job"]["status"], "done")
        self.assertEqual(result["afterStaleEvents"]["status"], "done")

    def test_non_gate_409_refreshes_instead_of_waiting_for_gate(self):
        result = self._run([("conflict", """
(async () => {
  const originalPost = api.post;
  const originalGet = api.get;
  const originalToast = toast;
  const originalToastApiError = toastApiError;
  const gets = [];
  const toasts = [];
  api.post = async function () {
    const err = new Error('A transcript reconstruction is running. Wait for it to finish.');
    err.status = 409;
    throw err;
  };
  api.get = async function (url) {
    gets.push(String(url));
    return {
      transcription: { id: 't1', status: 'paused', segmentCount: 1 },
      segments: [],
      transcript: { text: '', revision: 0, throughSeq: 0 },
      transcriptJob: { transcriptionId: 't1', status: 'running',
                       phase: 'reconstructing', revision: 0 },
      note: null, job: null, backgroundSummarize: false,
    };
  };
  toast = function (message) { toasts.push(String(message)); };
  toastApiError = function (err, fallback) {
    toasts.push(String((err && err.message) || fallback));
  };
  try {
    activeLiveTranscriptionId = 't1';
    liveRecording = false;
    livePaused = true;
    liveGatePending = false;
    liveBackgroundSummarize = false;
    liveJob = null;
    liveTranscriptJob = null;
    liveDetail = {
      transcription: { id: 't1', status: 'paused', segmentCount: 1 },
      transcript: { text: '', revision: 0 },
    };
    await summarizeLive();
    return {
      pending: liveGatePending,
      toasts: toasts,
      gets: gets,
      job: liveTranscriptJob,
    };
  } finally {
    api.post = originalPost;
    api.get = originalGet;
    toast = originalToast;
    toastApiError = originalToastApiError;
  }
})()
""")])["conflict"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertFalse(result["pending"])
        self.assertTrue(any("reconstruction is running" in message
                            for message in result["toasts"]))
        self.assertEqual(result["gets"], ["live/transcriptions/t1"])
        self.assertEqual(result["job"]["status"], "running")

    def test_notes_empty_hint_matches_pause_only_updates(self):
        self.assertIn("Pause or stop the recording to update the note.",
                      self.source)
        self.assertNotIn("Pause the recording, or press", self.source)


    def test_open_raw_edit_is_not_clobbered_by_transcript_sse(self):
        result = self._run([("edit", """
(() => {
  activeLiveTranscriptionId = 't1';
  liveDetail = {
    transcription: { id: 't1' },
    transcript: { text: 'old', revision: 1, throughSeq: 1 },
    segments: [{ id: 's1', text: 'raw words to edit', speaker: 'Ana', startSec: 0, endSec: 2 }],
  };
  liveEditingSegmentId = null;
  editLiveSegment('s1');
  const beforeHtml = document.getElementById('live-segments').innerHTML;
  onLiveTranscriptUpdated({ transcriptionId: 't1', transcript: { text: 'new transcript', revision: 2, throughSeq: 2 } });
  return {
    editingId: liveEditingSegmentId,
    beforeHtml: beforeHtml,
    afterHtml: document.getElementById('live-segments').innerHTML,
    segments: liveDetail.segments,
    rendered: document.getElementById('live-reconstructed-transcript').textContent,
  };
})()
""")])["edit"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["editingId"], "s1")
        self.assertIn("raw words to edit", result["beforeHtml"])
        self.assertIn("<textarea", result["beforeHtml"])
        self.assertEqual(result["afterHtml"], result["beforeHtml"])
        self.assertEqual(result["segments"][0]["text"], "raw words to edit")
        self.assertEqual(result["rendered"], "new transcript")



class NoteTemplateSelectionTests(unittest.TestCase):
    def test_note_job_uses_template_tool_when_none_selected(self):
        blocks = [
            {**block("b1", 1, 0, "We need to buy milk and send the deck.",
                     source_ids=["s1"]),
             "modifiedRevision": 1, "notedRevision": 0},
        ]
        harness = _NoteJobHarness(
            blocks,
            segments=[{**raw("s1", 0, "buy milk"), "reconstructedRevision": 1}],
            note={"id": "note-1", "name": "Live notes", "text": ""},
        )
        harness.note_template = None
        harness.simulate_template_selection = "todo_list"
        namespace = harness.namespace()
        public = harness.run_job(namespace)
        internal = namespace["_NOTE_JOBS"]["tr-1"]
        self.assertEqual(internal["status"], "done")
        self.assertEqual(harness.note_template, "todo_list")
        self.assertGreaterEqual(harness.template_tool_calls, 1)


class _FakeGate:
    """The slice of LivePriorityGate that `_guarded` touches, scripted.

    `blocked` answers `blocks_work` in order (then False), `register_answers`
    answers `register_llm_cancel` in order (then True), and every hook handed to
    the gate is kept so a test can assert it was cleared by identity.
    """

    def __init__(self, blocked=(), register_answers=()):
        self.blocked = list(blocked)
        self.register_answers = list(register_answers)
        self.registered = []
        self.cleared = []

    def blocks_work(self, user_id):
        return self.blocked.pop(0) if self.blocked else False

    def register_llm_cancel(self, user_id, callback):
        answer = self.register_answers.pop(0) if self.register_answers else True
        if answer:
            self.registered.append(callback)
        return answer

    def clear_llm_cancel(self, user_id, callback=None):
        self.cleared.append(callback)

    def begin_recording(self, user_id):
        """Invoke and clear every hook, as LivePriorityGate.begin_recording does."""
        callbacks, self.registered = list(self.registered), []
        for callback in callbacks:
            callback()


class BriefJobsTests(unittest.TestCase):
    """The brief's in-memory job registry and its audio-priority wrapper.

    `brief_jobs` is imported directly: it is stdlib-only at import time and
    resolves `brief_manager` and `LIVE_GATE` inside its functions, so this
    suite runs on a box with no fastapi, no httpx and no graph driver. The
    manager's `cached_brief` is pinned in `test_briefing.py` for the same
    reason.
    """

    def setUp(self):
        bj._BRIEF_JOBS.clear()
        self._wait = bj._WAIT_SECONDS
        bj._WAIT_SECONDS = 0

    def tearDown(self):
        bj._BRIEF_JOBS.clear()
        bj._WAIT_SECONDS = self._wait

    def _job(self, **extra):
        job = {"jobId": "j1", "userId": "u1", "kind": "client",
               "clientId": "c1", "contextId": "", "scopeId": "c1",
               "status": "queued", "phase": "", "detail": "", "rounds": 0,
               "degraded": False, "error": "", "startedAt": "",
               "updatedAt": "", "finishedAt": "", "task": None,
               "result": None}
        job.update(extra)
        return job

    # -- registry ---------------------------------------------------------

    def test_a_second_start_joins_the_running_job(self):
        fake = {"jobId": "j1", "userId": "u1", "status": "running"}
        bj._BRIEF_JOBS[("u1", "client", "c1")] = fake
        self.assertEqual(bj._running_job_for("u1", "client", "c1"), fake)

    def test_a_finished_job_is_not_joined(self):
        bj._BRIEF_JOBS[("u1", "client", "c1")] = {
            "jobId": "j1", "userId": "u1", "status": "done"}
        self.assertIsNone(bj._running_job_for("u1", "client", "c1"))

    def test_start_joins_a_running_job_instead_of_starting_a_second(self):
        fake = {"jobId": "j1", "userId": "u1", "kind": "client",
                "clientId": "c1", "contextId": "", "scopeId": "c1",
                "status": "running", "phase": "writing"}
        bj._BRIEF_JOBS[("u1", "client", "c1")] = fake
        kind, payload = asyncio.run(bj.start_brief_job("c1", "u1", refresh=True))
        self.assertEqual(kind, "job")
        self.assertEqual(payload["jobId"], "j1")
        self.assertEqual(len(bj._BRIEF_JOBS), 1)

    def test_a_fresh_cached_brief_returns_without_starting_a_job(self):
        cached = {"markdown": "# Brief", "degraded": False, "cached": True,
                  "scope": {"name": "C1"}, "name": "C1"}

        async def fake_cached(*args, **kwargs):
            return cached

        fake_manager = types.SimpleNamespace(cached_brief=fake_cached)
        with mock.patch.dict(sys.modules, {"brief_manager": fake_manager}):
            kind, payload = asyncio.run(bj.start_brief_job("c1", "u1"))
        self.assertEqual((kind, payload), ("result", cached))
        self.assertEqual(bj._BRIEF_JOBS, {})

    def test_start_creates_one_job_and_the_next_call_joins_it(self):
        async def fake_cached(*args, **kwargs):
            return None

        async def fake_run(job):
            return None

        fake_manager = types.SimpleNamespace(cached_brief=fake_cached)
        with mock.patch.dict(sys.modules, {"brief_manager": fake_manager}), \
                mock.patch.object(bj, "_run_brief_job", fake_run), \
                mock.patch.object(bj, "_announce", lambda job: None):
            async def scenario():
                first = await bj.start_brief_job("c1", "u1")
                second = await bj.start_brief_job("c1", "u1")
                return first, second

            first, second = asyncio.run(scenario())
        self.assertEqual(first[0], "job")
        self.assertEqual(first[1]["status"], "queued")
        self.assertEqual(second[1]["jobId"], first[1]["jobId"])
        self.assertEqual(len(bj._BRIEF_JOBS), 1)

    def test_refresh_skips_the_cache_but_still_joins(self):
        calls = []

        async def fake_cached(*args, **kwargs):
            calls.append(1)
            return {"markdown": "# old", "cached": True}

        fake_manager = types.SimpleNamespace(cached_brief=fake_cached)
        running = {"jobId": "j1", "userId": "u1", "kind": "client",
                   "clientId": "c1", "contextId": "", "scopeId": "c1",
                   "status": "running"}
        bj._BRIEF_JOBS[("u1", "client", "c1")] = running
        with mock.patch.dict(sys.modules, {"brief_manager": fake_manager}):
            kind, payload = asyncio.run(
                bj.start_brief_job("c1", "u1", refresh=True))
        self.assertEqual(calls, [], msg="refresh must not read the cache")
        self.assertEqual((kind, payload["jobId"]), ("job", "j1"))

    def test_pruning_drops_finished_jobs_first(self):
        for index in range(bj._BRIEF_JOBS_MAX - 2):
            bj._BRIEF_JOBS[("u1", "client", f"done-{index}")] = {
                "jobId": f"done-{index}", "status": "done",
                "finishedAt": f"2026-12-20T00:00:{index:02d}+00:00"}
        old_running = {"jobId": "run-old", "status": "running"}
        new_running = {"jobId": "run-new", "status": "running"}
        bj._BRIEF_JOBS[("u1", "client", "run-old")] = old_running
        bj._BRIEF_JOBS[("u1", "client", "run-new")] = new_running
        self.assertEqual(len(bj._BRIEF_JOBS), bj._BRIEF_JOBS_MAX)

        bj._prune()

        self.assertEqual(len(bj._BRIEF_JOBS), bj._BRIEF_JOBS_MAX - 1)
        self.assertIs(bj._BRIEF_JOBS[("u1", "client", "run-old")], old_running)
        self.assertIs(bj._BRIEF_JOBS[("u1", "client", "run-new")], new_running)
        self.assertNotIn(("u1", "client", "done-0"), bj._BRIEF_JOBS)

    def test_pruning_never_drops_a_running_job(self):
        for index in range(bj._BRIEF_JOBS_MAX):
            bj._BRIEF_JOBS[("u1", "client", f"run-{index}")] = {
                "jobId": f"run-{index}", "status": "running"}
        bj._prune()
        self.assertEqual(len(bj._BRIEF_JOBS), bj._BRIEF_JOBS_MAX)

    def test_resync_reads_a_running_job_without_starting_work(self):
        fake = {"jobId": "j1", "userId": "u1", "kind": "client",
                "clientId": "c1", "contextId": "", "scopeId": "c1",
                "status": "running", "phase": "gathering"}
        bj._BRIEF_JOBS[("u1", "client", "c1")] = fake
        kind, payload = asyncio.run(bj.brief_resync("c1", "u1"))
        self.assertEqual(kind, "job")
        self.assertEqual(payload["jobId"], "j1")

    def test_resync_returns_the_cached_brief_when_no_job_runs(self):
        cached = {"markdown": "# Brief", "cached": True}

        async def fake_cached(*args, **kwargs):
            return cached

        fake_manager = types.SimpleNamespace(cached_brief=fake_cached)
        with mock.patch.dict(sys.modules, {"brief_manager": fake_manager}):
            self.assertEqual(asyncio.run(bj.brief_resync("c1", "u1")),
                             ("result", cached))

    def test_resync_is_none_without_a_job_or_a_cached_brief(self):
        async def fake_cached(*args, **kwargs):
            return None

        fake_manager = types.SimpleNamespace(cached_brief=fake_cached)
        with mock.patch.dict(sys.modules, {"brief_manager": fake_manager}):
            self.assertEqual(asyncio.run(bj.brief_resync("c1", "u1")),
                             ("none", None))

    # -- public payload ---------------------------------------------------

    def test_public_payload_hides_the_task_and_user(self):
        payload = bj.brief_job_public(self._job(
            status="running", phase="writing", task=object()))
        self.assertNotIn("userId", payload)
        self.assertNotIn("task", payload)
        self.assertEqual(payload["phase"], "writing")
        self.assertNotIn("result", payload)

    def test_a_done_payload_carries_the_result_as_uncached(self):
        job = self._job(status="done", phase="done", result={
            "markdown": "# Brief", "degraded": True,
            "scope": {"name": "C1"}, "name": "C1", "cached": True})
        payload = bj.brief_job_public(job)
        self.assertEqual(payload["result"]["markdown"], "# Brief")
        self.assertTrue(payload["result"]["degraded"])
        self.assertFalse(payload["result"]["cached"],
                         msg="a job result is fresh by definition")

    # -- the job run ------------------------------------------------------

    def test_a_finished_job_announces_its_phases(self):
        seen = []

        async def fake_build(client_id, user_id, context_id=None, **kwargs):
            self.assertEqual((client_id, user_id), ("c1", "u1"))
            self.assertIsNone(context_id)
            self.assertTrue(kwargs["force"], msg="the job always rebuilds")
            kwargs["on_phase"]("gathering")
            kwargs["on_phase"]("writing")
            kwargs["on_phase"]("continuing")
            return {"markdown": "# Brief", "degraded": False,
                    "scope": {"name": "C1"}, "name": "C1"}

        fake_manager = types.SimpleNamespace(db_build_brief=fake_build)
        with mock.patch.dict(sys.modules, {"brief_manager": fake_manager}), \
                mock.patch.object(bj, "_gate", lambda: _FakeGate()), \
                mock.patch.object(
                    bj, "_announce",
                    lambda job: seen.append((job.get("status"),
                                             job.get("phase")))):
            job = self._job()
            asyncio.run(bj._run_brief_job(job))

        self.assertEqual(job["status"], "done")
        self.assertEqual(job["phase"], "done")
        self.assertFalse(job["degraded"])
        self.assertEqual(job["rounds"], 1, msg="one 'continuing' is one round")
        self.assertTrue(job["startedAt"] and job["finishedAt"])
        self.assertIn(("running", ""), seen)
        self.assertIn(("running", "gathering"), seen)
        self.assertEqual(bj.brief_job_public(job)["result"]["markdown"], "# Brief")

    def test_an_unexpected_error_ends_the_job_and_caches_nothing(self):
        async def boom(*args, **kwargs):
            raise RuntimeError("graph exploded")

        fake_manager = types.SimpleNamespace(db_build_brief=boom)
        with mock.patch.dict(sys.modules, {"brief_manager": fake_manager}), \
                mock.patch.object(bj, "_gate", lambda: _FakeGate()), \
                mock.patch.object(bj, "_announce", lambda job: None):
            job = self._job()
            asyncio.run(bj._run_brief_job(job))

        self.assertEqual(job["status"], "error")
        self.assertIn("graph exploded", job["error"])
        self.assertIsNone(job["result"])
        self.assertTrue(job["finishedAt"])
        self.assertNotIn("result", bj.brief_job_public(job))

    # -- the audio-priority wrapper --------------------------------------

    def test_a_cancelled_call_waits_and_is_redone(self):
        gate = _FakeGate(blocked=[True, True])
        runs = []

        async def work():
            runs.append(1)
            if len(runs) == 1:
                gate.registered[-1]()  # a recording begins mid-call
                raise asyncio.CancelledError()
            return "ok"

        job = self._job(phase="writing", detail="brief")
        phases = []
        with mock.patch.object(bj, "_gate", lambda: gate), \
                mock.patch.object(
                    bj, "_announce",
                    lambda job: phases.append(job.get("phase"))):
            result = asyncio.run(bj._guarded(job, work))

        self.assertEqual(result, "ok")
        self.assertEqual(len(runs), 2, msg="the cancelled call is redone")
        self.assertIn("waiting", phases)
        self.assertEqual(job["phase"], "writing",
                         msg="the previous non-waiting phase is restored")
        self.assertEqual(job["error"], "")
        self.assertIs(gate.cleared[0], gate.registered[0],
                      msg="the hook must be cleared by the same object it was "
                          "registered with")

    def test_a_cancellation_without_a_recording_is_raised(self):
        gate = _FakeGate()

        async def work():
            raise asyncio.CancelledError()

        job = self._job(phase="writing")
        with mock.patch.object(bj, "_gate", lambda: gate), \
                mock.patch.object(bj, "_announce", lambda job: None):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(bj._guarded(job, work))

        self.assertIs(gate.cleared[0], gate.registered[0])

    def test_a_refused_registration_waits_instead_of_running(self):
        # register_llm_cancel says False when audio started before the call;
        # the callable must not run until the gate lets it.
        gate = _FakeGate(blocked=[False, True], register_answers=[False, True])
        runs = []

        async def work():
            runs.append(1)
            return "ok"

        job = self._job(phase="writing")
        with mock.patch.object(bj, "_gate", lambda: gate), \
                mock.patch.object(bj, "_announce", lambda job: None):
            result = asyncio.run(bj._guarded(job, work))

        self.assertEqual(result, "ok")
        self.assertEqual(runs, [1])
        self.assertEqual(job["phase"], "writing")

    def test_one_gate_registration_per_build_survives_two_recordings(self):
        # A recording during a nested call used to consume the outer guard's
        # hook: the inner guard swallowed the cancellation and redid only its
        # own call, so the build was never redone and a second recording found
        # no hook at all. One registration for the whole build means every
        # recording cancels the build, which is then redone from fresh state.
        gate = _FakeGate()
        builds = []
        model_runs = []

        async def one_model_call():
            model_runs.append(1)
            if len(model_runs) < 3:
                gate.begin_recording("u1")
                raise asyncio.CancelledError()
            return "ok"

        async def fake_build(client_id, user_id, context_id=None, **kwargs):
            builds.append(kwargs)
            guard = kwargs.get("gate_hook") or (lambda fn: fn())
            await guard(one_model_call)

        fake_manager = types.SimpleNamespace(db_build_brief=fake_build)
        job = self._job()
        with mock.patch.dict(sys.modules, {"brief_manager": fake_manager}), \
                mock.patch.object(bj, "_gate", lambda: gate), \
                mock.patch.object(bj, "_announce", lambda job: None):
            asyncio.run(bj._run_brief_job(job))

        self.assertEqual(job["status"], "done")
        self.assertEqual(job["error"], "")
        self.assertEqual(len(builds), 3,
                         msg="each recording cancels the build and it is redone")
        self.assertEqual(len(model_runs), 3)
        self.assertTrue(all(kwargs.get("gate_hook") is None for kwargs in builds),
                        msg="the job guards the whole build once; no nested hooks")


if __name__ == "__main__":
    unittest.main()
