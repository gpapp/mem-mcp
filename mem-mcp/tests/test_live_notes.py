"""Tests for the dependency-light Live notes helpers.

`live_notes.py` imports nothing from the app, so unlike most suites here these
tests **call** the shipping functions instead of lifting source segments. That
matters because every property worth guarding is behavioural: what the prompt
contains, which ids survive validation, and whether the generation counter
actually preempts a job are all invisible in the shape of the code.
"""

import types
import typing
import unittest
from unittest import mock

import live_notes as ln
import source_lookup


def seg(start, text, speaker="Ana", end=None):
    return {
        "startSec": start,
        "endSec": start + 5 if end is None else end,
        "speaker": speaker,
        "text": text,
    }


def _import_llm_harness():
    """Import `llm_harness` without the database drivers `common` pulls in.

    `llm_harness` imports `common`, which imports qdrant and neo4j, so a stub
    `common` is installed for the import and removed again afterwards - the
    same trick `test_llm_harness.py` uses. The transport is patched per test.
    """
    import sys
    if "llm_harness" not in sys.modules:
        stub = types.ModuleType("common")

        async def _unpatched(*args, **kwargs):  # pragma: no cover - guard
            raise AssertionError("the transport must be patched in every test")

        stub.get_llm_response = _unpatched
        previous = sys.modules.get("common")
        sys.modules["common"] = stub
        try:
            import llm_harness
        finally:
            if previous is not None:
                sys.modules["common"] = previous
            else:
                sys.modules.pop("common", None)
    return sys.modules["llm_harness"]


def harness_call_class(transport):
    """`LLMCall` whose run() uses `transport` as the model transport.

    The harness resolves `get_llm_response` from its module at call time, so
    the patch is scoped to the run instead of leaking into the next test.
    """
    harness = _import_llm_harness()

    class _TransportBoundCall(harness.LLMCall):
        async def run(self, sampling=None):
            with mock.patch.object(harness, "get_llm_response", transport):
                return await super().run(sampling)

    return _TransportBoundCall


def gui_functions(names, namespace, path="src/mem_mcp/api/gui.py"):
    """Exec selected top-level functions out of `path` into `namespace`.

    The module cannot be imported here (no fastapi, no database drivers), so the
    shipping functions are lifted with `ast` and **called**. A source assertion
    would not be able to tell a probe that checks the cheap endpoint from one
    that opens a socket, and that difference is the whole property below.
    """
    import ast
    source = source_lookup.read(path)
    tree = ast.parse(source)
    wanted = [n for n in tree.body
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
              and n.name in names]
    missing = set(names) - {n.name for n in wanted}
    if missing:
        raise AssertionError(f"{path} has no top-level {sorted(missing)}")
    module = ast.Module(body=wanted, type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, path, "exec"), namespace)
    return namespace


class ParagraphTests(unittest.TestCase):
    """A live turn is a fragment, so the transcript must be joined before use.

    asr-mcp ends a turn on 320 ms of silence, not at a sentence, so one spoken
    sentence arrives as several segments with no punctuation. Rendered one line
    per segment the model summarised captions and wrote run-on sentences with no
    sentence boundary to hang a decision on. Joining is a rendering: the rows,
    their ids and their `consumedBy` markers are untouched.
    """

    def test_consecutive_turns_from_one_speaker_become_one_paragraph(self):
        text = ln.format_segments([
            {"speaker": "Speaker 1", "startSec": 0,
             "text": "the tlp process has 180 submissions per year"},
            {"speaker": "Speaker 1", "startSec": 4,
             "text": "while the arb process handles over 300"},
        ])
        self.assertEqual(
            text,
            "[00:00] Speaker 1: The tlp process has 180 submissions per year. "
            "While the arb process handles over 300.")

    def test_a_speaker_change_starts_a_new_paragraph_with_its_own_time(self):
        runs = ln.segment_paragraphs([
            {"speaker": "Speaker 1", "startSec": 0, "text": "first"},
            {"speaker": "Speaker 2", "startSec": 7, "text": "second"},
        ])
        self.assertEqual([run[0] for run in runs], ["Speaker 1", "Speaker 2"])
        self.assertEqual(runs[1][1], 7.0,
                         msg="the second paragraph takes the time of its own "
                             "first turn, not the run before it")

    def test_a_trailing_comma_does_not_become_a_comma_full_stop(self):
        # ASR leaves clauses hanging on a comma; joining them verbatim produced
        # "over 300,. Because" in the prompt.
        text = ln.format_segments([
            {"speaker": "S", "startSec": 0, "text": "handles over 300,"},
            {"speaker": "S", "startSec": 1, "text": "which is a lot"},
        ])
        self.assertIn("over 300. Which is a lot", text)
        self.assertNotIn(",.", text)

    def test_an_already_punctuated_turn_is_not_double_stopped(self):
        text = ln.format_segments([
            {"speaker": "S", "startSec": 0, "text": 'he said "yes."'},
            {"speaker": "S", "startSec": 1, "text": "then left"},
        ])
        self.assertIn('"yes." Then left', text,
                      msg="a quote after the full stop must not become yes.\".")

    def test_a_silent_turn_does_not_split_the_run(self):
        # `empty` turns are asr-mcp's silence; a pause is not a new speaker.
        runs = ln.segment_paragraphs([
            {"speaker": "S", "startSec": 0, "text": "one"},
            {"speaker": "S", "startSec": 1, "text": "   "},
            {"speaker": "S", "startSec": 2, "text": "two"},
        ])
        self.assertEqual(len(runs), 1)
        self.assertIn("One. Two.", runs[0][2])

    def test_the_prompt_gets_the_joined_form(self):
        # The point of the change: the model reads prose, not captions.
        prompt = ln.build_live_prompt(
            None,
            [{"speaker": "Speaker 1", "startSec": 0, "text": "first part"},
             {"speaker": "Speaker 1", "startSec": 2, "text": "second part"}],
            [], [],
        )
        self.assertIn("[00:00] Speaker 1: First part. Second part.", prompt)
        self.assertEqual(prompt.count("Speaker 1:"), 1,
                         msg="one line per speaker run, not per turn")

    def test_a_leading_quote_or_digit_is_left_alone(self):
        self.assertEqual(ln._capitalise('"quoted'), '"Quoted')
        self.assertEqual(ln._capitalise("300 units"), "300 units",
                         msg="capitalising a number would be a typo, not a fix")


class PromptTests(unittest.TestCase):
    """The prompt is the only instruction the model gets, so it is pinned."""

    def setUp(self):
        self.segments = [seg(0, "We should migrate the PPC reports first."),
                         seg(65, "Jane Smith will own the cutover.")]
        self.referenced = [{"id": "f1", "name": "PPC migration", "text": "BODY-SECRET-1"}]
        self.candidates = [{"id": "f2", "name": "Jane Smith", "text": "BODY-SECRET-2"},
                           {"id": "f3", "name": "Cutover checklist", "text": "BODY-SECRET-3"}]
        self.note = {"name": "Kickoff", "text": "## Decisions\n- Migrate in May"}

    def prompt(self, **kwargs):
        values = {
            "note": self.note,
            "segments": self.segments,
            "referenced": self.referenced,
            "candidates": self.candidates,
            "client": "EPAM",
            "context": "PPC",
        }
        values.update(kwargs)
        return ln.build_live_prompt(**values)

    def test_prompt_includes_forced_language_directive_when_set(self):
        prompt = self.prompt(language="hu")
        self.assertIn("LANGUAGE DIRECTIVE", prompt)
        self.assertIn("Hungarian", prompt)
        self.assertIn("Write the note in Hungarian", prompt)
        self.assertNotIn("### LANGUAGE", prompt)
        for value in ("", "auto", None):
            self.assertNotIn("LANGUAGE DIRECTIVE",
                             self.prompt(language=value))

    def test_prompt_has_exactly_the_four_content_blocks(self):
        prompt = self.prompt()
        for heading in (ln.BLOCK_NOTE, ln.BLOCK_TRANSCRIPT,
                        ln.BLOCK_REFERENCES, ln.BLOCK_CANDIDATES):
            self.assertEqual(prompt.count(f"### {heading}"), 1)
        # A fifth heading is how an unreviewed block gets added.
        self.assertEqual(prompt.count("### "), 4)

    def test_fact_bodies_never_reach_the_prompt(self):
        prompt = self.prompt()
        self.assertNotIn("BODY-SECRET-1", prompt)
        self.assertNotIn("BODY-SECRET-2", prompt)
        self.assertNotIn("BODY-SECRET-3", prompt)

    def test_candidates_are_id_and_title_only(self):
        prompt = self.prompt()
        self.assertIn("- f2: Jane Smith", prompt)
        self.assertIn("- PPC migration", prompt)
        self.assertNotIn("- f1: PPC migration", prompt)

    def test_existing_note_title_and_text_are_included(self):
        prompt = self.prompt()
        self.assertIn("Kickoff", prompt)
        self.assertIn("Migrate in May", prompt)

    def test_client_and_project_are_named(self):
        prompt = self.prompt()
        self.assertIn("Client: EPAM", prompt)
        self.assertIn("Project: PPC", prompt)

    def test_missing_note_and_scope_have_explicit_placeholders(self):
        prompt = self.prompt(note=None, client="", context="")
        self.assertIn("(no note yet)", prompt)
        self.assertIn("(none identified)", prompt)
        self.assertIn("Scope: general recording", prompt)

    def test_general_recording_scope_is_not_client_filtered(self):
        prompt = self.prompt()
        self.assertNotIn("Scope: general recording", prompt)
        general = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("general recording", general)
        self.assertIn("do not filter by client or project", general)
        self.assertIn("cover every distinct topic", general)
        self.assertIn("from start to finish", general)
        self.assertIn("Do not repeat the note title as a heading", general)
        self.assertIn("never emit the same heading twice", general)
        self.assertIn("claims, examples, explanations", general)
        self.assertIn("or learn from", general)
        self.assertIn("garbled ASR words", general)

    def test_only_the_segments_passed_are_rendered(self):
        prompt = self.prompt(segments=[self.segments[1]])
        self.assertIn("Jane Smith will own", prompt)
        self.assertNotIn("migrate the PPC reports", prompt)

    def test_blank_segments_are_not_rendered_as_speech(self):
        prompt = self.prompt(segments=[seg(0, "  "), seg(10, "Real speech")])
        self.assertIn("Real speech", prompt)
        self.assertNotIn("[00:00] Ana:  \n", prompt)

    def test_the_prompt_demands_markdown_sections_and_paragraphs(self):
        # The structure is template-driven, but the base prompt must still
        # require structured Markdown (not a wall of text) and defer to the
        # template for the shape.
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("Write the note as Markdown", prompt)
        self.assertIn("NOTE TEMPLATE", prompt)
        self.assertIn("one thought per paragraph", prompt)
        self.assertIn("wall of text", prompt.lower())
        self.assertIn("distinct thoughts", prompt)

    def test_the_answer_shape_is_two_strings_and_a_list(self):
        # Production answered `"text": [{"paragraphs": []}]` on the retry: the
        # prompt said "one paragraph per thought" and the model built a
        # paragraph *structure* for a field that has to be one string.
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("`title` and `text` are **strings**", prompt)
        self.assertIn("never one entry per paragraph", prompt)
        self.assertIn('{"title": "...", "text": "...", "referencedFactIds": ["<id>"]}',
                      prompt)

    def test_an_empty_note_is_refused_as_the_answer(self):
        # The first window has no note, and "if a new section adds nothing,
        # return the note unchanged" was satisfied by returning "" -- which is
        # the note unchanged. The model returned an empty note twice and the
        # job failed with nothing written.
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("An empty note is never the answer", prompt)
        self.assertIn("when there is no note yet, these sections are what you "
                      "write it from", prompt)
        self.assertIn("pause boundaries", prompt)
        # Reported symptom: the note carried the rambling. The old prompt said
        # "incorporate every new section", which mandates exactly that -- an
        # instruction to summarise by topic has to say what to leave out.
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("meeting's topic", prompt)
        self.assertIn("small talk", prompt)
        self.assertIn("Summarise; do not transcribe", prompt)
        self.assertIn("If a new section adds nothing and the note already has text, "
                      "return the note unchanged", prompt)

    def test_the_candidate_list_is_not_a_checklist(self):
        # Reported symptom: a note linked its whole project scope. The list is
        # the scope; the prompt has to say that being in it is not evidence.
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("context rather than a checklist", prompt)
        self.assertIn("do not cite a fact merely because it belongs to the same "
                      "client or project", prompt)
        self.assertIn("do not cite the whole list", prompt)

    def test_the_prompt_asks_for_the_link_the_note_earns(self):
        # The opposite complaint followed: "most sections need no reference at
        # all" produced a note with `referencedFactIds: []` on a meeting that
        # was plainly about a listed record, so the fact carried metadata and
        # no links. The discouragement has to be paired with an instruction to
        # link what the note actually discusses.
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("Reference a fact whenever the note discusses or depends "
                      "on that record", prompt)
        self.assertIn("naming a listed record should link it", prompt)

    def test_the_answer_replaces_the_reference_list(self):
        # Without this sentence the model cannot know that pruning is allowed,
        # and the code would be dropping ids it expected to be unioned in.
        self.assertIn("replaces the current list", ln.LIVE_SYSTEM_PROMPT)
        self.assertIn("return the ones to keep", ln.BLOCK_REFERENCES)

    def test_the_model_is_told_the_input_is_a_transcript(self):
        # Reported symptom: a note carried "Dan Pyre is identified as
        # suspectable" -- a misheard name and a nonsense word presented as
        # findings. The model was never told the text is speech recognition, so
        # it had no licence to read through a homophone and no instruction to
        # drop what it could not resolve.
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("machine speech recognition", prompt)
        self.assertIn("mishears words", prompt)
        self.assertIn("sounds like", prompt,
                      msg="the licence to normalise is the point; without it the "
                          "model either keeps the garble or invents a meaning")
        self.assertIn("not inventing a fact", prompt,
                      msg="the permission has to be bounded, or it licenses "
                          "invention instead of correction")
        self.assertIn("leave it out", prompt)

    def test_every_sentence_must_carry_something(self):
        # The same note restated its own numbers three times and closed with a
        # hedged guess. Relevance at sentence granularity is a separate
        # instruction from relevance at topic granularity.
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("must carry something a reader would act on", prompt)
        self.assertIn("only restates another", prompt)
        self.assertIn("hedged commentary", prompt)

    def test_general_note_system_prompt_is_concise_thought_map_without_tools(self):
        prompt = ln.GENERAL_NOTE_SYSTEM_PROMPT
        self.assertIn("thoughts, concepts, topics and ideas spoken out loud",
                      prompt)
        self.assertIn("NOTE TEMPLATE", prompt)
        self.assertIn("Do not repeat the note title as a heading", prompt)
        self.assertIn("never emit the same heading twice", prompt)
        self.assertIn("not only a task list", prompt)
        self.assertIn("action items may be derived", prompt)
        self.assertIn("machine speech recognition", prompt)
        self.assertIn("leave it out", prompt)
        self.assertIn("Never invent facts", prompt)
        self.assertIn("EXISTING NOTE block is the current note", prompt)
        self.assertIn("return the complete updated note", prompt)
        self.assertIn("never only the new section", prompt)
        self.assertIn("do not drop earlier themes", prompt)
        self.assertIn('"title"', prompt)
        self.assertNotIn("lookup_fact", prompt)
        self.assertNotIn("get_note_block", prompt)
        self.assertIn("load_note_template", ln.note_system_prompt("", ""))
        self.assertEqual(
            ln.note_system_prompt("", ""),
            ln.GENERAL_NOTE_SYSTEM_PROMPT + ln.NOTE_TEMPLATE_INSTRUCTION)
        self.assertEqual(
            ln.note_system_prompt("EPAM", "PPC"),
            ln.LIVE_SYSTEM_PROMPT + ln.NOTE_TEMPLATE_INSTRUCTION)

    def test_general_template_groups_by_theme_with_context_points_implications(self):
        prompt = ln.NOTE_TEMPLATES["general"]["instructions"].lower()
        self.assertIn("## [theme name]", prompt)
        self.assertIn("major topic", prompt)
        self.assertIn("context & why", prompt)
        self.assertIn("key points", prompt)
        self.assertIn("implications", prompt)
        self.assertIn("merge non-linear mentions", prompt)

    def test_general_template_ends_with_action_items(self):
        # Structure now lives in the selected template; base prompt defers to it.
        prompt = ln.NOTE_TEMPLATES["general"]["instructions"]
        base = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("## Action items", prompt)
        self.assertIn("- [ ]", prompt)
        self.assertIn("No explicit action items captured", prompt)
        self.assertIn("NOTE TEMPLATE", base)

    def test_note_prompt_records_thoughts_topics_ideas_and_optional_actions(self):
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("thoughts, concepts, topics and ideas spoken out loud",
                      prompt)
        self.assertIn("topics discussed", prompt)
        self.assertIn("ideas, claims, examples, arguments and conclusions",
                      prompt)
        self.assertIn("action items may be derived", prompt)
        self.assertIn("not only a task list", prompt)
        self.assertIn("do not drop ideas merely because they are not decisions",
                      prompt)

    def test_general_recording_prompt_requires_full_coverage_and_no_duplicate_headings(self):
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("For a scoped client/project session", prompt)
        self.assertIn("podcast, talk, interview or personal note", prompt)
        self.assertIn("cover every distinct topic, claim, example and conclusion", prompt)
        self.assertIn("Do not repeat the note title as a heading", prompt)
        self.assertIn("never emit the same heading twice", prompt)
        self.assertIn("extend an existing section", prompt)
        self.assertIn("garbled ASR words", prompt)

    def test_timestamps_are_minutes_and_seconds(self):
        self.assertEqual(ln.format_timestamp(0), "00:00")
        self.assertEqual(ln.format_timestamp(65), "01:05")
        self.assertEqual(ln.format_timestamp(3661), "1:01:01")
        self.assertEqual(ln.format_timestamp(None), "00:00")


class CandidateTests(unittest.TestCase):
    def test_title_overlap_ranks_first(self):
        candidates = [{"id": "a", "name": "Annual budget"},
                      {"id": "b", "name": "Jane Smith"},
                      {"id": "c", "name": "Office move"}]
        ranked = ln.rank_fact_candidates(
            candidates, [seg(0, "Jane Smith raised the cutover risk.")], limit=3)
        self.assertEqual(ranked[0]["id"], "b")

    def test_verbatim_title_beats_token_overlap(self):
        candidates = [{"id": "a", "name": "Jane Smith"},
                      {"id": "b", "name": "Jane Smith cutover"}]
        ranked = ln.rank_fact_candidates(
            candidates, [seg(0, "We agreed Jane Smith cutover plan")], limit=2)
        self.assertEqual(ranked[0]["id"], "b")

    def test_referenced_ids_are_excluded_not_repeated(self):
        ranked = ln.rank_fact_candidates(
            [{"id": "a", "name": "Jane Smith"}], [], referenced_ids=["a"])
        self.assertEqual(ranked, [])

    def test_cap_is_applied_and_order_is_deterministic(self):
        candidates = [{"id": str(i), "name": f"Topic {i}"} for i in range(5)]
        ranked = ln.rank_fact_candidates(candidates, [], limit=2)
        self.assertEqual([item["id"] for item in ranked], ["0", "1"])

    def test_duplicate_ids_are_dropped(self):
        ranked = ln.rank_fact_candidates(
            [{"id": "a", "name": "One"}, {"id": "a", "name": "One again"}], [], limit=10)
        self.assertEqual(len(ranked), 1)

    def test_ranking_returns_titles_only(self):
        ranked = ln.rank_fact_candidates(
            [{"id": "a", "name": "Jane", "text": "SECRET"}], [], limit=10)
        self.assertEqual(ranked, [{"id": "a", "name": "Jane"}])

    def test_blank_candidates_are_ignored(self):
        self.assertEqual(ln.rank_fact_candidates([{"id": "", "name": ""}], []), [])


class ParseNoteTests(unittest.TestCase):
    ALLOWED = {"f1", "f2"}

    def parse(self, raw, existing=(), max_chars=1000):
        return ln.parse_note_json(raw, self.ALLOWED, existing, max_chars=max_chars)

    def test_fenced_json_is_accepted(self):
        result = self.parse('```json\n{"title":"T","text":"Body","referencedFactIds":["f1"]}\n```')
        self.assertEqual(result, {"title": "T", "text": "Body", "referencedFactIds": ["f1"]})

    def test_prose_around_the_object_is_ignored(self):
        result = self.parse('Here it is:\n{"title":"T","text":"Body"}\nThanks')
        self.assertEqual(result["text"], "Body")

    def test_unknown_fact_ids_are_dropped(self):
        result = self.parse('{"title":"T","text":"Body","referencedFactIds":["f1","nope"]}')
        self.assertEqual(result["referencedFactIds"], ["f1"])

    def test_the_answer_replaces_the_reference_list(self):
        # The old behaviour unioned existing ids in front, so a note that once
        # cited its whole project scope could never shed a link: the list only
        # ever grew. The model is told the field replaces the list, and the
        # facts it cites today are in the prompt, so dropping one is a choice
        # it made rather than an oversight.
        result = self.parse('{"title":"T","text":"Body","referencedFactIds":["f2"]}',
                            existing=["f1", "old"])
        self.assertEqual(result["referencedFactIds"], ["f2"])

    def test_an_empty_list_clears_the_references(self):
        result = self.parse('{"title":"T","text":"Body","referencedFactIds":[]}',
                            existing=["f1", "f2"])
        self.assertEqual(result["referencedFactIds"], [])

    def test_an_answer_without_the_key_keeps_the_existing_references(self):
        # "If a new section adds nothing, return the note unchanged" -- an
        # unchanged answer must not silently unlink everything.
        result = self.parse('{"title":"T","text":"Body"}', existing=["f1"])
        self.assertEqual(result["referencedFactIds"], ["f1"])

    def test_the_reference_count_is_capped(self):
        allowed = {f"f{i}" for i in range(20)}
        result = ln.parse_note_json(
            '{"title":"T","text":"Body","referencedFactIds":[%s]}'
            % ",".join('"f%d"' % i for i in range(20)),
            allowed, (), max_chars=1000,
        )
        self.assertEqual(len(result["referencedFactIds"]),
                         ln.LIVE_REFERENCE_LIMIT,
                         msg="the candidate list is the client scope; a note "
                             "citing all of it describes the project, not the meeting")

    def test_missing_title_defaults(self):
        self.assertEqual(self.parse('{"text":"Body"}')["title"], "Live notes")

    def test_long_title_is_truncated_but_text_is_not(self):
        title = "x" * 500
        result = self.parse('{"title":"%s","text":"Body"}' % title)
        self.assertEqual(len(result["title"]), ln.NOTE_TITLE_MAX_CHARS)

    def test_empty_text_is_refused(self):
        with self.assertRaises(ln.LiveNoteError):
            self.parse('{"title":"T","text":"   "}')

    def test_a_structured_text_field_is_refused_with_the_same_reason(self):
        # Production's retry answered `"text": [{"paragraphs": []}]`. The field
        # is one string; a paragraph *structure* is not a note, and accepting
        # it would store a JSON blob the reader then sees as text.
        with self.assertRaises(ln.LiveNoteError) as caught:
            self.parse('{"title":"T","text":[{"paragraphs":[]}]}')
        self.assertIn("no note text", str(caught.exception))

    def test_over_long_text_is_refused_rather_than_sliced(self):
        with self.assertRaises(ln.LiveNoteTooLong):
            self.parse('{"title":"T","text":"%s"}' % ("y" * 50), max_chars=20)

    def test_missing_json_is_refused(self):
        with self.assertRaises(ln.LiveNoteError):
            self.parse("I could not do that.")

    def test_invalid_json_is_refused(self):
        with self.assertRaises(ln.LiveNoteError):
            self.parse('{"title": "T", "text": }')

    def test_non_object_json_is_refused(self):
        with self.assertRaises(ln.LiveNoteError):
            self.parse('["not", "a", "note"]')

    def test_string_reference_is_accepted_as_one_id(self):
        result = self.parse('{"title":"T","text":"Body","referencedFactIds":"f1"}')
        self.assertEqual(result["referencedFactIds"], ["f1"])

    def test_non_list_references_are_ignored(self):
        result = self.parse('{"title":"T","text":"Body","referencedFactIds":{"a":1}}')
        self.assertEqual(result["referencedFactIds"], [])

    def test_duplicate_references_are_collapsed(self):
        result = self.parse('{"title":"T","text":"Body","referencedFactIds":["f1","f1"]}')
        self.assertEqual(result["referencedFactIds"], ["f1"])


class JsonObjectEscapeTests(unittest.TestCase):
    """A model writes Markdown, and Markdown is full of lone backslashes.

    `\\*`, `\\$` and friends are not JSON escapes, so the strict decoder
    rejects an otherwise complete answer. Tolerating them must not turn a
    truncated answer into a success: that one still has no complete object to
    parse.
    """

    def test_invalid_escape_is_tolerated(self):
        self.assertEqual(ln._json_object('{"text": "a\\eb"}'), {"text": "a\\eb"})

    def test_escaped_backslash_before_a_letter_is_kept(self):
        self.assertEqual(ln._json_object(r'{"text": "C:\\Users"}'),
                         {"text": "C:\\Users"})

    def test_doubled_backslash_before_markdown_is_kept(self):
        self.assertEqual(ln._json_object(r'{"text": "use \\* for emphasis"}'),
                         {"text": r"use \* for emphasis"})

    def test_unicode_escape_without_hex_digits_is_tolerated(self):
        self.assertEqual(ln._json_object(r'{"text": "a \underline b"}'),
                         {"text": r"a \underline b"})

    def test_valid_unicode_escape_is_kept(self):
        # `u` is a valid escape starter; only a `\u` without four hex digits
        # is doubled. Guards against corrupting a real `\uXXXX` escape.
        self.assertEqual(ln._json_object(r'{"text": "caf\u00e9"}'),
                         {"text": "café"})

    def test_truncated_json_still_fails(self):
        # Not a RED test: this already passed on the base commit. It guards the
        # sanitiser against becoming so tolerant that a cut-off answer parses.
        with self.assertRaises(ValueError) as caught:
            ln._json_object('{"text": "abc\\')
        self.assertIn("no JSON object", str(caught.exception))


class NoteResponseFormatTests(unittest.TestCase):
    """The answer contract is the one `parse_note_json` enforces."""

    def test_schema_matches_the_note_contract(self):
        schema = ln.build_note_response_format()
        self.assertEqual(schema["type"], "object")
        self.assertEqual(set(schema["required"]) - {"referencedFactIds"},
                         {"title", "text"})
        self.assertNotIn("referencedFactIds", schema["required"])
        self.assertEqual(schema["properties"]["referencedFactIds"],
                         {"type": "array", "items": {"type": "string"}})


class BudgetTests(unittest.TestCase):
    def test_budget_is_context_minus_prompt(self):
        result = ln.live_output_budget(27000, context_tokens=10000, min_predict=1000)
        self.assertTrue(result["ok"])
        self.assertEqual(result["prompt_tokens"], 9000)
        self.assertEqual(result["budget"], 1000)

    def test_floor_is_inclusive(self):
        self.assertTrue(ln.live_output_budget(
            27000, context_tokens=10000, min_predict=1000)["ok"])

    def test_one_token_below_the_floor_is_refused(self):
        result = ln.live_output_budget(27003, context_tokens=10000, min_predict=1000)
        self.assertFalse(result["ok"])
        self.assertEqual(result["budget"], 999)
        self.assertIn("MEM_LIVE_CONTEXT_TOKENS", result["reason"])

    def test_prompt_larger_than_context_is_refused_without_a_negative_budget(self):
        result = ln.live_output_budget(60000, context_tokens=10000, min_predict=1000)
        self.assertFalse(result["ok"])
        self.assertEqual(result["budget"], 0)

    def test_prompt_estimate_rounds_up(self):
        self.assertEqual(ln.estimate_prompt_tokens(1), 1)
        self.assertEqual(ln.estimate_prompt_tokens(0), 0)
        self.assertEqual(ln.estimate_prompt_tokens(4), 2)


class WindowTests(unittest.TestCase):
    def test_blank_segments_produce_no_windows(self):
        self.assertEqual(ln.segment_windows([]), [])
        self.assertEqual(ln.segment_windows([seg(0, "   ")]), [])

    def test_short_input_is_one_window(self):
        segments = [seg(0, "one"), seg(10, "two")]
        self.assertEqual(ln.segment_windows(segments, window=1000), [segments])

    def test_every_segment_appears_exactly_once_in_order(self):
        segments = [seg(i, "word " * 20) for i in range(8)]
        windows = ln.segment_windows(segments, window=100)
        flat = [item for window in windows for item in window]
        self.assertEqual(flat, segments)

    def test_no_segment_is_split_across_windows(self):
        segments = [seg(0, "x" * 200), seg(10, "y" * 50)]
        windows = ln.segment_windows(segments, window=100)
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0], [segments[0]])

    def test_oversize_segment_gets_its_own_window_instead_of_being_dropped(self):
        windows = ln.segment_windows([seg(0, "x" * 5000)], window=100)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0][0]["text"], "x" * 5000)


class PauseBoundaryTests(unittest.TestCase):
    """A thought ends where the speaker stopped, not where the characters ran out.

    asr-mcp ends a turn on 320 ms of sub-threshold audio, so its boundaries are
    sentencing, not thoughts. The only boundary that means anything to a note is
    the one the user made by pressing pause, and it is stored on the row by the
    WebSocket proxy (`db_set_segment_boundary`) because it cannot be derived
    afterwards: asr-mcp restarts its clock on every connection, so a gap in the
    timestamps is an artefact of reconnecting rather than evidence.
    """

    def test_a_pause_splits_a_paragraph_even_for_one_speaker(self):
        runs = ln.segment_paragraphs([
            {"speaker": "S", "startSec": 0, "text": "first thought",
             "boundary": True},
            {"speaker": "S", "startSec": 30, "text": "second thought"},
        ])
        self.assertEqual([run[2] for run in runs],
                         ["First thought.", "Second thought."],
                         msg="the same person starting a new thought is a new "
                             "paragraph; a speaker change is not required")

    def test_a_pause_shows_as_a_blank_line_in_the_transcript(self):
        text = ln.format_segments([
            {"speaker": "S", "startSec": 0, "text": "first", "boundary": True},
            {"speaker": "S", "startSec": 30, "text": "second"},
        ])
        self.assertIn("\n\n", text,
                      msg="a blank line is the only way a pause survives into "
                          "the prompt")

    def test_no_pause_means_no_blank_line(self):
        text = ln.format_segments([
            {"speaker": "S", "startSec": 0, "text": "first"},
            {"speaker": "S", "startSec": 4, "text": "second"},
        ])
        self.assertNotIn("\n\n", text)

    def test_a_pause_closes_a_window(self):
        segments = [dict(seg(0, "one"), boundary=True), seg(10, "two")]
        windows = ln.segment_windows(segments, window=10000)
        self.assertEqual(windows, [[segments[0]], [segments[1]]],
                         msg="the character budget had room for both; the "
                             "pause is what closed the window")

    def test_a_window_without_a_pause_stays_one_window(self):
        segments = [seg(0, "one"), seg(10, "two"), seg(20, "three")]
        self.assertEqual(ln.segment_windows(segments, window=10000), [segments])


class SegmentWindowPackingTests(unittest.TestCase):
    """A rebuild packs windows by size; block boundaries stop closing them."""

    def _segment(self, i, text, boundary=True):
        return {"id": f"s{i}", "text": text, "speaker": "S1",
                "startSec": i, "endSec": i + 1, "boundary": boundary}

    def test_boundary_still_closes_by_default(self):
        segments = [self._segment(i, "x" * 100) for i in range(3)]
        self.assertEqual(len(ln.segment_windows(segments, window=1000)), 3)

    def test_rebuild_packs_boundary_segments_into_one_window(self):
        segments = [self._segment(i, "x" * 100) for i in range(3)]
        windows = ln.segment_windows(segments, window=1000, close_on_boundary=False)
        self.assertEqual(len(windows), 1)
        self.assertEqual([s["id"] for s in windows[0]], ["s0", "s1", "s2"])

    def test_packing_opens_a_second_window_at_the_cap(self):
        segments = [self._segment(i, "x" * 400) for i in range(3)]
        windows = ln.segment_windows(segments, window=1000, close_on_boundary=False)
        self.assertEqual([[s["id"] for s in w] for w in windows],
                         [["s0", "s1"], ["s2"]])

    def test_packing_never_splits_a_segment(self):
        segments = [self._segment(0, "x" * 900), self._segment(1, "x" * 900)]
        windows = ln.segment_windows(segments, window=1000, close_on_boundary=False)
        self.assertEqual([[len(w), sum(len(s["text"]) for s in w)] for w in windows],
                         [[1, 900], [1, 900]])

    def test_rebuild_window_chars_floors_at_live_window(self):
        with mock.patch.object(ln, "LIVE_CONTEXT_TOKENS", 1000):
            self.assertEqual(ln.rebuild_window_chars(), ln.LIVE_WINDOW)

    def test_rebuild_window_chars_reserves_min_predict(self):
        chars = ln.rebuild_window_chars()
        self.assertLessEqual(
            ln.estimate_prompt_tokens(chars) + ln.LIVE_MIN_NUM_PREDICT,
            ln.LIVE_CONTEXT_TOKENS)
        # `<=` alone still passes when the reserve is zero, so pin the reserve:
        # without it the cap must grow by exactly the reserved chars.
        with mock.patch.object(ln, "REBUILD_RESERVE_TOKENS", 0):
            unreserved = ln.rebuild_window_chars()
        self.assertEqual(
            unreserved - chars,
            int(8192 * ln.LIVE_PROMPT_CHARS_PER_TOKEN),
            msg="the cap must actually subtract the 8192-token rebuild reserve")

    def test_note_predict_cap_covers_a_maximal_note(self):
        self.assertGreaterEqual(
            ln.note_predict_cap(),
            ln.estimate_prompt_tokens(ln.LIVE_NOTE_MAX_CHARS) + ln.LIVE_MIN_NUM_PREDICT)


class NoteBlockTests(unittest.TestCase):
    """The note is addressed by paragraph number, which is what the tools edit."""

    def test_paragraphs_are_the_blocks(self):
        self.assertEqual(ln.note_blocks("one\n\ntwo\n\nthree"),
                         ["one", "two", "three"])

    def test_rendering_numbers_the_paragraphs_for_the_model(self):
        self.assertEqual(ln.render_note_blocks("one\n\ntwo"),
                         "[1] one\n\n[2] two")

    def test_an_empty_note_says_so(self):
        self.assertEqual(ln.render_note_blocks(""), "(no note yet)")

    def test_a_replaced_block_leaves_the_others_alone(self):
        text = ln.replace_note_block("one\n\ntwo\n\nthree", 2, "TWO")
        self.assertEqual(ln.note_blocks(text), ["one", "TWO", "three"])

    def test_replacing_a_block_that_does_not_exist_is_refused(self):
        # "change paragraph 7 of a four-paragraph note" is a mistake; turning it
        # into an append would be a wrong edit dressed as a success.
        with self.assertRaises(ln.LiveNoteError) as caught:
            ln.replace_note_block("one", 7, "x")
        self.assertIn("1 paragraph", str(caught.exception))

    def test_an_empty_replacement_is_refused(self):
        with self.assertRaises(ln.LiveNoteError):
            ln.replace_note_block("one", 1, "   ")

    def test_appending_adds_one_paragraph(self):
        self.assertEqual(ln.append_note_block("one", "two"), "one\n\ntwo")

    def test_block_markers_are_stripped_before_storage(self):
        # The numbering is a tool address, not content: a model echoing it back
        # must not write `[2]` into the note.
        self.assertEqual(ln.strip_block_markers("[1] one\n[2] two"),
                         "one\ntwo")

    def test_parse_strips_markers_from_the_returned_note(self):
        result = ln.parse_note_json(
            '{"title": "T", "text": "[1] first\\n\\n[2] second",'
            ' "referencedFactIds": []}', set())
        self.assertEqual(result["text"], "first\n\nsecond")

    def test_the_prompt_shows_the_numbered_blocks(self):
        prompt = ln.build_live_prompt(
            {"name": "T", "text": "one\n\ntwo"}, [], [], [])
        self.assertIn("[1] one", prompt)
        self.assertIn("[2] two", prompt)


class ToolSchemaTests(unittest.TestCase):
    """The schemas are text here; the executors live in `live_jobs`."""

    def test_the_tools_are_offered(self):
        names = [tool["function"]["name"] for tool in ln.LIVE_TOOLS]
        self.assertEqual(sorted(names), [
            "append_note_block", "get_note_block", "lookup_fact",
            "replace_note_block",
        ])

    def test_every_schema_names_its_own_required_arguments(self):
        for tool in ln.LIVE_TOOLS:
            function = tool["function"]
            self.assertEqual(tool["type"], "function")
            self.assertTrue(function["description"])
            properties = function["parameters"]["properties"]
            for name in function["parameters"]["required"]:
                self.assertIn(name, properties,
                              msg=f"{function['name']} requires an argument "
                                  "it does not describe")

    def test_the_tool_round_budget_is_bounded(self):
        self.assertGreaterEqual(ln.LIVE_TOOL_ROUNDS, 1)
        self.assertLessEqual(ln.LIVE_TOOL_ROUNDS, 10,
                             msg="every round is a full prompt evaluation on a "
                                 "card ASR shares")

    def test_the_prompt_describes_every_tool(self):
        # A tool the prompt does not mention is a tool the model will not call.
        for name in ("lookup_fact", "get_note_block", "replace_note_block",
                     "append_note_block"):
            self.assertIn(name, ln.LIVE_SYSTEM_PROMPT)


class OffsetTests(unittest.TestCase):
    def test_offset_is_added_to_both_ends(self):
        result = ln.with_time_offset(seg(10, "hello", end=14), 100)
        self.assertEqual((result["startSec"], result["endSec"]), (110, 114))

    def test_negative_offset_is_clamped(self):
        result = ln.with_time_offset(seg(10, "hello"), -5)
        self.assertEqual(result["startSec"], 10)

    def test_original_is_not_mutated(self):
        original = seg(10, "hello")
        ln.with_time_offset(original, 100)
        self.assertEqual(original["startSec"], 10)

    def test_offset_list_preserves_order(self):
        result = ln.offset_segments([seg(0, "a"), seg(5, "b")], 60)
        self.assertEqual([item["startSec"] for item in result], [60, 65])


class OriginTests(unittest.TestCase):
    BASE = "https://mcp.example.test/mem-mcp"

    def test_same_origin_is_allowed_despite_the_mount_path(self):
        self.assertTrue(ln.origin_allowed("https://mcp.example.test", self.BASE))

    def test_case_and_trailing_slash_are_normalised(self):
        self.assertTrue(ln.origin_allowed("HTTPS://MCP.EXAMPLE.TEST/", self.BASE))

    def test_other_scheme_is_refused(self):
        self.assertFalse(ln.origin_allowed("http://mcp.example.test", self.BASE))

    def test_other_host_and_port_are_refused(self):
        self.assertFalse(ln.origin_allowed("https://evil.test", self.BASE))
        self.assertFalse(ln.origin_allowed("https://mcp.example.test:8443", self.BASE))

    def test_absent_origin_is_allowed_for_non_browser_clients(self):
        self.assertTrue(ln.origin_allowed("", self.BASE))
        self.assertTrue(ln.origin_allowed(None, self.BASE))

    def test_null_origin_is_refused(self):
        self.assertFalse(ln.origin_allowed("null", self.BASE))

    def test_relative_base_fails_closed_for_a_supplied_origin(self):
        self.assertFalse(ln.origin_allowed("https://evil.test", "/mem-mcp"))

    def test_request_origin_can_stand_in_for_a_relative_base(self):
        self.assertTrue(ln.origin_allowed(
            "https://mcp.example.test", "/mem-mcp", request_origin=self.BASE))

    def test_no_base_at_all_still_allows_an_absent_origin(self):
        self.assertTrue(ln.origin_allowed("", ""))
        self.assertFalse(ln.origin_allowed("https://evil.test", ""))


class PriorityGateTests(unittest.TestCase):
    def setUp(self):
        self.gate = ln.LivePriorityGate()

    def test_begin_marks_recording_and_increments_generation(self):
        first = self.gate.begin_recording("alice")
        second = self.gate.begin_recording("alice")
        self.assertTrue(self.gate.is_recording("alice"))
        self.assertEqual((first, second), (1, 2))
        self.assertEqual(self.gate.current_generation("alice"), 2)

    def test_assert_idle_raises_while_recording(self):
        self.gate.begin_recording("alice")
        with self.assertRaises(ln.RecordingActiveError):
            self.gate.assert_idle("alice")

    def test_end_recording_allows_work_again(self):
        self.gate.begin_recording("alice")
        self.gate.end_recording("alice")
        self.assertFalse(self.gate.is_recording("alice"))
        self.gate.assert_idle("alice")

    def test_begin_invokes_and_clears_the_llm_cancel_hook(self):
        calls = []
        self.assertTrue(self.gate.register_llm_cancel("alice", lambda: calls.append(1)))
        self.gate.begin_recording("alice")
        self.assertEqual(calls, [1])
        self.gate.end_recording("alice")
        self.gate.begin_recording("alice")
        self.assertEqual(calls, [1])

    def test_cancel_cannot_be_registered_while_recording(self):
        self.gate.begin_recording("alice")
        self.assertFalse(self.gate.register_llm_cancel("alice", lambda: None))

    def test_clear_only_removes_the_matching_hook(self):
        calls = []
        first = lambda: calls.append("first")
        second = lambda: calls.append("second")
        self.gate.register_llm_cancel("alice", first)
        self.gate.clear_llm_cancel("alice", second)
        self.gate.begin_recording("alice")
        self.assertEqual(calls, ["first"])

    def test_two_hooks_are_both_invoked(self):
        calls = []
        self.assertTrue(self.gate.register_llm_cancel("u1", lambda: calls.append("a")))
        self.assertTrue(self.gate.register_llm_cancel("u1", lambda: calls.append("b")))
        self.gate.begin_recording("u1")
        self.assertEqual(calls, ["a", "b"])

    def test_clearing_one_hook_keeps_the_other(self):
        calls = []
        a = lambda: calls.append("a")
        b = lambda: calls.append("b")
        self.gate.register_llm_cancel("u1", a)
        self.gate.register_llm_cancel("u1", b)
        self.gate.clear_llm_cancel("u1", b)
        self.gate.begin_recording("u1")
        self.assertEqual(calls, ["a"])

    def test_begin_clears_all_hooks(self):
        calls = []
        self.gate.register_llm_cancel("u1", lambda: calls.append("a"))
        self.gate.register_llm_cancel("u1", lambda: calls.append("b"))
        self.gate.begin_recording("u1")
        self.gate.end_recording("u1")
        self.gate.begin_recording("u1")
        self.assertEqual(sorted(calls), ["a", "b"])

    def test_clear_all_removes_every_hook(self):
        calls = []
        self.gate.register_llm_cancel("u1", lambda: calls.append("a"))
        self.gate.register_llm_cancel("u1", lambda: calls.append("b"))
        self.gate.clear_llm_cancel("u1")
        self.gate.begin_recording("u1")
        self.assertEqual(calls, [])

    def test_a_failing_hook_cannot_block_recording(self):
        def boom():
            raise RuntimeError("job bug")
        self.gate.register_llm_cancel("alice", boom)
        self.gate.begin_recording("alice")
        self.assertTrue(self.gate.is_recording("alice"))

    def test_a_failing_hook_does_not_suppress_a_later_hook(self):
        calls = []

        def boom():
            raise RuntimeError("job bug")

        def recorder():
            calls.append("ran")
        self.gate.register_llm_cancel("alice", boom)
        self.gate.register_llm_cancel("alice", recorder)
        self.gate.begin_recording("alice")
        self.assertEqual(calls, ["ran"])

    def test_users_are_isolated(self):
        self.gate.begin_recording("alice")
        self.assertFalse(self.gate.is_recording("bob"))
        self.gate.assert_idle("bob")

    def test_empty_user_is_refused(self):
        with self.assertRaises(ValueError):
            self.gate.begin_recording("")


    def test_live_stream_owner_survives_pause_and_blocks_other_browsers(self):
        self.assertTrue(self.gate.claim_live_stream(
            "alice", "tr-1", "mobile-session"))
        self.assertEqual(self.gate.live_stream_info("alice"), {
            "transcriptionId": "tr-1", "owner": "mobile-session"})
        # A second browser cannot claim the same account's live stream, even
        # after the recording gate itself is released by a pause.
        self.assertFalse(self.gate.claim_live_stream(
            "alice", "tr-1", "desktop-session"))
        self.gate.begin_recording("alice")
        self.gate.end_recording("alice")
        self.assertFalse(self.gate.is_recording("alice"))
        self.assertEqual(
            self.gate.live_stream_info("alice")["owner"], "mobile-session")
        self.assertFalse(self.gate.release_live_stream(
            "alice", "tr-1", "desktop-session"))
        self.assertTrue(self.gate.release_live_stream(
            "alice", "tr-1", "mobile-session"))
        self.assertIsNone(self.gate.live_stream_info("alice"))
        self.assertTrue(self.gate.claim_live_stream(
            "alice", "tr-1", "desktop-session"))

    def test_live_stream_claims_are_per_user(self):
        self.assertTrue(self.gate.claim_live_stream(
            "alice", "tr-1", "mobile-session"))
        self.assertTrue(self.gate.claim_live_stream(
            "bob", "tr-2", "bob-session"))
        self.assertEqual(
            self.gate.live_stream_info("bob")["owner"], "bob-session")


class BackgroundSummarizeTests(unittest.TestCase):
    """MEM_LIVE_BACKGROUND_SUMMARIZE=1 lets note jobs run while audio flows."""

    def test_background_gate_allows_work_while_recording(self):
        gate = ln.LivePriorityGate(background_summarize=True)
        calls = []
        self.assertTrue(gate.register_llm_cancel("alice", lambda: calls.append(1)))
        gen = gate.current_generation("alice")
        gate.begin_recording("alice")
        self.assertTrue(gate.is_recording("alice"))
        gate.assert_idle("alice")  # must not raise in background mode
        self.assertTrue(gate.register_llm_cancel("alice", lambda: None))
        self.assertEqual(calls, [], "recording must not cancel a background LLM call")
        self.assertEqual(gate.current_generation("alice"), gen,
                         "recording must not invalidate a background job's generation")
        self.assertFalse(gate.blocks_work("alice"))

    def test_default_gate_still_blocks_work_while_recording(self):
        gate = ln.LivePriorityGate()
        gate.begin_recording("alice")
        with self.assertRaises(ln.RecordingActiveError):
            gate.assert_idle("alice")
        self.assertTrue(gate.blocks_work("alice"))

    def test_still_current_accepts_a_recording_job_in_background_mode(self):
        import types as _types
        gate = ln.LivePriorityGate(background_summarize=True)
        fn = _lift_manager_function("_still_current", LIVE_GATE=gate)
        job = {"userId": "alice", "generation": gate.current_generation("alice")}
        gate.begin_recording("alice")
        self.assertTrue(fn(job))

    def test_unload_live_model_is_skipped_in_background_mode(self):
        import asyncio
        import types as _types
        called = []
        mem = _types.SimpleNamespace(
            LIVE_UNLOAD_ON_RECORD=True,
            LIVE_BACKGROUND_SUMMARIZE=True,
            LARGE_MODEL="granite3.3:2b", LARGE_LLM_URL="http://ollama:11434",
            logger=_types.SimpleNamespace(info=lambda *a: None,
                                          warning=lambda *a: None),
        )
        async def fetch(*a, **k):
            called.append("fetch")
            return {"models": []}
        async def unload(*a, **k):
            called.append("unload")
        mem.fetch_ollama_status = fetch
        mem.unload_ollama_model = unload
        ns = {"mem": mem, "asyncio": asyncio}
        gui_functions({"_unload_live_model"}, ns,
                      path="src/mem_mcp/api/routes_live.py")
        asyncio.run(ns["_unload_live_model"]())
        self.assertEqual(called, [])

    def test_live_detail_exposes_background_summarize_flag(self):
        import types as _types
        mem = _types.SimpleNamespace(
            LIVE_BACKGROUND_SUMMARIZE=True,
            repair_stale_recording_status=lambda r, u: r,
            db_get_transcription=lambda tid, uid: {"id": tid},
            db_get_note_for_transcription=lambda tid, uid: None,
            db_list_segments=lambda tid, uid: [],
            note_job_status=lambda tid, uid: {"status": "idle"},
            db_get_transcript=lambda tid, uid: {"text": "", "revision": 0,
                                                "throughSeq": 0,
                                                "updatedAt": None},
            transcript_job_status=lambda tid, uid: {"status": "idle"},
        )
        ns = {"mem": mem}
        gui_functions({"_live_detail"}, ns,
                      path="src/mem_mcp/api/routes_live.py")
        out = ns["_live_detail"]("t1", "alice")
        self.assertTrue(out["backgroundSummarize"])
        self.assertEqual(out["transcript"],
                         {"text": "", "revision": 0, "updatedAt": None,
                          "throughSeq": 0})
        self.assertEqual(out["transcriptJob"], {"status": "idle"})

    def test_dashboard_uses_background_summarize_flag(self):
        import test_share_endpoints
        body = source_lookup.dashboard_source()
        self.assertIn("backgroundSummarize", body)
        self.assertIn("liveBackgroundSummarize", body)


class ContinuousSchedulerTests(unittest.TestCase):
    """Stored segments schedule at most one debounced transcript job."""

    SOURCES = (
        "mem-mcp/src/mem_mcp/api/live_jobs.py",
        "mem-mcp/src/mem_mcp/api/live_pipeline.py",
    )

    def _lift(self, *, background=True, debounce=0,
              start_transcript_job=None, start_note_job=None,
              logger=None, extra=None):
        import ast
        import asyncio
        import threading
        import test_share_endpoints

        names = {
            "notify_live_segments_stored",
            "_continuous_after_debounce",
            "_kick_continuous_job",
            "_schedule_continuous_if_dirty",
            "_run_note_job",
            "clear_continuous_state",
        }
        wanted = []
        found = set()
        for relpath in self.SOURCES:
            try:
                source = test_share_endpoints._read(relpath)
            except FileNotFoundError:
                self.fail(f"lift source does not exist: {relpath}")
            tree = ast.parse(source)
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and node.name in names and node.name not in found:
                    wanted.append((relpath, node))
                    found.add(node.name)
        missing = names - found
        if missing:
            self.fail(
                f"{list(self.SOURCES)} has no top-level {sorted(missing)}")
        warnings = []
        if logger is None:
            logger = types.SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda *a, **k: warnings.append((a, k)),
                error=lambda *a, **k: warnings.append((a, k)),
            )
        namespace = {
            "__builtins__": __builtins__,
            "asyncio": asyncio,
            "threading": threading,
            "LIVE_BACKGROUND_SUMMARIZE": background,
            "LIVE_CONTINUOUS_DEBOUNCE_MS": debounce,
            "_CONTINUOUS": {},
            "_CONTINUOUS_LOCK": threading.Lock(),
            "_JOB_LOCK": threading.Lock(),
            "_NOTE_JOBS": {},
            "_TRANSCRIPT_JOBS": {},
            "LiveNoteTooLong": ln.LiveNoteTooLong,
            "logger": logger,
            "start_note_job": start_note_job or (lambda *a: None),
            "start_transcript_job": start_transcript_job or (lambda *a: None),
        }
        if extra:
            namespace.update(extra)
        for relpath, node in wanted:
            module = ast.Module(body=[node], type_ignores=[])
            ast.fix_missing_locations(module)
            exec(compile(module, relpath, "exec"), namespace)
        namespace["warnings"] = warnings
        return namespace

    def test_default_mode_notification_is_a_noop(self):
        import asyncio
        lib = self._lift(background=False)

        async def scenario():
            before = len(asyncio.all_tasks())
            result = await lib["notify_live_segments_stored"]("t1", "alice")
            after = len(asyncio.all_tasks())
            return result, dict(lib["_CONTINUOUS"]), after - before

        result, entries, task_delta = asyncio.run(scenario())
        self.assertFalse(result)
        self.assertEqual(entries, {})
        self.assertEqual(task_delta, 0)

    def test_notifications_coalesce_into_one_debounce_and_one_job(self):
        import asyncio
        started = []
        note_started = []
        lib = self._lift(
            background=True, debounce=0,
            start_transcript_job=lambda *args: started.append(args),
            start_note_job=lambda *args: note_started.append(args),
        )

        async def scenario():
            notify = lib["notify_live_segments_stored"]
            self.assertTrue(await notify("t1", "alice"))
            self.assertTrue(await notify("t1", "alice"))
            self.assertTrue(await notify("t1", "alice"))
            entry = lib["_CONTINUOUS"]["t1"]
            self.assertTrue(entry["dirty"])
            self.assertIsNotNone(entry["timer"])
            await entry["timer"]

        asyncio.run(scenario())
        self.assertEqual(started, [("t1", "alice")])
        self.assertEqual(note_started, [],
                         msg="continuous scheduling targets transcript jobs")
        self.assertFalse(lib["_CONTINUOUS"]["t1"]["dirty"])
        self.assertIsNone(lib["_CONTINUOUS"]["t1"]["timer"])

    def test_a_firing_timer_does_not_start_while_a_job_is_active(self):
        import asyncio
        started = []
        lib = self._lift(
            background=True, debounce=0,
            start_transcript_job=lambda *args: started.append(args),
        )

        async def scenario():
            lib["_TRANSCRIPT_JOBS"]["t1"] = {
                "userId": "alice", "status": "running"}
            await lib["notify_live_segments_stored"]("t1", "alice")
            await lib["_CONTINUOUS"]["t1"]["timer"]
            self.assertEqual(started, [])
            self.assertTrue(lib["_CONTINUOUS"]["t1"]["dirty"])
            self.assertIsNone(lib["_CONTINUOUS"]["t1"]["timer"])

            lib["_TRANSCRIPT_JOBS"].pop("t1")
            lib["_schedule_continuous_if_dirty"]("t1", "alice")
            timer = lib["_CONTINUOUS"]["t1"]["timer"]
            self.assertIsNotNone(timer)
            await timer
            self.assertEqual(started, [("t1", "alice")])
            self.assertFalse(lib["_CONTINUOUS"]["t1"]["dirty"])

        asyncio.run(scenario())

    def test_a_job_finishing_resumes_dirty_work(self):
        import asyncio
        started = []
        note_started = []
        scheduler_calls = []
        lib = self._lift(
            background=True, debounce=0,
            start_transcript_job=lambda *args: started.append(args),
            start_note_job=lambda *args: note_started.append(args),
        )

        async def refresh(job):
            with lib["_CONTINUOUS_LOCK"]:
                entry = lib["_CONTINUOUS"].setdefault(
                    "t1", {"userId": "alice", "dirty": False, "timer": None},
                )
                entry["dirty"] = True

        original_schedule = lib["_schedule_continuous_if_dirty"]

        def schedule_spy(transcription_id, user_id):
            scheduler_calls.append((transcription_id, user_id))
            return original_schedule(transcription_id, user_id)

        class _NullLock:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *exc):
                return False

        class _Gate:
            def current_generation(self, user_id):
                return 1

            def is_recording(self, user_id):
                return True

        def fake_set_job(job, status=None, phase=None, error=None,
                         recording=None):
            if status is not None:
                job["status"] = status
            if phase is not None:
                job["phase"] = phase
            if error is not None:
                job["error"] = error
            if recording is not None:
                job["recording"] = bool(recording)

        lib.update({
            "_refresh_note": refresh,
            "_user_lock": lambda user_id: _NullLock(),
            "_still_current": lambda job: True,
            "LIVE_GATE": _Gate(),
            "_set_job": fake_set_job,
            "_safe_transcription_status": lambda *args: None,
            "_now": lambda: "now",
            "NoteJobDeferred": type("NoteJobDeferred", (RuntimeError,), {}),
            "RecordingActiveError": ln.RecordingActiveError,
            "_schedule_continuous_if_dirty": schedule_spy,
        })
        job = {
            "transcriptionId": "t1",
            "userId": "alice",
            "status": "queued",
            "phase": "queued",
            "generation": 1,
            "baseStatus": "recording",
            "task": object(),
        }

        async def scenario():
            lib["_NOTE_JOBS"]["t1"] = job
            await lib["_run_note_job"](job)
            self.assertIsNone(job["task"])
            await asyncio.sleep(0.02)
            return job["status"]

        status = asyncio.run(scenario())
        self.assertEqual(status, "done")
        self.assertEqual(scheduler_calls, [("t1", "alice")])
        self.assertEqual(started, [("t1", "alice")])
        self.assertEqual(note_started, [],
                         msg="a finishing note job starts a transcript job")
        self.assertFalse(lib["_CONTINUOUS"]["t1"]["dirty"])

    def test_start_errors_are_logged_not_raised(self):
        for error_cls in (ValueError, ln.LiveNoteTooLong, RuntimeError):
            with self.subTest(error=error_cls.__name__):
                def raiser(*args, _cls=error_cls):
                    raise _cls("cannot start")

                lib = self._lift(background=True,
                                 start_transcript_job=raiser)
                lib["_CONTINUOUS"]["t1"] = {
                    "userId": "alice", "dirty": True, "timer": None,
                }
                lib["_kick_continuous_job"]("t1", "alice")
                self.assertTrue(lib["warnings"])
                self.assertFalse(lib["_CONTINUOUS"]["t1"]["dirty"])

    def test_clearing_continuous_state_drops_entry_and_cancels_timer(self):
        import asyncio
        started = []
        lib = self._lift(
            background=True, debounce=60000,
            start_transcript_job=lambda *args: started.append(args),
        )

        async def scenario():
            await lib["notify_live_segments_stored"]("t1", "alice")
            timer = lib["_CONTINUOUS"]["t1"]["timer"]
            self.assertIsNotNone(timer)
            lib["clear_continuous_state"]("t1")
            self.assertNotIn("t1", lib["_CONTINUOUS"])
            try:
                await timer
            except asyncio.CancelledError:
                pass
            self.assertTrue(timer.cancelled())

        asyncio.run(scenario())
        self.assertEqual(started, [])


class _FakeResult:
    def __init__(self, rows=None, single=None):
        self._rows = rows or []
        self._single = single

    def single(self):
        return self._single

    def data(self):
        return list(self._rows)


class _FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, query, **params):
        self.queries.append((query, params))
        return self.handler(query, params)


class _FakeDriver:
    def __init__(self, handler):
        self.handler = handler
        self.sessions = []

    def session(self):
        session = _FakeSession(self.handler)
        self.sessions.append(session)
        return session

    @property
    def queries(self):
        return [query for session in self.sessions for query, _ in session.queries]


_LIFT_SOURCES = (
    "src/mem_mcp/api/live_manager.py",
    "src/mem_mcp/api/live_jobs.py",
    "src/mem_mcp/api/live_storage.py",
    "src/mem_mcp/api/live_pipeline.py",
)


def _lift_manager_function(name, **extra_globals):
    """Exec one function out of the live_manager sources with stubs for its imports.

    `live_manager` imports `common`, which imports `httpx`, so it cannot be
    imported on a machine with no web dependencies. Lifting the single function
    keeps the real body under test rather than a copy of it. Sources are tested
    in order; the first defining `name` wins.
    """
    import ast
    import os
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    trees = []
    for relpath in _LIFT_SOURCES:
        path = os.path.join(base, relpath)
        if not os.path.isfile(path):
            raise AssertionError(f"lift source does not exist: {relpath}")
        with open(path, "r", encoding="utf-8") as handle:
            trees.append((path, ast.parse(handle.read())))
    node = None
    path = None
    for path, tree in trees:
        node = next((n for n in tree.body
                     if isinstance(n, ast.FunctionDef) and n.name == name), None)
        if node is not None:
            break
    if node is None:
        raise AssertionError(
            f"no top-level {[name]} in {list(_LIFT_SOURCES)}")
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {"__builtins__": __builtins__}
    namespace.update(extra_globals)
    exec(compile(module, path, "exec"), namespace)
    return namespace[name]


class SegmentStorageTests(unittest.TestCase):
    """The L4 invariants that are about *not* writing somewhere.

    A segment edit must not rewrite the note, and deleting a segment must not
    delete the note. Both are properties of which nodes a query names, so the
    tests inspect the queries the real function issued.
    """

    def _node(self):
        return {"id": "seg-1", "transcriptionId": "tr-1", "seq": 1,
                "startSec": 0.0, "endSec": 4.0, "speaker": "Ana",
                "text": "We should migrate PPC first."}

    def test_a_segment_edit_never_touches_a_note_fact(self):
        node = self._node()
        driver = _FakeDriver(lambda query, params: _FakeResult(single={"seg": node}))
        update = _lift_manager_function(
            "db_update_segment",
            _require_driver=lambda: driver,
            _segment_dict=lambda value: value,
            Optional=object,
        )
        result = update("tr-1", "seg-1", "alice",
                        text="We should migrate PPC reports first.")
        self.assertEqual(result["text"], "We should migrate PPC first.")
        joined = "\n".join(driver.queries)
        self.assertIn("seg.text = coalesce", joined)
        self.assertIn("seg.editedAt", joined)
        self.assertNotIn(":Fact", joined)
        self.assertNotIn("REFERENCES", joined)
        self.assertNotIn("consumedBy", joined)

    def test_open_segment_update_extends_text_without_an_edit_marker(self):
        node = self._node()
        driver = _FakeDriver(
            lambda query, params: _FakeResult(single={"seg": node}))
        update = _lift_manager_function(
            "db_update_open_segment",
            _require_driver=lambda: driver,
            _segment_dict=lambda value: value,
            Optional=object,
        )
        result = update("tr-1", "alice", "seg-1",
                        "We should migrate PPC first. New words.", 5.5, "You")
        self.assertEqual(result["id"], "seg-1")
        joined = "\n".join(driver.queries)
        self.assertIn("seg.text = $text", joined)
        self.assertIn("seg.endSec", joined)
        self.assertIn("seg.reconstructedRevision = 0", joined)
        self.assertNotIn("seg.editedAt", joined)
        self.assertNotIn(":Fact", joined)

    def test_marking_a_segment_dirty_touches_only_its_reconstruction_revision(self):
        driver = _FakeDriver(
            lambda query, params: _FakeResult(single={"n": 1}))
        dirty = _lift_manager_function(
            "db_mark_segment_dirty",
            _require_driver=lambda: driver,
        )
        self.assertTrue(dirty("tr-1", "alice", "seg-1"))
        self.assertIn("SET seg.reconstructedRevision = 0",
                      "\n".join(driver.queries))

    def test_deleting_a_segment_cannot_delete_the_note(self):
        driver = _FakeDriver(
            lambda query, params: _FakeResult(single={"n": 1})
            if "RETURN count(seg)" in query else _FakeResult()
        )
        delete = _lift_manager_function(
            "db_delete_segment",
            _require_driver=lambda: driver,
            Optional=object,
        )
        self.assertTrue(delete("tr-1", "seg-1", "alice"))
        joined = "\n".join(driver.queries)
        self.assertIn("DETACH DELETE seg", joined)
        self.assertNotIn(":Fact", joined)
        self.assertNotIn("REFERENCES", joined)

    def test_a_missing_segment_is_a_false_not_a_delete(self):
        driver = _FakeDriver(lambda query, params: _FakeResult(single={"n": 0}))
        delete = _lift_manager_function(
            "db_delete_segment",
            _require_driver=lambda: driver,
            Optional=object,
        )
        self.assertFalse(delete("tr-1", "missing", "alice"))
        self.assertFalse(any("DETACH DELETE" in query for query in driver.queries))


class TranscriptRegenerationTests(unittest.TestCase):
    """Update now is a redo of the transcript, not a note-only pass."""

    def test_mark_all_segments_dirty_resets_only_speech_segments(self):
        driver = _FakeDriver(lambda query, params: _FakeResult(rows=[{"marked": 3}]))
        mark = _lift_manager_function(
            "db_mark_all_segments_dirty", _require_driver=lambda: driver)
        self.assertEqual(mark("tr-1", "alice"), 3)
        query, params = driver.sessions[0].queries[0]
        self.assertIn("SET seg.reconstructedRevision = 0", query)
        self.assertIn("trim(coalesce(seg.text, '')) <> ''", query)
        self.assertIn("TranscriptionSegment {userId: $userId}", query)
        self.assertEqual(params, {"id": "tr-1", "userId": "alice"})

    def test_regenerate_marks_every_segment_then_runs_the_pipeline(self):
        calls = []
        regenerate = _lift_manager_function(
            "regenerate_transcript",
            Optional=typing.Optional,
            db_get_transcription=lambda tid, uid: {"id": tid, "noteId": "note-1"},
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda user: False),
            RecordingActiveError=ln.RecordingActiveError,
            db_mark_all_segments_dirty=(
                lambda tid, uid: calls.append(("mark", tid, uid)) or 7),
            schedule_note_pipeline=(
                lambda tid, uid, mode: calls.append(("schedule", tid, uid, mode))),
            logger=types.SimpleNamespace(info=lambda *a, **k: None),
        )
        job = regenerate("tr-1", "alice")
        # Order matters: a pipeline scheduled before the marks could read the
        # old blocks in the same pass. "all" is what makes the note stage pack
        # its windows: every segment was just regenerated, so every block is
        # reopened, and an incremental pass would rewrite the whole note once
        # per block.
        self.assertEqual(calls, [("mark", "tr-1", "alice"),
                                 ("schedule", "tr-1", "alice", "all")])
        self.assertEqual(job["transcriptionId"], "tr-1")
        self.assertEqual(job["mode"], "all")
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["noteId"], "note-1")
        self.assertEqual(job["markedSegments"], 7)
        self.assertFalse(job["recording"])

    def test_regenerate_with_no_speech_still_queues(self):
        regenerate = _lift_manager_function(
            "regenerate_transcript",
            Optional=typing.Optional,
            db_get_transcription=lambda tid, uid: {"id": tid},
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda user: False),
            RecordingActiveError=ln.RecordingActiveError,
            db_mark_all_segments_dirty=lambda tid, uid: 0,
            schedule_note_pipeline=lambda *a: None,
            logger=types.SimpleNamespace(info=lambda *a, **k: None),
        )
        job = regenerate("tr-1", "alice")
        self.assertIsNotNone(job)
        self.assertEqual(job["markedSegments"], 0)

    def test_regenerate_refuses_while_recording(self):
        regenerate = _lift_manager_function(
            "regenerate_transcript",
            Optional=typing.Optional,
            db_get_transcription=lambda tid, uid: {"id": tid},
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda user: True),
            RecordingActiveError=ln.RecordingActiveError,
            db_mark_all_segments_dirty=lambda *a: self.fail("marked while recording"),
            schedule_note_pipeline=lambda *a: self.fail("scheduled while recording"),
            logger=types.SimpleNamespace(info=lambda *a, **k: None),
        )
        with self.assertRaises(ln.RecordingActiveError):
            regenerate("tr-1", "alice")

    def test_regenerate_answers_none_for_an_unknown_transcription(self):
        regenerate = _lift_manager_function(
            "regenerate_transcript",
            Optional=typing.Optional,
            db_get_transcription=lambda tid, uid: None,
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda user: False),
            RecordingActiveError=ln.RecordingActiveError,
            db_mark_all_segments_dirty=lambda *a: self.fail("marked an unknown transcription"),
            schedule_note_pipeline=lambda *a: self.fail("scheduled an unknown transcription"),
            logger=types.SimpleNamespace(info=lambda *a, **k: None),
        )
        self.assertIsNone(regenerate("tr-1", "alice"))

    def test_the_regenerate_route_hands_failures_to_the_shared_helpers(self):
        import ast
        source = source_lookup.read("src/mem_mcp/api/routes_live.py")
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == "api_regenerate_live_transcription")
        body = ast.get_source_segment(source, node)
        self.assertIn("mem.regenerate_transcript(transcription_id, user_id)", body)
        self.assertIn("raise _conflict(exc)", body)
        self.assertIn("raise _service_unavailable(exc)", body)
        self.assertIn("status_code=404", body)
        self.assertNotIn("status_code=409", body,
                         msg="the conflict must go through _conflict so it is logged")


class SegmentMutationRegenerationTests(unittest.TestCase):
    """Editing raw speech regenerates it even when the transcription is idle."""

    def _drive_update(self, status, recording, background=False, dirty=True):
        import asyncio
        scheduled, notified = [], []

        async def notify(transcription_id, user_id):
            notified.append((transcription_id, user_id))

        mem = types.SimpleNamespace(
            LIVE_GATE=types.SimpleNamespace(is_recording=lambda user: recording),
            LIVE_BACKGROUND_SUMMARIZE=background,
            db_get_transcription=lambda tid, uid: {"id": tid, "status": status},
            db_update_segment=lambda tid, sid, uid, text, speaker: {"id": sid, "text": text},
            db_invalidate_transcript_segments=lambda tid, uid, ids: (
                {"dirtySegmentIds": ids} if dirty else {}),
            schedule_note_pipeline=lambda tid, uid, mode: scheduled.append((tid, uid, mode)),
            notify_live_segments_stored=notify,
            transcript_job_active=lambda tid, uid: False,
        )
        namespace = {
            "asyncio": asyncio, "mem": mem,
            "router": types.SimpleNamespace(
                patch=lambda *a, **k: (lambda fn: fn),
                delete=lambda *a, **k: (lambda fn: fn)),
            "JSONResponse": type("JSONResponse", (), {}),
            "_require_user": lambda request: "alice",
            "_live_control_conflict": lambda *a: False,
            "_live_owner_token": lambda request: "owner",
            "HTTPException": type("HTTPException", (Exception,), {}),
            "_conflict": lambda exc: exc,
        }
        gui_functions({"api_update_live_segment"}, namespace,
                      path="src/mem_mcp/api/routes_live.py")
        body = types.SimpleNamespace(text="hello", speaker="Ana")
        asyncio.run(namespace["api_update_live_segment"](object(), "tr-1", "seg-1", body))
        return scheduled, notified

    def test_an_idle_transcription_still_regenerates(self):
        scheduled, notified = self._drive_update("idle", recording=False)
        self.assertEqual(scheduled, [("tr-1", "alice", "unconsumed")])
        self.assertEqual(notified, [])

    def test_a_paused_transcription_regenerates_as_before(self):
        scheduled, _ = self._drive_update("paused", recording=False)
        self.assertEqual(scheduled, [("tr-1", "alice", "unconsumed")])

    def test_recording_keeps_the_background_branch(self):
        scheduled, notified = self._drive_update("recording", recording=True,
                                                 background=False)
        self.assertEqual(scheduled, [])
        self.assertEqual(notified, [])

    def test_recording_with_background_summarize_notifies(self):
        scheduled, notified = self._drive_update("recording", recording=True,
                                                 background=True)
        self.assertEqual(scheduled, [])
        self.assertEqual(notified, [("tr-1", "alice")])

    def test_nothing_invalidated_schedules_nothing(self):
        scheduled, notified = self._drive_update("idle", recording=False, dirty=False)
        self.assertEqual(scheduled, [])
        self.assertEqual(notified, [])

    def test_the_delete_route_uses_the_same_condition(self):
        import ast
        source = source_lookup.read("src/mem_mcp/api/routes_live.py")
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == "api_delete_live_segment")
        body = ast.get_source_segment(source, node)
        self.assertIn("if record and not mem.LIVE_GATE.is_recording(user_id):", body)
        self.assertNotIn('record.get("status") == "paused"', body)


class StaleRecordingRepairTests(unittest.TestCase):
    """A `recording` row no socket backs is stale, and the read paths repair it.

    The WS route writes `recording` after the gate opens and writes `paused`
    in its own ``finally`` — a reload, a restart or a dropped socket can skip
    that ``finally``, and the row then said "Recording" forever while the
    Start button looked free and every press answered 409. The gate is the
    truth about whether a socket is open (it is what the route refuses a
    second connection on), so a `recording` row under a free gate is
    provably dead and is rewritten to `paused` -- with a log line, because a
    silent rewrite of a status this visible is undiagnosable later.
    """

    def _repair(self, calls, gate_open):
        logger_warnings = []
        warn = lambda *a, **k: logger_warnings.append(
            (a[0] % a[1:]) if len(a) > 1 else a)  # noqa: E731
        return _lift_manager_function(
            "_repair_stale_recording",
            LIVE_GATE=types.SimpleNamespace(
                is_recording=lambda user_id: gate_open),
            _safe_transcription_status=lambda tid, user, status: calls.append(
                (tid, user, status)),
            logger=types.SimpleNamespace(warning=warn),
        ), logger_warnings

    def test_a_recording_row_under_a_free_gate_is_repaired(self):
        calls = []
        repair, warnings = self._repair(calls, gate_open=False)
        row = {"id": "t1", "status": "recording"}
        out = repair(row, "alice")
        self.assertEqual(out["status"], "paused")
        self.assertEqual(calls, [("t1", "alice", "paused")])
        self.assertTrue(warnings, msg="a silent repair of a visible status "
                                      "is undiagnosable later")

    def test_a_recording_row_under_an_open_gate_is_left_alone(self):
        calls = []
        repair, _ = self._repair(calls, gate_open=True)
        row = {"id": "t1", "status": "recording"}
        out = repair(row, "alice")
        self.assertEqual(out["status"], "recording")
        self.assertEqual(calls, [], msg="the socket is real when the gate "
                                        "is held; rewriting it would lie")
        self.assertEqual(row["status"], "recording",
                         msg="the row must not be mutated either")

    def test_a_non_recording_row_is_untouched(self):
        calls = []
        repair, _ = self._repair(calls, gate_open=False)
        row = {"id": "t1", "status": "paused"}
        out = repair(row, "alice")
        self.assertEqual(out["status"], "paused")
        self.assertEqual(calls, [])
        self.assertIs(out, row)

    def test_a_non_dict_passes_through(self):
        calls = []
        repair, _ = self._repair(calls, gate_open=False)
        self.assertIsNone(repair(None, "alice"))
        self.assertEqual(calls, [])

    def test_the_wrapper_repairs_a_list(self):
        calls = []
        helper, _ = self._repair(calls, gate_open=False)
        wrapper = _lift_manager_function(
            "repair_stale_recording_status",
            _repair_stale_recording=helper,
        )
        out = wrapper([{"id": "t1", "status": "recording"},
                       {"id": "t2", "status": "idle"}], "alice")
        self.assertEqual([r.get("status") for r in out], ["paused", "idle"])
        self.assertEqual(calls, [("t1", "alice", "paused")],
                         msg="every row is threaded through the repair, and "
                             "only the stale one is written")


class DeadSessionStatusResetTests(unittest.TestCase):
    """Boot resets the statuses a restart can strand in the graph.

    A restart deletes the in-memory job registry that `processing` rows
    point at, and the WS ``finally`` that would clear `recording` never ran
    for a session alive when the process died. Both are provably dead at
    boot -- no gate can be open while the lifespan starts -- so the reset is
    vault-wide, makes no per-user question, and takes no maintenance lock.
    """

    def test_both_dead_statuses_are_reset_vault_wide(self):
        driver = _FakeDriver(
            lambda query, params: _FakeResult(single={"n": 2})
            if "recording" in query else _FakeResult(single={"n": 1}))
        reset = _lift_manager_function(
            "db_reset_dead_session_statuses",
            _require_driver=lambda: driver,
            logger=types.SimpleNamespace(warning=lambda *a, **k: None),
        )
        report = reset()
        joined = "\n".join(driver.queries)
        self.assertEqual(report.get("ok"), True)
        self.assertEqual(report.get("recordingReset"), 2)
        self.assertEqual(report.get("processingReset"), 1)
        self.assertIn("recording", joined)
        self.assertIn("'paused'", joined)
        self.assertIn("processing", joined)
        self.assertIn("'error'", joined)
        self.assertNotIn("$userId", joined,
                         msg="the reset is vault-wide: a restart strands "
                             "rows for every user at once")

    def test_an_unreachable_graph_is_skipped_not_failed(self):
        driver = _FakeDriver(lambda query, params: None)
        warnings = types.SimpleNamespace(warning=lambda *a, **k: None)
        reset = _lift_manager_function(
            "db_reset_dead_session_statuses",
            _require_driver=lambda: (_ for _ in ()).throw(
                RuntimeError("no graph")),
            logger=warnings,
        )
        report = reset()
        self.assertEqual(report.get("ok"), False)
        self.assertEqual(report.get("recordingReset"), 0)
        self.assertEqual(report.get("processingReset"), 0)
        self.assertEqual(driver.queries, [])


class AsrProxyTests(unittest.TestCase):
    """The parts of the proxy that can be exercised without a socket."""

    def _route_source(self):
        source = source_lookup.read("src/mem_mcp/api/routes_live.py")
        start = source.index('@router.websocket("/api/live/stream')
        return source[start:]

    def test_url_helper_replaces_language_and_keeps_other_parameters(self):
        import ast
        import urllib.parse
        path = "src/mem_mcp/api/routes_admin.py"
        source = source_lookup.read(path)
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, ast.FunctionDef)
                    and n.name == "_asr_url_with_language")
        module = ast.Module(body=[node], type_ignores=[])
        ast.fix_missing_locations(module)
        namespace = {"__builtins__": __builtins__, "urllib": urllib}
        exec(compile(module, path, "exec"), namespace)
        build = namespace["_asr_url_with_language"]
        self.assertEqual(
            build("ws://asr:8080/api/asr/ws/stream?foo=1&language=de", "auto"),
            "ws://asr:8080/api/asr/ws/stream?foo=1&language=auto",
        )
        self.assertEqual(
            build("wss://asr/api/asr/ws/stream", "hu"),
            "wss://asr/api/asr/ws/stream?language=hu",
        )

    def test_identity_and_ownership_come_before_the_upstream_connection(self):
        route = self._route_source()
        token = route.index("get_asr_token")
        owner = route.index("db_get_transcription")
        begin = route.index("begin_recording")
        connect = route.index("_ws_connect(")
        self.assertLess(owner, begin)
        self.assertLess(token, begin)
        self.assertLess(begin, connect)
        self.assertIn("X-API-Key", route)

    def test_transcript_is_forwarded_before_it_is_queued_for_writing(self):
        route = self._route_source()
        forwarded = route.index("await websocket.send_text(raw)")
        queued = route.index("queue.put_nowait")
        self.assertLess(forwarded, queued)
        self.assertIn("mem.db_append_segment", route)

    def test_writer_loop_notifies_only_after_a_successful_store(self):
        import re
        route = self._route_source()
        start = route.index("async def writer_loop():")
        end = route.index("async def asr_reader(", start)
        writer = route[start:end]
        store = max(writer.index("mem.db_update_open_segment"),
                    writer.index("mem.db_append_segment"))
        notify = re.search(
            r"await\s+mem\.notify_live_segments_stored\s*\(", writer,
        )
        self.assertIsNotNone(notify, msg="notify must be awaited in writer_loop")
        self.assertLess(store, notify.start())
        failure = writer.index("except Exception as exc:  # noqa: BLE001 - keep the socket alive")
        success = writer.index("else:", failure)
        self.assertGreater(notify.start(), success,
                           msg="notification belongs in the success branch")
        self.assertNotIn("notify_live_segments_stored",
                         writer[failure:success],
                         msg="a failed store must not schedule an update")

    def test_writer_loop_upserts_slices_and_publishes_raw_segment_sse(self):
        route = self._route_source()
        start = route.index("async def writer_loop():")
        end = route.index("async def asr_reader(", start)
        writer = route[start:end]
        self.assertIn("segment_slice_continuation", writer)
        self.assertIn("mem.db_update_open_segment", writer)
        self.assertIn("live_segment_updated", writer)
        self.assertIn("live_segment_added", writer)
        self.assertIn("mem.db_invalidate_transcript_segments", writer)
        self.assertIn("live_transcript_updated", writer)
        store_update = writer.index("mem.db_update_open_segment")
        upsert_event = writer.index("live_segment_updated")
        self.assertLess(store_update, upsert_event)
        store_append = writer.index("mem.db_append_segment")
        add_event = writer.index('"live_segment_added"')
        self.assertLess(store_append, add_event)
        self.assertIn('"segment": stored', writer)
        self.assertIn('"transcriptionId": transcription_id', writer)
        self.assertIn("open_segment[\"value\"] = None", route,
                      msg="pause must close the open raw segment")

    def test_recording_rearms_the_open_segment_for_llm_at_least_every_10s(self):
        route = self._route_source()
        self.assertIn("async def segment_llm_ticker()", route)
        self.assertIn("LIVE_LLM_MAX_INTERVAL_SEC", route)
        self.assertIn("mem.db_mark_segment_dirty", route)
        self.assertIn("await mem.notify_live_segments_stored(", route)
        self.assertIn("llm_ticker_task = asyncio.create_task(segment_llm_ticker())",
                      route)
        self.assertIn("llm_ticker_task.cancel()", route)

    def test_the_gate_is_released_on_every_exit_path(self):
        route = self._route_source()
        self.assertGreaterEqual(route.count("end_recording"), 1)
        self.assertIn("finally:", route)
        self.assertIn("LIVE_GATE.end_recording(user_id)", route)

    def test_the_gate_covers_setup_before_the_main_loop(self):
        """A setup failure must not strand the in-memory recording gate.

        ``begin_recording`` used to run before the ``try`` that released the
        gate, so a failure in the pre-loop setup (DB status update, correction
        rules, ...) leaked the gate for the rest of the process lifetime. The
        gate must be acquired immediately before the ``try`` whose
        ``finally`` releases it -- no await in between, or two connections
        can both slip past the recording check -- and every name the
        ``finally`` touches must be bound before the ``try``, or an early
        setup failure raises UnboundLocalError in the finally *above* the
        gate release and leaks it anyway.
        """
        route = self._route_source()
        check = route.index("if mem.LIVE_GATE.is_recording(user_id):")
        begin = route.index("generation = mem.LIVE_GATE.begin_recording(user_id)")
        first_setup_await = route.index(
            'await asyncio.to_thread(\n            mem.db_update_transcription'
        )
        try_ = route.index("    try:\n", begin)
        release = route.index("if gate_started:\n            mem.LIVE_GATE.end_recording(user_id)")
        self.assertLess(check, begin)
        self.assertLess(begin, first_setup_await)
        self.assertLess(begin, try_)
        # The ordering the first version of this test missed: the try must
        # precede the first setup await, or that await sits outside the
        # guard entirely and its failure leaks the gate.
        self.assertLess(try_, first_setup_await,
                        msg="the try must precede the first setup await")
        # And the finally's names must be bound before the try, for the
        # same reason: an early failure runs the finally with unbound
        # writer_task/audio_task, whose checks are outside any try.
        for bound in ("queue = None", "writer_task = None",
                      "audio_task = None", 'audio_blocks = {"value": 0}'):
            self.assertLess(route.index(bound, begin), try_,
                            msg=f"{bound!r} must be bound before the try")
        self.assertLess(route.index("async def close_upstream", begin), try_,
                        msg="the no-op close_upstream must precede the try")
        self.assertLess(try_, release)
        # The reject blocks contain awaited _ws_fail calls on their failure
        # paths; the success path after the last return must fall straight
        # through to begin_recording with no await.
        success_path = route[check:begin].rsplit("return", 1)[-1]
        self.assertNotIn("await ", success_path,
                         msg="an await between the check and begin_recording "
                             "lets two connections pass the gate")

    def test_pause_releases_the_gate_before_it_acknowledges(self):
        """A paused microphone must allow the summarise it just triggered.

        The gate used to stay set for the whole pause, so every
        pause-triggered job answered 409 while the socket looked closed. The
        release has to be before the `paused` message: the browser starts the
        job from that message.
        """
        route = self._route_source()
        pause = route.index('if kind == "pause":')
        resume = route.index('elif kind == "resume":', pause)
        branch = route[pause:resume]
        self.assertIn("LIVE_GATE.end_recording(user_id)", branch)
        self.assertLess(branch.index("LIVE_GATE.end_recording(user_id)"),
                        branch.index('{"type": "paused"}'),
                        "the paused acknowledgement would race the gate release")

    def test_resume_acquires_the_gate_before_opening_upstream(self):
        route = self._route_source()
        resume = route.index('elif kind == "resume":')
        branch = route[resume:resume + 1200]
        self.assertIn("LIVE_GATE.begin_recording(user_id)", branch)
        self.assertLess(branch.index("LIVE_GATE.begin_recording(user_id)"),
                        branch.index("open_upstream("),
                        "resume must preempt a queued note job before audio flows")

    def test_pause_schedules_pause_pipeline_after_gate_release_without_awaiting(self):
        route = self._route_source()
        pause = route.index('if kind == "pause":')
        resume = route.index('elif kind == "resume":', pause)
        branch = route[pause:resume]
        schedule_stmt = "mem.schedule_pause_pipeline(transcription_id, user_id)"
        announce_stmt = "await _announce_gate_release(user_id, transcription_id)"
        upstream_none = branch.index("if upstream is None:")
        empty_continue = branch.index("continue", upstream_none)
        empty_upstream = branch[upstream_none:empty_continue]
        normal_pause = branch[empty_continue:]
        for name, segment in (("empty-upstream", empty_upstream),
                              ("normal", normal_pause)):
            with self.subTest(branch=name):
                self.assertIn(schedule_stmt, segment,
                              msg=f"{name} pause branch must schedule")
                self.assertNotIn("await mem.schedule_pause_pipeline", segment,
                                 msg="the socket writer must not await "
                                     "the pipeline")
                announce = segment.rindex(
                    announce_stmt, 0, segment.index(schedule_stmt))
                self.assertLess(
                    announce, segment.index(schedule_stmt),
                    msg=f"{name} pause must schedule after gate release",
                )
                self.assertLess(
                    segment.index("LIVE_GATE.end_recording(user_id)"),
                    segment.index(schedule_stmt),
                    msg=f"{name} pause must release the gate first",
                )
        self.assertLess(
            normal_pause.index('"paused",'),
            normal_pause.index(schedule_stmt),
            msg="normal pause must persist paused before scheduling the pipeline",
        )

    def test_stop_schedules_pause_pipeline_after_gate_release_without_awaiting(self):
        route = self._route_source()
        finally_at = route.rindex("    finally:")
        cleanup = route[finally_at:]
        schedule_stmt = "mem.schedule_pause_pipeline(transcription_id, user_id)"
        announce_stmt = "await _announce_gate_release(user_id, transcription_id)"
        gate = cleanup.index("mem.LIVE_GATE.end_recording(user_id)")
        announce = cleanup.index(announce_stmt)
        schedule = cleanup.index(schedule_stmt)
        self.assertLess(gate, announce)
        self.assertLess(announce, schedule)
        self.assertLess(
            cleanup.index('"paused",'),
            schedule,
            msg="Stop must persist paused before scheduling the pipeline",
        )
        self.assertNotIn("await mem.schedule_pause_pipeline", cleanup,
                         msg="the socket teardown must not await the pipeline")


    def test_a_plain_http_handshake_is_answered_with_the_reason(self):
        """A dropped Upgrade must not be reported as a bad access key.

        A WebSocketRoute cannot match an http scope, so before this route existed
        the handshake fell through to the catch-all MCP mount and was refused
        with a 401 naming an access key. The realistic cause is a proxy that
        stripped `Upgrade`/`Connection`, so the answer names the directive and
        the status is the one that means "use the upgrade protocol".
        """
        import asyncio
        import types

        class JSON:
            def __init__(self, content, status_code=200, headers=None):
                self.content = content
                self.status_code = status_code
                self.headers = headers or {}

        messages = []
        namespace = {
            "JSONResponse": JSON,
            "Request": object,      # only ever an annotation
            "mem": types.SimpleNamespace(
                logger=types.SimpleNamespace(warning=messages.append)),
            "router": types.SimpleNamespace(
                get=lambda *args, **kwargs: (lambda fn: fn)),
        }
        gui_functions({"live_stream_needs_upgrade"}, namespace,
                      path="src/mem_mcp/api/routes_live.py")
        response = asyncio.run(namespace["live_stream_needs_upgrade"](
            "t1", types.SimpleNamespace(method="GET")))
        self.assertEqual(response.status_code, 426)
        self.assertEqual(response.headers.get("Upgrade"), "websocket")
        self.assertIn("Upgrade", response.content["detail"])
        self.assertIn("proxy_http_version 1.1", response.content["detail"])
        # Logged: the log is the only place an operator sees why no socket
        # opened, and this request never reaches the WebSocket route.
        self.assertTrue(messages)
        self.assertIn("t1", messages[0])


class AsrLanguagesUrlTests(unittest.TestCase):
    """The token probe URL is derived from the socket URL, not configured twice.

    asr-mcp's socket and its HTTP surface are one server. Two knobs would drift,
    and the wrong one would be the one nobody edits.
    """

    def test_the_default_socket_url_maps_to_the_languages_route(self):
        self.assertEqual(
            ln.asr_languages_url(
                "ws://host.docker.internal:8087/api/asr/ws/stream"),
            "http://host.docker.internal:8087/api/asr/languages",
        )

    def test_a_secure_socket_maps_to_https(self):
        self.assertEqual(
            ln.asr_languages_url("wss://asr.example/api/asr/ws/stream"),
            "https://asr.example/api/asr/languages",
        )

    def test_a_trailing_slash_does_not_produce_a_double_slash(self):
        self.assertEqual(
            ln.asr_languages_url("ws://asr:8087/api/asr/ws/stream/"),
            "http://asr:8087/api/asr/languages",
        )

    def test_an_unconfigured_url_is_empty_so_the_caller_can_say_so(self):
        self.assertEqual(ln.asr_languages_url(""), "")

    def test_asr_unload_url(self):
        self.assertEqual(
            ln.asr_unload_url("ws://host.docker.internal:8087/api/asr/ws/stream"),
            "http://host.docker.internal:8087/api/asr/unload",
        )


class _ProbeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


class _Handshake(Exception):
    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class LiveLanguagePayloadTests(unittest.TestCase):
    """The live language list comes from asr-mcp, with a useful fallback."""

    def make(self, status=200, data=None, token="asr_secret", error=None):
        import asyncio
        import types
        calls = []
        messages = []

        class Response:
            status_code = status

            def json(self):
                if isinstance(data, BaseException):
                    raise data
                return data

        class Client:
            def __init__(self, timeout=None):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, target, headers=None):
                calls.append((target, dict(headers or {}), self.timeout))
                if error is not None:
                    raise error
                return Response()

        logger = types.SimpleNamespace(
            info=lambda message: None,
            warning=messages.append,
        )
        namespace = {
            "asyncio": asyncio,
            "httpx": types.SimpleNamespace(AsyncClient=Client),
            "LIVE_LANGUAGE_FALLBACK": ln.LIVE_LANGUAGE_FALLBACK,
            "mem": types.SimpleNamespace(
                ASR_WS_URL="ws://asr:8087/api/asr/ws/stream",
                asr_languages_url=ln.asr_languages_url,
                logger=logger,
            ),
            "vault_sessions": types.SimpleNamespace(
                get_asr_token=lambda user_id: token),
        }
        gui_functions({"_live_language_fallback", "_live_languages_payload"},
                      namespace, path="src/mem_mcp/api/routes_live.py")
        return namespace["_live_languages_payload"], calls, messages

    def test_success_returns_the_asr_language_list(self):
        import asyncio
        payload, calls, _ = self.make(
            status=200,
            data={"backend": "whisper", "supports_auto": True,
                  "languages": [{"code": "hu", "name": "Hungarian"},
                                {"code": "en", "name": "English"},
                                {"code": "", "name": "bad"},
                                "junk"]},
        )
        result = asyncio.run(payload("alice"))
        self.assertEqual(result["source"], "asr")
        self.assertEqual(result["backend"], "whisper")
        self.assertTrue(result["supports_auto"])
        self.assertEqual(result["languages"],
                         [{"code": "hu", "name": "Hungarian"},
                          {"code": "en", "name": "English"}])
        self.assertEqual(len(calls), 1)
        url, headers, timeout = calls[0]
        self.assertEqual(url, "http://asr:8087/api/asr/languages")
        self.assertEqual(headers, {"X-API-Key": "asr_secret"})
        self.assertIsNotNone(timeout)

    def test_missing_token_or_unreachable_asr_falls_back_with_hungarian(self):
        import asyncio
        import types
        no_token, calls, _ = self.make(token=None)
        result = asyncio.run(no_token("alice"))
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(calls, [])
        codes = [item["code"] for item in result["languages"]]
        self.assertIn("hu", codes)
        self.assertIn("en", codes)

        broken, calls, messages = self.make(
            error=types.SimpleNamespace(status_code=503, json=lambda: {}))
        result = asyncio.run(broken("alice"))
        self.assertEqual(result["source"], "fallback")
        self.assertIn("hu", [item["code"] for item in result["languages"]])
        self.assertTrue(messages)


class AsrTokenProbeTests(unittest.TestCase):
    """Checking a key must not load a model.

    asr-mcp loads the recogniser when a socket opens, and the probe used to open
    one -- on a 4 GB card Ollama is also using. These tests drive the shipping
    probe, so the assertion is which URL it asked and whether a socket was
    opened at all; neither is visible in the shape of the code.
    """

    TOKEN = "asr_secret_key"

    def make(self, status=200, error=None, url="ws://asr:8087/api/asr/ws/stream",
             install_ws=True):
        import asyncio
        import types
        calls = []
        connections = []

        class Client:
            def __init__(self, timeout=None):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, target, headers=None):
                calls.append((target, dict(headers or {}), self.timeout))
                if error is not None:
                    raise error
                return _ProbeResponse(status)

        class Connection:
            async def close(self):
                pass

        async def connect(target, **kwargs):
            connections.append((target, kwargs))
            return Connection()

        logger = types.SimpleNamespace(
            info=lambda message: None,
            warning=lambda message: None,
        )
        namespace = {
            "asyncio": asyncio,
            "httpx": types.SimpleNamespace(AsyncClient=Client),
            "Optional": __import__("typing").Optional,
            "mem": types.SimpleNamespace(
                ASR_WS_URL=url,
                # The real helper: the URL the probe asks is part of the
                # property, and stubbing it would assume the answer.
                asr_languages_url=ln.asr_languages_url,
                logger=logger,
            ),
            "_ws_connect": connect if install_ws else None,
            "_WS_HEADER_KWARG": "extra_headers",
            "_asr_url_with_language": lambda base, language: base,
        }
        gui_functions(
            {"_probe_asr_token", "_probe_asr_websocket"}, namespace,
            path="src/mem_mcp/api/routes_admin.py")
        return namespace["_probe_asr_token"], calls, connections

    def run_probe(self, **kwargs):
        import asyncio
        probe, calls, connections = self.make(**kwargs)
        return asyncio.run(probe(self.TOKEN, "alice")), calls, connections

    def test_it_asks_the_cheap_authenticated_route_and_opens_no_socket(self):
        result, calls, connections = self.run_probe(status=200)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(calls), 1)
        url, headers, timeout = calls[0]
        self.assertEqual(url, "http://asr:8087/api/asr/languages")
        self.assertEqual(headers, {"X-API-Key": self.TOKEN})
        self.assertIsNotNone(timeout, "the probe needs its own timeout")
        self.assertEqual(connections, [],
                         "validating a key must not load the recogniser")

    def test_a_refusal_is_rejected_rather_than_unreachable(self):
        result, _, connections = self.run_probe(status=401)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("401", result["detail"])
        self.assertEqual(connections, [])

    def test_an_unreachable_server_is_not_reported_as_a_bad_key(self):
        result, _, _ = self.run_probe(error=ConnectionError("no route to host"))
        self.assertEqual(result["status"], "unreachable")
        self.assertNotEqual(result["status"], "rejected")

    def test_an_older_asr_mcp_falls_back_to_the_socket_handshake(self):
        result, _, connections = self.run_probe(status=404)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(connections), 1,
                         "a server without the languages route must still be able "
                         "to have a working key saved")

    def test_a_missing_websockets_client_does_not_block_the_http_probe(self):
        result, calls, _ = self.run_probe(status=200, install_ws=False)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(calls), 1)

    def test_an_unconfigured_server_is_named_as_such(self):
        result, calls, _ = self.run_probe(url="")
        self.assertEqual(result["status"], "unreachable")
        self.assertIn("MEM_ASR_WS_URL", result["detail"])
        self.assertEqual(calls, [])


class AsrSegmentTests(unittest.TestCase):
    def test_a_transcript_becomes_a_segment_with_the_connection_offset(self):
        item = ln.asr_segment({
            "type": "transcript", "speaker": "Speaker 1", "text": " Next point. ",
            "start": 1.5, "end": 4.0,
        }, offset=90.0)
        self.assertEqual(item, {
            "text": "Next point.", "speaker": "Speaker 1",
            "startSec": 91.5, "endSec": 94.0,
        })

    def test_duration_is_the_end_fallback(self):
        item = ln.asr_segment({
            "type": "transcript", "text": "Hello", "start": 2.0, "duration": 3.5,
        })
        self.assertEqual((item["startSec"], item["endSec"]), (2.0, 5.5))

    def test_non_transcript_and_blank_messages_are_not_stored(self):
        self.assertIsNone(ln.asr_segment({"type": "stats"}))
        self.assertIsNone(ln.asr_segment({"type": "transcript", "text": "  "}))
        self.assertIsNone(ln.asr_segment(None))

    def test_unparseable_timings_are_refused_rather_than_raising(self):
        item = ln.asr_segment({
            "type": "transcript", "text": "Still useful", "start": "nope",
        })
        self.assertIsNone(item)

    def test_an_inverted_end_is_clamped_to_start(self):
        item = ln.asr_segment({
            "type": "transcript", "text": "Boundary", "start": 10.0, "end": 9.0,
        })
        self.assertEqual((item["startSec"], item["endSec"]), (10.0, 10.0))


    def test_slice_continuation_uses_one_second_separation(self):
        open_seg = {"id": "s1", "startSec": 0.0, "endSec": 10.0,
                    "text": "first slice", "speaker": "You"}
        self.assertTrue(ln.segment_slice_continuation(
            open_seg, {"startSec": 10.99, "endSec": 12.0, "text": "next"}))
        self.assertFalse(ln.segment_slice_continuation(
            open_seg, {"startSec": 11.0, "endSec": 12.0, "text": "next"}))
        self.assertFalse(ln.segment_slice_continuation(
            None, {"startSec": 10.0, "endSec": 11.0, "text": "next"}))
        self.assertEqual(ln.LIVE_SEGMENT_SEPARATION_SEC, 1.0)

    def test_merge_segment_slice_appends_text_and_extends_the_span(self):
        merged = ln.merge_segment_slice(
            {"id": "s1", "startSec": 1.0, "endSec": 3.0,
             "text": "first slice", "speaker": "You"},
            {"startSec": 3.4, "endSec": 5.5,
             "text": "second slice", "speaker": "Other"})
        self.assertEqual(merged, {
            "text": "first slice second slice",
            "startSec": 1.0,
            "endSec": 5.5,
            "speaker": "You",
        })
        self.assertEqual(
            ln.merge_segment_slice(
                {"startSec": 0.0, "endSec": 1.0, "text": "", "speaker": ""},
                {"startSec": 1.1, "endSec": 2.0, "text": "words",
                 "speaker": "You "})["speaker"], "You")


class NoteStorageTests(unittest.TestCase):
    def test_deleting_a_note_releases_its_segments_and_clears_the_link(self):
        driver = _FakeDriver(lambda query, params: _FakeResult(single={"released": 3}))
        release = _lift_manager_function(
            "release_note_segments",
            _require_driver=lambda: driver,
        )
        self.assertEqual(release("note-1", "alice"), 3)
        joined = "\n".join(driver.queries)
        self.assertIn("REMOVE seg.consumedBy, seg.consumedAt", joined)
        self.assertIn("REMOVE t.noteId", joined)
        self.assertIn("consumedBy: $noteId", joined)
        self.assertNotIn(":Fact", joined)

    def test_references_are_written_in_one_direction_only(self):
        def handler(query, params):
            if "RETURN count(n)" in query:
                return _FakeResult(single={"n": 1})
            if "RETURN referenced" in query:
                return _FakeResult(single={"referenced": 2})
            return _FakeResult()

        driver = _FakeDriver(handler)
        set_refs = _lift_manager_function(
            "db_set_note_references",
            _require_driver=lambda: driver,
        )
        self.assertEqual(set_refs("note-1", ["f1", "f2"], "alice"), 2)
        joined = "\n".join(driver.queries)
        self.assertIn("MERGE (n)-[:REFERENCES]->(f)", joined)
        self.assertNotIn("(f)-[:REFERENCES]->(n)", joined)
        self.assertIn("WHERE f.id <> n.id", joined)
        # The old outgoing set is replaced, so a reference the user removed
        # does not survive a later update.
        self.assertIn("-[r:REFERENCES]->() DELETE r", joined)

    def test_a_fact_delete_hook_only_releases_live_note_segments(self):
        import os
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "src/mem_mcp/domain/fact_manager.py")
        with open(path, "r", encoding="utf-8") as handle:
            source = handle.read()
        self.assertIn('note_source == "live_notes"', source)
        self.assertIn("release_note_segments(memory_id, user_id)", source)


class CandidateStorageTests(unittest.TestCase):
    def _lift_candidates(self, handler, limit=2):
        driver = _FakeDriver(handler)
        candidates = _lift_manager_function(
            "db_note_fact_candidates",
            _require_driver=lambda: driver,
            NOTE_CATEGORY="Notes",
            LIVE_FACT_LIMIT=limit,
            _CANDIDATE_SCAN_LIMIT=2000,
            Optional=object,
        )
        return candidates, driver

    def test_no_client_means_no_candidates_at_all(self):
        candidates, driver = self._lift_candidates(
            lambda query, params: _FakeResult(single={"clientId": None})
        )
        self.assertEqual(candidates("tr-1", "alice"), [])
        joined = "\n".join(driver.queries)
        self.assertNotIn("FOR_CLIENT", joined)
        self.assertNotIn("IN_CONTEXT", joined)

    def test_candidates_are_titles_only_and_capped(self):
        def handler(query, params):
            if "t.clientId AS clientId" in query:
                return _FakeResult(single={"clientId": "c1", "contextId": None,
                                           "noteId": None})
            return _FakeResult(rows=[
                {"id": "f1", "name": "PPC migration"},
                {"id": "f1", "name": "PPC migration"},
                {"id": "f2", "name": ""},
                {"id": "f3", "name": "Jane Smith"},
                {"id": "f4", "name": "Cutover checklist"},
            ])

        candidates, driver = self._lift_candidates(handler)
        result = candidates("tr-1", "alice")
        self.assertEqual([row["id"] for row in result], ["f1", "f3"])
        joined = "\n".join(driver.queries)
        self.assertIn("FOR_CLIENT", joined)
        self.assertIn("<> $noteCategory", joined)
        self.assertNotIn("f.text", joined)
        # No project selected: no context branch is issued at all.
        self.assertNotIn("IN_CONTEXT", joined)


class CompactionPromptTests(unittest.TestCase):
    """The compaction pass is a prompt, so its properties are text properties."""

    def test_the_target_is_a_number_below_the_hard_limit(self):
        prompt = ln.build_compaction_prompt({"title": "Weekly sync", "text": "a" * 5000},
                                         max_chars=10000)
        self.assertIn("at most 7000 characters", prompt)
        self.assertIn("hard limit is 10000", prompt)
        self.assertIn("### NOTE TITLE\nWeekly sync", prompt)
        self.assertIn("### NOTE TEXT\na", prompt)

    def test_it_never_slices_the_note(self):
        note = {"title": "T", "text": "b" * 9000}
        prompt = ln.build_compaction_prompt(note, max_chars=10000)
        # The whole body reaches the model. A compaction that receives a
        # prefix condenses a fragment and silently drops the tail.
        self.assertIn("b" * 9000, prompt)

    def test_a_missing_body_still_returns_a_prompt(self):
        prompt = ln.build_compaction_prompt({}, max_chars=100)
        self.assertIn("(untitled)", prompt)
        self.assertIn("(empty)", prompt)


class NoteStructureTests(unittest.TestCase):
    """A note that renders as one paragraph is the reported defect.

    Production returned `{"text": "The HAL Context Layer will ... "}` -- 1023
    characters with no newline in it at all -- and `renderLiveNote` handed it
    to `marked.parse`, which correctly rendered one `<p>`. The model had been
    asked for "multiple paragraphs" and answered a summary; a prompt is not a
    guard, so the shape of the answer is now checked.
    """

    def test_a_long_single_paragraph_is_a_problem(self):
        problem = ln.note_structure_problem("The layer will generate " * 40)
        self.assertTrue(problem)
        self.assertIn("block", problem)

    def test_two_paragraphs_are_structure(self):
        text = "First thought about the migration.\n\nSecond thought about the owner."
        self.assertEqual(ln.note_structure_problem(text), "")

    def test_a_short_single_paragraph_is_left_alone(self):
        # Nothing to split, and forcing a break into two sentences would be
        # editorial rather than structural.
        self.assertEqual(ln.note_structure_problem("Short note."), "")

    def test_a_heading_does_not_rescue_one_long_paragraph(self):
        text = "## Decisions\n\n" + "The same dense block of prose. " * 30
        self.assertTrue(ln.note_structure_problem(text))

    def test_a_heading_with_paragraphs_under_it_is_structure(self):
        text = "## Decisions\n\nOne decision.\n\n## Actions\n\nOne action."
        self.assertEqual(ln.note_structure_problem(text), "")

    def test_an_empty_note_is_reported_rather_than_read_as_structure(self):
        self.assertIn("empty", ln.note_structure_problem("   "))

    def test_the_repair_prompt_carries_the_note_and_no_transcript(self):
        prompt = ln.build_structure_prompt(
            {"title": "Weekly sync", "text": "One long block."})
        self.assertIn("### NOTE TITLE\nWeekly sync", prompt)
        self.assertIn("### NOTE TEXT\nOne long block.", prompt)
        self.assertIn("Re-format this note", prompt)

    def test_the_repair_system_prompt_forbids_rewriting_content(self):
        prompt = ln.STRUCTURE_SYSTEM_PROMPT
        self.assertIn("not a summary", prompt)
        self.assertIn("Do not shorten, merge or drop", prompt)


class NoteReferenceFallbackTests(unittest.TestCase):
    """A note that names a record must link it, even when the model says [].

    Production wrote a note on the HAL context layer with `referencedFactIds:
    []`, so the fact carried metadata (`source: live_notes`, `transcriptionId`,
    `segmentIds`) and no `REFERENCES` edge at all -- "not linked to the
    corresponding facts, only the metadata is added". The model is asked to
    choose; this is the floor underneath the choice.
    """

    CANDS = [
        {"id": "f1", "name": "HAL Context Layer architecture"},
        {"id": "f2", "name": "Jane Smith"},
        {"id": "f3", "name": "AI"},
    ]

    def test_a_title_the_note_names_is_linked(self):
        text = "## Design\n\nThe HAL Context Layer architecture was agreed."
        self.assertEqual(ln.note_reference_fallback(text, self.CANDS), ["f1"])

    def test_matching_is_case_insensitive(self):
        text = "jane smith will own the cutover."
        self.assertEqual(ln.note_reference_fallback(text, self.CANDS), ["f2"])

    def test_a_short_title_is_not_a_name(self):
        # "AI" is a word, not a record title. Linking on it would put the note
        # on a fact it never mentioned, which is the over-linking the prompt
        # was first corrected for.
        self.assertEqual(ln.note_reference_fallback("the AI work", self.CANDS), [])

    def test_nothing_named_links_nothing(self):
        self.assertEqual(ln.note_reference_fallback("Unrelated text.", self.CANDS), [])

    def test_an_empty_note_links_nothing(self):
        self.assertEqual(ln.note_reference_fallback("", self.CANDS), [])

    def test_the_reference_limit_is_honoured(self):
        cands = [{"id": "g%d" % i, "name": "Project Alpha %d" % i}
                 for i in range(30)]
        text = " ".join(c["name"] for c in cands)
        self.assertEqual(len(ln.note_reference_fallback(text, cands)),
                         ln.LIVE_REFERENCE_LIMIT)

    def test_longer_titles_win_the_cap(self):
        # With one slot, the more specific record is the one the note is about.
        cands = [{"id": "short", "name": "Alpha"},
                 {"id": "long", "name": "Alpha Beta Gamma"}]
        self.assertEqual(
            ln.note_reference_fallback("Alpha Beta Gamma and Alpha", cands,
                                       limit=1),
            ["long"])


class NoteStructureRepairTests(unittest.TestCase):
    """The repair pass is driven, because keeping the original is the property.

    A re-format that fails must return the note unchanged: a wall of text is
    still worth reading, and a rewrite with a decision dropped is not something
    this pass can detect.
    """

    PATH = "mem-mcp/src/mem_mcp/api/live_pipeline.py"

    def _lift(self, reply):
        import ast
        import asyncio
        import json
        import types
        import test_share_endpoints

        source = test_share_endpoints._read(self.PATH)
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == "_reformat_note")
        module = ast.Module(body=[node], type_ignores=[])
        ast.fix_missing_locations(module)

        calls = []
        logs = []

        async def fake_call(job, prompt, system, num_predict, parse=None,
                            model=None, base_url=None):
            calls.append({"prompt": prompt, "system": system,
                          "num_predict": num_predict,
                          "model": model, "base_url": base_url})
            if isinstance(reply, BaseException):
                raise reply
            return parse(reply) if parse else reply

        namespace = {
            "asyncio": asyncio,
            "json": json,
            "LARGE_MODEL": "test-large", "LARGE_LLM_URL": "http://large:11434",
            "logger": types.SimpleNamespace(
                warning=lambda *a, **k: logs.append(a[0] % a[1:])),
            "_set_job": lambda job, **kwargs: None,
            "live_output_budget": ln.live_output_budget,
            "build_structure_prompt": ln.build_structure_prompt,
            "note_structure_problem": ln.note_structure_problem,
            "parse_note_json": ln.parse_note_json,
            "STRUCTURE_SYSTEM_PROMPT": ln.STRUCTURE_SYSTEM_PROMPT,
            "LiveNoteError": ln.LiveNoteError,
            "LiveNoteTooLong": ln.LiveNoteTooLong,
            "_call_live_llm": fake_call,
        }
        exec(compile(module, "<lift:_reformat_note>", "exec"), namespace)
        return namespace["_reformat_note"], calls, logs

    NOTE = {"title": "Weekly sync", "text": "One long block of prose. " * 30,
            "referencedFactIds": ["f1"]}

    def test_a_structured_answer_is_used_when_it_keeps_the_content(self):
        import asyncio
        import json
        body = "One long block of prose. " * 30
        answer = json.dumps({
            "title": "Weekly sync",
            "text": ("## Decisions\n\n" + body[:len(body)//2] +
                     "\n\n## Actions\n\n" + body[len(body)//2:]),
        })
        reformat, calls, _logs = self._lift(answer)
        result = asyncio.run(reformat({}, dict(self.NOTE), {"f1"}))
        self.assertIn("## Decisions", result["text"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["system"], ln.STRUCTURE_SYSTEM_PROMPT)
        self.assertIn("One long block of prose.", calls[0]["prompt"])

    def test_a_repair_that_drops_content_keeps_the_original(self):
        import asyncio
        import json
        answer = json.dumps({
            "title": "Weekly sync",
            "text": "## Decisions\n\nOne decision.\n\n## Actions\n\nOne action.",
        })
        reformat, _calls, logs = self._lift(answer)
        note = dict(self.NOTE)
        result = asyncio.run(reformat({}, note, {"f1"}))
        self.assertEqual(result["text"], note["text"],
                         msg="a formatting pass must not shorten the note")
        self.assertTrue(
            any("lost content" in message for message in logs),
            msg=f"a content-dropping repair must be logged: {logs}",
        )

    def test_an_answer_that_is_still_one_block_keeps_the_original(self):
        import asyncio
        import json
        answer = json.dumps({"title": "Weekly sync",
                             "text": "Still one block. " * 60})
        reformat, _calls, logs = self._lift(answer)
        note = dict(self.NOTE)
        result = asyncio.run(reformat({}, note, {"f1"}))
        self.assertEqual(result["text"], note["text"])
        self.assertTrue(logs, "a repair that did not take must say so")

    def test_a_failed_repair_keeps_the_original(self):
        import asyncio
        reformat, _calls, _logs = self._lift(ln.LiveNoteError("unusable answer"))
        note = dict(self.NOTE)
        result = asyncio.run(reformat({}, note, {"f1"}))
        self.assertEqual(result["text"], note["text"])

    def test_an_over_long_repair_keeps_the_original(self):
        import asyncio
        reformat, _calls, _logs = self._lift(ln.LiveNoteTooLong("too long"))
        note = dict(self.NOTE)
        result = asyncio.run(reformat({}, note, {"f1"}))
        self.assertEqual(result["text"], note["text"])


class JobContractTests(unittest.TestCase):
    """Pins the source-level contract of the background note job."""

    SOURCES = (
        "src/mem_mcp/api/live_manager.py",
        "src/mem_mcp/api/live_jobs.py",
        "src/mem_mcp/api/live_storage.py",
        "src/mem_mcp/api/live_pipeline.py",
    )

    @classmethod
    def setUpClass(cls):
        import ast
        from pathlib import Path
        base = Path(__file__).resolve().parent.parent
        cls.parsed = []
        for relpath in cls.SOURCES:
            path = base / relpath
            if not path.is_file():
                raise AssertionError(f"lift source does not exist: {relpath}")
            source = path.read_text()
            cls.parsed.append((source, ast.parse(source)))

    def _segment(self, name):
        import ast
        for source, tree in self.parsed:
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                    return ast.get_source_segment(source, node) or ""
        self.fail(f"{name} not found")

    def test_commit_rechecks_the_generation_before_writing(self):
        body = self._segment("_commit_note_window")
        check = body.index("_still_current(job)")
        first_write = body.index("db_update_memory")
        self.assertLess(check, first_write,
                        "the generation check must precede the first write")

    def test_commit_is_shielded(self):
        body = self._segment("_refresh_note")
        self.assertIn("asyncio.shield(", body)

    def test_a_recording_job_is_deferred_not_consumed(self):
        body = self._segment("_run_note_job")
        self.assertIn("deferred", body)
        self.assertIn("RecordingActiveError", body)

    def test_background_summarize_yields_between_windows(self):
        body = self._segment("_refresh_note")
        self.assertIn("await asyncio.sleep(0)", body,
                      msg="the background note job must yield so the recording "
                          "WebSocket keeps processing audio")

    def test_background_summarize_skips_asr_unload(self):
        body = self._segment("_call_live_llm")
        self.assertIn("if not LIVE_BACKGROUND_SUMMARIZE:", body)
        self.assertLess(body.index("if not LIVE_BACKGROUND_SUMMARIZE:"),
                        body.index("await _unload_asr()"))

    def test_windows_are_processed_sequentially(self):
        body = self._segment("_refresh_note")
        self.assertNotIn("gather(", body)
        self.assertIn("for window in", body)

    def test_an_unstructured_note_is_reformatted_before_it_is_committed(self):
        # Checking after the commit would repair a note the reader already has.
        # The check and the repair are a pair, so both are pinned here: a
        # helper that is tested in isolation is not a test of its call site.
        body = self._segment("_refresh_note")
        check = body.index("note_structure_problem(")
        repair = body.index("_reformat_note(")
        commit = body.index("_commit_note_window")
        self.assertLess(check, repair,
                        "the structure check must be what decides to repair")
        self.assertLess(repair, commit,
                        "the note must be re-formatted before it is written")

    def test_references_the_model_dropped_are_linked_from_the_note(self):
        # The note is written with `db_set_note_references`, so the fallback has
        # to run before the commit or the fact keeps its metadata and no links.
        body = self._segment("_refresh_note")
        fallback = body.index("note_reference_fallback(")
        commit = body.index("_commit_note_window")
        self.assertLess(fallback, commit)

    def test_refresh_note_loads_history_before_the_window_loop(self):
        body = self._segment("_refresh_note")
        self.assertIn("_history_messages_for_job(", body)
        self.assertIn("for window in windows:", body)
        self.assertLess(body.index("_history_messages_for_job("),
                        body.index("for window in windows:"))

    def test_refresh_note_passes_history_seed_and_a_live_note_label(self):
        body = self._segment("_refresh_note")
        call = body[body.index("_call_live_llm("):]
        self.assertIn("history_seed=history", call)
        self.assertIn(
            'label=f"live_note {transcription_id} w{window_index}/{len(windows)}"',
            call,
        )
        self.assertIn("window_index = 0", body)
        self.assertIn("window_index += 1", body)

    def test_refresh_note_counts_history_and_resets_before_refusing(self):
        body = self._segment("_refresh_note")
        self.assertIn("len(prompt) + len(system_prompt)", body)
        self.assertIn("note_system_prompt(", body)
        self.assertIn(
            "tools = note_tools(", body,
            msg="every window carries the same tools: a tool call must be "
                "honored, never dropped",
        )
        self.assertIn("include_fact_tools=not general_note", body)
        self.assertIn("include_template_tool=True", body)
        self.assertIn("total_chars <= max(int(LIVE_WINDOW) * 2, 12000)", body)
        self.assertIn("windows = [segments]", body)
        self.assertIn("history_chars=live_history_chars(history)", body)
        self.assertIn('if not budget["ok"] and history:', body)
        budget_idx = body.index("history_chars=live_history_chars(history)")
        # A rebuild also clears the continuation cache at the top of the job;
        # this test pins the budget-driven reset, so search after the count.
        reset_idx = body.index("clear_note_history(transcription_id)",
                               budget_idx)
        raise_idx = body.index("raise LiveNoteTooLong(")
        self.assertLess(budget_idx, reset_idx,
                        msg="history must be counted before any reset decision")
        self.assertLess(reset_idx, raise_idx,
                        msg="history must be reset before refusing the window")
        reset_slice = body[budget_idx:reset_idx]
        self.assertIn("logger.info(", reset_slice)
        self.assertIn("live_history_chars(history)", reset_slice)
        self.assertIn("history = []", reset_slice)
        recomputed = body.index("history_chars=0")
        self.assertGreater(recomputed, reset_idx)
        self.assertLess(recomputed, raise_idx)

    def test_refresh_note_remembers_history_only_after_commit(self):
        body = self._segment("_refresh_note")
        self.assertIn("assistant_note_turn(result)", body)
        self.assertIn('{"role": "user", "content": prompt}', body)
        commit = body.index("_commit_note_window")
        appended = body.index("assistant_note_turn(result)")
        remember = body.index("_remember_note_history(")
        self.assertLess(commit, appended,
                        msg="a failed turn must never enter history")
        self.assertLess(appended, remember)
        remember_block = body[remember:remember + 400]
        self.assertIn("working", remember_block)
        self.assertIn('result["referencedFactIds"]', remember_block)

    def test_deleting_a_transcription_clears_history_before_graph_deletes(self):
        body = self._segment("db_delete_transcription")
        self.assertIn("clear_note_history(transcription_id)", body)
        self.assertLess(body.index("clear_note_history(transcription_id)"),
                        body.index("DETACH DELETE"))

    def test_deleting_a_transcription_clears_continuous_state(self):
        body = self._segment("db_delete_transcription")
        self.assertIn("clear_continuous_state(transcription_id)", body)
        self.assertLess(body.index("clear_continuous_state(transcription_id)"),
                        body.index("DETACH DELETE"))

    def test_releasing_a_note_clears_history_for_its_transcriptions(self):
        body = self._segment("release_note_segments")
        self.assertIn("RETURN t.id AS id", body)
        self.assertIn(".data()", body)
        self.assertIn("clear_note_history(", body)


class AudioWatchdogTests(unittest.TestCase):
    """An open recorder that sends nothing must leave a line in the log.

    This is the diagnostic for a suspended `AudioContext`: the socket is up,
    the UI says "recording", and the browser is producing no audio at all. Every
    other symptom of that is "no transcript yet", which is also what a quiet
    room looks like, so the absence of audio has to be counted and reported
    rather than inferred.
    """

    _route_source = AsrProxyTests._route_source

    def test_forwarded_audio_is_counted_after_it_is_sent(self):
        route = self._route_source()
        send = route.index("await upstream.send(payload)")
        count = route.index('audio_blocks["value"] += 1')
        self.assertLess(send, count,
                        msg="the block counter must account for audio that was "
                            "actually forwarded, not for one that raised")

    def test_a_silent_recording_warns_once_and_names_the_cause(self):
        route = self._route_source()
        self.assertIn("async def audio_watchdog()", route)
        self.assertIn('if stopping or audio_blocks["value"]:', route,
                      msg="the watchdog must not warn after audio arrived")
        self.assertIn("mem.logger.warning(", route)
        self.assertIn("AudioContext", route,
                      msg="the warning has to name the cause, or the operator has "
                          "the same puzzle with a log line attached")

    def test_the_watchdog_is_started_and_cancelled(self):
        route = self._route_source()
        self.assertIn("audio_task = asyncio.create_task(audio_watchdog())", route)
        self.assertIn("audio_task.cancel()", route,
                      msg="an uncancelled watchdog leaks one task per recording")
        self.assertIn("audioBlocks=", route,
                      msg="the stopped line reports the count, so a completed "
                          "recording with audioBlocks=0 explains itself")


class LiveCaptureAudioOrderTests(unittest.TestCase):
    """The audio context must be running before anything else awaits.

    Chrome hands out a user activation that any `await` spends. A context
    created after the permission prompt -- or after the WebSocket connect --
    therefore starts `suspended`, a suspended context never runs the audio
    graph, `process()` is never called, the worklet posts nothing and **not one
    byte reaches the socket**. There is no exception and no console error
    anywhere: the recorder simply looks live and silent. That is why `start()`
    is driven here against a fake audio graph instead of being read.
    """

    @classmethod
    def setUpClass(cls):
        import shutil
        cls.node = shutil.which("node")
        if not cls.node:
            raise unittest.SkipTest("node is not installed; the JS is not executable here")
        import test_share_endpoints
        cls._share = test_share_endpoints

    def _run(self, cases):
        import json
        import os
        import re
        import subprocess
        import tempfile

        share = self._share
        payload = "".join(
            f"  try {{ out[{name!r}] = ({expr}); }} "
            f"catch (e) {{ out[{name!r}] = 'THREW: ' + e.message; }}\n"
            for name, expr in cases
        )
        harness = share._NODE_HARNESS.replace(
            "__APP_JS__", source_lookup.dashboard_js()
        ).replace("__CASES__", payload)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "live.js")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(harness)
            proc = subprocess.run([self.node, path], capture_output=True,
                                  text=True, timeout=120)
        if proc.returncode != 0:
            self.fail("the dashboard script did not load under the fake DOM: "
                      + proc.stderr.strip()[:400])
        return json.loads(proc.stdout)

    # A fake graph that records the order in which it is touched. `stuck`
    # models the autoplay policy: the context exists but never leaves
    # `suspended`, which is exactly what the old code got.
    _FAKES = r"""
      const order = [];
      const stuck = __STUCK__;
      class FakeCtx {
        constructor() {
          this.state = stuck ? 'suspended' : 'running';
          this.sampleRate = 48000;
          this.audioWorklet = { addModule: async () => { order.push('module'); } };
          order.push('ctx');
        }
        async resume() { order.push('resume'); if (!stuck) this.state = 'running'; }
        createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
        close() { this.state = 'closed'; }
      }
      window.AudioContext = FakeCtx;
      navigator.mediaDevices = {
        getUserMedia: async () => {
          order.push('mic');
          return { getTracks: () => [{ stop() {} }] };
        },
      };
      window.AudioWorkletNode = class {
        constructor() { this.port = {}; order.push('worklet'); }
        connect() {} disconnect() {}
      };
      class FakeWS {
        constructor() {
          order.push('ws');
          this.readyState = 0;
          setTimeout(() => {
            this.readyState = 1;
            if (this.onopen) this.onopen();
          }, 0);
        }
        send() {}
        close() {}
      }
      FakeWS.OPEN = 1;
      window.WebSocket = FakeWS;
    """

    def _fakes(self, stuck):
        return self._FAKES.replace("__STUCK__", "true" if stuck else "false")

    def test_the_context_is_created_before_the_microphone_and_the_socket(self):
        expr = ("(async () => { %s\n"
                "  await LiveCapture.start('t1', {});\n"
                "  LiveCapture._clearSilenceWatch();\n"
                "  const out = { order: order, blocks: LiveCapture.blocksSent };\n"
                "  await LiveCapture.stop(true);\n"
                "  return out; })()" % self._fakes(False))
        result = self._run([("started", expr)])["started"]
        self.assertNotIsInstance(result, str, msg=result)
        order = result["order"]
        self.assertLess(order.index("ctx"), order.index("mic"),
                        msg="the context was created after the permission prompt, "
                            "which spends the click's activation and leaves it "
                            "suspended in Chrome: nothing is ever captured")
        self.assertLess(order.index("ctx"), order.index("ws"),
                        msg="the context was created after the WebSocket connect")
        self.assertEqual(result["blocks"], 0,
                         msg="no worklet block has been seen yet, so the count "
                             "must start at zero for the watchdog to mean anything")

    def test_a_suspended_context_refuses_instead_of_recording_silence(self):
        expr = ("(async () => { %s\n"
                "  try { await LiveCapture.start('t2', {}); return {ok: true, order: order}; }\n"
                "  catch (e) { return {ok: false, msg: e.message, order: order}; } })()"
                % self._fakes(True))
        result = self._run([("stuck", expr)])["stuck"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertFalse(result["ok"], msg="a suspended context started anyway")
        self.assertIn("blocked audio", result["msg"])
        self.assertIn("suspended", result["msg"])
        self.assertNotIn("ws", result["order"],
                         msg="the socket was opened for a recorder that can never "
                             "send anything -- an open, silent connection is the "
                             "symptom this check exists to prevent")

    def test_stop_does_not_close_the_socket_before_the_server_tail_cleanup(self):
        # The server may flush asr-mcp for tens of seconds (tail drain + reader +
        # writer join). Closing the browser socket at 2.5 s cut off the decoded
        # tail. The safety close must outlast that bounded cleanup while still
        # remaining a fallback for a stuck connection.
        expr = ("(async () => {\n"
                "  const realSetTimeout = window.setTimeout;\n"
                "  let scheduled = null;\n"
                "  let closed = false;\n"
                "  window.setTimeout = (fn, ms) => { scheduled = { fn: fn, ms: ms }; return 1; };\n"
                "  window.WebSocket = { OPEN: 1 };\n"
                "  LiveCapture.active = true;\n"
                "  LiveCapture.ws = { readyState: 1, send() {}, close() { closed = true; } };\n"
                "  LiveCapture._teardownAudio = () => {};\n"
                "  try { await LiveCapture.stop(true); }\n"
                "  finally { window.setTimeout = realSetTimeout; }\n"
                "  const ms = scheduled ? scheduled.ms : null;\n"
                "  const callback = scheduled && typeof scheduled.fn === 'function';\n"
                "  if (scheduled) scheduled.fn();\n"
                "  return { ms: ms, callback: callback, closed: closed };\n"
                "})()")
        result = self._run([("stopped", expr)])["stopped"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertTrue(result["callback"],
                        msg="a stuck socket still needs a bounded close fallback")
        self.assertTrue(result["closed"],
                        msg="the fallback callback must close the socket")
        ms = result["ms"]
        self.assertIsNotNone(ms, msg="stop did not schedule a safety close")
        self.assertGreaterEqual(
            ms, 35000,
            msg=f"the browser closed after only {ms}ms, before the server's "
                "bounded tail cleanup (20s drain + 6s reader + 5s writer join)",
        )
        self.assertLessEqual(ms, 60000,
                             msg="the stuck-socket fallback must stay bounded")

    def _socket_fakes(self):
        return r"""
      const sockets = [];
      const tracks = [];
      window.setTimeout = () => 1;
      window.clearTimeout = () => {};
      class FakeCtx {
        constructor() {
          this.state = 'running';
          this.sampleRate = 48000;
          this.closed = false;
          this.audioWorklet = { addModule: async () => {} };
        }
        async resume() {}
        createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
        close() { this.state = 'closed'; this.closed = true; }
      }
      window.AudioContext = FakeCtx;
      navigator.mediaDevices = {
        getUserMedia: async () => {
          const track = { stopped: false, stop() { this.stopped = true; } };
          tracks.push(track);
          return { getTracks: () => [track] };
        },
      };
      window.AudioWorkletNode = class {
        constructor() { this.port = {}; }
        connect() {}
        disconnect() {}
      };
      class FakeWS {
        constructor(url) {
          this.url = url;
          this.readyState = 0;
          this.sent = [];
          sockets.push(this);
        }
        send(data) { this.sent.push(data); }
        close() { this.readyState = 3; }
        open() { this.readyState = 1; if (this.onopen) this.onopen({}); }
        closeFromServer(code, reason) {
          this.readyState = 3;
          if (this.onclose) this.onclose({ code: code || 1006, reason: reason || '' });
        }
        message(data) { if (this.onmessage) this.onmessage({ data: data }); }
        error() { if (this.onerror) this.onerror({}); }
      }
      FakeWS.OPEN = 1;
      window.WebSocket = FakeWS;
      const flush = () => new Promise(resolve => setImmediate(resolve));
    """

    def test_an_old_socket_close_after_a_new_start_does_not_tear_down_the_new_capture(self):
        expr = ("(async () => { %s\n"
                "  const events1 = [];\n"
                "  const events2 = [];\n"
                "  const handlers1 = {\n"
                "    open: () => events1.push('open'),\n"
                "    closed: () => events1.push('closed'),\n"
                "    message: () => events1.push('message'),\n"
                "    error: () => events1.push('error'),\n"
                "    started: () => events1.push('started'),\n"
                "    stopped: () => events1.push('stopped'),\n"
                "  };\n"
                "  const handlers2 = {\n"
                "    open: () => events2.push('open'),\n"
                "    closed: (info) => events2.push(['closed', info && info.wasActive]),\n"
                "    message: (p) => events2.push(['message', p && p.type]),\n"
                "    error: (e) => events2.push(['error', e && e.message]),\n"
                "    started: () => events2.push('started'),\n"
                "    stopped: () => events2.push('stopped'),\n"
                "  };\n"
                "  const starting1 = LiveCapture.start('t1', handlers1);\n"
                "  for (let i = 0; i < 5 && sockets.length < 1; i++) await flush();\n"
                "  const ws1 = sockets[0];\n"
                "  if (!ws1) return { fatal: 'first socket was not created' };\n"
                "  ws1.open();\n"
                "  await starting1;\n"
                "  LiveCapture._clearSilenceWatch();\n"
                "  events1.length = 0;\n"
                "  await LiveCapture.stop(false);\n"
                "  const stoppedEvents = events1.slice();\n"
                "  const starting2 = LiveCapture.start('t2', handlers2);\n"
                "  for (let i = 0; i < 5 && sockets.length < 2; i++) await flush();\n"
                "  const ws2 = sockets[1];\n"
                "  if (!ws2) return { fatal: 'second socket was not created' };\n"
                "  ws2.open();\n"
                "  await starting2;\n"
                "  LiveCapture._clearSilenceWatch();\n"
                "  const ctx2 = LiveCapture.ctx;\n"
                "  const stream2 = LiveCapture.stream;\n"
                "  const node2 = LiveCapture.node;\n"
                "  const source2 = LiveCapture.source;\n"
                "  const activeBefore = LiveCapture.active;\n"
                "  const ownerBefore = LiveCapture.ws === ws2;\n"
                "  events2.length = 0;\n"
                "  ws1.error();\n"
                "  ws1.message(JSON.stringify({ type: 'paused' }));\n"
                "  ws1.message(JSON.stringify({ type: 'transcript', text: 'old tail', speaker: 'Old', start: 0, end: 1 }));\n"
                "  ws1.closeFromServer(1006, 'old socket closed late');\n"
                "  const afterOld = {\n"
                "    active: LiveCapture.active,\n"
                "    ownerIs2: LiveCapture.ws === ws2,\n"
                "    ctxSame: LiveCapture.ctx === ctx2,\n"
                "    ctxClosed: !!(ctx2 && ctx2.closed),\n"
                "    streamSame: LiveCapture.stream === stream2,\n"
                "    trackStopped: !!(tracks[1] && tracks[1].stopped),\n"
                "    nodeSame: LiveCapture.node === node2,\n"
                "    sourceSame: LiveCapture.source === source2,\n"
                "    paused: LiveCapture.paused,\n"
                "    events2: events2.slice(),\n"
                "  };\n"
                "  ws2.error();\n"
                "  const eventsAfterError = events2.slice();\n"
                "  ws2.closeFromServer(1001, 'bye');\n"
                "  const afterActiveClose = {\n"
                "    active: LiveCapture.active,\n"
                "    ws: LiveCapture.ws,\n"
                "    ctxClosed: !!(ctx2 && ctx2.closed),\n"
                "    trackStopped: !!(tracks[1] && tracks[1].stopped),\n"
                "    eventsAfterError: eventsAfterError,\n"
                "    events2: events2.slice(),\n"
                "  };\n"
                "  return {\n"
                "    stoppedEvents: stoppedEvents,\n"
                "    activeBefore: activeBefore,\n"
                "    ownerBefore: ownerBefore,\n"
                "    afterOld: afterOld,\n"
                "    afterActiveClose: afterActiveClose,\n"
                "  };\n"
                "})()" % self._socket_fakes())
        result = self._run([("old", expr)])["old"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertNotIn("fatal", result, msg=result.get("fatal"))
        self.assertEqual(result["stoppedEvents"], ["stopped"],
                         msg="an intentional Stop must still announce once")
        self.assertTrue(result["activeBefore"])
        self.assertTrue(result["ownerBefore"])
        old = result["afterOld"]
        self.assertTrue(old["active"],
                        msg="the old socket's late close deactivated the new recording")
        self.assertTrue(old["ownerIs2"],
                        msg="the old socket's late close cleared the new socket")
        self.assertTrue(old["ctxSame"])
        self.assertFalse(old["ctxClosed"],
                         msg="the old socket's late close tore down the new audio context")
        self.assertTrue(old["streamSame"])
        self.assertFalse(old["trackStopped"],
                         msg="the old socket's late close stopped the new microphone track")
        self.assertTrue(old["nodeSame"])
        self.assertTrue(old["sourceSame"])
        self.assertFalse(old["paused"],
                         msg="the old socket's message mutated the new capture's state")
        self.assertEqual(old["events2"], [],
                         msg=f"the old socket dispatched through the new handlers: {old['events2']}")
        closed = result["afterActiveClose"]
        self.assertFalse(closed["active"])
        self.assertIsNone(closed["ws"])
        self.assertTrue(closed["ctxClosed"])
        self.assertTrue(closed["trackStopped"])
        self.assertEqual(closed["eventsAfterError"],
                         [["error", "The live transcription connection failed."]],
                         msg="an active socket error must still reach its handlers")
        self.assertEqual(closed["events2"][-1], ["closed", True],
                         msg=f"the active socket close must still emit closed: {closed['events2']}")

    def test_an_intentional_stop_still_announces_once_and_ignores_the_late_close(self):
        expr = ("(async () => { %s\n"
                "  const events = [];\n"
                "  const handlers = {\n"
                "    open: () => events.push('open'),\n"
                "    closed: () => events.push('closed'),\n"
                "    message: () => events.push('message'),\n"
                "    error: () => events.push('error'),\n"
                "    started: () => events.push('started'),\n"
                "    stopped: () => events.push('stopped'),\n"
                "  };\n"
                "  const starting = LiveCapture.start('t1', handlers);\n"
                "  for (let i = 0; i < 5 && sockets.length < 1; i++) await flush();\n"
                "  const ws = sockets[0];\n"
                "  if (!ws) return { fatal: 'socket was not created' };\n"
                "  ws.open();\n"
                "  await starting;\n"
                "  LiveCapture._clearSilenceWatch();\n"
                "  events.length = 0;\n"
                "  await LiveCapture.stop(false);\n"
                "  const afterStop = {\n"
                "    events: events.slice(),\n"
                "    active: LiveCapture.active,\n"
                "    ws: LiveCapture.ws,\n"
                "    ctx: LiveCapture.ctx,\n"
                "    trackStopped: !!(tracks[0] && tracks[0].stopped),\n"
                "  };\n"
                "  ws.closeFromServer(1000, 'server finished');\n"
                "  ws.message(JSON.stringify({ type: 'transcript', text: 'late', speaker: 'A', start: 0, end: 1 }));\n"
                "  return {\n"
                "    afterStop: afterStop,\n"
                "    eventsAfterLateClose: events.slice(),\n"
                "    activeAfterLateClose: LiveCapture.active,\n"
                "    wsAfterLateClose: LiveCapture.ws,\n"
                "  };\n"
                "})()" % self._socket_fakes())
        result = self._run([("stop", expr)])["stop"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertNotIn("fatal", result, msg=result.get("fatal"))
        after = result["afterStop"]
        self.assertEqual(after["events"], ["stopped"],
                         msg="an intentional Stop must announce stopped exactly once")
        self.assertFalse(after["active"])
        self.assertIsNone(after["ws"])
        self.assertIsNone(after["ctx"])
        self.assertTrue(after["trackStopped"])
        self.assertEqual(result["eventsAfterLateClose"], ["stopped"],
                         msg="the stopped socket's late server close/messages must be ignored")
        self.assertFalse(result["activeAfterLateClose"])
        self.assertIsNone(result["wsAfterLateClose"])

    def test_an_old_connecting_socket_late_open_closes_without_touching_a_new_capture(self):
        expr = r"""(async () => {
          __FAKES__
          const events1 = [];
          const events2 = [];
          const handlers1 = {
            open: () => events1.push('open'),
            closed: () => events1.push('closed'),
            message: () => events1.push('message'),
            error: () => events1.push('error'),
            started: () => events1.push('started'),
            stopped: () => events1.push('stopped'),
          };
          const handlers2 = {
            open: () => events2.push('open'),
            closed: () => events2.push('closed'),
            message: () => events2.push('message'),
            error: (e) => events2.push(['error', e && e.message]),
            started: () => events2.push('started'),
            stopped: () => events2.push('stopped'),
          };
          const starting1 = LiveCapture.start('t1', handlers1).then(
            () => ({ ok: true }),
            (e) => ({ ok: false, msg: e && e.message }),
          );
          for (let i = 0; i < 8 && sockets.length < 1; i++) await flush();
          const ws1 = sockets[0];
          if (!ws1) return { fatal: 'first socket was not created' };
          await LiveCapture.stop(false);
          const starting2 = LiveCapture.start('t2', handlers2);
          for (let i = 0; i < 8 && sockets.length < 2; i++) await flush();
          const ws2 = sockets[1];
          if (!ws2) return { fatal: 'second socket was not created' };
          ws2.open();
          await starting2;
          LiveCapture._clearSilenceWatch();
          const ctx2 = LiveCapture.ctx;
          const stream2 = LiveCapture.stream;
          const node2 = LiveCapture.node;
          const source2 = LiveCapture.source;
          events1.length = 0;
          events2.length = 0;
          // The old socket finished its handshake after a new capture owns the mic.
          ws1.open();
          const oldResult = await starting1;
          for (let i = 0; i < 4; i++) await flush();
          return {
            oldResult: oldResult,
            ws1State: ws1.readyState,
            ws2State: ws2.readyState,
            active: LiveCapture.active,
            ownerIs2: LiveCapture.ws === ws2,
            ctxSame: LiveCapture.ctx === ctx2,
            ctxClosed: !!(ctx2 && ctx2.closed),
            streamSame: LiveCapture.stream === stream2,
            track2Stopped: !!(tracks[1] && tracks[1].stopped),
            nodeSame: LiveCapture.node === node2,
            sourceSame: LiveCapture.source === source2,
            events1: events1.slice(),
            events2: events2.slice(),
            ws2Sent: ws2.sent.slice(),
          };
        })()""".replace("__FAKES__", self._socket_fakes())
        result = self._run([("connecting", expr)])["connecting"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertNotIn("fatal", result, msg=result.get("fatal"))
        self.assertFalse(result["oldResult"]["ok"],
                         msg="the old connecting start should reject after losing ownership")
        self.assertEqual(result["ws1State"], 3,
                         msg="the orphaned connecting socket was left open")
        self.assertEqual(result["ws2State"], 1,
                         msg="the new capture's socket must remain open")
        self.assertTrue(result["active"],
                        msg="the old rejected start stopped the new capture")
        self.assertTrue(result["ownerIs2"],
                        msg="the old rejected start cleared the new socket")
        self.assertTrue(result["ctxSame"])
        self.assertFalse(result["ctxClosed"],
                         msg="the old rejected start tore down the new audio context")
        self.assertTrue(result["streamSame"])
        self.assertFalse(result["track2Stopped"],
                         msg="the old rejected start stopped the new microphone track")
        self.assertTrue(result["nodeSame"])
        self.assertTrue(result["sourceSame"])
        self.assertEqual(result["events1"], [],
                         msg="an old start must not dispatch through its stale handlers")
        self.assertEqual(result["events2"], [],
                         msg=f"the old start dispatched through the new handlers: {result['events2']}")
        self.assertEqual(result["ws2Sent"], [],
                         msg="the old rejected start sent stop on the new capture's socket")


class PauseTailTests(unittest.TestCase):
    """A pause must end the stream, not merely hang up on it.

    asr-mcp ends a turn on 320 ms of sub-threshold *audio* and then holds the
    closed turn for a wall-clock second before decoding. A client that stops
    sending therefore loses the last utterance twice over: the detector's open
    turn is only flushed at disconnect, and whatever that flush produces is
    written to a socket the client has already closed. Both halves are pinned
    here -- the frames by calling the builder, the order by reading the one
    call site, because a swapped pair of awaits is invisible in a diff.
    """

    _route_source = AsrProxyTests._route_source

    def test_the_tail_is_silence_then_the_end_of_stream_frame(self):
        frames = ln.pause_flush_frames()
        self.assertGreater(len(frames), 1,
                           msg="the flush frame alone drops the open utterance: "
                               "asr-mcp skips its own detector flush once it sees one")
        self.assertEqual(frames[-1], ln.LIVE_FLUSH_FRAME,
                         msg="the end-of-stream frame must come last, after the "
                             "silence that closes the turn")

    def test_the_end_of_stream_frame_is_the_shape_asr_mcp_parses(self):
        import struct
        magic, version, msg_type, channel, start, samples, sequence = struct.unpack(
            "<4sBBHQII", ln.LIVE_FLUSH_FRAME
        )
        self.assertEqual(magic, b"LVT1")
        self.assertEqual(version, 1)
        self.assertEqual(msg_type, 2, msg="2 is MSG_FLUSH; 1 would be an empty turn")
        self.assertEqual((channel, start, samples, sequence), (0, 0, 0, 0))
        self.assertEqual(len(ln.LIVE_FLUSH_FRAME), 24)

    def test_the_silence_is_longer_than_the_hangover_and_short_enough_to_wait_for(self):
        frames = ln.pause_flush_frames()[:-1]
        samples = sum(len(frame) - 8 for frame in frames) // 2
        ms = samples * 1000.0 / ln.LIVE_ASR_SAMPLE_RATE
        self.assertGreaterEqual(ms, 320,
                                msg="the detector needs 10 frames of 32 ms below "
                                    "the end threshold before it closes a turn")
        self.assertLess(ms, 2000,
                        msg="a pause must not feel like a stall")

    def test_the_silence_frames_are_legacy_mic_frames_of_zeros(self):
        import struct
        for index, frame in enumerate(ln.pause_flush_frames()[:-1]):
            with self.subTest(frame=index):
                channel, _sequence = struct.unpack("<II", frame[:8])
                self.assertEqual(channel, 0, msg="channel 0 is the microphone; any "
                                                 "other channel is discarded by asr-mcp")
                self.assertFalse(any(frame[8:]),
                                 msg="the tail has to be silence, not noise")
                self.assertEqual((len(frame) - 8) % 2, 0)

    def test_no_silence_still_releases_what_the_coalescer_holds(self):
        self.assertEqual(ln.pause_flush_frames(silence_ms=0), [ln.LIVE_FLUSH_FRAME])

    def test_the_proxy_sends_the_tail_before_it_closes(self):
        route = self._route_source()
        flush = route.index("for frame in mem.pause_flush_frames():")
        close = route.index("await connection.close()")
        self.assertLess(flush, close,
                        msg="closing first is the bug: asr-mcp's flushed transcripts "
                            "are then written to a socket nobody is reading")
        drain = route.index("drained.wait()")
        self.assertLess(flush, drain)
        self.assertLess(drain, close,
                        msg="the ack has to be awaited before the local close, or "
                            "the frames that carry the tail are thrown away")

    def test_the_reader_marks_the_drain_on_the_stats_ack(self):
        route = self._route_source()
        stats = route.index('payload.get("type") == "stats"')
        self.assertIn("drained.set()", route[stats:stats + 400].split("continue", 1)[0],
                      msg="`stats` is the only end-of-stream ack asr-mcp sends, so "
                          "that branch is where the pause stops waiting")
        self.assertIn("asr_reader(upstream, offset, asr_quiet, asr_drained", route,
                      msg="the reader and the closer must share one event")
        self.assertIn('asr_drained["event"] = asyncio.Event()', route,
                      msg="a reused event would let the next pause return before "
                          "its own tail had been transcribed")


class WavSampleWriterTests(unittest.TestCase):
    """The debug WAV is exactly what asr-mcp heard, and it is playable.

    The file exists to answer "is it the browser or the recogniser?": it must
    contain the forwarded PCM byte for byte (header stripped) and a correct
    header, or listening to it proves nothing.
    """

    _route_source = AsrProxyTests._route_source

    @staticmethod
    def _frames():
        import struct
        header = ln.LIVE_AUDIO_HEADER
        return [
            header.pack(0, 0) + struct.pack("<4h", 100, -200, 300, -400),
            header.pack(0, 1) + struct.pack("<2h", 500, -600),
        ]

    def test_the_file_is_a_mono_16k_wav_with_the_forwarded_pcm(self):
        import os
        import struct
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sample.wav")
            writer = ln.WavSampleWriter(path)
            for frame in self._frames():
                writer.write(frame)
            writer.close()
            with open(path, "rb") as handle:
                blob = handle.read()

        expected = b"".join(frame[8:] for frame in self._frames())
        self.assertEqual(blob[:4], b"RIFF")
        self.assertEqual(blob[8:12], b"WAVE")
        channels, rate, byte_rate, block_align, bits = struct.unpack(
            "<HIIHH", blob[22:36])
        self.assertEqual((channels, rate, byte_rate, block_align, bits),
                         (1, 16000, 32000, 2, 16))
        self.assertEqual(blob[44:], expected,
                         msg="the 8-byte frame header must not reach the WAV")
        self.assertEqual(struct.unpack("<I", blob[40:44])[0], len(expected),
                         msg="the data chunk size is rewritten on close")
        self.assertEqual(struct.unpack("<I", blob[4:8])[0], 36 + len(expected))

    def test_the_proxy_writes_forwarded_frames_and_finalises_on_stop(self):
        route = self._route_source()
        self.assertIn("payload = highpass.process_frame(payload)", route,
                      msg="the recogniser must hear the conditioned audio")
        self.assertIn("await upstream.send(payload)", route)
        self.assertIn("sample_writer.write(payload)", route,
                      msg="the WAV must store what was forwarded upstream")
        self.assertIn("await asyncio.to_thread(sample_writer.close)", route,
                      msg="without close the header keeps zero sizes and the "
                          "file does not play")


class HighPassFilterTests(unittest.TestCase):
    """The conditioner must remove rumble without touching speech band.

    Silero's gate rejects a bass-heavy capture even when a human calls it
    clear, so the filter is what makes the recogniser accept it. Being wrong
    in either direction matters: too weak and the recording is still
    rejected, too strong and the voice itself is filtered away.
    """

    @staticmethod
    def _tone(freq, seconds=1.0, amplitude=20000):
        import math
        import struct
        count = int(ln.LIVE_ASR_SAMPLE_RATE * seconds)
        samples = [int(amplitude * math.sin(
            2.0 * math.pi * freq * index / ln.LIVE_ASR_SAMPLE_RATE))
            for index in range(count)]
        return struct.pack(f"<{count}h", *samples)

    @staticmethod
    def _rms(pcm):
        import struct
        count = len(pcm) // 2
        samples = struct.unpack(f"<{count}h", pcm)
        return (sum(sample * sample for sample in samples) / count) ** 0.5

    def _gain_at(self, freq):
        ip = ln.HighPassFilter(200.0)
        pcm = self._tone(freq)
        # Skip the settling transient, measure the steady state.
        out = ip.process(pcm[: 1600]) + ip.process(pcm[1600:])
        return self._rms(out[1600:]) / self._rms(pcm[1600:])

    def test_rumble_is_attenuated(self):
        gain = self._gain_at(100)
        self.assertLess(gain, 0.3, msg=f"100 Hz survived at {gain:.3f}")

    def test_the_cutoff_is_minus_three_db(self):
        gain = self._gain_at(200)
        self.assertAlmostEqual(gain, 0.7071, delta=0.05)

    def test_speech_band_passes_unchanged(self):
        gain = self._gain_at(1000)
        self.assertGreater(gain, 0.95, msg=f"1 kHz was altered to {gain:.3f}")

    def test_state_carries_across_blocks(self):
        pcm = self._tone(150)
        whole = ln.HighPassFilter(200.0).process(pcm)
        split_filter = ln.HighPassFilter(200.0)
        split = (split_filter.process(pcm[: 1024 * 2])
                 + split_filter.process(pcm[1024 * 2:]))
        self.assertEqual(split, whole,
                         msg="a per-block reset would click at every boundary")

    def test_the_frame_header_is_preserved(self):
        import struct
        frame = ln.LIVE_AUDIO_HEADER.pack(0, 7) + struct.pack("<4h", 100, -200, 300, -400)
        out = ln.HighPassFilter(200.0).process_frame(frame)
        self.assertEqual(out[:8], frame[:8])
        self.assertEqual(len(out), len(frame))

    def test_an_impossible_cutoff_is_refused(self):
        for cutoff in (0, -10, ln.LIVE_ASR_SAMPLE_RATE / 2):
            with self.subTest(cutoff=cutoff):
                with self.assertRaises(ValueError):
                    ln.HighPassFilter(cutoff)


class StopCleanupTests(unittest.TestCase):
    """Stop must flush the tail and always finish teardown.

    The route's ``finally`` cancels the writer and watchdog tasks. In Python
    3.11+ ``asyncio.CancelledError`` is a ``BaseException``, so an
    ``except Exception`` around ``await task`` let the cancellation escape the
    ``finally`` and skipped the status write, gate release, final log and
    websocket close. The shared cleanup also closed upstream with
    ``wait_tail=False``, dropping the open final utterance on Stop. These tests
    drive the shipping route with a fake socket and upstream rather than
    reading the source, so either regression fails behaviourally.
    """

    def _run_stop(self, *, fail_send=False, send_stats=True,
                  cancel_reader=False, drain_timeout=0.5,
                  browser_send_fails=False, browser_fail_after=None,
                  browser_send_cancels=False, tail_text=None,
                  tail_binary=False, session_id="desktop-session",
                  preclaim_owner=None):
        import asyncio
        import json
        import types
        import urllib.parse

        events = []
        logs = []
        status_writes = []
        sent_frames = []
        published = []
        scheduled_pipelines = []
        ws = None
        upstream = None

        class FakeDisconnect(Exception):
            pass

        class FakeLogger:
            def info(self, msg):
                logs.append(("info", msg))
                events.append(("log", "info", msg))

            def warning(self, msg):
                logs.append(("warning", msg))
                events.append(("log", "warning", msg))

            def error(self, msg):
                logs.append(("error", msg))
                events.append(("log", "error", msg))

        class FakeWebSocket:
            def __init__(self):
                self.headers = {}
                self.scope = {"session": types.SimpleNamespace(
                    session_id=session_id)}
                self.sent_json = []
                self.sent_text = []
                self.closed = []
                self.browser_send_attempts = 0

            async def accept(self):
                events.append(("ws_accept",))

            async def send_json(self, payload):
                events.append(("ws_send_json", payload))
                self.sent_json.append(payload)

            def _maybe_interrupt_browser_send(self):
                self.browser_send_attempts += 1
                if browser_send_cancels:
                    raise asyncio.CancelledError()
                if browser_send_fails and (
                    browser_fail_after is None
                    or self.browser_send_attempts > browser_fail_after
                ):
                    raise FakeDisconnect("browser socket closed")

            async def send_text(self, raw):
                events.append(("ws_send_text", raw))
                self._maybe_interrupt_browser_send()
                self.sent_text.append(raw)

            async def send_bytes(self, raw):
                events.append(("ws_send_bytes", raw))
                self._maybe_interrupt_browser_send()

            async def receive(self):
                events.append(("ws_receive",))
                return {"type": "websocket.receive",
                        "text": json.dumps({"type": "stop"})}

            async def close(self, code=1000):
                events.append(("ws_close",))
                self.closed.append(code)

        class FakeUpstream:
            def __init__(self):
                self.incoming = asyncio.Queue()
                self.sent = []
                self.closed = False

            async def send(self, frame):
                self.sent.append(frame)
                sent_frames.append(frame)
                events.append(("upstream_send", frame == ln.LIVE_FLUSH_FRAME))
                if fail_send:
                    raise RuntimeError("upstream gone")
                if frame == ln.LIVE_FLUSH_FRAME:
                    if tail_binary:
                        await self.incoming.put(b"\x00\x01")
                    if tail_text:
                        await self.incoming.put(json.dumps({
                            "type": "transcript",
                            "text": tail_text,
                            "speaker": "Ana",
                            "start": 1.0,
                            "end": 2.0,
                        }))
                    if send_stats:
                        await self.incoming.put(json.dumps({"type": "stats"}))

            async def close(self):
                self.closed = True
                events.append(("upstream_close",))
                if cancel_reader:
                    await self.incoming.put(asyncio.CancelledError())
                else:
                    await self.incoming.put(None)

            def __aiter__(self):
                return self

            async def __anext__(self):
                item = await self.incoming.get()
                if item is None:
                    raise StopAsyncIteration
                if isinstance(item, BaseException):
                    raise item
                return item

        gate = ln.LivePriorityGate()

        class TrackingGate:
            def is_recording(self, user_id):
                return gate.is_recording(user_id)

            def begin_recording(self, user_id):
                events.append(("gate_begin", user_id))
                return gate.begin_recording(user_id)

            def end_recording(self, user_id):
                events.append(("gate_end", user_id))
                gate.end_recording(user_id)

            def claim_live_stream(self, user_id, transcription_id, owner):
                events.append(("stream_claim", user_id, transcription_id, owner))
                return gate.claim_live_stream(
                    user_id, transcription_id, owner)

            def release_live_stream(self, user_id, transcription_id=None,
                                    owner=None):
                events.append(("stream_release", user_id, transcription_id, owner))
                return gate.release_live_stream(
                    user_id, transcription_id, owner)

            def live_stream_info(self, user_id):
                return gate.live_stream_info(user_id)

        if preclaim_owner is not None:
            gate.claim_live_stream("alice", "tr-1", preclaim_owner)

        def db_get_transcription(transcription_id, user_id):
            events.append(("db_get_transcription", transcription_id))
            return {"clientId": None, "language": "auto"}

        def db_update_transcription(transcription_id, user_id, a, b, status):
            events.append(("db_status", status))
            status_writes.append(status)

        def db_client_correction_rules(user_id, client_id):
            return []

        def db_transcription_state(transcription_id, user_id):
            return {"maxEndSec": 0.0, "segmentCount": 0, "unconsumedCount": 0}

        def db_append_segment(*args, **kwargs):
            events.append(("db_append_segment", args))

        def db_set_segment_boundary(*args):
            events.append(("db_set_boundary",))

        async def notify_live_segments_stored(*args):
            events.append(("notify",))

        def schedule_pause_pipeline(transcription_id, user_id):
            events.append((
                "schedule_pause_pipeline", transcription_id, user_id))
            scheduled_pipelines.append((transcription_id, user_id))

        async def publish_db_event(user_id, event_type, payload):
            events.append(("publish", event_type, payload))
            published.append((user_id, event_type, payload))

        async def no_op():
            return None

        async def fake_ws_fail(websocket, code, message):
            events.append(("ws_fail", code, message))
            await websocket.send_json({
                "type": "error", "code": code, "message": message})
            await websocket.close(code=code)

        async def ws_connect(url, **kwargs):
            nonlocal upstream
            upstream = FakeUpstream()
            events.append(("upstream_connect", url))
            return upstream

        mem = types.SimpleNamespace(
            LIVE_GATE=TrackingGate(),
            logger=FakeLogger(),
            BASE_URL="https://example.test",
            ASR_WS_URL="ws://asr.invalid/api/asr/ws/stream",
            LIVE_UNLOAD_ON_RECORD=False,
            LIVE_BACKGROUND_SUMMARIZE=False,
            LARGE_MODEL="test-model",
            live_notes_origin_allowed=lambda *args: True,
            db_get_transcription=db_get_transcription,
            db_update_transcription=db_update_transcription,
            db_client_correction_rules=db_client_correction_rules,
            db_transcription_state=db_transcription_state,
            db_append_segment=db_append_segment,
            db_set_segment_boundary=db_set_segment_boundary,
            notify_live_segments_stored=notify_live_segments_stored,
            schedule_pause_pipeline=schedule_pause_pipeline,
            pause_flush_frames=ln.pause_flush_frames,
            publish_db_event=publish_db_event,
        )
        namespace = {
            "__builtins__": __builtins__,
            "asyncio": asyncio,
            "json": json,
            "urllib": urllib.parse,
            "mem": mem,
            "vault_sessions": types.SimpleNamespace(
                get_asr_token=lambda user_id: "test-token"),
            "WebSocket": object,
            "WebSocketDisconnect": FakeDisconnect,
            "_websocket_user": lambda websocket: "alice",
            "_websocket_request_origin": lambda websocket: "",
            "_live_owner_token": lambda target: (
                target.scope["session"].session_id if target.scope else ""),
            "_live_stream_info": lambda uid: gate.live_stream_info(uid),
            "_ws_fail": fake_ws_fail,
            "_ws_connect": ws_connect,
            "_WS_HEADER_KWARG": "additional_headers",
            "_asr_url_with_language": lambda base, language: base,
            "_unload_live_model": no_op,
            "asr_segment": ln.asr_segment,
            "segment_slice_continuation": ln.segment_slice_continuation,
            "merge_segment_slice": ln.merge_segment_slice,
            "LIVE_SEGMENT_SEPARATION_SEC": ln.LIVE_SEGMENT_SEPARATION_SEC,
            "apply_corrections": lambda text, rules: (text, []),
            "_LIVE_AUDIO_WARN_SECONDS": 60,
            "_LIVE_TAIL_DRAIN_SECONDS": drain_timeout,
            "router": types.SimpleNamespace(
                websocket=lambda *args, **kwargs: (lambda fn: fn)),
        }
        gui_functions({"live_stream", "_announce_gate_release"}, namespace,
                      path="src/mem_mcp/api/routes_live.py")
        ws = FakeWebSocket()
        failure = None
        try:
            asyncio.run(namespace["live_stream"](ws, "tr-1"))
        except BaseException as exc:  # noqa: BLE001 -- report what escaped
            failure = exc
        return types.SimpleNamespace(
            failure=failure,
            events=events,
            logs=logs,
            status_writes=status_writes,
            sent_frames=sent_frames,
            published=published,
            scheduled_pipelines=scheduled_pipelines,
            ws=ws,
            upstream=upstream,
            gate=gate,
            gate_recording=gate.is_recording("alice"),
            live_stream=gate.live_stream_info("alice"),
        )

    def _assert_cleanup_finished(self, result):
        import asyncio
        self.assertIsNone(
            result.failure,
            msg=f"stop cleanup leaked {type(result.failure).__name__}: "
                f"{result.failure}; events={result.events}",
        )
        self.assertEqual(result.status_writes[-1:], ["paused"],
                         msg=f"final status write missing: {result.status_writes}")
        self.assertIn(("gate_end", "alice"), result.events)
        self.assertFalse(result.gate_recording,
                         msg="the in-memory live gate was not released")
        self.assertIn(
            ("publish", "live_gate_released", {"transcriptionId": "tr-1"}),
            result.events,
        )
        self.assertTrue(
            any(level == "info" and "recording stopped" in msg
                for level, msg in result.logs),
            msg=f"final stop log missing: {result.logs}",
        )
        self.assertTrue(result.ws.closed,
                        msg="websocket.close() was skipped")
        self.assertEqual(
            result.scheduled_pipelines,
            [("tr-1", "alice")],
            msg="Stop must trigger the server-side pause pipeline once",
        )
        events = result.events
        paused_at = events.index(("db_status", "paused"))
        gate_at = events.index(("gate_end", "alice"))
        publish_at = next(i for i, e in enumerate(events)
                          if e[0] == "publish"
                          and e[1] == "live_gate_released")
        schedule_at = events.index(
            ("schedule_pause_pipeline", "tr-1", "alice"))
        log_at = next(i for i, e in enumerate(events)
                      if e[0] == "log" and "recording stopped" in e[2])
        close_at = events.index(("ws_close",))
        self.assertLess(paused_at, gate_at)
        self.assertLess(gate_at, publish_at)
        self.assertLess(publish_at, schedule_at,
                        msg="the pause pipeline must run after gate release")
        self.assertLess(schedule_at, log_at)
        self.assertLess(log_at, close_at)

    def test_stop_releases_live_stream_ownership(self):
        result = self._run_stop()
        self._assert_cleanup_finished(result)
        self.assertIsNone(result.live_stream,
                          msg="the live-stream owner must be released on stop")
        claims = [e for e in result.events if e[0] == "stream_claim"]
        releases = [e for e in result.events if e[0] == "stream_release"]
        self.assertEqual(claims, [
            ("stream_claim", "alice", "tr-1", "desktop-session")])
        self.assertEqual(releases, [
            ("stream_release", "alice", "tr-1", "desktop-session")])

    def test_another_browser_cannot_start_or_resume_a_paused_recording(self):
        result = self._run_stop(preclaim_owner="mobile-session")
        self.assertIsNone(result.failure)
        self.assertEqual(result.sent_frames, [],
                         msg="the rejected browser must never reach asr-mcp")
        self.assertIsNone(result.upstream)
        self.assertEqual(result.status_writes, [])
        self.assertEqual(result.gate.live_stream_info("alice")["owner"],
                         "mobile-session")
        self.assertTrue(any(
            e[0] == "ws_fail" and e[1] == 4502 and "another browser" in e[2]
            for e in result.events), result.events)

    def test_stop_cleanup_cancels_writer_and_watchdog_without_skipping_teardown(self):
        result = self._run_stop()
        self._assert_cleanup_finished(result)

    def test_stop_flushes_the_upstream_tail_before_closing(self):
        result = self._run_stop()
        self.assertIsNone(result.failure,
                          msg=f"stop cleanup leaked: {result.failure!r}")
        expected = ln.pause_flush_frames()
        self.assertEqual(result.sent_frames, expected,
                         msg="Stop must send silence + MSG_FLUSH, not just close "
                             "upstream")
        events = result.events
        flush_at = max(i for i, e in enumerate(events)
                       if e == ("upstream_send", True))
        stats_at = next(i for i, e in enumerate(events)
                        if e[0] == "ws_send_text" and '"stats"' in e[1])
        close_at = events.index(("upstream_close",))
        self.assertLess(flush_at, stats_at,
                        msg="the tail must be flushed before the stats ack")
        self.assertLess(stats_at, close_at,
                        msg="upstream must stay open until the stats ack arrives")
        self.assertTrue(result.upstream.sent)

    def test_stop_cleanup_survives_a_failed_tail_flush(self):
        result = self._run_stop(fail_send=True)
        self.assertTrue(result.sent_frames,
                        msg="stop must attempt the tail flush even if it fails")
        self._assert_cleanup_finished(result)

    def test_a_closed_browser_does_not_drop_the_tail_or_stop_the_stats_ack(self):
        # A real stop can outlive the browser's socket: the server spends a few
        # seconds flushing asr-mcp's tail, and the browser's safety close fires
        # first. Forwarding is best-effort, so a failed browser send must not
        # abort the reader before it parses and queues the tail that follows.
        tail = "the missing tail words"
        result = self._run_stop(
            browser_send_fails=True, tail_text=tail, tail_binary=True,
            drain_timeout=1.0, send_stats=True,
        )
        self._assert_cleanup_finished(result)
        self.assertTrue(
            any(event[0] == "ws_send_bytes" for event in result.events),
            msg="the binary frame must still be offered to the browser first",
        )
        stored = [event[1] for event in result.events
                  if event[0] == "db_append_segment"]
        self.assertTrue(
            any(args[2] == tail for args in stored),
            msg=f"the decoded tail was lost after the browser send failed: "
                f"stored={stored}; logs={result.logs}",
        )
        tail_at = next(i for i, event in enumerate(result.events)
                       if event[0] == "db_append_segment" and event[1][2] == tail)
        paused_at = result.events.index(("db_status", "paused"))
        self.assertLess(tail_at, paused_at,
                        msg="the tail must be stored before stop marks the row paused")
        self.assertFalse(
            any(level == "warning" and "ASR stream ended" in msg
                for level, msg in result.logs),
            msg="a disconnected browser is not an ASR stream failure",
        )
        self.assertFalse(
            any(level == "warning" and "tail of tr-1 did not arrive" in msg
                for level, msg in result.logs),
            msg="the stats ack was not processed after the browser send failed",
        )
        self.assertEqual(
            len([msg for level, msg in result.logs
                 if level == "warning" and "browser forward failed" in msg]),
            1,
            msg="a closed browser must be reported once, not on every later message",
        )

    def test_a_browser_send_that_fails_after_an_earlier_success_still_stores_the_tail(self):
        import json
        tail = "spoken words before the browser closed"
        result = self._run_stop(
            browser_send_fails=True, browser_fail_after=1,
            tail_text=tail, tail_binary=False,
            drain_timeout=1.0, send_stats=True,
        )
        self._assert_cleanup_finished(result)
        self.assertEqual(len(result.ws.sent_text), 1,
                         msg="the first transcript should have been forwarded; "
                             "the failing stats send must not be recorded as sent")
        self.assertEqual(json.loads(result.ws.sent_text[0])["text"], tail)
        stored = [event[1] for event in result.events
                  if event[0] == "db_append_segment"]
        self.assertTrue(
            any(args[2] == tail for args in stored),
            msg=f"the transcript sent before the browser closed was not stored: "
                f"stored={stored}; logs={result.logs}",
        )
        self.assertEqual(
            len([msg for level, msg in result.logs
                 if level == "warning" and "browser forward failed" in msg]),
            1,
            msg="only the first failed browser send should warn",
        )
        self.assertFalse(
            any(level == "warning" and "tail of tr-1 did not arrive" in msg
                for level, msg in result.logs),
            msg="the stats ack was not processed after the later browser send failed",
        )

    def test_cancelled_browser_forwarding_propagates_instead_of_becoming_a_disconnect(self):
        tail = "must not be parsed after cancellation"
        result = self._run_stop(
            browser_send_cancels=True, tail_text=tail, tail_binary=False,
            drain_timeout=1.0, send_stats=True,
        )
        self._assert_cleanup_finished(result)
        stored = [event[1] for event in result.events
                  if event[0] == "db_append_segment"]
        self.assertFalse(
            any(args[2] == tail for args in stored),
            msg=f"CancelledError was swallowed and the reader continued: stored={stored}",
        )
        self.assertFalse(
            any(level == "warning" and "browser forward failed" in msg
                for level, msg in result.logs),
            msg="CancelledError must propagate, not be logged as an ordinary "
                "browser disconnect",
        )

    def test_stop_cleanup_survives_a_tail_drain_timeout(self):
        result = self._run_stop(send_stats=False, drain_timeout=0.05)
        self.assertEqual(result.sent_frames, ln.pause_flush_frames(),
                         msg="stop must flush the tail before waiting for stats")
        self.assertTrue(
            any(level == "warning" and "tail of tr-1 did not arrive" in msg
                for level, msg in result.logs),
            msg=f"drain timeout was not reported: {result.logs}",
        )
        self._assert_cleanup_finished(result)

    def test_stop_cleanup_survives_a_cancelled_upstream_reader(self):
        result = self._run_stop(cancel_reader=True)
        self._assert_cleanup_finished(result)


class LiveGateRaceTests(unittest.TestCase):
    """The gate the server holds outlives the browser's own pause/stop.

    Reported as a pair of 409s from the Live pane. The pause now ends the stream
    properly, which means the server keeps the audio gate closed while asr-mcp
    finishes the last sentence -- seconds after the browser has already decided
    it is paused. The client was acting on its own optimistic flag, so the
    buttons were enabled throughout that window and every click in it answered
    409.
    """

    @classmethod
    def setUpClass(cls):
        import test_share_endpoints
        import test_auth_guard
        cls._share = test_share_endpoints
        cls._js = staticmethod(test_auth_guard._js_function_source)
        cls.dashboard = source_lookup.dashboard_source()

    def _between(self, start, end):
        i = self.dashboard.find(start)
        self.assertTrue(i >= 0, msg=f"missing marker: {start!r}")
        j = self.dashboard.find(end, i)
        self.assertTrue(j > i, msg=f"missing {end!r} after {start!r}")
        return self.dashboard[i:j]

    # -- the server half ---------------------------------------------------

    def test_the_gate_says_the_pause_may_still_be_finishing(self):
        # The old message said "pause the microphone", which is exactly what a
        # user who just paused has already done. A 409 that accuses the reader
        # of the thing they did sends them looking for a bug that is not there.
        gate = ln.LivePriorityGate()
        gate.begin_recording("alice")
        with self.assertRaises(ln.RecordingActiveError) as caught:
            gate.assert_idle("alice")
        message = str(caught.exception).lower()
        self.assertIn("still being transcribed", message,
                      msg="the reason must allow for a pause that has not finished")
        self.assertIn("try again", message,
                      msg="a transient refusal must name the remedy")

    def test_both_note_routes_log_their_409_through_conflict(self):
        # A bare HTTPException(status_code=409, ...) is formatted into the
        # response and then discarded: the access log records the status and
        # nothing records which of the two conditions produced it.
        namespace = {
            "router": types.SimpleNamespace(
                post=lambda *a, **k: (lambda fn: fn)),
            "_conflict": lambda exc: exc,
            "mem": types.SimpleNamespace(RecordingActiveError=ln.RecordingActiveError),
            "HTTPException": type("HTTPException", (Exception,), {}),
            "JSONResponse": type("JSONResponse", (), {}),
        }
        gui_functions({"api_summarize_live_transcription",
                       "api_reprocess_live_transcription"}, namespace,
                      path="src/mem_mcp/api/routes_live.py")
        for name in ("api_summarize_live_transcription",
                     "api_reprocess_live_transcription"):
            with self.subTest(route=name):
                source = source_lookup.read("src/mem_mcp/api/routes_live.py")
                tree = __import__("ast").parse(source)
                node = [n for n in tree.body
                        if isinstance(n, (__import__("ast").FunctionDef,
                                          __import__("ast").AsyncFunctionDef))
                        and n.name == name][0]
                body = __import__("ast").get_source_segment(source, node)
                self.assertIn("raise _conflict(exc)", body)
                self.assertNotIn("status_code=409", body,
                                 msg="the conflict must go through _conflict so it "
                                     "is logged")

    def _live_llm_call_kwargs(self, function_name):
        import ast
        source = self._share._read("mem-mcp/src/mem_mcp/api/live_pipeline.py")
        tree = ast.parse(source)
        function = next(
            n for n in tree.body
            if isinstance(n, ast.AsyncFunctionDef) and n.name == function_name)
        calls = [n for n in ast.walk(function)
                 if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name)
                 and n.func.id == "_call_live_llm"]
        self.assertTrue(calls, msg=f"{function_name} must make at least one model call")
        return [{keyword.arg: keyword.value for keyword in call.keywords}
                for call in calls]

    def test_every_note_update_uses_the_large_model(self):
        import ast
        for name in ("_compact_note", "_reformat_note", "_refresh_note"):
            with self.subTest(function=name):
                for kwargs in self._live_llm_call_kwargs(name):
                    self.assertIsInstance(kwargs.get("model"), ast.Name)
                    self.assertEqual(kwargs["model"].id, "LARGE_MODEL")
                    self.assertIsInstance(kwargs.get("base_url"), ast.Name)
                    self.assertEqual(kwargs["base_url"].id, "LARGE_LLM_URL")

    # -- the client half ---------------------------------------------------

    def test_a_pause_marks_the_gate_pending_until_the_server_answers(self):
        body = self._js("templates/dashboard.html", "pauseLiveRecording")
        self.assertIn("liveGatePending = true", body,
                      msg="the click that pauses must also disable the actions")
        ack = self._between("else if (payload.type === 'paused') {",
                            "else if (payload.type === 'resumed') {")
        self.assertIn("liveGatePending = false", ack,
                      msg="the pause ack is the only proof the gate is free")

    def test_the_write_actions_are_disabled_while_the_gate_is_held(self):
        body = self._js("templates/dashboard.html", "renderLiveControls")
        for line in ('if (update) update.disabled', 'if (rebuild) rebuild.disabled'):
            with self.subTest(control=line):
                start = body.index(line)
                self.assertIn("liveGatePending", body[start:body.index(";", start)],
                              msg=f"{line} ignores the pending gate")
        self.assertIn("Finishing the last seconds", body,
                      msg="the state line must say why the buttons are dead")

    def test_both_note_actions_wait_instead_of_reporting_the_race(self):
        for name in ("summarizeLive", "rebuildLiveNote"):
            with self.subTest(action=name):
                body = self._js("templates/dashboard.html", name)
                self.assertIn("liveGatePending", body,
                              msg="the optimistic guard is what produced the 409")
                self.assertIn("awaitLiveGate", body,
                              msg="a 409 here is a wait, not a failure the user "
                                  "can act on")
                self.assertIn("status === 409", body)

    def test_the_gate_is_read_from_the_server_not_assumed(self):
        state = self._js("templates/dashboard.html", "onLiveGateState")
        self.assertIn("data.recording !== false", state,
                      msg="only the server knows when its writer and ASR tail are done")
        settle = self._js("templates/dashboard.html", "settleLiveGate")
        self.assertNotIn("/status", settle,
                         msg="gate state arrives as an SSE message")
        stopped = self._js("templates/dashboard.html", "onLiveCaptureStopped")
        self.assertIn("liveGatePending = true", stopped)
        self.assertIn("awaitLiveGate(id, LIVE_STOP_GATE_WAIT_MS)", stopped)

    def test_start_is_disabled_while_the_row_still_says_recording(self):
        # A `recording` row the gate does not back kept the sidebar label on
        # "Recording" while Start looked free, and every press answered 409.
        body = self._js("templates/dashboard.html", "renderLiveControls")
        start = body.index("if (start) start.disabled")
        self.assertIn("t.status === 'recording'", body[start:body.index(";", start)],
                      msg="Start must not look free while the row names a "
                          "recording the server has not repaired yet")

    def test_start_refuses_a_stale_recording_row_instead_of_hitting_the_409(self):
        body = self._js("templates/dashboard.html", "startLiveRecording")
        guard = body.index("liveDetail.transcription.status === 'recording'")
        self.assertLess(guard, body.index("LiveCapture.start"),
                        msg="the stale-row guard must run before any capture "
                            "is opened")
        toast = body.index("toast(", guard)
        self.assertLess(toast, body.index("LiveCapture.start"),
                        msg="the refusal must say why, not die silently")

    def test_update_now_regenerates_and_the_pause_fallback_only_summarises(self):
        regenerate = self._js("templates/dashboard.html", "regenerateLiveTranscript")
        self.assertIn("/regenerate", regenerate)
        for guard in ("liveGatePending", "liveRecording",
                      "liveTranscriptJobActive", "awaitLiveGate"):
            self.assertIn(guard, regenerate)
        self.assertIn("status === 409", regenerate)
        pause = self._js("templates/dashboard.html", "pauseLiveRecording")
        self.assertIn("await summarizeLive()", pause,
                      msg="the pause fallback means 'summarise the note', not 'redo the transcript'")
        # The live page's markup moved into its partial; follow the includes.
        html = source_lookup.dashboard_source()
        self.assertIn('onclick="regenerateLiveTranscript()"', html)


class RepeatAbortTests(unittest.TestCase):
    """Ollama aborts a prediction that repeats itself; retry with other sampling.

    Reported as `ERROR live notes: note job failed ... Ollama returned HTTP 500
    for model 'granite3.3:2b': {"error":"prediction aborted, token repeat limit
    reached"}`. The prompt was fine and the model answered -- it just looped
    until Ollama's own guard stopped it, which is what greedy decoding of a long
    Markdown rewrite does to a 2b model.
    """

    @classmethod
    def setUpClass(cls):
        import test_share_endpoints
        cls.source = test_share_endpoints._read("mem-mcp/src/mem_mcp/api/live_pipeline.py")

    def test_the_predicate_matches_the_abort_and_nothing_else(self):
        abort = ('Ollama returned HTTP 500 for model \'granite3.3:2b\': '
                 '{"error":"prediction aborted, token repeat limit reached"}')
        self.assertTrue(ln.is_repeat_abort(abort))
        # The predicate drives a retry, so a false positive costs a second call
        # on a failure that cannot improve -- a timeout, a missing model, a 404.
        for other in ("LLM call timed out after 300.0s",
                      "model 'nope' is not installed",
                      "Ollama returned HTTP 404"):
            with self.subTest(case=other):
                self.assertFalse(ln.is_repeat_abort(other))
        self.assertFalse(ln.is_repeat_abort(None))

    def test_the_first_attempt_inherits_recommended_sampling_and_the_retry_does_not(self):
        # The model's own recommended sampling is the baseline; the first
        # attempt must not override it with a client-side temperature.
        self.assertNotIn("temperature", ln.LIVE_SAMPLING,
                         msg="the recommended sampling must not be pinned down")
        self.assertGreater(ln.LIVE_SAMPLING["repeat_penalty"], 1.0,
                           msg="without a penalty a loop just re-runs")
        self.assertGreater(ln.LIVE_SAMPLING_RETRY["repeat_penalty"],
                           ln.LIVE_SAMPLING["repeat_penalty"])
        self.assertLess(ln.LIVE_SAMPLING_RETRY["repeat_last_n"],
                        ln.LIVE_SAMPLING["repeat_last_n"],
                        msg="the retry must act on the run that is looping")
        self.assertGreater(ln.LIVE_SAMPLING_RETRY["temperature"], 0.0,
                           msg="a retry at temperature 0 is the same decode")

    def test_the_note_call_passes_them_and_retries_only_the_abort(self):
        start = self.source.index("async def _call_live_llm")
        body = self.source[start:self.source.index("async def _compact_note")]
        self.assertNotIn("num_ctx", body,
                         msg="the serving server owns the context window per "
                             "model; the request must not override it")
        self.assertIn("for attempt, sampling in enumerate((LIVE_SAMPLING, "
                      "LIVE_SAMPLING_RETRY))", body)
        self.assertIn("await call.run(sampling)", body,
                      msg="the sampling sets are useless unless the retry is "
                          "the run that sends them")
        # Exactly one retry, and only when the abort is the repetition one:
        # `attempt or not is_repeat_abort(exc)` is the whole policy.
        self.assertIn("if attempt or not is_repeat_abort(exc):", body)
        self.assertEqual(body.count("LLMCall("), 1,
                         msg="the conversation harness owns the transport")
        self.assertNotIn("get_llm_response(", body,
                         msg="the note call must not reach around the harness")
        # The second failure must name the remedy rather than the raw 500.
        self.assertIn("MEM_LARGE_MODEL", body)
        self.assertIn("ollama ps", body,
                      msg="the empty answer is a residency symptom; say how to "
                          "check it")


class NoteCallRetryTests(unittest.TestCase):
    """`_call_live_llm` drives one model call, and retries exactly once.

    Production reported `content:"" done_reason:"stop" eval_count:1` after 85 s
    of prompt evaluation -- the model loaded, read the prompt and emitted one
    token. At temperature 0 that is a fixed point: the same request produces the
    same nothing, so this is a case for different sampling rather than patience.
    Driven rather than read, because the retry decision is a control-flow
    property and the sources of a `continue` and a `break` are one character
    apart.
    """

    PATH = "mem-mcp/src/mem_mcp/api/live_pipeline.py"

    def _exec_with_fake(self, fake_llm, warnings=None,
                        large_model="granite3.3:2b",
                        large_url="http://ollama:11434"):
        """Lift `_call_live_llm` with the given `get_llm_response` fake."""
        import ast
        import asyncio
        import json
        import test_share_endpoints

        source = test_share_endpoints._read(self.PATH)
        tree = ast.parse(source)
        node = next(n for n in tree.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "_call_live_llm")
        module = ast.Module(body=[node], type_ignores=[])
        ast.fix_missing_locations(module)

        class NoteJobDeferred(RuntimeError):
            pass

        namespace = {
            "asyncio": asyncio,
            "json": json,
            "LARGE_MODEL": large_model, "LARGE_LLM_URL": large_url,
            "SMALL_MODEL": "granite3.3:2b", "TINY_MODEL": "granite3.3:2b",
            "SMALL_LLM_URL": "http://ollama:11434",
            "LIVE_BACKGROUND_SUMMARIZE": False,
            "LIVE_SAMPLING": ln.LIVE_SAMPLING,
            "LIVE_SAMPLING_RETRY": ln.LIVE_SAMPLING_RETRY,
            "LIVE_TOOL_ROUNDS": ln.LIVE_TOOL_ROUNDS,
            "LIVE_CONTEXT_TOKENS": ln.LIVE_CONTEXT_TOKENS,
            "is_repeat_abort": ln.is_repeat_abort,
            "LiveNoteError": ln.LiveNoteError,
            "LiveNoteTooLong": ln.LiveNoteTooLong,
            "NoteJobDeferred": NoteJobDeferred,
            "LLMCall": harness_call_class(fake_llm),
            "LIVE_GATE": types.SimpleNamespace(
                register_llm_cancel=lambda user, cb: True,
                clear_llm_cancel=lambda user, cb=None: None,
            ),
            "logger": types.SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda *a, **k: (warnings if warnings is not None else []).append(a[0]),
                error=lambda *a, **k: None,
            ),
        }
        exec(compile(module, self.PATH, "exec"), namespace)
        return namespace["_call_live_llm"]

    def _lift(self, replies, warnings=None, **kwargs):
        """`_call_live_llm` with a scripted `get_llm_response`."""
        scripted = list(replies)

        class CallLog(list):
            pass

        calls = CallLog()
        calls.histories = []
        calls.labels = []
        calls.conversation_ids = []
        calls.models = []
        calls.urls = []
        calls.tools = []

        async def fake_llm(prompt, system="", model="", num_predict=0,
                           timeout=0.0, options=None, tools=None,
                           history=None, return_message=False,
                           label="", **kw):
            calls.append(dict(options or {}))
            calls.histories.append([dict(message) for message in (history or [])])
            calls.labels.append(label)
            calls.conversation_ids.append(kw.get("conversation_id"))
            calls.models.append(model)
            calls.urls.append(kw.get("base_url"))
            calls.tools.append(tools)
            if not scripted:
                # A missing retry must read as the property under test, not as
                # an IndexError from the harness.
                raise AssertionError(
                    f"unexpected call {len(calls)}: the scripted replies are used up"
                )
            value = scripted.pop(0)
            if isinstance(value, BaseException):
                raise value
            if isinstance(value, dict):
                # A scripted tool turn: this is the whole message shape, which
                # a string reply cannot express.
                return value
            # The tool loop asks for the whole message; a plain string is what
            # every other caller gets, so the two shapes are both real.
            if return_message:
                return {"role": "assistant", "content": value,
                        "tool_calls": []}
            return value

        return self._exec_with_fake(fake_llm, warnings, **kwargs), calls

    def run_call(self, replies, parse=None):
        import asyncio
        warnings = []
        call, calls = self._lift(replies, warnings)
        return (asyncio.run(call({"userId": "alice"}, "prompt", "system", 900,
                                 parse=parse)),
                calls, warnings)

    def test_an_empty_answer_is_retried_with_different_sampling(self):
        answer, calls, _ = self.run_call(["", '{"title":"T","text":"Body"}'])
        self.assertEqual(answer, '{"title":"T","text":"Body"}')
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ln.LIVE_SAMPLING,
                         msg="the first attempt must inherit the model's "
                             "recommended sampling plus the loop guard")
        self.assertEqual(calls[1], ln.LIVE_SAMPLING_RETRY,
                         msg="a retry at the same settings is the same decode")

    def test_whitespace_only_is_an_empty_answer(self):
        _, calls, _ = self.run_call(["   ", "ok"])
        self.assertEqual(len(calls), 2)

    # -- the tool channel -------------------------------------------------
    #
    # Tools were the one capability the note model was assumed to have and
    # never did: `/api/chat` accepts `tools`, but nothing sent any and nothing
    # read `tool_calls`, so a model that asked for a lookup got its own request
    # retried as an unusable answer. Driven through the lifted function because
    # the round count, the prompt rebuild and the message order are all
    # control-flow properties.

    def _tool_turn(self, name="append_note_block", arguments='{"markdown": "new"}'):
        return {"role": "assistant", "content": "",
                "tool_calls": [{"function": {"name": name,
                                             "arguments": arguments}}]}

    def test_a_tool_round_is_executed_and_the_prompt_rebuilt(self):
        import asyncio
        call, calls = self._lift([self._tool_turn(), "done"])
        seen, rebuilt = [], []

        async def run_tool(name, args):
            seen.append((name, args))
            return "appended"

        answer = asyncio.run(call(
            {"userId": "alice"}, "prompt", "system", 900,
            tools=ln.LIVE_TOOLS, run_tool=run_tool,
            refresh_prompt=lambda: rebuilt.append(1) or "refreshed",
        ))
        self.assertEqual(answer, "done")
        self.assertEqual(seen, [("append_note_block", {"markdown": "new"})],
                         msg="the arguments arrived as a JSON string and must "
                             "be decoded before the executor sees them")
        self.assertEqual(rebuilt, [1],
                         msg="an edit tool changes the paragraph numbering, so "
                             "the prompt the model answers against is rebuilt")
        self.assertEqual(len(calls), 2,
                         msg="one call to ask, one to answer -- not a retry")

    def test_the_tool_rounds_are_bounded(self):
        # A small model can ask for another lookup forever, and every round is
        # a full prompt evaluation on a card that ASR shares.
        import asyncio
        call, calls = self._lift(
            [self._tool_turn()] * ln.LIVE_TOOL_ROUNDS + ["final"])

        async def run_tool(name, args):
            return "ok"

        answer = asyncio.run(call(
            {"userId": "alice"}, "prompt", "system", 900,
            tools=ln.LIVE_TOOLS, run_tool=run_tool,
            refresh_prompt=lambda: "refreshed",
        ))
        self.assertEqual(answer, "final")
        self.assertEqual(len(calls), ln.LIVE_TOOL_ROUNDS + 1)

    def test_a_failing_tool_is_reported_to_the_model_rather_than_raised(self):
        import asyncio
        call, _ = self._lift([self._tool_turn(), "done"])

        async def run_tool(name, args):
            raise ValueError("that paragraph does not exist")

        answer = asyncio.run(call(
            {"userId": "alice"}, "prompt", "system", 900,
            tools=ln.LIVE_TOOLS, run_tool=run_tool,
            refresh_prompt=lambda: "refreshed",
        ))
        self.assertEqual(answer, "done",
                         msg="the note still has to be written; a tool that "
                             "failed is something the model is told, not a "
                             "reason to lose the window")

    def test_garbage_is_retried_and_a_too_long_answer_is_not(self):
        # A non-empty but unusable answer is the same class as an empty one: the
        # decoder, not the prompt. Production got 62 tokens of word salad where
        # a JSON note was asked for, and parsing *outside* the retry loop made
        # that a dead end while an empty answer got a second attempt.
        def parse(text):
            if text == "LONG":
                raise ln.LiveNoteTooLong("too long")
            if not text.startswith("{"):
                raise ln.LiveNoteError("the model answer contained no JSON object")
            return {"text": text}

        import asyncio
        import json
        import test_share_endpoints
        import ast

        source = test_share_endpoints._read(self.PATH)
        node = next(n for n in ast.parse(source).body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "_call_live_llm")
        module = ast.Module(body=[node], type_ignores=[])
        ast.fix_missing_locations(module)

        calls = []
        scripted = ["Pro Ad Access At S", '{"title":"T","text":"Body"}']

        async def fake_llm(prompt, system="", model="", num_predict=0,
                           timeout=0.0, options=None, tools=None,
                           history=None, return_message=False,
                           label="", **kwargs):
            calls.append(dict(options or {}))
            if not scripted:
                raise AssertionError(
                    f"unexpected call {len(calls)}: the scripted replies are used up"
                )
            value = scripted.pop(0)
            if return_message:
                return {"role": "assistant", "content": value,
                        "tool_calls": []}
            return value

        namespace = {
            "asyncio": asyncio,
            "json": json,
            "LARGE_MODEL": "granite3.3:2b", "LARGE_LLM_URL": "http://ollama:11434",
            "SMALL_MODEL": "granite3.3:2b", "TINY_MODEL": "granite3.3:2b",
            "SMALL_LLM_URL": "http://ollama:11434",
            "LIVE_BACKGROUND_SUMMARIZE": False,
            "LIVE_SAMPLING": ln.LIVE_SAMPLING,
            "LIVE_SAMPLING_RETRY": ln.LIVE_SAMPLING_RETRY,
            "LIVE_TOOL_ROUNDS": ln.LIVE_TOOL_ROUNDS,
            "LIVE_CONTEXT_TOKENS": ln.LIVE_CONTEXT_TOKENS,
            "is_repeat_abort": ln.is_repeat_abort,
            "LiveNoteError": ln.LiveNoteError,
            "LiveNoteTooLong": ln.LiveNoteTooLong,
            "NoteJobDeferred": type("NoteJobDeferred", (RuntimeError,), {}),
            "LLMCall": harness_call_class(fake_llm),
            "LIVE_GATE": types.SimpleNamespace(
                register_llm_cancel=lambda user, cb: True,
                clear_llm_cancel=lambda user, cb=None: None,
            ),
            "logger": types.SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda *a, **k: None, error=lambda *a, **k: None),
        }
        exec(compile(module, self.PATH, "exec"), namespace)
        call = namespace["_call_live_llm"]

        result = asyncio.run(call({"userId": "alice"}, "p", "s", 900, parse=parse))
        self.assertEqual(result, {"text": '{"title":"T","text":"Body"}'})
        self.assertEqual(len(calls), 2,
                         msg="an unparseable answer must get the retry too")
        self.assertEqual(calls[1], ln.LIVE_SAMPLING_RETRY)

        # A too-long answer is a GOOD answer to a different problem: the caller
        # compacts it. Retrying would ask the same model for the same length.
        calls.clear()
        scripted[:] = ["LONG", "LONG"]
        with self.assertRaises(ln.LiveNoteTooLong):
            asyncio.run(call({"userId": "alice"}, "p", "s", 900, parse=parse))
        self.assertEqual(len(calls), 1)

    def test_a_failing_harness_construction_still_clears_the_cancel_hook(self):
        # The per-user cancel hook is registered before the conversation is
        # built, so the finally must cover the construction too: a harness that
        # raises on the way up must not leave the user's hook registered.
        import asyncio
        import ast
        import json
        import test_share_endpoints

        source = test_share_endpoints._read(self.PATH)
        node = next(n for n in ast.parse(source).body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "_call_live_llm")
        module = ast.Module(body=[node], type_ignores=[])
        ast.fix_missing_locations(module)

        events = []

        def register(user, callback):
            events.append("register")
            return True

        def clear(user, callback=None):
            events.append("clear")

        class FailingCall:
            def __init__(self, *args, **kwargs):
                raise RuntimeError("the conversation harness could not start")

        namespace = {
            "asyncio": asyncio,
            "json": json,
            "LARGE_MODEL": "granite3.3:2b", "LARGE_LLM_URL": "http://ollama:11434",
            "SMALL_MODEL": "granite3.3:2b", "TINY_MODEL": "granite3.3:2b",
            "SMALL_LLM_URL": "http://ollama:11434",
            "LIVE_BACKGROUND_SUMMARIZE": True,
            "LIVE_SAMPLING": ln.LIVE_SAMPLING,
            "LIVE_SAMPLING_RETRY": ln.LIVE_SAMPLING_RETRY,
            "LIVE_TOOL_ROUNDS": ln.LIVE_TOOL_ROUNDS,
            "LIVE_CONTEXT_TOKENS": ln.LIVE_CONTEXT_TOKENS,
            "is_repeat_abort": ln.is_repeat_abort,
            "LiveNoteError": ln.LiveNoteError,
            "LiveNoteTooLong": ln.LiveNoteTooLong,
            "NoteJobDeferred": type("NoteJobDeferred", (RuntimeError,), {}),
            "LLMCall": FailingCall,
            "LIVE_GATE": types.SimpleNamespace(
                register_llm_cancel=register,
                clear_llm_cancel=clear,
            ),
            "logger": types.SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda *a, **k: None, error=lambda *a, **k: None),
        }
        exec(compile(module, self.PATH, "exec"), namespace)

        with self.assertRaises(RuntimeError):
            asyncio.run(namespace["_call_live_llm"](
                {"userId": "alice"}, "p", "s", 100))

        self.assertEqual(events, ["register", "clear"],
                         msg="the cancel hook must never outlive the call")

    def test_two_unparseable_answers_name_the_model(self):
        def parse(text):
            raise ln.LiveNoteError("the model answer contained no JSON object")

        import asyncio

        with self.assertRaises(ln.LiveNoteError) as caught:
            self.run_call(["garbage", "garbage"], parse=parse)
        self.assertIn("granite3.3:2b", str(caught.exception))
        self.assertIn("MEM_LARGE_MODEL", str(caught.exception))

    def test_two_empty_answers_fail_with_the_model_and_the_check(self):
        with self.assertRaises(ln.LiveNoteError) as caught:
            self.run_call(["", ""])
        message = str(caught.exception)
        self.assertEqual(len(self.run_call(["ok"])[1]), 1,
                         msg="a usable answer costs exactly one call")
        self.assertIn("granite3.3:2b", message)
        self.assertIn("ollama ps", message,
                      msg="the operator needs the residency check, not a 500")

    def test_a_repeat_abort_is_retried(self):
        abort = RuntimeError(
            'Ollama returned HTTP 500 for model \'granite3.3:2b\': '
            '{"error":"prediction aborted, token repeat limit reached"}'
        )
        answer, calls, _ = self.run_call([abort, "ok"])
        self.assertEqual(answer, "ok")
        self.assertEqual(len(calls), 2)

    def test_the_retry_log_names_the_model_that_was_actually_asked(self):
        import asyncio
        warnings = []
        abort = RuntimeError(
            '{"error":"prediction aborted, token repeat limit reached"}')
        call, _calls = self._lift([abort, "ok"], warnings)
        asyncio.run(call({"userId": "alice"}, "prompt", "system", 64,
                         model="tiny-custom"))
        joined = " ".join(str(item) for item in warnings)
        self.assertIn("tiny-custom", joined,
                      msg="the log must name the model that answered")
        self.assertNotIn("granite3.3:2b", joined,
                         msg="the lifted namespace's LARGE_MODEL value must not be assumed")

    def test_any_other_failure_is_not_retried(self):
        # The count is the property: a retryable abort consumes both calls, and
        # anything else must fail on the first one. `expected_calls` is asserted
        # rather than "it raised", because raising looks the same either way.
        import asyncio
        for label, error, expected_calls in (
            ("timeout", RuntimeError("LLM call to 'granite3.3:2b' timed out"), 1),
            ("missing model", RuntimeError("model 'nope' is not installed"), 1),
            ("repeat abort", RuntimeError(
                '{"error":"prediction aborted, token repeat limit reached"}'), 2),
        ):
            with self.subTest(case=label):
                call, calls = self._lift([error, error])
                with self.assertRaises(RuntimeError):
                    asyncio.run(call({"userId": "alice"}, "p", "s", 900))
                self.assertEqual(len(calls), expected_calls)

    # -- one-tier escalation -----------------------------------------------
    def test_validation_failure_escalates_to_the_large_model(self):
        import asyncio
        warnings = []
        call, calls = self._lift(
            ["", "", '{"title":"T","text":"Body"}'], warnings,
            large_model="large-stub", large_url="http://large:8091/v1")

        def parse(text):
            if not text.startswith("{"):
                raise ln.LiveNoteError("not JSON")
            return {"text": text}

        answer = asyncio.run(call({"userId": "alice"}, "p", "s", 900,
                                  parse=parse, label="live_note x w1/2"))
        self.assertEqual(answer, {"text": '{"title":"T","text":"Body"}'})
        self.assertEqual(len(calls), 3, msg="two small attempts then one large")
        self.assertEqual(calls.models, ["granite3.3:2b", "granite3.3:2b",
                                        "large-stub"])
        self.assertEqual(calls.urls[2], "http://large:8091/v1")
        self.assertEqual(calls.labels[2], "live_note x w1/2")
        self.assertEqual(calls[2], ln.LIVE_SAMPLING,
                         msg="the escalated call starts at the first sampling")
        self.assertTrue(any("escalating" in str(w) for w in warnings),
                        msg="the escalation must be visible in the log")

    def test_the_escalated_call_preserves_the_caller_kwargs(self):
        import asyncio
        tools_sentinel = [{"type": "function", "function": {"name": "t"}}]
        call, calls = self._lift(
            ["", "", "ok"], large_model="large-stub",
            large_url="http://large:8091/v1")
        seen = {}

        async def run_tool(name, args):
            return "ok"

        answer = asyncio.run(call(
            {"userId": "alice"}, "p", "s", 900,
            tools=tools_sentinel, run_tool=run_tool,
            refresh_prompt=lambda: "refreshed",
            history_seed=[{"role": "user", "content": "old"}],
            label="live_note x", response_format={"type": "json_object"}))
        self.assertEqual(answer, "ok")
        self.assertEqual(calls.tools[2], tools_sentinel)
        self.assertEqual(calls.histories[2], [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "old"},
            {"role": "user", "content": "p"},
        ], msg="the escalated call rebuilds from the same continuation seed")

    def test_a_too_long_answer_is_not_escalated(self):
        import asyncio
        call, calls = self._lift(
            ["LONG"], large_model="large-stub",
            large_url="http://large:8091/v1")

        def parse(text):
            if text == "LONG":
                raise ln.LiveNoteTooLong("too long")
            return text

        with self.assertRaises(ln.LiveNoteTooLong):
            asyncio.run(call({"userId": "alice"}, "p", "s", 900, parse=parse))
        self.assertEqual(len(calls), 1,
                         msg="a good answer that is too long is compacted, not escalated")

    def test_a_timeout_is_not_escalated(self):
        import asyncio
        call, calls = self._lift(
            [RuntimeError("timed out")], large_model="large-stub",
            large_url="http://large:8091/v1")
        with self.assertRaises(RuntimeError):
            asyncio.run(call({"userId": "alice"}, "p", "s", 900))
        self.assertEqual(len(calls), 1,
                         msg="a transport/timeout failure is not a validation failure")

    # -- continuation history & labels ------------------------------------

    def test_history_seed_is_prepended_after_system_before_new_prompt(self):
        import asyncio
        seed = [{"role": "user", "content": "old prompt"},
                {"role": "assistant", "content": "old note"}]
        call, calls = self._lift(["ok"])
        answer = asyncio.run(call(
            {"userId": "alice"}, "new prompt", "system", 900,
            history_seed=seed))
        self.assertEqual(answer, "ok")
        self.assertEqual(calls.histories[0], [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "old prompt"},
            {"role": "assistant", "content": "old note"},
            {"role": "user", "content": "new prompt"},
        ])
        self.assertEqual(seed, [
            {"role": "user", "content": "old prompt"},
            {"role": "assistant", "content": "old note"},
        ], msg="the caller's cached continuation list must not be mutated")

    def test_a_retry_rebuilds_from_the_same_seed_without_failed_tool_turns(self):
        import asyncio
        seed = [{"role": "user", "content": "old prompt"},
                {"role": "assistant", "content": "old note"}]
        call, calls = self._lift([self._tool_turn(), "", "good"])

        async def run_tool(name, args):
            return "appended"

        answer = asyncio.run(call(
            {"userId": "alice"}, "new prompt", "system", 900,
            history_seed=seed, tools=ln.LIVE_TOOLS, run_tool=run_tool,
            refresh_prompt=lambda: "refreshed"))
        self.assertEqual(answer, "good")
        self.assertEqual(len(calls.histories), 3)
        self.assertEqual(calls.histories[2], [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "old prompt"},
            {"role": "assistant", "content": "old note"},
            {"role": "user", "content": "new prompt"},
        ], msg="a retry starts from the same seed, not the failed attempt")
        self.assertFalse(any(m.get("role") == "tool"
                             for m in calls.histories[2]))
        self.assertTrue(calls.conversation_ids[0],
                        msg="every call must carry a conversation id")
        self.assertEqual(len(set(calls.conversation_ids)), 1,
                         msg="one id per logical call: the retry keeps the "
                             "conversation id of the attempt it replaces")

    def test_a_tool_refresh_appends_the_newest_user_message(self):
        import asyncio
        seed = [
            {"role": "user", "content": "seed prompt 1"},
            {"role": "assistant", "content": "seed note 1"},
            {"role": "user", "content": "seed prompt 2"},
            {"role": "assistant", "content": "seed note 2"},
        ]
        call, calls = self._lift([self._tool_turn(), "done"])

        async def run_tool(name, args):
            return "appended"

        answer = asyncio.run(call(
            {"userId": "alice"}, "new prompt", "system", 900,
            history_seed=seed, tools=ln.LIVE_TOOLS, run_tool=run_tool,
            refresh_prompt=lambda: "refreshed"))
        self.assertEqual(answer, "done")
        self.assertEqual(calls.histories[0], [
            {"role": "system", "content": "system"},
            *seed,
            {"role": "user", "content": "new prompt"},
        ])
        second = calls.histories[1]
        self.assertEqual(second[:5],
                         [{"role": "system", "content": "system"}, *seed],
                         msg="seeded turns must stay byte-identical")
        self.assertEqual(second[5], {"role": "user", "content": "new prompt"},
                         msg="the prefix is append-only: the original prompt "
                             "stays exactly where it was sent")
        self.assertEqual(second[-1], {"role": "user", "content": "refreshed"},
                         msg="refreshed state is appended as a superseding "
                             "user message, never substituted into the prefix")

    def test_label_is_forwarded_only_when_present(self):
        import asyncio
        call, calls = self._lift(["ok"])
        answer = asyncio.run(call(
            {"userId": "alice"}, "p", "s", 900, label="live_note t1 w1/1"))
        self.assertEqual(answer, "ok")
        self.assertEqual(calls.labels, ["live_note t1 w1/1"])

        async def strict_fake_llm(prompt, system="", model="", num_predict=0,
                                  timeout=0.0, options=None, tools=None,
                                  history=None, return_message=False,
                                  base_url="", label="", format=None,
                                  conversation_id=""):
            return {"role": "assistant", "content": "ok", "tool_calls": []}

        strict_call = self._exec_with_fake(strict_fake_llm)
        answer = asyncio.run(strict_call({"userId": "alice"}, "p", "s", 900))
        self.assertEqual(answer, "ok",
                         msg="a fake without a label parameter must keep "
                             "working when no label is passed")


class LiveJobEventTests(unittest.TestCase):
    """A note job ran below the HTTP layer, so it published nothing at all.

    Every other write in the app announces itself from its route handler
    (`publish_db_event` lives only in `gui.py`), which is why the Live panel had
    to poll `/status` every 1.5 s and why a note written by a background job was
    invisible to Memories and Diary. These pin the push: a job announces each
    state change, and the commit announces the fact like any other write.
    """

    SOURCES = (
        "src/mem_mcp/api/live_jobs.py",
        "src/mem_mcp/api/live_pipeline.py",
    )

    @classmethod
    def setUpClass(cls):
        import ast
        from pathlib import Path
        base = Path(__file__).resolve().parent.parent
        cls.sources = []
        for relpath in cls.SOURCES:
            path = base / relpath
            if not path.is_file():
                raise AssertionError(f"lift source does not exist: {relpath}")
            source = path.read_text()
            cls.sources.append((relpath, source, ast.parse(source)))
        cls.gui = source_lookup.read("src/mem_mcp/api/routes_live.py")

    def _segment(self, name):
        import ast
        for _relpath, source, tree in self.sources:
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                    return ast.get_source_segment(source, node) or ""
        self.fail(f"{name} not found")

    def _announcer(self):
        """`_publish_job_event` and `_announce`, exec'd against a recording bus."""
        import ast
        import asyncio
        import types

        published = []

        async def publish_db_event(user_id, event_type, payload=None):
            published.append((user_id, event_type, payload))

        namespace = {
            "asyncio": asyncio,
            "logger": types.SimpleNamespace(
                warning=lambda *a, **k: None, info=lambda *a, **k: None,
                error=lambda *a, **k: None),
            "publish_db_event": publish_db_event,
        }
        for name in ("_job_public", "_publish_job_event", "_announce"):
            for relpath, source, tree in self.sources:
                node = next(
                    (n for n in tree.body
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and n.name == name), None)
                if node is not None:
                    exec(compile(ast.get_source_segment(source, node),
                                 relpath, "exec"), namespace)
                    break
        return namespace, published

    def test_announcing_a_job_publishes_the_whole_snapshot(self):
        # Called, not read: the payload is what the browser renders, and a
        # source assertion cannot see whether it carries a status.
        import asyncio
        namespace, published = self._announcer()

        async def run():
            namespace["_announce"]({
                "transcriptionId": "t1", "userId": "alice",
                "status": "running", "phase": "summarising",
                "mode": "unconsumed", "consumedSegments": 3,
            })
            await asyncio.sleep(0)  # let the fire-and-forget task run

        asyncio.run(run())
        self.assertEqual(len(published), 1)
        user_id, event_type, payload = published[0]
        self.assertEqual(user_id, "alice")
        self.assertEqual(event_type, "live_note_job")
        self.assertEqual(payload["transcriptionId"], "t1")
        self.assertEqual(payload["status"], "running")
        self.assertEqual(payload["consumedSegments"], 3)

    def test_announcing_without_a_running_loop_is_not_an_error(self):
        # `_set_job` is sync and is called from tools and tests as well as from
        # the job task; scheduling a task there would raise.
        namespace, published = self._announcer()
        namespace["_announce"]({"transcriptionId": "t1", "userId": "alice"})
        self.assertEqual(published, [])

    def test_every_state_change_announces(self):
        body = self._segment("_set_job")
        self.assertIn("_announce(job)", body,
                      msg="a status change nobody hears about leaves the panel "
                          "on the poll it exists to replace")

    def test_the_job_is_announced_before_its_task_starts(self):
        body = self._segment("start_note_job")
        self.assertLess(body.index("_announce(job)"),
                        body.index("create_task(_run_note_job"),
                        msg="a tab that opened between the POST and the first "
                            "state change would never learn the job exists")

    def test_the_commit_announces_the_note_like_any_other_write(self):
        # The one gap the poll was papering over: the note is an ordinary fact,
        # but it is written by a job rather than by a handler, so nothing told
        # Memories or Diary about it.
        body = self._segment("_commit_note_window")
        self.assertIn('"memory_changed"', body)
        self.assertIn('"source": "live_notes"', body)
        self.assertLess(body.index("db_mark_segments_consumed"),
                        body.index('"memory_changed"'),
                        msg="announcing before the write would tell open tabs to "
                            "refetch a note that is not there yet")
        self.assertIn('"add" if created else "update"', body)

    def test_the_gate_release_is_announced_at_every_exit(self):
        releases = self.gui.count("mem.LIVE_GATE.end_recording(user_id)")
        announced = self.gui.count(
            "_announce_gate_release(user_id, transcription_id)")
        self.assertGreaterEqual(releases, 3)
        self.assertEqual(
            announced, releases,
            msg="every path that opens the audio gate must say so, or the "
                "buttons wait for a poll that no longer runs")


class LiveNoteUpdateEventTests(unittest.TestCase):
    """A committed note pushes its snapshot to the Live panel over SSE.

    `live_note_job` says a job is running or finished; it does not carry the
    note text. Without a note snapshot the panel only changed after the
    terminal detail refetch, so a continuous background update had nothing to
    show while the next pass was already arriving.
    """

    @classmethod
    def setUpClass(cls):
        import ast
        from pathlib import Path
        cls.path = str(Path(__file__).resolve().parent.parent
                       / "src/mem_mcp/api/live_pipeline.py")
        cls.source = Path(cls.path).read_text()
        cls.tree = ast.parse(cls.source)

    def _segment(self, name):
        import ast
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name == name:
                return ast.get_source_segment(self.source, node) or ""
        self.fail(f"{name} not found")

    def _lift(self, names):
        import ast
        wanted = []
        found = set()
        for node in self.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name in names:
                wanted.append(node)
                found.add(node.name)
        missing = set(names) - found
        self.assertFalse(missing,
                         msg=f"live_pipeline.py has no top-level {sorted(missing)}")
        module = ast.Module(body=wanted, type_ignores=[])
        ast.fix_missing_locations(module)
        namespace = {}
        exec(compile(module, self.path, "exec"), namespace)
        return namespace

    def test_payload_carries_only_the_snapshot_fields(self):
        namespace = self._lift(["_note_update_payload"])
        payload_fn = namespace["_note_update_payload"]
        references = [{"id": "f1", "name": "Fact"}]
        note = {
            "title": "Kickoff",
            "name": "Ignored old name",
            "text": "## A\n\nBody",
            "category": "Notes",
            "metadata": {"source": "live_notes", "secret": "must-not-leak"},
            "referencedFactIds": ["f1"],
        }
        payload = payload_fn("t1", "n1", note, references, [123, "456"])
        self.assertEqual(payload, {
            "transcriptionId": "t1",
            "note": {
                "id": "n1",
                "name": "Kickoff",
                "text": "## A\n\nBody",
                "references": [{"id": "f1", "name": "Fact"}],
            },
            "segmentIds": ["123", "456"],
        })
        self.assertIsNot(payload["note"]["references"], references,
                         msg="the payload copies the list so later mutation "
                             "cannot change the published snapshot")
        references.append({"id": "f2", "name": "Later"})
        self.assertEqual(payload["note"]["references"],
                         [{"id": "f1", "name": "Fact"}])

        fallback = payload_fn("t1", "n1", {"name": "Only Name"}, None, None)
        self.assertEqual(fallback, {
            "transcriptionId": "t1",
            "note": {
                "id": "n1",
                "name": "Only Name",
                "text": "",
                "references": [],
            },
            "segmentIds": [],
        })
        default = payload_fn("t1", "n1", {}, [], [])
        self.assertEqual(default["note"]["name"], "Live notes")

    def test_commit_writes_and_marks_before_it_publishes_the_snapshot(self):
        body = self._segment("_commit_note_window")
        publish = body.index('"live_note_updated"')
        self.assertIn("_note_update_payload(", body)
        self.assertIn("db_get_note_references(writable_id, user_id)", body)
        self.assertLess(body.index("db_set_note_references"), publish)
        self.assertLess(body.index("db_mark_segments_consumed"), publish)
        self.assertLess(body.index('"memory_changed"'), publish)
        self.assertGreater(body.rfind("try:", 0, publish),
                           body.index("db_mark_segments_consumed"))
        except_at = body.index("except Exception", publish)
        return_at = body.index("return {", publish)
        self.assertLess(except_at, return_at,
                        msg="the SSE publish needs its own guarded try/except")
        self.assertIn("logger.warning", body[except_at:return_at])

    def _run_commit(self, publish_db_event, events=None,
                    get_note_references=None):
        import asyncio
        import sys
        import types

        namespace = self._lift(["_note_update_payload", "_commit_note_window"])
        events = [] if events is None else events
        stored_refs = {}
        ref_names = {"f1": "Fact"}

        async def fake_update_memory(note_id, title, text, category, user_id,
                                     metadata=None, **kwargs):
            events.append(("update", note_id, title, text, metadata))
            return True

        async def fake_add_memory(*args, **kwargs):
            events.append(("add", args, kwargs))
            return "n-new"

        fake_fm = types.ModuleType("fact_manager")
        fake_fm.db_update_memory = fake_update_memory
        fake_fm.db_add_memory = fake_add_memory

        def fake_set_refs(note_id, fact_ids, user_id):
            events.append(("refs", note_id, list(fact_ids)))
            stored_refs[note_id] = [
                {"id": fid, "name": ref_names.get(fid, "")} for fid in fact_ids
            ]
            return len(fact_ids)

        def fake_mark(tid, segment_ids, note_id, user_id):
            events.append(("consumed", tid, list(segment_ids), note_id))
            return len(segment_ids)

        warnings = []
        namespace.update({
            "_still_current": lambda job: True,
            "LIVE_GATE": types.SimpleNamespace(
                blocks_work=lambda user_id: False),
            "NoteJobDeferred": type("NoteJobDeferred", (RuntimeError,), {}),
            "NOTE_CATEGORY": "Notes",
            "db_get_transcription": lambda tid, uid: {
                "id": tid, "clientId": None, "contextId": None},
            "db_set_note_transcription": lambda *a, **k: True,
            "db_set_note_references": fake_set_refs,
            "db_get_note_references": get_note_references or (
                lambda note_id, uid: list(stored_refs.get(note_id, []))),
            "db_mark_segments_consumed": fake_mark,
            "publish_db_event": publish_db_event,
            "logger": types.SimpleNamespace(
                warning=lambda msg, *a: warnings.append(
                    msg % a if a else msg),
                info=lambda *a, **k: None),
        })
        note = {"title": "Kickoff", "text": "## A\n\nBody",
                "referencedFactIds": ["f1"]}
        job = {"userId": "alice", "transcriptionId": "t1", "generation": 1}
        saved = sys.modules.get("fact_manager")
        sys.modules["fact_manager"] = fake_fm
        try:
            result = asyncio.run(namespace["_commit_note_window"](
                job, note, "n1", ["s1", "s2"]))
        finally:
            if saved is None:
                sys.modules.pop("fact_manager", None)
            else:
                sys.modules["fact_manager"] = saved
        return result, events, warnings

    def test_a_commit_publishes_memory_changed_and_the_note_snapshot(self):
        events = []

        async def publish_db_event(user_id, event_type, payload=None):
            events.append(("publish", user_id, event_type, payload))

        result, _events, warnings = self._run_commit(publish_db_event, events)
        self.assertEqual(result, {"noteId": "n1", "marked": 2})
        published = [e for e in events if e[0] == "publish"]
        self.assertEqual([e[2] for e in published],
                         ["memory_changed", "live_note_updated"])
        self.assertLess(
            max(i for i, e in enumerate(events)
                if e[0] in ("update", "refs", "consumed")),
            min(i for i, e in enumerate(events) if e[0] == "publish"),
            msg="the snapshot must not be pushed before the write commits",
        )
        self.assertEqual(published[1][1], "alice")
        self.assertEqual(published[1][3], {
            "transcriptionId": "t1",
            "note": {
                "id": "n1",
                "name": "Kickoff",
                "text": "## A\n\nBody",
                "references": [{"id": "f1", "name": "Fact"}],
            },
            "segmentIds": ["s1", "s2"],
        })
        self.assertEqual(warnings, [])

    def test_a_failing_note_update_push_does_not_fail_the_commit(self):
        events = []

        async def flaky_publish(user_id, event_type, payload=None):
            if event_type == "live_note_updated":
                raise RuntimeError("event bus closed")
            events.append(("publish", user_id, event_type, payload))

        result, _events, warnings = self._run_commit(flaky_publish, events)
        self.assertEqual(result, {"noteId": "n1", "marked": 2},
                         msg="the note is already written; an SSE failure "
                             "must not turn the commit into an error")
        self.assertEqual(
            [e[2] for e in events if e[0] == "publish"],
            ["memory_changed"],
        )
        self.assertTrue(warnings,
                        msg="a swallowed publish failure must leave a WARNING")

    def test_a_failing_reference_read_does_not_fail_the_commit(self):
        events = []

        async def publish_db_event(user_id, event_type, payload=None):
            events.append(("publish", user_id, event_type, payload))

        def broken_references(note_id, uid):
            raise RuntimeError("neo4j read failed")

        result, _events, warnings = self._run_commit(
            publish_db_event, events,
            get_note_references=broken_references,
        )
        self.assertEqual(result, {"noteId": "n1", "marked": 2},
                         msg="the note is already committed; a reference "
                             "read failure must not turn the commit into an "
                             "error")
        published = [e for e in events if e[0] == "publish"]
        self.assertEqual([e[2] for e in published],
                         ["memory_changed", "live_note_updated"])
        self.assertEqual(published[1][3]["note"]["references"], [],
                         msg="a failed reference read degrades to an empty "
                             "reference list")
        self.assertTrue(warnings,
                        msg="a swallowed read failure must leave a WARNING")


class LivePanelPushTests(unittest.TestCase):
    """The Live panel reads status from pushes only; no /status polling."""



    @classmethod
    def setUpClass(cls):
        import shutil
        cls.node = shutil.which("node")
        cls.source = source_lookup.dashboard_source()

    def _body(self, name):
        """The JS function's source, by brace matching (the template is not Python)."""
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
        import json
        import os
        import re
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
            path = os.path.join(tmp, "live-push.js")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(harness)
            proc = subprocess.run([self.node, path], capture_output=True,
                                  text=True, timeout=120)
        if proc.returncode != 0:
            self.fail("the dashboard script did not load under the fake DOM: "
                      + proc.stderr.strip()[:400])
        return json.loads(proc.stdout)

    def test_the_panel_subscribes_to_live_events(self):
        body = self._body("initSSE")
        self.assertIn("'live_note_job'", body,
                      msg="without it a job that finished is only visible to a "
                          "poll that no longer runs")
        self.assertIn("'live_gate_released'", body)
        self.assertIn("'live_gate_state'", body)

    def test_the_panel_subscribes_to_live_note_updates(self):
        body = self._body("initSSE")
        self.assertIn("'live_note_updated'", body,
                      msg="without it a background note commit is only "
                          "visible after a terminal detail refetch")

    def test_a_note_update_event_replaces_the_visible_note(self):
        result = self._run([("note", """
(() => {
  activeLiveTranscriptionId = 't1';
  liveSessions = [{ id: 't1', name: 'Kickoff', status: 'paused', segmentCount: 2 }];
  liveDetail = { transcription: { id: 't1' }, note: null };
  onLiveNoteUpdated({
    transcriptionId: 't1',
    note: { id: 'n1', name: 'Kickoff', text: '## A\\n\\nBody',
            references: [{ id: 'f1', name: 'Fact' }] }
  });
  return {
    note: liveDetail.note,
    noteId: liveDetail.transcription.noteId,
    noteTitle: liveDetail.transcription.noteTitle,
    renderedTitle: document.getElementById('live-note-title').textContent,
    renderedBody: document.getElementById('live-note-body').innerHTML,
    renderedRefs: document.getElementById('live-references').innerHTML,
    sessionHtml: document.getElementById('live-session-list').innerHTML,
  };
})()
""")])["note"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["note"], {
            "id": "n1",
            "name": "Kickoff",
            "text": "## A\n\nBody",
            "references": [{"id": "f1", "name": "Fact"}],
        })
        self.assertEqual(result["noteId"], "n1")
        self.assertEqual(result["noteTitle"], "Kickoff")
        self.assertEqual(result["renderedTitle"], "Kickoff")
        self.assertIn("## A", result["renderedBody"])
        self.assertIn("Body", result["renderedBody"])
        self.assertIn("Fact", result["renderedRefs"])
        self.assertIn("live-session", result["sessionHtml"])

    def test_a_note_update_for_another_transcription_is_ignored(self):
        result = self._run([("note", """
(() => {
  activeLiveTranscriptionId = 't1';
  liveDetail = {
    transcription: { id: 't1' },
    note: { id: 'old', name: 'Old', text: 'old',
            references: [{ id: 'f0', name: 'OldFact' }] }
  };
  onLiveNoteUpdated({
    transcriptionId: 't2',
    note: { id: 'n2', name: 'Other', text: 'new', references: [] }
  });
  return {
    note: liveDetail.note,
    noteId: liveDetail.transcription.noteId || null,
    renderedTitle: document.getElementById('live-note-title').textContent,
  };
})()
""")])["note"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertEqual(result["note"], {
            "id": "old",
            "name": "Old",
            "text": "old",
            "references": [{"id": "f0", "name": "OldFact"}],
        })
        self.assertIsNone(result["noteId"])
        self.assertEqual(result["renderedTitle"], "")

    def test_note_updates_do_not_reintroduce_status_polling(self):
        import re
        handler = self._body("onLiveNoteUpdated")
        self.assertNotIn("/status", handler)
        self.assertIsNone(
            re.search(r"live/transcriptions/[^\n]{0,160}/status", self.source),
            msg="live note snapshots arrive by SSE, never by polling /status")

    def test_there_is_no_status_polling(self):
        import re
        self.assertIsNone(
            re.search(r"live/transcriptions/[^\n]{0,160}/status", self.source),
            msg="live status must arrive as SSE messages, not /status polling")

    def test_a_release_that_arrived_before_the_waiter_settles_it_at_once(self):
        # The server publishes `live_gate_released` when the gate opens, and
        # `onLiveCaptureStopped` only asks 1.8 s later -- so the event is
        # delivered to nobody. Remembering it is what keeps `/status` out of
        # the stop path.
        out = self._run([("gate", """
(async () => {
  liveGateReleased = { id: 't1', at: Date.now() };
  const started = Date.now();
  const free = await settleLiveGate('t1');
  return [free, Date.now() - started];
})()
""")])
        free, elapsed = out["gate"]
        self.assertTrue(free, msg=out.get("fatal", "the remembered release was ignored"))
        self.assertLess(elapsed, 1000,
                        msg="waiting means it fell through to the timeout")

    def test_stop_refreshes_the_paused_label_when_the_gate_releases_late(self):
        # The stop handler's first refresh can run while the server still says
        # `recording`; the gate release can then arrive after the short default
        # waiter would have timed out. The stop path must wait for that release
        # with a tail-sized timeout and re-fetch detail + sidebar once it lands,
        # rather than leaving `Recording` on screen while the API says `paused`.
        out = self._run([("stop", r"""
(async () => {
  const realSetTimeout = window.setTimeout;
  const realClearTimeout = window.clearTimeout;
  const timers = [];
  let now = 0;
  window.setTimeout = (fn, ms) => {
    const id = timers.length + 1;
    timers.push({ id: id, fn: fn, ms: Number(ms || 0), due: now + Number(ms || 0), cancelled: false });
    return id;
  };
  window.clearTimeout = (id) => {
    const timer = timers.find(t => t.id === id);
    if (timer) timer.cancelled = true;
  };
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const originalGet = api.get;
  try {
    let released = false;
    let detailCalls = 0;
    let listCalls = 0;
    let statusCalls = 0;
    const recordingDetail = {
      transcription: {
        id: 't1', name: 'Kickoff', status: 'recording', segmentCount: 7,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [{ id: 's1', text: 'first words', speaker: 'Ana', startSec: 0, endSec: 1 }],
      note: null, job: null,
    };
    const pausedDetail = {
      transcription: {
        id: 't1', name: 'Kickoff', status: 'paused', segmentCount: 9,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [
        { id: 's1', text: 'first words', speaker: 'Ana', startSec: 0, endSec: 1 },
        { id: 's9', text: 'final tail words', speaker: 'Ana', startSec: 170, endSec: 182 },
      ],
      note: null, job: null,
    };
    api.get = async (url) => {
      const u = String(url);
      if (u.indexOf('/status') !== -1) { statusCalls += 1; return { recording: false }; }
      if (u === 'live/transcriptions') {
        listCalls += 1;
        return { transcriptions: [(released ? pausedDetail : recordingDetail).transcription] };
      }
      if (u === 'live/transcriptions/t1') {
        detailCalls += 1;
        return JSON.parse(JSON.stringify(released ? pausedDetail : recordingDetail));
      }
      return {};
    };
    activeLiveTranscriptionId = 't1';
    liveRecording = true;
    livePaused = false;
    liveGatePending = false;
    liveGateReleased = null;
    liveLoaded = true;
    liveJob = null;
    liveSessions = [recordingDetail.transcription];
    liveDetail = JSON.parse(JSON.stringify(recordingDetail));
    asrTokenSet = true;
    await onLiveCaptureStopped('t1');
    if (liveGatePending !== true) return { fatal: 'stop did not mark the gate pending' };
    const first = timers.find(t => !t.cancelled && t.ms === 1800);
    if (!first) return { fatal: 'stop did not schedule its initial detail refresh' };
    now = first.due;
    first.cancelled = true;
    const pending = first.fn();
    await flush();
    const wait = timers.find(t => !t.cancelled && t !== first);
    const waitMs = wait ? wait.ms : null;
    // Deliver the release at 3.5 s. A short 1.5 s waiter would already have
    // timed out here; the stop-specific waiter must still be listening.
    now = 3500;
    for (const timer of timers) {
      if (!timer.cancelled && timer !== first && timer.due <= now) {
        timer.cancelled = true;
        timer.fn();
      }
    }
    await flush();
    const beforeRelease = { detail: detailCalls, list: listCalls };
    released = true;
    onLiveGateReleased({ transcriptionId: 't1' });
    await flush();
    await pending;
    await flush();
    return {
      waitMs: waitMs,
      statusCalls: statusCalls,
      detailCalls: detailCalls,
      listCalls: listCalls,
      beforeRelease: beforeRelease,
      pending: liveGatePending,
      status: liveDetail && liveDetail.transcription ? liveDetail.transcription.status : null,
      state: document.getElementById('live-state').textContent,
      sessions: document.getElementById('live-session-list').innerHTML,
      segments: document.getElementById('live-segments').innerHTML,
    };
  } finally {
    api.get = originalGet;
    window.setTimeout = realSetTimeout;
    window.clearTimeout = realClearTimeout;
  }
})()
""")])["stop"]
        self.assertNotIsInstance(out, str, msg=out)
        self.assertNotIn("fatal", out, msg=out.get("fatal"))
        self.assertEqual(out["statusCalls"], 0,
                         msg="gate state arrives by SSE; never poll /status")
        self.assertIsNotNone(out["waitMs"], msg="the stop path did not wait for the gate")
        self.assertGreaterEqual(
            out["waitMs"], 30000,
            msg=f"the stop waiter gave up after {out['waitMs']}ms -- shorter "
                "than the server's tail cleanup",
        )
        self.assertEqual(out["status"], "paused")
        self.assertEqual(out["state"], "Paused · 9 segments",
                         msg="the post-release refresh did not replace the stale Recording label")
        self.assertIn("Paused · 9 segments", out["sessions"],
                      msg="the sidebar row stayed stale after the gate release")
        self.assertIn("final tail words", out["segments"],
                      msg="the final segments were not fetched after the gate release")
        self.assertFalse(out["pending"])
        self.assertGreater(
            out["detailCalls"], out["beforeRelease"]["detail"],
            msg="the stop path did not re-fetch detail after release",
        )
        self.assertGreater(
            out["listCalls"], out["beforeRelease"]["list"],
            msg="the stop path did not refresh the sidebar after release",
        )

    def test_a_stale_stop_refresh_cannot_override_a_newer_selection(self):
        out = self._run([("stale-selection", r"""
(async () => {
  const realSetTimeout = window.setTimeout;
  const realClearTimeout = window.clearTimeout;
  const originalGet = api.get;
  const timers = [];
  let now = 0;
  window.setTimeout = (fn, ms) => {
    const id = timers.length + 1;
    timers.push({ id: id, fn: fn, ms: Number(ms || 0), due: now + Number(ms || 0), cancelled: false });
    return id;
  };
  window.clearTimeout = (id) => {
    const timer = timers.find(t => t.id === id);
    if (timer) timer.cancelled = true;
  };
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const clone = (x) => JSON.parse(JSON.stringify(x));
  try {
    let detail1Calls = 0;
    let resolveStale = null;
    const oldDetail = {
      transcription: {
        id: 't1', name: 'Old selection', status: 'paused', segmentCount: 9,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [{ id: 's1', text: 'old tail words', speaker: 'Ana', startSec: 0, endSec: 171 }],
      note: null, job: null,
    };
    const newDetail = {
      transcription: {
        id: 't2', name: 'New selection', status: 'paused', segmentCount: 2,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [{ id: 'n1', text: 'new selection words', speaker: 'Bea', startSec: 0, endSec: 2 }],
      note: null, job: null,
    };
    api.get = async (url) => {
      const u = String(url);
      if (u === 'live/transcriptions/t1') {
        detail1Calls += 1;
        if (detail1Calls === 1) {
          return await new Promise(resolve => { resolveStale = resolve; });
        }
        return clone(oldDetail);
      }
      if (u === 'live/transcriptions/t2') return clone(newDetail);
      if (u === 'live/transcriptions') {
        return { transcriptions: [
          clone(oldDetail).transcription,
          clone(newDetail).transcription,
        ] };
      }
      return {};
    };
    activeLiveTranscriptionId = 't1';
    liveRecording = true;
    livePaused = false;
    liveGatePending = false;
    liveGateReleased = null;
    liveLoaded = true;
    liveLoadedTranscriptionId = 't1';
    liveJob = null;
    liveSessions = [
      clone(oldDetail).transcription,
      clone(newDetail).transcription,
    ];
    liveDetail = clone(oldDetail);
    liveOffset = 171;
    liveEditingSegmentId = null;
    asrTokenSet = true;
    await onLiveCaptureStopped('t1');
    const first = timers.find(t => !t.cancelled && t.ms === 1800);
    if (!first) return { fatal: 'stop refresh timer was not scheduled' };
    now = first.due;
    first.cancelled = true;
    first.fn();
    await flush();
    if (!resolveStale) return { fatal: 'stop refresh detail fetch did not start' };
    await openLiveTranscription('t2', { force: true });
    const beforeStale = {
      id: activeLiveTranscriptionId,
      detailId: liveDetail.transcription.id,
      loaded: liveLoadedTranscriptionId,
      offset: liveOffset,
    };
    resolveStale(clone(oldDetail));
    for (let i = 0; i < 8; i++) await flush();
    const afterStale = {
      id: activeLiveTranscriptionId,
      detailId: liveDetail.transcription.id,
      detailName: liveDetail.transcription.name,
      detailStatus: liveDetail.transcription.status,
      loaded: liveLoadedTranscriptionId,
      offset: liveOffset,
      editing: liveEditingSegmentId,
      state: document.getElementById('live-state').textContent,
      segments: document.getElementById('live-segments').innerHTML,
      sessions: document.getElementById('live-session-list').innerHTML,
    };
    return { beforeStale: beforeStale, afterStale: afterStale };
  } finally {
    api.get = originalGet;
    window.setTimeout = realSetTimeout;
    window.clearTimeout = realClearTimeout;
  }
})()
""")])["stale-selection"]
        self.assertNotIsInstance(out, str, msg=out)
        self.assertNotIn("fatal", out, msg=out.get("fatal"))
        self.assertEqual(out["beforeStale"], {
            "id": "t2", "detailId": "t2", "loaded": "t2", "offset": 2,
        })
        after = out["afterStale"]
        self.assertEqual(after["id"], "t2",
                         msg="a stale stop-refresh response overwrote the new selection")
        self.assertEqual(after["detailId"], "t2",
                         msg="a stale stop-refresh response replaced the new detail")
        self.assertEqual(after["detailName"], "New selection")
        self.assertEqual(after["detailStatus"], "paused")
        self.assertEqual(after["loaded"], "t2")
        self.assertEqual(after["offset"], 2,
                         msg="a stale stop-refresh response reset the new offset")
        self.assertIsNone(after["editing"])
        self.assertEqual(after["state"], "Paused · 2 segments")
        self.assertIn("new selection words", after["segments"])
        self.assertNotIn("old tail words", after["segments"],
                         msg="the stale transcript rendered over the new selection")
        self.assertIn("New selection", after["sessions"])

    def test_a_user_selection_pending_during_the_stop_list_fetch_still_wins(self):
        out = self._run([("list-selection", r"""
(async () => {
  const realSetTimeout = window.setTimeout;
  const realClearTimeout = window.clearTimeout;
  const originalGet = api.get;
  const timers = [];
  let now = 0;
  window.setTimeout = (fn, ms) => {
    const id = timers.length + 1;
    timers.push({ id: id, fn: fn, ms: Number(ms || 0), due: now + Number(ms || 0), cancelled: false });
    return id;
  };
  window.clearTimeout = (id) => {
    const timer = timers.find(t => t.id === id);
    if (timer) timer.cancelled = true;
  };
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const clone = (x) => JSON.parse(JSON.stringify(x));
  try {
    let resolveList = null;
    let listCalls = 0;
    let resolveNew = null;
    let detail1Calls = 0;
    const oldDetail = {
      transcription: {
        id: 't1', name: 'Old selection', status: 'paused', segmentCount: 9,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [{ id: 's1', text: 'old tail words', speaker: 'Ana', startSec: 0, endSec: 171 }],
      note: null, job: null,
    };
    const newDetail = {
      transcription: {
        id: 't2', name: 'New selection', status: 'paused', segmentCount: 2,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [{ id: 'n1', text: 'new selection words', speaker: 'Bea', startSec: 0, endSec: 2 }],
      note: null, job: null,
    };
    api.get = async (url) => {
      const u = String(url);
      if (u === 'live/transcriptions/t1') {
        detail1Calls += 1;
        return clone(oldDetail);
      }
      if (u === 'live/transcriptions/t2') {
        return await new Promise(resolve => { resolveNew = resolve; });
      }
      if (u === 'live/transcriptions') {
        listCalls += 1;
        if (listCalls === 1) {
          return await new Promise(resolve => { resolveList = resolve; });
        }
        return { transcriptions: [
          clone(oldDetail).transcription,
          clone(newDetail).transcription,
        ] };
      }
      return {};
    };
    activeLiveTranscriptionId = 't1';
    liveRecording = true;
    livePaused = false;
    liveGatePending = false;
    liveGateReleased = null;
    liveLoaded = true;
    liveLoadedTranscriptionId = 't1';
    liveJob = null;
    liveSessions = [
      clone(oldDetail).transcription,
      clone(newDetail).transcription,
    ];
    liveDetail = clone(oldDetail);
    liveOffset = 171;
    liveEditingSegmentId = null;
    asrTokenSet = true;
    await onLiveCaptureStopped('t1');
    const first = timers.find(t => !t.cancelled && t.ms === 1800);
    if (!first) return { fatal: 'stop refresh timer was not scheduled' };
    now = first.due;
    first.cancelled = true;
    first.fn();
    for (let i = 0; i < 12 && !resolveList; i++) await flush();
    if (!resolveList) return { fatal: 'stop refresh list fetch did not start' };
    const userOpen = openLiveTranscription('t2', { force: true });
    for (let i = 0; i < 12 && !resolveNew; i++) await flush();
    if (!resolveNew) return { fatal: 'user detail fetch did not start' };
    resolveList({ transcriptions: [
      clone(oldDetail).transcription,
      clone(newDetail).transcription,
    ] });
    for (let i = 0; i < 12; i++) await flush();
    resolveNew(clone(newDetail));
    await userOpen;
    for (let i = 0; i < 12; i++) await flush();
    return {
      id: activeLiveTranscriptionId,
      detailId: liveDetail.transcription.id,
      detailName: liveDetail.transcription.name,
      detailStatus: liveDetail.transcription.status,
      loaded: liveLoadedTranscriptionId,
      offset: liveOffset,
      editing: liveEditingSegmentId,
      state: document.getElementById('live-state').textContent,
      segments: document.getElementById('live-segments').innerHTML,
      sessions: document.getElementById('live-session-list').innerHTML,
      listCalls: listCalls,
      detail1Calls: detail1Calls,
    };
  } finally {
    api.get = originalGet;
    window.setTimeout = realSetTimeout;
    window.clearTimeout = realClearTimeout;
  }
})()
""")])["list-selection"]
        self.assertNotIsInstance(out, str, msg=out)
        self.assertNotIn("fatal", out, msg=out.get("fatal"))
        self.assertEqual(out["id"], "t2",
                         msg="an automatic loadLive detail open discarded the pending selection")
        self.assertEqual(out["detailId"], "t2")
        self.assertEqual(out["detailName"], "New selection")
        self.assertEqual(out["detailStatus"], "paused")
        self.assertEqual(out["loaded"], "t2")
        self.assertEqual(out["offset"], 2)
        self.assertIsNone(out["editing"])
        self.assertEqual(out["state"], "Paused · 2 segments")
        self.assertIn("new selection words", out["segments"])
        self.assertNotIn("old tail words", out["segments"])
        self.assertIn("New selection", out["sessions"])

    def test_a_same_id_new_recording_cycle_survives_the_stop_list_fetch(self):
        out = self._run([("list-cycle", r"""
(async () => {
  const realSetTimeout = window.setTimeout;
  const realClearTimeout = window.clearTimeout;
  const originalGet = api.get;
  const originalStart = LiveCapture.start;
  const timers = [];
  let now = 0;
  window.setTimeout = (fn, ms) => {
    const id = timers.length + 1;
    timers.push({ id: id, fn: fn, ms: Number(ms || 0), due: now + Number(ms || 0), cancelled: false });
    return id;
  };
  window.clearTimeout = (id) => {
    const timer = timers.find(t => t.id === id);
    if (timer) timer.cancelled = true;
  };
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const clone = (x) => JSON.parse(JSON.stringify(x));
  try {
    let resolveList = null;
    let listCalls = 0;
    const oldDetail = {
      transcription: {
        id: 't1', name: 'Old cycle', status: 'paused', segmentCount: 9,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [{ id: 's1', text: 'old tail words', speaker: 'Ana', startSec: 0, endSec: 171 }],
      note: null, job: null,
    };
    const freshDetail = {
      transcription: {
        id: 't1', name: 'New cycle', status: 'paused', segmentCount: 1,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [{ id: 'f1', text: 'fresh cycle words', speaker: 'Cid', startSec: 0, endSec: 5 }],
      note: null, job: null,
    };
    api.get = async (url) => {
      const u = String(url);
      if (u === 'live/transcriptions/t1') return clone(oldDetail);
      if (u === 'live/transcriptions') {
        listCalls += 1;
        if (listCalls === 1) {
          return await new Promise(resolve => { resolveList = resolve; });
        }
        return { transcriptions: [clone(oldDetail).transcription] };
      }
      return {};
    };
    activeLiveTranscriptionId = 't1';
    liveRecording = true;
    livePaused = false;
    liveGatePending = false;
    liveGateReleased = null;
    liveLoaded = true;
    liveLoadedTranscriptionId = 't1';
    liveJob = null;
    liveSessions = [clone(oldDetail).transcription];
    liveDetail = clone(oldDetail);
    liveOffset = 171;
    liveEditingSegmentId = null;
    asrTokenSet = true;
    await onLiveCaptureStopped('t1');
    const first = timers.find(t => !t.cancelled && t.ms === 1800);
    if (!first) return { fatal: 'stop refresh timer was not scheduled' };
    now = first.due;
    first.cancelled = true;
    first.fn();
    for (let i = 0; i < 12 && !resolveList; i++) await flush();
    if (!resolveList) return { fatal: 'stop refresh list fetch did not start' };
    // A fresh same-id recording cycle replaces the panel state while the old
    // stop refresh is still waiting on its list response.
    liveDetail = clone(freshDetail);
    liveLoadedTranscriptionId = 't1';
    liveOffset = 5;
    liveEditingSegmentId = null;
    liveGatePending = false;
    liveSessions = [clone(freshDetail).transcription];
    renderLive();
    LiveCapture.start = async () => 1;
    await startLiveRecording();
    const beforeList = {
      name: liveDetail.transcription.name,
      offset: liveOffset,
      state: document.getElementById('live-state').textContent,
    };
    resolveList({ transcriptions: [clone(oldDetail).transcription] });
    for (let i = 0; i < 12; i++) await flush();
    return {
      beforeList: beforeList,
      id: activeLiveTranscriptionId,
      detailName: liveDetail.transcription.name,
      detailStatus: liveDetail.transcription.status,
      loaded: liveLoadedTranscriptionId,
      offset: liveOffset,
      state: document.getElementById('live-state').textContent,
      segments: document.getElementById('live-segments').innerHTML,
      sessions: document.getElementById('live-session-list').innerHTML,
      recording: liveRecording,
    };
  } finally {
    api.get = originalGet;
    LiveCapture.start = originalStart;
    window.setTimeout = realSetTimeout;
    window.clearTimeout = realClearTimeout;
  }
})()
""")])["list-cycle"]
        self.assertNotIsInstance(out, str, msg=out)
        self.assertNotIn("fatal", out, msg=out.get("fatal"))
        self.assertEqual(out["beforeList"]["name"], "New cycle")
        self.assertEqual(out["beforeList"]["offset"], 5)
        self.assertEqual(out["id"], "t1")
        self.assertEqual(out["detailName"], "New cycle",
                         msg="the old stop refresh list fetch overwrote the new recording cycle")
        self.assertEqual(out["detailStatus"], "paused")
        self.assertEqual(out["loaded"], "t1")
        self.assertEqual(out["offset"], 5,
                         msg="the old stop refresh list fetch reset the new cycle's offset")
        self.assertIn("fresh cycle words", out["segments"])
        self.assertNotIn("old tail words", out["segments"])
        self.assertIn("New cycle", out["sessions"])
        self.assertNotIn("Old cycle", out["sessions"])
        self.assertTrue(out["recording"])

    def test_a_stale_stop_refresh_cannot_override_a_newer_gate_cycle_on_the_same_id(self):
        out = self._run([("stale-token", r"""
(async () => {
  const realSetTimeout = window.setTimeout;
  const realClearTimeout = window.clearTimeout;
  const originalGet = api.get;
  const timers = [];
  let now = 0;
  window.setTimeout = (fn, ms) => {
    const id = timers.length + 1;
    timers.push({ id: id, fn: fn, ms: Number(ms || 0), due: now + Number(ms || 0), cancelled: false });
    return id;
  };
  window.clearTimeout = (id) => {
    const timer = timers.find(t => t.id === id);
    if (timer) timer.cancelled = true;
  };
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const clone = (x) => JSON.parse(JSON.stringify(x));
  try {
    let detailCalls = 0;
    let resolveStale = null;
    const oldDetail = {
      transcription: {
        id: 't1', name: 'Old gate cycle', status: 'paused', segmentCount: 9,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [{ id: 's1', text: 'old tail words', speaker: 'Ana', startSec: 0, endSec: 171 }],
      note: null, job: null,
    };
    const freshDetail = {
      transcription: {
        id: 't1', name: 'Fresh gate cycle', status: 'paused', segmentCount: 1,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [{ id: 'f1', text: 'fresh state words', speaker: 'Cid', startSec: 0, endSec: 5 }],
      note: null, job: null,
    };
    api.get = async (url) => {
      const u = String(url);
      if (u === 'live/transcriptions/t1') {
        detailCalls += 1;
        if (detailCalls === 1) {
          return await new Promise(resolve => { resolveStale = resolve; });
        }
        return clone(oldDetail);
      }
      if (u === 'live/transcriptions') {
        return { transcriptions: [clone(freshDetail).transcription] };
      }
      return {};
    };
    activeLiveTranscriptionId = 't1';
    liveRecording = true;
    livePaused = false;
    liveGatePending = false;
    liveGateReleased = null;
    liveLoaded = true;
    liveLoadedTranscriptionId = 't1';
    liveJob = null;
    liveSessions = [clone(oldDetail).transcription];
    liveDetail = clone(oldDetail);
    liveOffset = 171;
    liveEditingSegmentId = null;
    asrTokenSet = true;
    await onLiveCaptureStopped('t1');
    const first = timers.find(t => !t.cancelled && t.ms === 1800);
    if (!first) return { fatal: 'stop refresh timer was not scheduled' };
    now = first.due;
    first.cancelled = true;
    first.fn();
    await flush();
    if (!resolveStale) return { fatal: 'stop refresh detail fetch did not start' };
    // A new capture cycle replaces the stop refresh state on the same id.
    cancelLiveStopRefresh();
    liveGatePending = false;
    liveDetail = clone(freshDetail);
    liveLoadedTranscriptionId = 't1';
    liveOffset = 5;
    liveEditingSegmentId = null;
    liveSessions = [clone(freshDetail).transcription];
    renderLive();
    const beforeStale = {
      id: activeLiveTranscriptionId,
      detailName: liveDetail.transcription.name,
      segments: document.getElementById('live-segments').innerHTML,
      state: document.getElementById('live-state').textContent,
    };
    resolveStale(clone(oldDetail));
    for (let i = 0; i < 8; i++) await flush();
    const afterStale = {
      id: activeLiveTranscriptionId,
      detailName: liveDetail.transcription.name,
      detailStatus: liveDetail.transcription.status,
      loaded: liveLoadedTranscriptionId,
      offset: liveOffset,
      state: document.getElementById('live-state').textContent,
      segments: document.getElementById('live-segments').innerHTML,
      sessions: document.getElementById('live-session-list').innerHTML,
    };
    return { beforeStale: beforeStale, afterStale: afterStale };
  } finally {
    api.get = originalGet;
    window.setTimeout = realSetTimeout;
    window.clearTimeout = realClearTimeout;
  }
})()
""")])["stale-token"]
        self.assertNotIsInstance(out, str, msg=out)
        self.assertNotIn("fatal", out, msg=out.get("fatal"))
        self.assertEqual(out["beforeStale"]["state"], "Paused · 1 segments")
        self.assertIn("fresh state words", out["beforeStale"]["segments"])
        after = out["afterStale"]
        self.assertEqual(after["id"], "t1")
        self.assertEqual(after["detailName"], "Fresh gate cycle",
                         msg="the old gate cycle's stop refresh overwrote the new cycle")
        self.assertEqual(after["detailStatus"], "paused")
        self.assertEqual(after["loaded"], "t1")
        self.assertEqual(after["offset"], 5,
                         msg="the old gate cycle's stop refresh reset the offset")
        self.assertEqual(after["state"], "Paused · 1 segments")
        self.assertIn("fresh state words", after["segments"])
        self.assertNotIn("old tail words", after["segments"],
                         msg="the old stop refresh rendered stale segments over the new cycle")
        self.assertIn("Fresh gate cycle", after["sessions"])

    def test_a_failed_start_without_a_key_keeps_the_pending_stop_refresh(self):
        out = self._run([("missing-key", r"""
(async () => {
  const realSetTimeout = window.setTimeout;
  const realClearTimeout = window.clearTimeout;
  const originalGet = api.get;
  const timers = [];
  let now = 0;
  window.setTimeout = (fn, ms) => {
    const id = timers.length + 1;
    timers.push({ id: id, fn: fn, ms: Number(ms || 0), due: now + Number(ms || 0), cancelled: false });
    return id;
  };
  window.clearTimeout = (id) => {
    const timer = timers.find(t => t.id === id);
    if (timer) timer.cancelled = true;
  };
  try {
    api.get = async (url) => {
      if (String(url) === 'settings/asr-token') return { set: false };
      return {};
    };
    activeLiveTranscriptionId = 't1';
    liveDetail = {
      transcription: {
        id: 't1', name: 'Kickoff', status: 'paused', segmentCount: 2,
        clientId: null, contextId: null, language: 'auto',
      },
      segments: [], note: null, job: null,
    };
    liveRecording = true;
    livePaused = false;
    liveGatePending = false;
    liveGateReleased = null;
    liveLoaded = true;
    liveJob = null;
    liveSessions = [liveDetail.transcription];
    asrTokenLoaded = false;
    asrTokenSet = false;
    await onLiveCaptureStopped('t1');
    const timer = timers.find(t => !t.cancelled && t.ms === 1800);
    if (!timer) return { fatal: 'stop did not schedule its pending refresh' };
    const tokenBefore = liveStopRefreshToken;
    const timerRefBefore = liveStopRefreshTimer;
    liveGateReleased = { id: 't1', at: 12345 };
    await startLiveRecording();
    return {
      liveRecording: liveRecording,
      asrTokenSet: asrTokenSet,
      tokenBefore: tokenBefore,
      tokenAfter: liveStopRefreshToken,
      timerRefBefore: timerRefBefore,
      timerRefAfter: liveStopRefreshTimer,
      timerCancelled: timer.cancelled,
      pending: liveGatePending,
      gateReleaseAfter: liveGateReleased,
    };
  } finally {
    api.get = originalGet;
    window.setTimeout = realSetTimeout;
    window.clearTimeout = realClearTimeout;
  }
})()
""")])["missing-key"]
        self.assertNotIsInstance(out, str, msg=out)
        self.assertNotIn("fatal", out, msg=out.get("fatal"))
        self.assertFalse(out["asrTokenSet"])
        self.assertFalse(out["liveRecording"],
                         msg="a failed Start must not start recording")
        self.assertNotEqual(out["timerRefBefore"], None)
        self.assertFalse(out["timerCancelled"],
                         msg="a failed Start without a key cancelled the pending stop refresh")
        self.assertEqual(out["tokenAfter"], out["tokenBefore"],
                         msg="a failed Start incremented the stop refresh token")
        self.assertEqual(out["timerRefAfter"], out["timerRefBefore"])
        self.assertTrue(out["pending"],
                        msg="the pending stop gate state was lost by a failed Start")
        self.assertEqual(out["gateReleaseAfter"], {"id": "t1", "at": 12345},
                         msg="a failed Start discarded the remembered gate release")

    def test_settle_live_gate_never_calls_the_status_endpoint(self):
        out = self._run([("gate", """
(async () => {
  liveGateReleased = null;
  let calls = 0;
  const original = api.get;
  api.get = (url) => {
    if (String(url).indexOf('/status') !== -1) calls += 1;
    return Promise.resolve({ recording: false });
  };
  const free = await settleLiveGate('t-open');
  api.get = original;
  return [free, calls];
})()
""")])
        free, calls = out["gate"]
        self.assertFalse(free)
        self.assertEqual(calls, 0,
                         msg="gate state arrives by SSE; never poll /status")

    def test_a_new_gate_cycle_forgets_the_previous_release(self):
        for name in ("pauseLiveRecording", "stopLiveRecording",
                     "startLiveRecording"):
            body = self._body(name)
            self.assertIn("liveGateReleased = null", body,
                          msg=f"{name} starts a new gate cycle")

    def test_the_release_is_remembered_not_only_delivered(self):
        body = self._body("onLiveGateReleased")
        self.assertIn("liveGateReleased = { id", body)

    def test_the_remembered_release_is_checked_before_waiting(self):
        body = self._body("settleLiveGate")
        self.assertLess(body.index("liveGateReleased"), body.index("waitForLiveGate("),
                        msg="checking after the wait would still time out")
        self.assertNotIn("/status", body)

    def test_stop_settles_a_capture_that_never_became_active(self):
        # Reported as "recording seems to be on, but stop is not working".
        # `LiveCapture.stop()` emits `stopped` only when it believed the capture
        # was active, so a Stop pressed while the microphone or the socket was
        # still opening cleared nothing and the panel stayed in Recording.
        out = self._run([("stop", """
(async () => {
  liveRecording = true;
  livePaused = false;
  LiveCapture.active = false;
  LiveCapture.ws = null;
  activeLiveTranscriptionId = 't1';
  const seen = [];
  const real = onLiveCaptureStopped;
  onLiveCaptureStopped = (id) => { seen.push(id); liveRecording = false; };
  await stopLiveRecording();
  onLiveCaptureStopped = real;
  return { seen, liveRecording };
})()
""")])
        result = out["stop"]
        self.assertEqual(result["seen"], ["t1"],
                         msg=out.get("fatal", "the panel was never settled"))
        self.assertFalse(result["liveRecording"])

    def test_a_stop_during_start_wins_over_the_start(self):
        self.assertIn("liveStartToken", self._body("stopLiveRecording"))
        self.assertIn("startToken !== liveStartToken",
                      self._body("startLiveRecording"),
                      msg="a start that lands after the click must not put the "
                          "panel back into Recording")

    def test_only_the_extension_error_is_recognised(self):
        # Chrome attributes an extension's `chrome.runtime.sendMessage` failure
        # to the page it injected into, where it reads as "Uncaught (in
        # promise)". The string is in no file we ship, so the listener is a
        # downgrade -- and it must not swallow a real rejection.
        out = self._run([
            ("chrome", "isExtensionMessagingError("
                       "'Could not establish connection. Receiving end does not exist.')"),
            ("ours", "isExtensionMessagingError('Live transcription failed')"),
            ("empty", "isExtensionMessagingError('')"),
        ])
        self.assertTrue(out["chrome"])
        self.assertFalse(out["ours"],
                         msg="a real app rejection must still surface")
        self.assertFalse(out["empty"])

    def test_the_gate_wait_is_settled_by_the_push(self):
        body = self._body("settleLiveGate")
        self.assertIn("waitForLiveGate(", body)
        self.assertNotIn("/status", body)
        state = self._body("onLiveGateState")
        self.assertIn("data.recording !== false", state)
        self.assertIn("liveGatePending = false", state)

    def test_a_gate_event_clears_the_flag_and_wakes_the_waiters(self):
        expr = ("(async () => {\n"
                "  liveGatePending = true;\n"
                "  liveDetail = null;\n"
                "  activeLiveTranscriptionId = 't1';\n"
                "  const waiting = waitForLiveGate(5000);\n"
                "  onLiveGateReleased({ transcriptionId: 't1' });\n"
                "  const woken = await waiting;\n"
                "  return { pending: liveGatePending, woken: woken };\n"
                "})()")
        result = self._run([("released", expr)])["released"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertFalse(result["pending"],
                         msg="the push must clear the flag the poll used to clear")
        self.assertTrue(result["woken"],
                         msg="a click queued behind the gate waits on the waiter "
                             "list; not waking it holds the toolbar for 1.5 s and "
                             "then starts a poll that has nothing to ask")

    def test_a_gate_state_message_clears_pending_and_wakes_waiters(self):
        expr = ("(async () => {\n"
                "  liveGatePending = true;\n"
                "  liveDetail = null;\n"
                "  activeLiveTranscriptionId = 't1';\n"
                "  const waiting = waitForLiveGate(5000);\n"
                "  onLiveGateState({ recording: false });\n"
                "  const woken = await waiting;\n"
                "  return { pending: liveGatePending, woken: woken };\n"
                "})()")
        result = self._run([("state", expr)])["state"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertFalse(result["pending"])
        self.assertTrue(result["woken"])

    def test_sse_connect_sends_initial_gate_state(self):
        source = source_lookup.read("src/mem_mcp/api/routes_admin.py")
        # The SSE route yields the current gate state before its wait loop.
        idx = source.index("async def event_generator", source.index('async def event_generator', source.index("/api/events")))
        body = source[idx:idx+800]
        self.assertIn("live_gate_state", body)
        self.assertIn("LIVE_GATE.is_recording(user_id)", body)

    def test_an_event_for_another_transcription_is_ignored(self):
        expr = ("(async () => {\n"
                "  activeLiveTranscriptionId = 't1';\n"
                "  liveJob = { transcriptionId: 't1', status: 'running' };\n"
                "  liveDetail = null;\n"
                "  liveGatePending = true;\n"
                "  onLiveGateReleased({ transcriptionId: 'other' });\n"
                "  return { pending: liveGatePending };\n"
                "})()")
        result = self._run([("ignored", expr)])["ignored"]
        self.assertNotIsInstance(result, str, msg=result)
        self.assertTrue(result["pending"],
                        msg="one recording's gate says nothing about another's")


class LiveContinuationTests(unittest.TestCase):
    """Pure helpers that keep background continuation history bounded/canonical."""

    def test_assistant_note_turn_is_canonical_json(self):
        import json
        turn = ln.assistant_note_turn({
            "title": "T",
            "text": "## A\n\nBody",
            "referencedFactIds": ["f2", "f1"],
            "extra": "drop",
        })
        self.assertEqual(turn["role"], "assistant")
        parsed = json.loads(turn["content"])
        self.assertEqual(parsed, {
            "title": "T",
            "text": "## A\n\nBody",
            "referencedFactIds": ["f2", "f1"],
        })
        self.assertNotIn("extra", parsed)
        self.assertNotIn("tool_calls", turn)
        self.assertNotIn("tool_calls", parsed)
        self.assertEqual(
            turn["content"],
            '{"title":"T","text":"## A\\n\\nBody",'
            '"referencedFactIds":["f2","f1"]}',
        )

    def test_assistant_note_turn_drops_empty_references(self):
        import json
        turn = ln.assistant_note_turn({
            "title": "T",
            "text": "Body",
            "referencedFactIds": ["f1", None, "", "f2"],
        })
        parsed = json.loads(turn["content"])
        self.assertEqual(parsed["referencedFactIds"], ["f1", "f2"])

    def test_live_history_chars_counts_content_and_tool_calls(self):
        import json
        self.assertEqual(ln.live_history_chars(None), 0)
        self.assertEqual(ln.live_history_chars([]), 0)
        self.assertEqual(ln.live_history_chars("not a list"), 0)
        self.assertEqual(ln.live_history_chars({}), 0)
        messages = [
            {"role": "user", "content": "abcd"},
            {"role": "assistant", "content": "ef"},
        ]
        self.assertEqual(ln.live_history_chars(messages), 6)
        tool_calls = [{"id": "1", "function": {
            "name": "lookup_fact", "arguments": "{}"}}]
        serialised = len(json.dumps(tool_calls, ensure_ascii=False,
                                    separators=(",", ":")))
        with_tools = [
            {"role": "assistant", "content": "ab", "tool_calls": tool_calls},
        ]
        self.assertEqual(ln.live_history_chars(with_tools), 2 + serialised)

    def test_live_output_budget_counts_history(self):
        without = ln.live_output_budget(
            300, context_tokens=1000, min_predict=100, history_chars=0)
        self.assertTrue(without["ok"])
        self.assertEqual(without["prompt_tokens"], 100)
        with_history = ln.live_output_budget(
            300, context_tokens=1000, min_predict=100, history_chars=3000)
        self.assertFalse(with_history["ok"])
        self.assertEqual(with_history["budget"], 0)
        self.assertEqual(with_history["prompt_tokens"], 1100)
        self.assertIn("prompt + history", with_history["reason"])

    def test_system_prompt_makes_newest_note_authoritative(self):
        prompt = ln.LIVE_SYSTEM_PROMPT
        self.assertIn("previous revisions", prompt)
        self.assertIn("EXISTING NOTE block in the newest user message is", prompt)
        self.assertIn("authoritative", prompt)

    def test_continuous_debounce_knob_is_exported(self):
        self.assertTrue(hasattr(ln, "LIVE_CONTINUOUS_DEBOUNCE_MS"))
        self.assertIsInstance(ln.LIVE_CONTINUOUS_DEBOUNCE_MS, int)
        self.assertGreaterEqual(ln.LIVE_CONTINUOUS_DEBOUNCE_MS, 0)


class LiveContinuationCacheTests(unittest.TestCase):
    """Lifted cache helpers keep continuation history tied to the graph note."""

    PATH = "mem-mcp/src/mem_mcp/api/live_jobs.py"
    TRANSCRIPTION = {
        "clientId": "c1", "contextId": "p1",
        "clientName": "Acme", "contextName": "Rollout",
    }
    NOTE = {"id": "n1", "name": "Kickoff", "text": "## Decisions\n- Ship"}
    REFS = [{"id": "f1", "name": "One"}, {"id": "f2", "name": "Two"}]
    MESSAGES = [
        {"role": "user", "content": "first prompt"},
        {"role": "assistant", "content": '{"title":"Kickoff","text":"x",'
                                         '"referencedFactIds":[]}'},
    ]

    def _lift(self):
        import ast
        import copy
        import hashlib
        import json
        import threading
        import test_share_endpoints

        source = test_share_endpoints._read(self.PATH)
        tree = ast.parse(source)
        names = {
            "_note_fingerprint", "_history_messages_for_job",
            "_remember_note_history", "clear_note_history",
        }
        wanted = [n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name in names]
        missing = names - {n.name for n in wanted}
        if missing:
            self.fail(f"live_jobs.py has no top-level {sorted(missing)}")
        module = ast.Module(body=wanted, type_ignores=[])
        ast.fix_missing_locations(module)
        namespace = {
            "LARGE_MODEL": "granite3.3:2b", "LARGE_LLM_URL": "http://ollama:11434",
            "_NOTE_HISTORY": {},
            "_HISTORY_LOCK": threading.Lock(),
            "hashlib": hashlib,
            "json": json,
            "copy": copy,
            "threading": threading,
        }
        exec(compile(module, self.PATH, "exec"), namespace)
        return namespace

    def _remember(self, lib, **overrides):
        values = {
            "transcription_id": "t1",
            "user_id": "alice",
            "transcription": self.TRANSCRIPTION,
            "note": self.NOTE,
            "referenced_ids": self.REFS,
            "messages": self.MESSAGES,
        }
        values.update(overrides)
        lib["_remember_note_history"](
            values["transcription_id"], values["user_id"],
            values["transcription"], values["note"],
            values["referenced_ids"], values["messages"],
        )

    def test_fingerprint_ignores_reference_order(self):
        fp = self._lift()["_note_fingerprint"]
        note = {"name": "Kickoff", "text": "Body"}
        a = fp(note, ["f1", "f2"])
        b = fp(note, ["f2", "f1"])
        self.assertEqual(a, b)
        self.assertEqual(a, fp(note, [{"id": "f2"}, {"id": "f1"}]),
                         msg="reference rows and raw ids must fingerprint alike")

    def test_fingerprint_changes_with_title_text_and_references(self):
        fp = self._lift()["_note_fingerprint"]
        base = fp({"name": "Kickoff", "text": "Body"}, ["f1", "f2"])
        self.assertNotEqual(base, fp({"name": "Other", "text": "Body"},
                                     ["f1", "f2"]))
        self.assertNotEqual(base, fp({"name": "Kickoff", "text": "Other"},
                                     ["f1", "f2"]))
        self.assertNotEqual(base, fp({"name": "Kickoff", "text": "Body"}, ["f1"]))
        self.assertNotEqual(base, fp({"name": "Kickoff", "text": "Body"},
                                     ["f1", "f2", "f3"]))

    def test_fingerprint_handles_none_and_empty_note_deterministically(self):
        fp = self._lift()["_note_fingerprint"]
        none_value = fp(None, [])
        self.assertEqual(none_value, fp({}, []))
        self.assertEqual(none_value, fp({"name": "", "text": ""}, []))
        self.assertEqual(len(none_value), 64)

    def test_valid_state_returns_a_copy_that_cannot_mutate_the_cache(self):
        lib = self._lift()
        self._remember(lib)
        got = lib["_history_messages_for_job"](
            "t1", "alice", self.TRANSCRIPTION, self.NOTE, self.REFS, False,
        )
        self.assertEqual(got, self.MESSAGES)
        self.assertIsNot(got, self.MESSAGES)
        self.assertIsNot(got[0], self.MESSAGES[0])
        got.append({"role": "user", "content": "extra"})
        got[0]["content"] = "mutated"
        again = lib["_history_messages_for_job"](
            "t1", "alice", self.TRANSCRIPTION, self.NOTE, self.REFS, False,
        )
        self.assertEqual(again, self.MESSAGES)

    def test_every_mismatch_returns_empty_and_drops_the_stale_entry(self):
        cases = [
            ("wrong user", {}, {"user_id": "bob"}),
            ("wrong model", {"LARGE_MODEL": "other:1b"}, {}),
            ("wrong note id", {}, {"note": {**self.NOTE, "id": "n2"}}),
            ("changed client id", {}, {"transcription": {
                **self.TRANSCRIPTION, "clientId": "c2"}}),
            ("changed context id", {}, {"transcription": {
                **self.TRANSCRIPTION, "contextId": "p2"}}),
            ("changed client name", {}, {"transcription": {
                **self.TRANSCRIPTION, "clientName": "Other"}}),
            ("changed context name", {}, {"transcription": {
                **self.TRANSCRIPTION, "contextName": "Other"}}),
            ("changed note title", {}, {"note": {
                **self.NOTE, "name": "Other"}}),
            ("changed note text", {}, {"note": {
                **self.NOTE, "text": "Other"}}),
            ("changed references", {}, {"referenced_ids": [{"id": "f1"}]}),
            ("rebuilding", {}, {"rebuilding": True}),
        ]
        for label, lib_changes, call_changes in cases:
            with self.subTest(label):
                lib = self._lift()
                self._remember(lib)
                lib.update(lib_changes)
                call = {
                    "transcription_id": "t1",
                    "user_id": "alice",
                    "transcription": self.TRANSCRIPTION,
                    "note": self.NOTE,
                    "referenced_ids": self.REFS,
                    "rebuilding": False,
                }
                call.update(call_changes)
                got = lib["_history_messages_for_job"](
                    call["transcription_id"], call["user_id"],
                    call["transcription"], call["note"],
                    call["referenced_ids"], call["rebuilding"],
                )
                self.assertEqual(got, [], label)
                self.assertNotIn("t1", lib["_NOTE_HISTORY"], label)

    def test_clear_removes_only_one_transcription(self):
        lib = self._lift()
        self._remember(lib)
        self._remember(lib, transcription_id="t2")
        lib["clear_note_history"]("t1")
        self.assertNotIn("t1", lib["_NOTE_HISTORY"])
        self.assertIn("t2", lib["_NOTE_HISTORY"])
        self.assertEqual(lib["_history_messages_for_job"](
            "t2", "alice", self.TRANSCRIPTION, self.NOTE, self.REFS, False,
        ), self.MESSAGES)


class ContinuousConfigTests(unittest.TestCase):
    """The continuous debounce knob must be documented and reach the container."""

    def test_continuous_debounce_knob_is_documented_and_forwarded(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent.parent
        env_example = (root / ".env.example").read_text(encoding="utf-8")
        compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("MEM_LIVE_CONTINUOUS_DEBOUNCE_MS=1500", env_example)
        self.assertIn(
            "- MEM_LIVE_CONTINUOUS_DEBOUNCE_MS="
            "${MEM_LIVE_CONTINUOUS_DEBOUNCE_MS:-1500}",
            compose,
        )



class NoteTemplateCatalogTests(unittest.TestCase):
    """Built-in note templates: fixed list, model-selected via tool."""

    def test_catalog_has_fixed_v1_templates(self):
        self.assertEqual(
            set(ln.NOTE_TEMPLATES.keys()),
            {"general", "todo_list", "presentation_prep",
             "reading_notes", "doc_draft", "client_prep"},
        )
        for tid, spec in ln.NOTE_TEMPLATES.items():
            self.assertTrue(spec.get("label"), tid)
            self.assertTrue(spec.get("description"), tid)
            self.assertTrue(spec.get("instructions"), tid)

    def test_default_template_is_general(self):
        self.assertEqual(ln.DEFAULT_NOTE_TEMPLATE, "general")

    def test_load_note_template_returns_instructions(self):
        out = ln.load_note_template("todo_list")
        self.assertEqual(out["templateId"], "todo_list")
        self.assertIn("checklist", out["instructions"].lower())
        self.assertIn("merge repeated mentions", out["instructions"].lower())

    def test_load_note_template_rejects_unknown(self):
        with self.assertRaises(Exception):
            ln.load_note_template("nope")

    def test_a_preset_template_is_sent_without_the_tool(self):
        prompt = ln.note_system_prompt("", "", "Use checklist format.")
        self.assertNotIn("load_note_template", prompt)
        self.assertIn("Use checklist format.", prompt)
        self.assertIn("already loaded", prompt.lower())

    def test_the_window_tools_hide_the_template_tool_once_loaded(self):
        import ast
        import test_share_endpoints
        source = test_share_endpoints._read("mem-mcp/src/mem_mcp/api/live_pipeline.py")
        tree = ast.parse(source)
        node = next(n for n in ast.walk(tree)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "_refresh_note")
        body = ast.get_source_segment(source, node)
        self.assertIn('include_template_tool=not template_state["id"]', body)

    def test_tool_definition_lists_fixed_templates(self):
        tool = ln.LOAD_NOTE_TEMPLATE_TOOL
        self.assertEqual(tool["type"], "function")
        fn = tool["function"]
        self.assertEqual(fn["name"], "load_note_template")
        enum = fn["parameters"]["properties"]["templateId"]["enum"]
        self.assertEqual(set(enum), set(ln.NOTE_TEMPLATES.keys()))
        # the model must see which template is which
        desc = fn["description"].lower()
        self.assertIn("todo", desc)
        self.assertIn("presentation", desc)
        self.assertIn("general", desc)

    def test_template_tools_compose_with_live_tools(self):
        tools = ln.note_tools(include_fact_tools=True, include_template_tool=True)
        names = [t["function"]["name"] for t in tools]
        self.assertIn("load_note_template", names)
        self.assertIn("lookup_fact", names)
        tools2 = ln.note_tools(include_fact_tools=False, include_template_tool=True)
        names2 = [t["function"]["name"] for t in tools2]
        self.assertEqual(names2, ["load_note_template"])


class NoteTemplatePromptTests(unittest.TestCase):
    """Template controls structure; safety invariants remain."""

    def test_system_prompt_requires_template_load(self):
        prompt = ln.note_system_prompt("", "")
        self.assertIn("load_note_template", prompt)
        self.assertIn("MUST", prompt.upper())

    def test_build_live_prompt_includes_template_instructions(self):
        prompt = ln.build_live_prompt(
            {"name": "N", "text": ""},
            [seg(0, "hello")],
            [], [],
            template_instructions="Use checklist format. Do not invent facts.",
        )
        self.assertIn("Use checklist format", prompt)
        self.assertIn("NOTE TEMPLATE", prompt.upper())

    def test_build_live_prompt_without_template_still_works(self):
        prompt = ln.build_live_prompt({"name": "N", "text": ""}, [seg(0, "hello")], [], [])
        self.assertIn("EXISTING NOTE", prompt)

    def test_the_template_layer_keeps_the_no_invention_rule(self):
        # The templates are structural only; the safety invariant lives in
        # NOTE_TEMPLATE_INSTRUCTION, which wraps every one of them.
        text = ln.NOTE_TEMPLATE_INSTRUCTION.lower()
        self.assertTrue(
            "do not invent" in text or "never invent" in text,
            text,
        )
if __name__ == "__main__":
    unittest.main()
