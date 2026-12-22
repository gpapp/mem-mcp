"""Token contract for the dashboard stylesheet (templates/dashboard.css).

The dashboard has two themes: ``:root`` holds the light values and
``[data-theme="dark"]`` the dark ones. There is no browser in this
environment, so what is pinned here is what a review cannot see by eye:

  * the two blocks define exactly the same token set -- a token added to
    one block only silently renders as the other theme's value;
  * every color in a component rule comes from a token -- a raw literal is
    the classic dark-mode regression (light ink on a light surface);
  * each block declares its ``color-scheme`` so native controls and
    scrollbars follow the theme;
  * the vocabulary the later redesign tasks consume actually exists.

The stylesheet is read through ``source_lookup`` so the assertions follow
the file if it ever moves, like the other dashboard-reading suites.
"""
import re
import unittest

import source_lookup

CSS = source_lookup.read("templates/dashboard.css")

# The token vocabulary every later redesign task builds on (the plan's
# Task 1 interface list). Checked per block, so a name present only in one
# theme is caught twice: here and by the equality test below.
REQUIRED_TOKENS = (
    # semantic colors
    "--bg", "--surface", "--surface-2", "--border", "--border-strong",
    "--text", "--muted", "--primary", "--primary-soft", "--on-primary",
    "--accent", "--accent-soft", "--danger", "--danger-soft", "--success",
    "--warning", "--focus-ring",
    # shape and motion
    "--radius-sm", "--radius-md", "--radius-lg",
    "--shadow-1", "--shadow-2", "--ease", "--dur",
)


def _block(css, selector):
    """The text inside one top-level ``selector { ... }`` block."""
    start = css.find(selector)
    if start < 0:
        raise AssertionError(f"no {selector} block in dashboard.css")
    start = css.index("{", start) + 1
    depth = 1
    i = start
    while depth:
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
        i += 1
    return css[start:i - 1]


def _without_token_blocks(css):
    """The stylesheet with the two token blocks removed.

    Neither block nests braces, so a non-greedy body match is exact. What
    is left is every component rule, where a raw color is a bug.
    """
    return re.sub(r'(:root|\[data-theme="dark"\])\s*\{[^}]*\}', "", css)


class TokenTest(unittest.TestCase):
    def test_both_themes_define_the_same_tokens(self):
        light = set(re.findall(r"(--[a-z0-9-]+)\s*:", _block(CSS, ":root")))
        dark = set(re.findall(r"(--[a-z0-9-]+)\s*:", _block(CSS, '[data-theme="dark"]')))
        self.assertEqual(light, dark)
        self.assertTrue(light, "the token blocks define no tokens at all")

    def test_no_raw_color_outside_the_token_blocks(self):
        # Hex AND rgba/rgb: the sheet's shadows, overlays and tints are rgba
        # literals, and one left behind is exactly the dark-mode bug.
        self.assertEqual(
            re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\(",
                       _without_token_blocks(CSS)),
            [],
        )

    def test_color_scheme_declared(self):
        self.assertIn("color-scheme: light", _block(CSS, ":root"))
        self.assertIn("color-scheme: dark", _block(CSS, '[data-theme="dark"]'))

    def test_the_vocabulary_later_tasks_consume_is_present(self):
        for selector in (":root", '[data-theme="dark"]'):
            block = _block(CSS, selector)
            for token in REQUIRED_TOKENS:
                with self.subTest(theme=selector, token=token):
                    self.assertRegex(
                        block, re.escape(token) + r"\s*:",
                        f"{token} is missing from {selector}; later tasks "
                        f"consume the vocabulary by these exact names",
                    )


if __name__ == "__main__":
    unittest.main()
