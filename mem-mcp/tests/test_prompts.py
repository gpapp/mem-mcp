"""Regression tests for the shipped-prompt loader (core/prompts.py).

Dependency-light on purpose: prompts.py imports only os, so the suite runs
without the DB drivers or the web framework. The loader's newline rule is the
contract every migrated prompt depends on for byte-identical text, so each
case is pinned with a temporary file rather than the real tree.
"""

import os
import shutil
import tempfile
import unittest

import prompts


class PromptLoaderTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        saved = prompts.PROMPTS_DIR
        prompts.PROMPTS_DIR = self.dir
        self.addCleanup(setattr, prompts, "PROMPTS_DIR", saved)

    def _write(self, name, text):
        path = os.path.join(self.dir, *name.split("/")) + ".md"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_a_file_is_read_with_one_trailing_newline_stripped(self):
        self._write("live/note-system", "rules\n")
        self.assertEqual(prompts.load_prompt("live/note-system"), "rules")

    def test_a_prompt_that_ends_with_a_newline_keeps_it(self):
        self._write("live/compact-system", "rules\n\n")
        self.assertEqual(prompts.load_prompt("live/compact-system"), "rules\n")

    def test_leading_newlines_are_kept(self):
        self._write("live/note-template-instruction", "\n\nUse {headings}.")
        self.assertEqual(prompts.load_prompt("live/note-template-instruction"),
                         "\n\nUse {headings}.")

    def test_a_file_without_a_trailing_newline_is_read_whole(self):
        self._write("brief/system", "rules")
        self.assertEqual(prompts.load_prompt("brief/system"), "rules")

    def test_a_missing_prompt_names_the_file_and_path(self):
        with self.assertRaises(RuntimeError) as caught:
            prompts.load_prompt("live/nope")
        self.assertIn("live/nope", str(caught.exception))
        self.assertIn(self.dir, str(caught.exception))
