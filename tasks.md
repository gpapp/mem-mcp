# Open Tasks

Only open work lives here. Completed tasks move to `task_history.md` (see
`AGENTS.md` → Task Tracking).

---

## Nothing open

The consultant-facing queue written 2026-11-08 against `0d372d1` is fully
shipped — tasks 1 to 11, each named in `task_history.md` with the commit that
delivered it. It covered skill discovery, the read-side skill, date- and
person-bounded search, the commitments register, the meeting-prep brief, the
stakeholder roster, the decision log, the engagement timeline, three orientation
skills, and the deliverables register.

The dashboard UX pass that followed it is shipped too: the client panel's
segmented switcher, the active-scope control and its one-click clear, the
Setup page's skills directory card, the empty-register hints, and the live level
meter. That entry is in `task_history.md` as well.

The diary/fact Markdown editor, the actions-to-source links, and per-client ASR
mishear corrections shipped after that — all three are in `task_history.md`.

The next piece of work should start from a problem rather than from this list.
Add it here with its acceptance criteria before starting, so the criteria are
not written to match the implementation.

---

## Chat with my data (in progress)

Dashboard Chat tab: a read-only agent over six simplified MCP read tools (search
facts/diary, diary listing, fact neighborhood, stakeholder roster, client
timeline), live client/context scope, tiny/small/large model presets, chat-style
UI using the standard tab layout. New code is modular (own Python module, Jinja
partial, JS/CSS assets). Design:
`docs/superpowers/specs/2026-12-21-chat-with-data-design.md`.
Plan: `docs/superpowers/plans/2026-12-21-chat-with-data.md`.

## Monolith refactor (after chat, agreed 2026-12-21)

Split `templates/dashboard.html` (10,195 lines) and `api/gui.py` (5,337 lines)
into modules. Needs its own design before any code: every tab is at risk.
Order agreed with the user: chat feature first, then this.
