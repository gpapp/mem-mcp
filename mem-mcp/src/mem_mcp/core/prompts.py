"""prompts.py - the shipped prompt files, read through one loader.

Prompt prose lives in templates/prompts/<area>/<name>.md so it can be
edited and diffed without touching Python. They are shipped assets
(Dockerfile `COPY . .`) read once at import, so a missing file fails at
boot, not mid-request.

A prompt that genuinely ends with a newline is stored with a blank line
at end of file (the loader strips exactly one editor newline), which is
why the repo's whitespace check runs with `-blank-at-eof` - see AGENTS.md.
"""

import os

PROMPTS_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "templates", "prompts"))


def load_prompt(name: str) -> str:
    """Read one shipped prompt; `name` is its slash path without the .md.

    Exactly one trailing newline is stripped - the newline an editor adds -
    so a prompt that genuinely ends with a newline is stored with a blank
    line at end of file. Nothing else is transformed.
    """
    path = os.path.join(PROMPTS_DIR, *name.split("/")) + ".md"
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        raise RuntimeError(
            f"prompt file {name!r} is missing at {path}") from exc
    return text[:-1] if text.endswith("\n") else text
