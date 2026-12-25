"""The meeting-prep brief: the pure layout, and the wiring that feeds it.

`briefing.py` is stdlib-only with zero imports, which is the whole reason it is
a separate module from `brief_manager.py` -- the layout rules are the part
worth testing, and this suite can import and *call* them on a box with no
database driver, no fastapi and no httpx.

The manager half is pinned rather than driven: it reaches four managers and a
model, so what matters there is the shape of the calls -- that the fallback is
rendered before the model is asked, that a model failure is caught rather than
raised, and that the brief a reader gets when Ollama is down is still a brief.
"""

import ast
import os
import unittest
from datetime import date, timedelta

import briefing
import source_lookup


def _source(*parts):
    """A source file's text; the dashboard entry resolves to the whole front end."""
    return source_lookup.template_text(os.path.join(*parts))


def _function_body(source, name):
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            segment = ast.get_source_segment(source, node)
            if segment:
                return segment
    raise AssertionError(f"{name} not found")


def _fact(name, category, text="", **extra):
    return {"id": f"f-{name}", "name": name, "category": category,
            "text": text or f"{name} does something.", **extra}


class GroupingTests(unittest.TestCase):
    """Categories render in a fixed order, and one bucket is alphabetical."""

    def test_categories_come_out_in_the_declared_order(self):
        grouped = briefing.group_facts_by_category([
            _fact("Zeta", "Tool"), _fact("Alpha", "People"), _fact("Beta", "Project"),
        ])
        self.assertEqual(list(grouped), ["Project", "People", "Tool"])

    def test_an_unknown_category_sorts_after_the_known_ones(self):
        # A vault that grows a category must not reshuffle every existing
        # section; new material goes at the end.
        grouped = briefing.group_facts_by_category([
            _fact("A", "Zebra"), _fact("B", "Project"),
        ])
        self.assertEqual(list(grouped), ["Project", "Zebra"])

    def test_a_bucket_is_alphabetical_by_name(self):
        grouped = briefing.group_facts_by_category([
            _fact("Charlie", "People"), _fact("Alice", "People"), _fact("Bob", "People"),
        ])
        self.assertEqual([f["name"] for f in grouped["People"]],
                         ["Alice", "Bob", "Charlie"])

    def test_an_empty_vault_is_an_empty_mapping(self):
        self.assertEqual(briefing.group_facts_by_category([]), {})


class SummariseTests(unittest.TestCase):
    def _scope(self, **extra):
        return {"id": "c1", "name": "Deutsche Bank (DB)", "active": True,
                "contexts": [{"id": "x1", "name": "DB AI Adoption"}], **extra}

    def test_the_counts_describe_what_was_gathered(self):
        brief = briefing.summarise(
            self._scope(),
            [],
            [_fact("A", "People"), _fact("B", "Technology")],
            [{"id": "d1", "date": "2026-05-01", "name": "Kickoff"}],
        )
        self.assertEqual(brief["fact_count"], 2)
        self.assertEqual(brief["meeting_count"], 1)
        self.assertEqual(brief["project_count"], 1)

    def test_where_names_the_client_and_its_projects(self):
        brief = briefing.summarise(self._scope(), [], [], [])
        self.assertIn("**Deutsche Bank (DB)**", brief["where"][0])
        self.assertIn("DB AI Adoption", brief["where"][1])

    def test_an_inactive_client_is_labelled(self):
        brief = briefing.summarise(self._scope(active=False), [], [], [])
        self.assertIn("inactive", brief["where"][0])

    def test_no_projects_is_stated_rather_than_omitted(self):
        # Silence would read as "this client has projects and none were
        # relevant"; the brief says which it is.
        brief = briefing.summarise({"name": "SAP SE", "active": True, "contexts": []},
                                   [], [], [])
        self.assertIn("_none recorded_", brief["where"][1])

    def test_an_unnamed_scope_still_renders(self):
        brief = briefing.summarise({}, [], [], [])
        self.assertEqual(brief["name"], "this engagement")


class RenderTests(unittest.TestCase):
    def _brief(self, **extra):
        base = briefing.summarise(
            {"name": "EPAM", "active": True, "contexts": [{"name": "PPC"}]},
            [], [], [])
        base.update(extra)
        return base

    def test_an_empty_section_says_so_instead_of_vanishing(self):
        text = briefing.render(self._brief())
        self.assertIn(briefing.SECTION_MEETINGS, text)
        self.assertIn(briefing.EMPTY, text)

    def test_actions_are_not_rendered(self):
        brief = self._brief()
        text = briefing.render(brief)
        self.assertNotIn("Open commitments", text)
        self.assertNotIn("OVERDUE", text)

    def test_the_gaps_section_is_omitted_when_there_are_no_gaps(self):
        brief = self._brief()
        self.assertNotIn(briefing.SECTION_GAPS,
                         briefing.render(brief, gaps_list=[]))

    def test_the_document_starts_with_the_name(self):
        self.assertTrue(briefing.render(self._brief()).startswith("# Brief — EPAM"))


class GapsTests(unittest.TestCase):
    def test_nothing_recorded_is_said_rather_than_implied(self):
        brief = briefing.summarise({"name": "X", "contexts": []}, [], [], [])
        said = " ".join(briefing.gaps(brief)).lower()
        self.assertIn("no meetings", said)
        self.assertIn("no facts", said)
        self.assertNotIn("commitment", said)

    def test_an_engagement_with_records_has_no_gap_noise(self):
        brief = briefing.summarise(
            {"name": "X", "contexts": [{"name": "P"}]},
            [],
            [_fact("A", "People")], [{"id": "d1", "date": "2026-05-01"}])
        said = " ".join(briefing.gaps(brief))
        self.assertNotIn("No meetings", said)
        self.assertNotIn("No facts", said)


class PolishTests(unittest.TestCase):
    def test_a_real_answer_is_kept(self):
        answer = "# Brief — EPAM\n\n" + ("The steering committee meets on Thursday. " * 4)
        self.assertEqual(briefing.polish(answer, "fallback"), answer.strip() + "\n")

    def test_an_empty_answer_falls_back(self):
        self.assertEqual(briefing.polish("", "fallback"), "fallback")

    def test_a_stub_answer_falls_back(self):
        # The floor is deliberately low -- it catches "OK" and "Here is the
        # brief:", not a terse brief.
        self.assertEqual(briefing.polish("Here is the brief:", "fallback"), "fallback")

    def test_the_result_always_ends_with_one_newline(self):
        out = briefing.polish("# Brief — EPAM\n\n" + ("Sentence. " * 12), "fallback")
        self.assertTrue(out.endswith("\n"))
        self.assertFalse(out.endswith("\n\n"))


class PromptTests(unittest.TestCase):
    def _brief(self):
        return briefing.summarise(
            {"name": "EPAM", "active": True, "contexts": [{"name": "PPC"}]},
            [],
            [_fact("Thomas Kraikauer", "People")],
            [{"id": "d1", "date": "2026-05-01", "name": "Kickoff"}])

    def test_every_section_heading_reaches_the_model(self):
        prompt = briefing.build_prompt(self._brief())
        for heading in (briefing.SECTION_WHERE,
                        briefing.SECTION_MEETINGS, briefing.SECTION_KNOWLEDGE,
                        briefing.SECTION_GAPS):
            self.assertIn(heading, prompt)
        self.assertNotIn("Open commitments", prompt)

    def test_the_material_is_the_rendered_brief(self):
        brief = self._brief()
        prompt = briefing.build_prompt(brief)
        self.assertIn("MATERIAL", prompt)
        self.assertIn("Thomas Kraikauer", prompt)

    def test_the_system_prompt_forbids_invention(self):
        # A prompt is text, and nothing else notices when a sentence carrying a
        # rule is softened. This is the sentence the whole brief rests on.
        self.assertIn("invented detail", briefing.SYSTEM_PROMPT)

    def test_brief_tools_are_the_scope_bound_lookups(self):
        names = [t["function"]["name"] for t in briefing.brief_tools()]
        self.assertEqual(names, ["search_facts", "get_fact", "search_diary",
                                 "get_diary_entry", "stakeholder_roster"])

    def test_brief_tool_schemas_declare_their_arguments(self):
        tools = {t["function"]["name"]: t["function"] for t in briefing.brief_tools()}
        self.assertEqual(tools["search_facts"]["parameters"]["required"], ["query"])
        self.assertEqual(tools["get_fact"]["parameters"]["required"], ["id"])
        self.assertEqual(tools["search_diary"]["parameters"]["required"], ["query"])
        self.assertEqual(tools["get_diary_entry"]["parameters"]["required"], ["id"])
        for name in ("search_facts", "search_diary"):
            props = tools[name]["parameters"]["properties"]
            self.assertEqual(sorted(props), ["after", "before", "query"])

    def test_the_prompt_names_the_material_window(self):
        text = briefing.build_prompt({"name": "Acme", "where": ["x"], "meetings": [], "facts": {}},
                                     window_start="2026-10-21")
        self.assertIn("2026-10-21", text)
        self.assertIn("lookup", text.lower())

    def test_the_system_prompt_allows_tool_results(self):
        self.assertIn("results of your lookup tools", briefing.SYSTEM_PROMPT)
        self.assertNotIn("Use ONLY the material supplied.", briefing.SYSTEM_PROMPT)


class ManagerSourceTests(unittest.TestCase):
    """The wiring, which no behavioural test here can reach."""

    def setUp(self):
        self.manager = _source("src/mem_mcp/domain/brief_manager.py")

    def test_the_fallback_is_rendered_before_the_model_is_asked(self):
        body = _function_body(self.manager, "db_build_brief")
        self.assertLess(body.index("briefing.render("), body.index("LLMCall("),
                        msg="the plain brief is the thing served when the model "
                            "fails, so it has to exist before the call")
        self.assertNotIn("get_llm_response(", body,
                         msg="the brief call must not reach around the harness")

    def test_a_model_failure_is_caught_not_raised(self):
        body = _function_body(self.manager, "db_build_brief")
        call = body.index("LLMCall(")
        # The try/except must bracket the call; a 503 on the way into a meeting
        # is worse than an unpolished brief.
        self.assertLess(body.index("try:"), call)
        self.assertGreater(body.index("except Exception"), call)

    def test_the_harness_call_forwards_the_brief_settings(self):
        body = _function_body(self.manager, "db_build_brief")
        start = body.index("LLMCall(")
        # Slice exactly to the call: a pin satisfied by later code in the
        # function would not prove the call itself carries the setting.
        call = body[start:body.index(").run()", start) + len(").run()")]
        self.assertIn("system=briefing.SYSTEM_PROMPT", call,
                      msg="the brief's own prompt rules must survive the move")
        self.assertIn("model=BRIEF_MODEL", call,
                      msg="the brief runs on the large tier")
        self.assertIn("base_url=LARGE_LLM_URL", call,
                      msg="the brief must resolve the large endpoint")
        self.assertIn("timeout=BRIEF_TIMEOUT", call,
                      msg="the brief's short bound must survive the move; the "
                          "transport default is a background pass's budget")
        self.assertIn("num_predict=BRIEF_MAX_TOKENS", call,
                      msg="the brief's answer is capped: a runaway decode must "
                          "not eat the whole timeout")

    def test_the_brief_timeout_defaults_to_the_background_budget(self):
        self.assertIn('MEM_BRIEF_TIMEOUT") or "300.0"', self.manager,
                      msg="a 120 s default times out a large-model brief; the "
                          "transport's 300 s background budget is the floor")

    def test_the_brief_is_cached_on_the_vault_fingerprint(self):
        body = _function_body(self.manager, "db_build_brief")
        self.assertIn("vault_fingerprint", self.manager)
        self.assertIn("_CACHE.get(key)", body)

    def test_the_brief_reads_only(self):
        # A brief that writes would put a maintenance lock in front of somebody
        # opening a meeting.
        for writer in ("db_save_diary(", "db_create_action_item(", "db_update_",
                       "db_add_memory("):
            self.assertNotIn(writer, self.manager,
                             msg=f"{writer} has no place in a read path")

    def test_the_model_call_offers_the_tools_and_a_round_cap(self):
        call = self.manager[self.manager.index("LLMCall("):]
        self.assertIn("tools=briefing.brief_tools()", call)
        self.assertIn("run_tool=run_tool", call)
        self.assertIn("max_rounds=BRIEF_TOOL_ROUNDS", call)

    def test_the_tool_rounds_and_result_cap_are_named_constants(self):
        self.assertIn('MEM_BRIEF_TOOL_ROUNDS") or "4"', self.manager)
        self.assertIn("BRIEF_TOOL_RESULT_CHARS = 4000", self.manager)
        helper = _function_body(self.manager, "_truncate_tool_result")
        self.assertIn("BRIEF_TOOL_RESULT_CHARS", helper)
        self.assertIn("truncated", helper)

    def test_the_runner_filters_search_results_to_the_scope(self):
        body = _function_body(self.manager, "_brief_tool_runner")
        for token in ("allowed_fact_ids", "allowed_diary_ids", "not in",
                      "unknown tool"):
            self.assertIn(token, body)
        self.assertIn("db_search_memories", body)
        self.assertIn("db_search_diary", body)
        self.assertIn("db_list_action_items", body)
        self.assertIn("db_stakeholder_roster", body)

    def test_the_runner_returns_errors_as_strings_not_raises(self):
        body = _function_body(self.manager, "_brief_tool_runner")
        self.assertIn("except Exception", body)
        self.assertIn("guard(", body)  # every tool call goes through the gate
        # get_fact / get_diary_entry reject out-of-scope ids before reading
        self.assertIn("db_get_fact_by_id", body)
        self.assertIn("d.content AS content", self.manager)

    def test_phases_are_announced_in_order(self):
        body = _function_body(self.manager, "db_build_brief")
        for phase in ('"gathering"', '"writing"', '"done"'):
            self.assertIn(phase, body)
        self.assertIn("on_phase(", body)

    def test_the_model_call_goes_through_the_injected_gate(self):
        body = _function_body(self.manager, "db_build_brief")
        self.assertIn("gate_hook", body)
        self.assertIn("await guard(", body)

    def test_the_scope_sets_come_from_the_full_scope_read(self):
        # The window only shapes the prompt material; the tool runner may reach
        # any older record the user can read, so its allowed sets are built
        # from the full scope read before the window trims it.
        body = _function_body(self.manager, "db_build_brief")
        self.assertIn("allowed_fact_ids", body)
        self.assertIn("allowed_diary_ids", body)
        self.assertLess(body.index("allowed_fact_ids"), body.index("_window_entries("))

    def test_cached_brief_reads_the_cache_without_asking_the_model(self):
        body = _function_body(self.manager, "cached_brief")
        self.assertIn("_fingerprint()", body)
        self.assertIn("_CACHE.get(", body)
        self.assertIn('"cached": True', body)
        self.assertNotIn("LLMCall(", body)
        self.assertNotIn("db_build_brief(", body)

    def test_cached_brief_resolves_the_same_scope_as_the_builder(self):
        body = _function_body(self.manager, "cached_brief")
        self.assertIn("_find_client(", body)
        self.assertIn("_find_context(", body)
        self.assertIn("raise ValueError", body)

    def test_the_job_registry_lives_in_the_api_layer(self):
        # brief_manager is pure: it may not own tasks, locks or the registry.
        self.assertNotIn("_BRIEF_JOBS", self.manager)


class MaterialWindowTests(unittest.TestCase):
    """The brief's material is a window, plus what hangs off it.

    ``brief_manager`` cannot be imported here (it pulls ``common``, which pulls
    ``httpx``), so the helpers are pinned in its source and the pure date
    arithmetic is lifted out of that same source and executed -- a pin proves
    the code names ``timedelta``, not that the boundary lands on the right
    side of the window.
    """

    PATH = "src/mem_mcp/domain/brief_manager.py"

    def setUp(self):
        self.manager = _source(self.PATH)

    def _helpers(self):
        tree = ast.parse(self.manager)
        namespace = {"date": date, "timedelta": timedelta,
                     "BRIEF_WINDOW_DAYS": 60, "BRIEF_MEETING_LIMIT": 8}
        for name in ("_entry_date", "_trim_entries", "_window_entries"):
            node = next((n for n in tree.body
                         if isinstance(n, ast.FunctionDef) and n.name == name), None)
            self.assertIsNotNone(node, msg=f"{name} not found in brief_manager")
            exec(compile(ast.get_source_segment(self.manager, node), self.PATH, "exec"),
                 namespace)
        return namespace

    def test_the_window_knobs_have_their_defaults(self):
        self.assertIn('MEM_BRIEF_WINDOW_DAYS") or "60"', self.manager)
        self.assertIn('MEM_BRIEF_FACTS") or "40"', self.manager)

    def test_entries_older_than_the_window_are_dropped(self):
        body = _function_body(self.manager, "_window_entries")
        self.assertIn("timedelta(days=BRIEF_WINDOW_DAYS)", body)
        self.assertIn("_entry_date", body)
        self.assertIn("_trim_entries", body)

    def test_the_window_helper_keeps_only_recent_entries(self):
        helpers = self._helpers()
        shown, start = helpers["_window_entries"](
            [{"id": "new", "date": "2026-12-01", "name": "Kickoff"},
             {"id": "old", "date": "2026-01-01", "name": "Last year"},
             {"id": "undated", "name": "No date at all"}],
            "2026-12-20")
        self.assertEqual([e["id"] for e in shown], ["new"])
        self.assertEqual(start, "2026-10-21")

    def test_the_first_day_of_the_window_is_inside_it(self):
        helpers = self._helpers()
        _, start = helpers["_window_entries"]([], "2026-12-20")
        just_outside = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
        shown, _ = helpers["_window_entries"](
            [{"id": "edge", "date": start},
             {"id": "outside", "date": just_outside}],
            "2026-12-20")
        self.assertEqual([e["id"] for e in shown], ["edge"])

    def test_the_meeting_cap_applies_to_the_kept_entries(self):
        helpers = self._helpers()
        rows = [{"id": f"d{i}", "date": "2026-12-01"} for i in range(12)]
        shown, _ = helpers["_window_entries"](rows, "2026-12-20")
        self.assertEqual(len(shown), 8)

    def test_an_entry_without_a_date_falls_back_to_its_timestamp(self):
        helpers = self._helpers()
        entry_date = helpers["_entry_date"]
        self.assertEqual(entry_date({"timestamp": "2026-12-01T09:30:00Z"}), "2026-12-01")
        self.assertEqual(entry_date({"date": "2026-11-02", "timestamp": "2026-12-01"}),
                         "2026-11-02")
        self.assertEqual(entry_date({}), "")

    def test_attached_facts_follow_the_mentions_edge(self):
        body = _function_body(self.manager, "_attached_facts")
        self.assertIn("[:MENTIONS]", body)
        self.assertIn("d.id IN $ids", body)
        self.assertIn("ORDER BY f.timestamp DESC", body)
        self.assertIn("BRIEF_FACTS", _function_body(self.manager, "db_build_brief"))

    def _attached_facts_run_call(self):
        tree = ast.parse(self.manager)
        node = next(n for n in tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "_attached_facts")
        for sub in ast.walk(node):
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "run"):
                return sub
        raise AssertionError("_attached_facts does not call session.run")

    def test_the_attached_facts_query_confines_both_sides(self):
        # The shown entries came from the caller's scope read, which already
        # resolved sharing -- but the facts they mention did not: a shared
        # diary entry's MENTIONS edges point at the owner's facts, and a grant
        # never widens to the owner's other records. So the diary side is the
        # shown ids and the fact side is the caller-visible fact ids. Pinned as
        # the exact WHERE clause, not a substring: a query that filtered only
        # the diary side would still pass a "does it mention d.id" check.
        call = self._attached_facts_run_call()
        query = call.args[0]
        self.assertIsInstance(query, ast.Constant,
                              msg="the Cypher must stay a literal this pin can read")
        where = [line.strip() for line in query.value.splitlines()
                 if line.strip().startswith("WHERE")]
        self.assertEqual(
            where, ["WHERE d.id IN $ids AND f.id IN $fact_ids"],
            msg="the diary side is the shown entry ids; the fact side is the "
                "caller-visible fact ids, because a grant does not widen to the "
                "owner's other records")
        ids = next(kw.value for kw in call.keywords if kw.arg == "ids")
        self.assertIsInstance(ids, ast.Call)
        self.assertEqual(getattr(ids.func, "id", None), "list")
        self.assertEqual(getattr(ids.args[0], "id", None), "entry_ids",
                         msg="$ids must be bound to the shown entry ids")
        fact_ids = next(kw.value for kw in call.keywords if kw.arg == "fact_ids")
        self.assertIsInstance(fact_ids, ast.Call)
        self.assertEqual(getattr(fact_ids.func, "id", None), "list")
        self.assertEqual(getattr(fact_ids.args[0], "id", None), "fact_ids",
                         msg="$fact_ids must be bound to the caller-visible fact ids")

    def test_the_attached_facts_are_confined_to_the_allowed_fact_ids(self):
        # The call site, not only the helper: a query that pins $fact_ids is
        # useless if db_build_brief never passes the full scope read's facts.
        tree = ast.parse(self.manager)
        node = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "db_build_brief")
        call = next(sub for sub in ast.walk(node)
                    if isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id == "_attached_facts")
        kwargs = {kw.arg: kw.value for kw in call.keywords}
        self.assertEqual(
            getattr(kwargs.get("fact_ids"), "id", None), "allowed_fact_ids",
            msg="the fact side is the full scope read's caller-visible facts")

    def test_build_brief_uses_the_windowed_material_not_all_rows(self):
        body = _function_body(self.manager, "db_build_brief")
        self.assertIn("_window_entries(", body)
        self.assertIn("_attached_facts(", body)
        self.assertNotIn('items.get("facts") or []', body)

    def test_force_skips_the_cache_read(self):
        body = _function_body(self.manager, "db_build_brief")
        self.assertIn("if not force:", body)
        self.assertLess(body.index("if not force:"), body.index("_CACHE.get(key)"),
                        msg="the cache read must sit inside the force guard")

    def test_build_brief_signature_takes_force_and_callbacks(self):
        tree = ast.parse(self.manager)
        node = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "db_build_brief")
        names = [a.arg for a in node.args.args]
        self.assertEqual(names, ["client_id", "user_id", "context_id", "use_llm",
                                 "force", "on_phase", "gate_hook"])
        defaults = dict(zip(names[-len(node.args.defaults):], node.args.defaults))
        self.assertIs(defaults["force"].value, False)
        self.assertIsNone(defaults["on_phase"].value)
        self.assertIsNone(defaults["gate_hook"].value)


class RouteWiringTests(unittest.TestCase):
    def test_both_brief_routes_exist(self):
        source = _source("src/mem_mcp/api/routes_clients.py")
        self.assertIn('@router.get("/api/clients/{client_id}/brief"', source)
        self.assertIn('@router.get("/api/contexts/{context_id}/brief"', source)

    def test_the_brief_routes_accept_post_and_get(self):
        gui = _source("src/mem_mcp/api/routes_clients.py")
        for decorator in ('@router.post("/api/clients/{client_id}/brief"',
                          '@router.post("/api/contexts/{context_id}/brief"',
                          '@router.get("/api/clients/{client_id}/brief"',
                          '@router.get("/api/contexts/{context_id}/brief"'):
            self.assertIn(decorator, gui)

    def test_the_get_routes_read_brief_state_without_starting_work(self):
        gui = _source("src/mem_mcp/api/routes_clients.py")
        for name in ("api_client_brief", "api_context_brief"):
            body = _function_body(gui, name)
            self.assertIn("brief_resync", body)
            self.assertNotIn("db_build_brief", body,
                             msg="GET is the state read; the POST starts work")

    def test_the_post_routes_start_or_join_the_job(self):
        gui = _source("src/mem_mcp/api/routes_clients.py")
        for name in ("api_client_brief_start", "api_context_brief_start"):
            body = _function_body(gui, name)
            self.assertIn("start_brief_job", body)
            self.assertNotIn("db_build_brief", body)

    def test_the_mcp_tool_was_retired_from_the_surface(self):
        # client_brief was removed from MCP (zero-use context diet); GUI/API remains.
        source = _source("src/mem_mcp/api/mcp_tools.py")
        self.assertNotIn('monitor_mcp_tool("client_brief"', source)
        self.assertNotIn("async def client_brief(", source)

    def test_the_skill_is_shipped(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "skills", "meeting-prep.md")
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
        self.assertTrue(text.startswith("---"))
        self.assertIn("name: meeting-prep", text)
        self.assertIn("/api/clients/{id}/brief", text,
                      msg="skill should point to the brief surface")

    def test_the_panel_offers_the_brief(self):
        # A feature reachable only by hand-written HTTP is a feature the
        # consultant who asked for it will never open.
        import test_auth_guard

        source = _source("templates", "dashboard.html")
        self.assertIn("async function showScopeBrief(", source)
        # The dashboard is JavaScript, so it is lifted with the JS extractor
        # rather than the AST one -- `ast.parse` on HTML raises on the first
        # typographic dash in the markup.
        panel = test_auth_guard._js_function_source("templates/dashboard.html",
                                                    "toggleScopeItems")
        self.assertIn("showScopeBrief(", panel,
                      msg="the button has to be on the panel, not only in a menu")
        self.assertIn("briefHtml +", panel,
                      msg="the brief is offered even when the panel has no items")
        for marker in ('class="scope-brief-block"', 'class="scope-tabs-panes"',
                       'class="scope-brief-status"',
                       'class="scope-brief-body markdown-body"'):
            with self.subTest(marker=marker):
                self.assertIn(marker, panel,
                              msg="the brief and tab panes must be sized by "
                                  "CSS classes, not inline styles")

    def test_a_rendered_brief_marks_and_clears_the_split(self):
        import test_auth_guard

        render = test_auth_guard._js_function_source("templates/dashboard.html",
                                                    "renderBriefResult")
        self.assertIn("classList.add('has-brief')", render)
        close = test_auth_guard._js_function_source("templates/dashboard.html",
                                                    "_closeScopeBrief")
        self.assertIn("classList.remove('has-brief')", close)
        show = test_auth_guard._js_function_source("templates/dashboard.html",
                                                   "showScopeBrief")
        self.assertIn("classList.remove('has-brief')", show)
        toggle = test_auth_guard._js_function_source("templates/dashboard.html",
                                                    "toggleScopeItems")
        self.assertIn("classList.remove('has-brief')", toggle)

    def test_the_brief_modal_shows_a_live_status_line(self):
        dashboard = _source("templates", "dashboard.html")
        self.assertIn('id="scope-brief-status"', dashboard)
        self.assertIn("onBriefJobEvent", dashboard)
        self.assertIn("'brief_job'", dashboard)

    def test_the_brief_modal_posts_and_reads_the_phase_labels(self):
        # The job answers a POST with 202 and a jobId, but a fresh cache answers
        # 200 with the markdown: the modal has to tell the two apart by payload,
        # not by status, because api.post parses any 2xx the same way.
        import test_auth_guard

        dashboard = _source("templates", "dashboard.html")
        body = test_auth_guard._js_function_source("templates/dashboard.html",
                                                   "showScopeBrief")
        self.assertIn("api.post(url", body)
        for text in ("Processing events and facts\u2026", "Writing the brief\u2026",
                     "Waiting for the recording to finish\u2026", "Performing lookups\u2026",
                     "Continuing\u2026"):
            self.assertIn(text, dashboard)

    def test_the_brief_modal_resyncs_on_sse_reconnect(self):
        # A reconnect can miss the terminal brief_job event; the open modal
        # re-reads the scope state instead of waiting forever on a dead job.
        dashboard = _source("templates", "dashboard.html")
        self.assertIn("resyncBrief", dashboard)

    def test_the_banner_labels_the_phase(self):
        # The job payload always carried `phase`; the banner showed only the
        # window count, so a template-selection or compaction pass looked
        # like a stalled update.
        import test_auth_guard

        dashboard = _source("templates", "dashboard.html")
        body = test_auth_guard._js_function_source("templates/dashboard.html",
                                                   "livePhaseLabel")
        self.assertIn("LIVE_PHASE_LABELS[phase]", body)
        for label in ("'Queued'", "'Updating the note'", "'Compacting'",
                      "'Formatting'", "'Saving'", "'Done'", "'Paused'",
                      "'Failed'"):
            self.assertIn(label, dashboard)

    def test_the_banner_shows_the_latest_tool_call(self):
        # A tool round is the slowest, least legible part of a window; the
        # banner names the call so a long lookup reads as work, not a hang.
        import test_auth_guard

        body = test_auth_guard._js_function_source("templates/dashboard.html",
                                                   "renderLiveJob")
        # The function aliases `const job = liveJob` at its top, so the pin
        # reads the alias; the behaviour is the same field read.
        self.assertIn("job.tool", body)
        self.assertIn("🔧", body)
        self.assertIn("job.toolCalls", body)

    def test_the_sse_handler_keeps_the_whole_job_payload(self):
        # `tool`/`toolCalls` reach the banner because the handler stores the
        # payload whole; a handler that copied selected fields would drop them.
        import test_auth_guard

        body = test_auth_guard._js_function_source("templates/dashboard.html",
                                                   "onLiveJobEvent")
        self.assertIn("liveJob = data", body)


if __name__ == "__main__":
    unittest.main()
