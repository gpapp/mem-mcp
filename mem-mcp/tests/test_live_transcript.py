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
import re
import types
import unittest
import uuid

import live_notes as ln
import live_transcript as lt
from test_live_notes import (
    _FakeDriver,
    _FakeResult,
    _lift_manager_function,
)


def _lift_manager_functions(names, **extra_globals):
    """Exec several top-level functions out of `live_manager.py` together.

    `live_manager` cannot be imported here (no web/DB dependencies), so the
    shipping bodies are lifted with `ast` into one namespace and **called**.
    Lifting them together lets helpers such as block JSON parsing resolve.
    """
    import ast
    from pathlib import Path

    path = (Path(__file__).resolve().parent.parent
            / "src/mem_mcp/api/live_manager.py")
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    wanted_names = set(names)
    wanted = [node for node in tree.body
              if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
              and node.name in wanted_names]
    missing = wanted_names - {node.name for node in wanted}
    if missing:
        raise AssertionError(
            f"live_manager.py has no top-level {sorted(missing)}")
    module = ast.Module(body=wanted, type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {"__builtins__": __builtins__}
    namespace.update(extra_globals)
    exec(compile(module, str(path), "exec"), namespace)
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
          source_ids=None):
    return {
        "id": block_id,
        "order": order,
        "speaker": speaker,
        "startSec": start,
        "endSec": start + 5 if end is None else end,
        "text": text,
        "sourceSegmentIds": list(source_ids or []),
        "modifiedRevision": 2,
        "notedRevision": 1,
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
        self.assertIn("sourceSegmentIds", prompt)
        self.assertIn("provided raw segment ids", prompt)
        self.assertIn('"blocks"', prompt)
        for key in ('"speaker"', '"startSec"', '"endSec"',
                    '"text"', '"sourceSegmentIds"'):
            self.assertIn(key, prompt)

    def test_build_prompt_includes_previous_context_and_raw_segment_lines(self):
        segments = [
            raw("seg-1", 5, "we meet Tuesday", speaker="Ana", end=12),
            raw("seg-2", 70, "sorry, Wednesday", speaker="Bo", end=75),
        ]
        prompt = lt.build_reconstruct_prompt("Earlier transcript text.", segments)
        self.assertIn("Earlier transcript text.", prompt)
        self.assertIn("id=seg-1", prompt)
        self.assertIn("[00:05-00:12]", prompt)
        self.assertIn("Ana: we meet Tuesday", prompt)
        self.assertIn("id=seg-2", prompt)
        self.assertIn("[01:10-01:15]", prompt)
        self.assertIn("Bo: sorry, Wednesday", prompt)
        self.assertIn('"blocks"', prompt)
        self.assertIn('"sourceSegmentIds"', prompt)

    def test_build_prompt_marks_missing_previous_transcript_as_none(self):
        prompt = lt.build_reconstruct_prompt("   ", [raw("seg-1", 0, "hello")])
        self.assertIn("(none)", prompt)
        self.assertIn("id=seg-1", prompt)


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
            if "SET seg.reconstructedRevision = $revision" in query:
                return _FakeResult(
                    single={"marked": len(params["segmentIds"])})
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
            through_seq=5, base_revision=2)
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
        self.assertIn("SET seg.reconstructedRevision = $revision", mark_query)
        self.assertIn("seg.id IN $segmentIds", mark_query)
        self.assertEqual(mark_params, {
            "id": "tr-1", "userId": "alice",
            "segmentIds": ["s1", "s2"], "revision": 3,
        })
        self.assertNotIn("seg.text", update_query + mark_query)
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
            ("db_mark_transcript_blocks_noted", "_parse_transcript_blocks"),
            _require_driver=lambda: driver,
            json=json,
            Optional=object,
        )
        return namespace["db_mark_transcript_blocks_noted"]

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
            if "RETURN t.reconstructedBlocks AS blocks" in query:
                return _FakeResult(single={"blocks": json.dumps(stored)})
            if "SET t.reconstructedBlocks = $blocks" in query:
                writes.append(params)
                return _FakeResult()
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
        write_query = driver.sessions[0].queries[-1][0]
        self.assertIn("SET t.reconstructedBlocks = $blocks", write_query)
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
            if "RETURN t.reconstructedBlocks AS blocks" in query:
                return _FakeResult(single={"blocks": json.dumps(stored)})
            if "SET t.reconstructedBlocks = $blocks" in query:
                writes.append(params)
                return _FakeResult()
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
        linked_rows = [{"id": "tr-1", "blocks": json.dumps(blocks)}]
        histories = []

        def handler(query, params):
            if "REMOVE seg.consumedBy, seg.consumedAt" in query:
                return _FakeResult(single={"released": 2})
            if "REMOVE t.noteId" in query:
                return _FakeResult(rows=linked_rows)
            if "SET t.reconstructedBlocks = $blocks" in query:
                return _FakeResult()
            raise AssertionError(query)

        driver = _FakeDriver(handler)
        namespace = _lift_manager_functions(
            ("release_note_segments", "_parse_transcript_blocks"),
            _require_driver=lambda: driver,
            json=json,
            clear_note_history=lambda tid: histories.append(tid),
        )
        released = namespace["release_note_segments"]("note-1", "alice")
        self.assertEqual(released, 2)
        self.assertEqual(histories, ["tr-1"])

        queries = driver.sessions[0].queries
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
        self.assertIn("t.reconstructedBlocks AS blocks", linked_query)
        update_params = queries[update_index][1]
        self.assertEqual(update_params["id"], "tr-1")
        self.assertEqual(update_params["userId"], "alice")
        saved = json.loads(update_params["blocks"])
        self.assertEqual([item["notedRevision"] for item in saved], [0, 0])
        joined = "\n".join(query for query, _ in queries)
        self.assertNotIn(":Fact", joined)

    def test_release_note_segments_tolerates_malformed_block_json(self):
        histories = []
        linked_rows = [{"id": "tr-1", "blocks": "{not json"}]

        def handler(query, params):
            if "REMOVE seg.consumedBy, seg.consumedAt" in query:
                return _FakeResult(single={"released": 1})
            if "REMOVE t.noteId" in query:
                return _FakeResult(rows=linked_rows)
            if "SET t.reconstructedBlocks = $blocks" in query:
                raise AssertionError("malformed blocks should not be rewritten")
            raise AssertionError(query)

        driver = _FakeDriver(handler)
        namespace = _lift_manager_functions(
            ("release_note_segments", "_parse_transcript_blocks"),
            _require_driver=lambda: driver,
            json=json,
            clear_note_history=lambda tid: histories.append(tid),
        )
        self.assertEqual(
            namespace["release_note_segments"]("note-1", "alice"), 1)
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
            if "SET t.reconstructedBlocks = $blocks" in query:
                if events is not None:
                    events.append(("writeBlocks", params["blocks"]))
                return _FakeResult()
            raise AssertionError(query)

        return _FakeDriver(handler)

    def _invalidate(self, driver, transcript, commit=None, events=None):
        calls = []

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
            return commit

        namespace = _lift_manager_functions(
            ("db_invalidate_transcript_segments",),
            _require_driver=lambda: driver,
            db_get_transcript=lambda tid, uid: transcript,
            db_commit_transcript_revision=fake_commit,
            json=json,
            Optional=object,
        )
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
        self.assertEqual(calls, [])
        self.assertEqual(result["transcript"]["revision"], 4)
        self.assertEqual(
            result["transcript"]["blocks"][0]["sourceSegmentIds"], ["s2"])

        reset_query, reset_params = driver.sessions[0].queries[0]
        self.assertIn("SET seg.reconstructedRevision = 0", reset_query)
        self.assertIn("REMOVE seg.consumedBy, seg.consumedAt", reset_query)
        self.assertIn("WHERE seg.id IN $segmentIds", reset_query)
        self.assertNotIn("seg.text", reset_query)
        self.assertNotIn("seg.speaker", reset_query)
        self.assertEqual(reset_params["segmentIds"], ["s1", "s2"])
        self.assertEqual(reset_params["id"], "tr-1")
        self.assertEqual(reset_params["userId"], "alice")

        write_query, write_params = driver.sessions[0].queries[1]
        self.assertIn("SET t.reconstructedBlocks = $blocks", write_query)
        self.assertNotIn("t.reconstructedText =", write_query)
        self.assertNotIn("t.reconstructedRevision =", write_query)
        saved = json.loads(write_params["blocks"])
        self.assertEqual(saved[0]["sourceSegmentIds"], ["s2"])
        self.assertEqual(saved[1]["sourceSegmentIds"], ["s3"])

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
        self.assertEqual(calls, [])
        self.assertEqual(
            result["transcript"]["blocks"][0]["sourceSegmentIds"], ["s2"])
        saved = json.loads(driver.sessions[0].queries[1][1]["blocks"])
        self.assertEqual(saved[0]["sourceSegmentIds"], ["s2"])
        self.assertEqual([event[0] for event in events],
                         ["reset", "writeBlocks"])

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


def reconstruct_reply(prompt, texts=None):
    """A valid reconstruction answer covering every raw id in the prompt."""
    ids = re.findall(r"^\d+\. id=(\S+)", prompt, re.M)
    blocks = []
    for sid in ids:
        blocks.append({
            "speaker": "Ana",
            "text": (texts or {}).get(sid, f"Corrected {sid}."),
            "sourceSegmentIds": [sid],
        })
    return json.dumps({"blocks": blocks})


class _TranscriptJobHarness:
    """In-memory graph, gate, LLM and event bus for the lifted job bodies."""

    def __init__(self, segments, *, transcript=None, llm_reply=None,
                 background=True, transcription_exists=True):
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
               included_segment_ids, through_seq, base_revision):
        self.commits.append({
            "transcription_id": transcription_id,
            "user_id": user_id,
            "blocks": copy.deepcopy(list(blocks or [])),
            "included_segment_ids": list(included_segment_ids or []),
            "through_seq": through_seq,
            "base_revision": base_revision,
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
        for segment in self.segments:
            if segment["id"] in wanted:
                segment["reconstructedRevision"] = new_revision
        return copy.deepcopy(self.transcript)

    async def publish(self, user_id, event_type, payload):
        self.events.append(
            (user_id, event_type, copy.deepcopy(payload)))

    def schedule(self, transcription_id, user_id):
        self.scheduled.append((transcription_id, user_id))

    async def fake_llm(self, prompt, system="", model="", num_predict=0,
                       timeout=0.0, options=None, tools=None, history=None,
                       return_message=False, label="", **kwargs):
        self.llm_calls.append({
            "prompt": prompt,
            "system": system,
            "model": model,
            "num_predict": num_predict,
            "options": options,
            "history": copy.deepcopy(history),
            "label": label,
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
            "LIVE_MODEL": "test-model",
            "LIVE_SAMPLING": dict(ln.LIVE_SAMPLING),
            "LIVE_SAMPLING_RETRY": dict(ln.LIVE_SAMPLING_RETRY),
            "LIVE_TOOL_ROUNDS": 0,
            "LIVE_CONTINUOUS_DEBOUNCE_MS": 0,
            "is_repeat_abort": ln.is_repeat_abort,
            "LiveNoteError": ln.LiveNoteError,
            "LiveNoteTooLong": ln.LiveNoteTooLong,
            "NoteJobDeferred": self.NoteJobDeferred,
            "RecordingActiveError": ln.RecordingActiveError,
            "get_llm_response": self.fake_llm,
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
            "db_commit_transcript_revision": self.commit,
            "db_clear_transcript_segment_consumption": self.clear_consumption,
            "RECONSTRUCT_SYSTEM_PROMPT": lt.RECONSTRUCT_SYSTEM_PROMPT,
            "render_reconstructed_text": lt.render_reconstructed_text,
            "context_tail_blocks": lt.context_tail_blocks,
            "build_reconstruct_prompt": lt.build_reconstruct_prompt,
            "parse_reconstruction_json": lt.parse_reconstruction_json,
            "segment_windows": ln.segment_windows,
            "live_output_budget": ln.live_output_budget,
            "_JOB_LOCK": threading.Lock(),
            "_TRANSCRIPT_JOBS": {},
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
        self.assertIn("id=s1", first_prompt)
        self.assertNotIn("id=s2", first_prompt)
        self.assertIn("id=s2", second_prompt)
        self.assertIn("id=s3", second_prompt)
        self.assertNotIn("id=s1", second_prompt)
        self.assertIn("[00:00] Ana: Corrected s1.", second_prompt)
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
            set(updates[0][1]), {"transcriptionId", "transcript"})
        self.assertEqual(updates[0][1]["transcriptionId"], "tr-1")
        first_transcript = updates[0][1]["transcript"]
        self.assertEqual(
            set(first_transcript),
            {"text", "revision", "updatedAt", "throughSeq"},
        )
        self.assertEqual(first_transcript["revision"], 1)
        self.assertEqual(first_transcript["throughSeq"], 1)
        self.assertEqual(
            first_transcript["text"], "[00:00] Ana: Corrected s1.")
        self.assertEqual(
            updates[1][1]["transcript"]["revision"], 2)
        self.assertEqual(
            updates[1][1]["transcript"]["throughSeq"], 3)
        self.assertIn(
            "Corrected s2.", updates[1][1]["transcript"]["text"])
        self.assertIn(
            "Corrected s3.", updates[1][1]["transcript"]["text"])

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
        self.assertIn("id=s1", mixed.llm_calls[0]["prompt"])
        self.assertNotIn("id=s2", mixed.llm_calls[0]["prompt"])
        self.assertIn("id=s2", mixed.llm_calls[1]["prompt"])
        self.assertNotIn("id=s1", mixed.llm_calls[1]["prompt"])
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


if __name__ == "__main__":
    unittest.main()
