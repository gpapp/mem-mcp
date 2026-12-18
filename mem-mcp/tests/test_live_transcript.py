"""Tests for the dependency-light live transcript reconstruction helpers.

`live_transcript.py` imports only stdlib and the two pure helpers from
`live_notes.py`, so these tests **call** the shipping functions directly rather
than lifting them out of a module with database dependencies. Every property
pinned here is behavioural: the exact rendered paragraph format, what the
reconstruction prompt demands of the model, and which malformed block answers
the parser refuses instead of committing as speech.
"""

import json
import unittest

import live_notes as ln
import live_transcript as lt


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


if __name__ == "__main__":
    unittest.main()
