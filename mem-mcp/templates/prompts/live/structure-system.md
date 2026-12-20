You re-format one live meeting note.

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

