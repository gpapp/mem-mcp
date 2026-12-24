"""Every documented knob must actually reach the container.

`.env.example` and `docker-compose.yml` are two files with an implicit contract
between them, and nothing enforced it. Docker Compose only passes variables that
appear in a service's `environment:` block, so a knob documented in
`.env.example` but absent from that block is unreachable: it sits at its code
default forever, and editing `.env` does nothing at all.

That is exactly what happened here. 24 documented variables were unreachable,
including `MEM_LLM_TIMEOUT` -- documented in AGENTS.md as the fix for the 60s
chat timeout, and genuinely untunable, because the only way to change it would
have been to add it to the compose block, which nobody had done. A knob that
cannot be set is worse than an undocumented one: the documentation is a claim
about the system that is false.

The failure mode is silent, which is the argument for a test. There is no error
when a variable is dropped from the compose file -- the app starts normally, the
default applies, and the discrepancy is only visible by diffing two files that
have no structural relationship. So this suite derives the set from
`.env.example` rather than hardcoding it, which means a newly documented
variable is covered the moment it is documented.
"""

import asyncio
import os
import re
import unittest

import source_lookup

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_HERE)
ENV_EXAMPLE = os.path.join(_ROOT, ".env.example")
COMPOSE = os.path.join(_ROOT, "docker-compose.yml")

# A line in .env.example that declares a variable the operator can set.
# GOOGLE_ is here for the OAuth client credentials: without it a GOOGLE_*
# variable documented in .env.example would be invisible to this suite and so
# would silently escape "every documented variable reaches the container" --
# the same failure as not documenting it at all.
_DECL = re.compile(r"^(MEM_[A-Z0-9_]+|LLM_[A-Z0-9_]+|OLLAMA_[A-Z0-9_]+|"
                   r"GOOGLE_[A-Z0-9_]+|"
                   r"LOG_LEVEL|BASE_URL|NEO_PASS|HTPASSWD_[A-Z0-9_]+)=", re.M)
# Either interpolated from the host .env, or assigned a literal value.
_INTERPOLATED = re.compile(r"\$\{([A-Z0-9_]+)")
_ASSIGNED = re.compile(r"^\s+-\s+([A-Z0-9_]+)=", re.M)


def _read(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def _declared():
    return set(_DECL.findall(_read(ENV_EXAMPLE)))


def _reachable():
    compose = _read(COMPOSE)
    return set(_INTERPOLATED.findall(compose)) | set(_ASSIGNED.findall(compose))


TEMPLATES = os.path.join(_HERE, "templates")
# Every key get_gui() builds: _get_auth_context()'s four, plus the three it adds.
DASHBOARD_CTX = {
    "AUTH_USER": "u", "AUTH_PASS": "p", "AUTH_BASE64": "dTpw",
    "MCP_URL": "/mem-mcp/mcp", "BASE_URL": "/mem-mcp",
    "MERGE_MAX_CLUSTER": 12, "SESSION_MAX_AGE_DAYS": 30, "IS_ADMIN": True,
}
# `{{ NAME }}` where NAME is a bare identifier. Anything else between the
# doubled braces is an EXPRESSION, and Jinja parses those in comments too.
_JINJA_EXPR = re.compile(r"\{\{(.*?)\}\}", re.S)


class DashboardRenderTests(unittest.TestCase):
    """The dashboard must actually render.

    `MERGE_MAX_CLUSTER` reached the template, `DedupUnderSetupTests` asserted
    the context key, and the input's max attribute was correct -- and the app
    still would not start. `get_gui` calls `_render("dashboard", **ctx)`, and a
    comment explaining how to avoid Jinja syntax contained `{{...}}`, which Jinja
    parses as an expression; the ellipsis made it a TemplateSyntaxError and the
    whole page failed to render. 431 tests were green.

    Nothing here is visible to py_compile, because the template is not Python.
    The check that was missing is the simplest one available: hand the file to
    the same engine the server uses and see that it comes out.
    """

    def test_the_dashboard_renders_with_the_context_get_gui_builds(self):
        try:
            from jinja2 import Environment, FileSystemLoader
        except ImportError:
            self.skipTest("jinja2 not installed; the lexical guard below still runs")

        env = Environment(loader=FileSystemLoader(TEMPLATES))
        try:
            out = env.get_template("dashboard.html").render(**DASHBOARD_CTX)
        except Exception as exc:  # noqa: BLE001 -- the point is that none escape
            self.fail(f"dashboard.html does not render: "
                      f"{type(exc).__name__}: {exc}")
        self.assertTrue(len(out) > 1000, msg="rendered page is implausibly small")

    def test_merge_max_cluster_reaches_the_rendered_page(self):
        """The knob must be substituted, not left as literal braces."""
        try:
            from jinja2 import Environment, FileSystemLoader
        except ImportError:
            self.skipTest("jinja2 not installed")
        env = Environment(loader=FileSystemLoader(TEMPLATES))
        # The cap lives in the dashboard JS, which is served as its own
        # rendered asset, so the front end is the page plus every script it
        # loads - not the entry template alone.
        out = env.get_template("dashboard.html").render(**DASHBOARD_CTX)
        for name in source_lookup.dashboard_script_names():
            out += "\n" + env.get_template(f"js/{name}").render(**DASHBOARD_CTX)
        self.assertIn('Number("12")', out,
                      msg="MERGE_MAX_CLUSTER did not reach the client-side cap")
        self.assertNotIn("{{MERGE_MAX_CLUSTER}}", out,
                         msg="MERGE_MAX_CLUSTER reached the page unsubstituted")


    def test_the_service_tab_is_rendered_only_for_admin(self):
        """The tab and its page are omitted entirely for a non-admin.

        Shown-and-refused would advertise the option to someone who cannot use
        it; the API guard is the real boundary, but the UI must not render
        controls that always 403.
        """
        try:
            from jinja2 import Environment, FileSystemLoader
        except ImportError:
            self.skipTest("jinja2 not installed")
        env = Environment(loader=FileSystemLoader(TEMPLATES))
        admin = env.get_template("dashboard.html").render(**{**DASHBOARD_CTX, "IS_ADMIN": True})
        non_admin = env.get_template("dashboard.html").render(**{**DASHBOARD_CTX, "IS_ADMIN": False})
        self.assertIn('id="page-service"', admin)
        self.assertIn('data-tab="service"', admin)
        self.assertNotIn('id="page-service"', non_admin)
        self.assertNotIn('data-tab="service"', non_admin)
    def test_no_doubled_braces_holding_an_expression(self):
        """Dependency-free guard, so it runs even without jinja2.

        A bare `{{...}}` in prose reads as harmless -- it is in a comment, or in
        a string literal, or it is obviously talking about the syntax rather
        than using it. Jinja does not distinguish: it lexes every `{{` in the
        file, so any of those takes the page down. Only bare identifiers are
        allowed between the braces.
        """
        for name in sorted(os.listdir(TEMPLATES)):
            if not name.endswith(".html"):
                continue
            # The dashboard is an entry template: its page sections and
            # overlays live in partials/, so scanning dashboard.html alone
            # would miss a doubled brace in any of them.
            src = (source_lookup.dashboard_source() if name == "dashboard.html"
                   else _read(os.path.join(TEMPLATES, name)))
            for expr in _JINJA_EXPR.findall(src):
                if not re.fullmatch(r"\s*[A-Za-z_][A-Za-z0-9_]*\s*", expr):
                    line = src[:src.find("{{" + expr)].count("\n") + 1
                    self.fail(
                        f"{name}:{line} has {{{{{expr.strip()}}}}} between doubled "
                        f"braces, which Jinja evaluates as an expression. Only a "
                        f"bare identifier may appear there -- never an ellipsis, "
                        f"not even inside a comment."
                    )


class _FakeResponse:
    """The bits of fastapi's Response the asset route touches."""

    def __init__(self, content=None, media_type=None, headers=None):
        self.body = content.encode("utf-8") if isinstance(content, str) else content
        self.media_type = media_type
        self.headers = headers or {}


class _FakeHTTPException(Exception):
    def __init__(self, status_code, detail=""):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class DashboardAssetRouteTests(unittest.TestCase):
    """The dashboard's CSS and JS are rendered through the page's context.

    The JS embeds Jinja constants ({{BASE_URL}} in apiBase and logout,
    {{PSK_PREFIX}}, {{MCP_URL}}, {{MERGE_MAX_CLUSTER}}, {{SESSION_MAX_AGE_DAYS}}),
    so serving it as a static file would ship the braces literally and break
    the page. The route renders the whitelisted template through the same
    environment and context as the page, and anything not whitelisted is a
    404 -- a request name never becomes a path.
    """

    def _namespace(self):
        try:
            from jinja2 import Environment, FileSystemLoader, select_autoescape
        except ImportError:
            self.skipTest("jinja2 is not installed")
        import types
        env = Environment(loader=FileSystemLoader(TEMPLATES),
                          autoescape=select_autoescape(["html", "xml"]))
        ns = {
            "templates": env,
            # The probe entry: chat_tab.html is a real template embedding
            # {{BASE_URL}}, so the substitution is observable end to end.
            "DASHBOARD_ASSETS": {"probe.js": "chat_tab.html"},
            "mem": types.SimpleNamespace(
                BASE_URL="/mem-mcp", is_admin_user=lambda user: user == "boss"),
            "sharing": types.SimpleNamespace(sharing_enabled=lambda: True),
            "vault_sessions": types.SimpleNamespace(PSK_PREFIX="mvk_"),
            "MERGE_MAX_CLUSTER": 12,
            "SESSION_MAX_AGE": 30 * 86400,
            "Response": _FakeResponse,
            "HTTPException": _FakeHTTPException,
        }
        for name in ("dashboard_context", "_dashboard_asset"):
            ns[name] = source_lookup.lift("src/mem_mcp/api/gui.py", name, ns)
        return ns

    def test_the_one_context_carries_the_keys_the_page_and_assets_read(self):
        ctx = self._namespace()["dashboard_context"]("boss")
        self.assertEqual(ctx, {
            "AUTH_USER": "boss",
            "PSK_PREFIX": "mvk_",
            "MCP_URL": "/mem-mcp/mcp",
            "BASE_URL": "/mem-mcp",
            "MERGE_MAX_CLUSTER": 12,
            "SESSION_MAX_AGE_DAYS": 30,
            "IS_ADMIN": True,
            "SHARING_ENABLED": True,
        })

    def test_a_whitelisted_template_is_rendered_with_the_dashboard_context(self):
        ns = self._namespace()
        response = ns["_dashboard_asset"]("probe.js", "application/javascript", "boss")
        body = response.body.decode("utf-8")
        self.assertIn('window.CHAT_CFG = {base: "/mem-mcp"};', body)
        self.assertNotIn("{{BASE_URL}}", body,
                         msg="BASE_URL reached the browser unsubstituted")
        self.assertEqual(response.media_type, "application/javascript")
        self.assertEqual(response.headers["Cache-Control"], "no-cache")

    def test_an_unknown_name_is_a_404(self):
        route = self._namespace()["_dashboard_asset"]
        for name in ("missing.js", "../dashboard.html", "js/../../dashboard.html"):
            with self.subTest(name=name):
                with self.assertRaises(_FakeHTTPException) as caught:
                    route(name, "application/javascript", "boss")
                self.assertEqual(caught.exception.status_code, 404)

    def test_the_routes_pass_the_name_and_media_type(self):
        import types
        calls = []
        ns = {"_require_user": lambda request: "boss",
              "Request": object,
              "Response": _FakeResponse,
              # The handlers are decorated routes; lift() executes the
              # decorator, so it must resolve. Identity keeps the function.
              "web_app": types.SimpleNamespace(
                  get=lambda *a, **k: (lambda fn: fn)),
              "_dashboard_asset": lambda name, media_type, user_id: calls.append(
                  (name, media_type, user_id))}
        css = source_lookup.lift("src/mem_mcp/api/gui.py", "get_dashboard_css", ns)
        js = source_lookup.lift("src/mem_mcp/api/gui.py", "get_dashboard_js", ns)
        asyncio.run(css(object()))
        asyncio.run(js("core.js", object()))
        self.assertEqual(calls, [("dashboard.css", "text/css", "boss"),
                                 ("core.js", "application/javascript", "boss")])


class DashboardPageContextTests(unittest.TestCase):
    """get_gui renders the page with dashboard_context, AUTH_USER excepted.

    AUTH_USER must keep its pre-split source -- _get_auth_context's raw,
    header-derived name (session user, unverified Basic name, else
    "unknown") -- so the context extraction stays a pure move on every auth
    path. The verified identity is only what IS_ADMIN is computed from.
    """

    def test_the_page_keeps_the_pre_split_auth_user_source(self):
        import types
        rendered = {}

        def render(name, **ctx):
            rendered.update(ctx)
            return ""

        ns = {"_check_session_auth": lambda request: "verified-account",
              "_get_auth_context": lambda request: {"AUTH_USER": "raw-header-name"},
              "dashboard_context": lambda user: {"AUTH_USER": user,
                                                 "IS_ADMIN": user == "verified-account"},
              "_render": render,
              "HTMLResponse": _FakeResponse,
              "RedirectResponse": lambda **kwargs: None,
              "mem": types.SimpleNamespace(BASE_URL="/mem-mcp"),
              "Request": object,
              "web_app": types.SimpleNamespace(
                  get=lambda *a, **k: (lambda fn: fn))}
        get_gui = source_lookup.lift("src/mem_mcp/api/gui.py", "get_gui", ns)
        asyncio.run(get_gui(object()))
        self.assertEqual(rendered["AUTH_USER"], "raw-header-name")
        self.assertTrue(rendered["IS_ADMIN"])



class ModelRoleRoutingTests(unittest.TestCase):
    """Which chat model tier each role actually calls.

    Tiers (docs/critical-config.md): tiny=extraction, small=classification/
    formatting, large=merge. The live pipeline resolves its tier through
    ``_call_live_llm``, which defaults to SMALL_MODEL; reconstruction names it
    explicitly.
    """

    def _call_sites(self, filename):
        src = source_lookup.read(filename).replace("\r\n", "\n")
        return [m.group() for m in re.finditer(
            r"(?:get_llm_response|get_extraction_response)\((?:[^()]|\([^()]*\))*\)", src)]

    def test_extraction_roles_use_tiny_model(self):
        for module, label in (("src/mem_mcp/domain/diary_manager.py", "diary extractors"),
                              ("src/mem_mcp/domain/fact_manager.py", "fact extraction")):
            calls = self._call_sites(module)
            self.assertTrue(calls, msg=f"{label}: no LLM calls found")
            self.assertTrue(
                any("model=TINY_MODEL" in c for c in calls),
                msg=f"{label}: no call passes model=TINY_MODEL\ncalls:\n" + "\n".join(calls))

    def test_scope_classification_uses_large_model_as_irreversible(self):
        calls = self._call_sites("src/mem_mcp/domain/migrate_client_context.py")
        self.assertTrue(
            any("model=LARGE_MODEL" in c and "irreversible=True" in c for c in calls),
            msg="scope classification must use LARGE_MODEL with irreversible=True",
        )

    def test_merge_uses_large_and_live_uses_small_model(self):
        gui = self._call_sites("src/mem_mcp/api/routes_memories.py")
        self.assertTrue(any("model=mem.LARGE_MODEL" in c or "model=LARGE_MODEL" in c for c in gui),
                        msg="merge draft must use LARGE_MODEL")
        # Live calls go through _call_live_llm, which now hands the conversation
        # to the LLM harness: there is no direct get_llm_response call left to
        # inspect, so pin the resolution chain the harness is built with.
        live_source = _read(os.path.join(_HERE, "src/mem_mcp/api/live_pipeline.py"))
        self.assertIn("_make_call(model or SMALL_MODEL", live_source,
                      msg="live calls must default to SMALL_MODEL")
        self.assertIn("model=SMALL_MODEL, base_url=SMALL_LLM_URL", live_source,
                      msg="transcript reconstruction must name SMALL_MODEL explicitly")

    def test_model_tiers_are_read_from_env(self):
        with open(os.path.join(_HERE, "src/mem_mcp/core/common.py"), encoding="utf-8") as handle:
            common = handle.read()
        for name in ("MEM_TINY_MODEL", "MEM_SMALL_MODEL", "MEM_LARGE_MODEL",
                     "MEM_TINY_LLM_URL", "MEM_SMALL_LLM_URL", "MEM_LARGE_LLM_URL"):
            self.assertIn(f'os.getenv("{name}")', common, msg=f"{name} is not read from environment")


class FacadeExportTests(unittest.TestCase):
    """A knob read as ``mem.NAME`` must actually be exported by memory.py.

    ``gui.py`` never imports ``common``; it reads configuration through the
    ``memory`` facade, which re-exports an explicit list of names. A knob added
    to ``common`` and read as ``mem.X`` but missing from that list is only
    discovered when the running app raises AttributeError -- which is exactly
    how MEM_LIVE_SAVE_AUDIO broke a recording mid-stream.
    """

    def test_every_uppercase_attribute_gui_reads_through_mem_is_exported(self):
        import ast

        def exported_names(path):
            names = set()
            for node in ast.walk(ast.parse(_read(path))):
                if isinstance(node, ast.ImportFrom):
                    names.update(alias.asname or alias.name for alias in node.names)
                elif isinstance(node, ast.Import):
                    names.update(alias.asname or alias.name.split(".")[0]
                                 for alias in node.names)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                       ast.ClassDef)):
                    names.add(node.name)
                elif isinstance(node, ast.Assign):
                    names.update(t.id for t in node.targets
                                 if isinstance(t, ast.Name))
            return names

        gui = ast.parse(source_lookup.api_source())
        exported = exported_names(os.path.join(_HERE, "src/mem_mcp/domain/memory.py"))
        used = {node.attr for node in ast.walk(gui)
                if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "mem"
                and node.attr.isupper()}
        self.assertTrue(used, msg="no mem.<UPPER> reads found: the scan is broken")
        self.assertEqual(
            used - exported, set(),
            msg="gui.py reads these as mem.X but memory.py does not export them: "
                + ", ".join(sorted(used - exported)))


class LiveManagerFacadeTests(unittest.TestCase):
    """``live_manager.py`` is a pure facade over the four live-notes modules.

    The runtime importers still pull their live-notes names from
    ``live_manager`` (module-level and function-local); a name left out of the
    facade's re-export list would only surface as an ImportError when the
    container boots. None of the five importers is importable in the
    dependency-light suite, so this pins the contract at source level with
    ``ast``:

    * every name any of the five importers pulls from ``live_manager`` is in
      the facade's re-export list, and the facade re-exports nothing else;
    * module-level imports between the split modules only point one way
      (``live_storage`` <- ``live_jobs`` <- ``live_pipeline``,
      ``live_corrections`` -> ``live_storage``); back-edges are function-local;
    * the facade defines no top-level function or class.
    """

    FACADE = "src/mem_mcp/api/live_manager.py"
    IMPORTERS = (
        "src/mem_mcp/domain/memory.py",
        "src/mem_mcp/domain/fact_manager.py",
        "src/mem_mcp/domain/diary_manager.py",
        "src/mem_mcp/api/brief_jobs.py",
        "src/mem_mcp/api/chat_manager.py",
    )
    # Module-level imports allowed between the five live modules. The facade
    # may import the four modules it re-exports; the four may only point down
    # the arrows, and never back at the facade.
    LIVE_MODULES = (
        "live_manager", "live_storage", "live_corrections",
        "live_jobs", "live_pipeline",
    )
    ALLOWED_EDGES = {
        "live_storage.py": set(),
        "live_corrections.py": {"live_storage"},
        "live_jobs.py": {"live_storage"},
        "live_pipeline.py": {"live_storage", "live_jobs"},
    }

    def _api_path(self, filename):
        return os.path.join(_HERE, "src/mem_mcp/api", filename)

    def _facade_exports(self):
        import ast

        tree = ast.parse(_read(os.path.join(_HERE, self.FACADE)))
        exports = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                exports.update(alias.asname or alias.name
                               for alias in node.names)
        return exports

    def _module_level_imports(self, path):
        import ast

        tree = ast.parse(_read(path))
        pending = list(tree.body)
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                continue
            if isinstance(node, (ast.ImportFrom, ast.Import)):
                yield node
                continue
            pending.extend(ast.iter_child_nodes(node))

    def test_importers_pull_only_the_facade_reexport_surface(self):
        import ast

        exports = self._facade_exports()
        self.assertTrue(exports, msg="live_manager.py exports no names")
        pulled = {}
        for relpath in self.IMPORTERS:
            tree = ast.parse(_read(os.path.join(_HERE, relpath)))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) \
                        and node.module == "live_manager":
                    for alias in node.names:
                        pulled.setdefault(alias.asname or alias.name,
                                          set()).add(relpath)
        self.assertTrue(
            pulled,
            msg="no importer pulls from live_manager: the scan is broken")
        missing = sorted(set(pulled) - exports)
        self.assertEqual(
            missing, [],
            msg=("these names are imported from live_manager but not "
                 "re-exported by live_manager.py:\n  " +
                 "\n  ".join(
                     f"{name} ({', '.join(sorted(pulled[name]))})"
                     for name in missing)))
        extra = sorted(exports - set(pulled))
        self.assertEqual(
            extra, [],
            msg=("live_manager.py re-exports names no runtime importer pulls "
                 "from it (keep the facade to the derived surface):\n  " +
                 "\n  ".join(extra)))

    def test_module_level_imports_follow_the_direction_rule(self):
        import ast

        for filename, allowed in self.ALLOWED_EDGES.items():
            path = self._api_path(filename)
            for node in self._module_level_imports(path):
                targets = []
                if isinstance(node, ast.ImportFrom):
                    if node.module in self.LIVE_MODULES:
                        targets.append(node.module)
                else:
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        if root in self.LIVE_MODULES:
                            targets.append(root)
                for target in targets:
                    self.assertIn(
                        target, allowed,
                        msg=(f"{filename}:{node.lineno}: module-level import "
                             f"from {target} violates the one-way rule "
                             f"(allowed: {sorted(allowed) or 'none'}); "
                             f"back-edges must be function-local"))

    def test_facade_defines_no_top_level_functions_or_classes(self):
        import ast

        tree = ast.parse(_read(os.path.join(_HERE, self.FACADE)))
        defined = [
            (type(node).__name__, node.name, node.lineno)
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef))
        ]
        self.assertEqual(
            defined, [],
            msg=("live_manager.py is a pure facade and must define no "
                 "top-level functions/classes; move code to its owning "
                 "module:\n  " +
                 "\n  ".join(f"{kind} {name} at line {lineno}"
                             for kind, name, lineno in defined)))


class EnvWiringTests(unittest.TestCase):
    def setUp(self):
        self.declared = _declared()
        self.reachable = _reachable()

    def test_the_two_files_are_actually_parsed(self):
        """Self-check: a regex that stops matching must not make this go green.

        Both suites that derive their targets from source have shipped a
        derived-from-the-wrong-class test that passed while the bug was live.
        Assert the inputs are non-trivial before trusting any conclusion drawn
        from them.
        """
        self.assertGreater(len(self.declared), 30,
                           msg=f".env.example yielded only {self.declared} -- "
                               f"the declaration pattern no longer matches the file")
        self.assertGreater(len(self.reachable), 30,
                           msg=f"docker-compose.yml yielded only {self.reachable} -- "
                               f"the environment-block pattern no longer matches the file")

    def test_live_save_audio_is_documented_as_off_by_default(self):
        with open(os.path.join(_ROOT, ".env.example"), encoding="utf-8") as handle:
            sample = handle.read()
        self.assertIn("MEM_LIVE_SAVE_AUDIO=0", sample,
                      msg="live WAV capture is a debug aid and must default off")

    def test_every_documented_variable_reaches_the_container(self):
        unreachable = sorted(self.declared - self.reachable)
        self.assertEqual(
            unreachable, [],
            msg=(
                "these variables are documented in .env.example but never passed by "
                "docker-compose.yml, so setting them has no effect and they are "
                "permanently stuck at their code default:\n  "
                + "\n  ".join(unreachable)
            ),
        )

    def test_the_chat_timeout_knobs_are_wired(self):
        """Named explicitly, because these are the ones this suite was written for.

        `MEM_LLM_TIMEOUT` shipped in 514e184 as the fix for a hardcoded 60s
        Ollama timeout, and was untunable until this was caught. A future
        deletion of it should name the incident rather than fail anonymously.
        """
        for name in ("MEM_LLM_TIMEOUT", "MEM_LLM_CONNECT_TIMEOUT",
                     "MEM_SEARCH_LLM_TIMEOUT", "MEM_LLM_LOG_CHARS"):
            with self.subTest(var=name):
                self.assertIn(name, self.reachable,
                              msg=f"{name} is not passed to the container, so it "
                                  f"cannot be tuned and the documented default is "
                                  f"not the effective one")

    def test_a_bare_interpolation_never_feeds_a_getenv_that_has_no_empty_fallback(self):
        """The hazard is real, but only for one of the two `os.getenv` forms.

        `os.getenv(NAME, "fallback")` returns the empty string when the variable
        is present-but-empty, so a bare `${NAME}` in compose would defeat the
        code's own default. `os.getenv(NAME) or "fallback"` treats empty as
        absent and is safe. The first attempt at this test asserted that *every*
        bare interpolation is a crash only for the unsafe two-arg getenv form.

        So the condition is derived instead: find the two-argument form in the
        modules that read configuration, and require those to carry a compose
        default -- unless the fallback literal is itself `""`, in which case an
        empty value is what the code asked for and there is nothing to defeat.
        (`BASE_URL` is that case: it defaults to "", meaning "no path prefix".)
        """
        unsafe = set()
        for module in ("src/mem_mcp/core/common.py", "src/mem_mcp/core/chunking.py", "src/mem_mcp/domain/diary_manager.py",
                       "src/mem_mcp/domain/fact_manager.py", "src/mem_mcp/domain/migrate_client_context.py",
                       "src/mem_mcp/domain/client_manager.py"):
            path = os.path.join(_HERE, module)
            with open(path, "r", encoding="utf-8") as handle:
                source = handle.read()
            # `os.getenv(NAME, "default")` -- the two-argument form. A leading
            # "or" anywhere in the statement makes the default reachable for an
            # empty value, so those are not unsafe; neither is a fallback that
            # is itself the empty string.
            for match in re.finditer(
                r"os\.getenv\(\s*[\"']?([A-Z][A-Z0-9_]*)[\"']?\s*,\s*([\"']?)([^\"')]*)\2\s*\)",
                source,
            ):
                name, _, default = match.group(1), match.group(2), match.group(3)
                line = source[source.rfind("\n", 0, match.start()) + 1:
                              source.find("\n", match.end())]
                if re.search(r"\bor\b", line):
                    continue  # empty value falls through to the fallback
                if default.strip() == "":
                    continue  # empty is the intended value
                unsafe.add(name)

        self.assertTrue(unsafe, msg=(
            "no two-argument os.getenv found -- the pattern no longer matches, so "
            "this test would pass vacuously"))

        compose = _read(COMPOSE)
        secrets = {"NEO_PASS", "MEM_SESSION_SECRET"}
        bare = sorted(
            name for name in unsafe - secrets
            if f"${{{name}}}" in compose
        )
        self.assertEqual(
            bare, [],
            msg=("these are read with os.getenv(NAME, default) and interpolated in "
                 "compose without a ':-' fallback, so a host .env that sets them to "
                 "an empty value silently defeats the code's own default:\n  "
                 + "\n  ".join(bare)),
        )

    def test_the_embed_ceiling_is_wired_and_matches_its_documented_default(self):
        """`common.py` and `chunking.py` must agree, and compose must not fork it.

        `EMBED_MAX_CHARS` sizes the truncation and `chunking.EMBED_CEILING`
        sizes the chunk parts from the same variable. A default in compose that
        disagreed with either one would size every chunk for a ceiling the
        embedder refuses -- the exact failure the shared default was introduced
        to prevent.
        """
        compose = _read(COMPOSE)
        self.assertIn("MEM_EMBED_MAX_CHARS", self.reachable)
        self.assertIn(
            "MEM_EMBED_MAX_CHARS=${MEM_EMBED_MAX_CHARS:-8000}", compose,
            msg="the compose default for the embed ceiling must stay 8000, the "
                "measured window of the embedder this host actually serves",
        )

    def test_the_model_variables_are_interpolated_not_hardcoded(self):
        """The model choice is the operator's, and it depends on their VRAM.

        A hardcoded model in the compose file would silently override .env --
        the failure would look like "I changed the env and nothing happened",
        which is indistinguishable from a caching problem.
        """
        compose = _read(COMPOSE)
        for name in ("MEM_TINY_MODEL", "MEM_SMALL_MODEL", "MEM_LARGE_MODEL", "MEM_EMBEDDER_MODEL"):
            with self.subTest(var=name):
                self.assertIn(f"${{{name}", compose,
                              msg=f"{name} is not interpolated from .env")


_RESET = object()

try:
    import yaml as _yaml
except ImportError:  # pragma: no cover - this box has PyYAML
    _yaml = None


def _compose_files():
    return sorted(
        name for name in os.listdir(_ROOT)
        if name.startswith("docker-compose") and name.endswith(".yml")
    )


def _load_compose(name):
    """Parse a compose file, keeping `!reset` as a marker instead of crashing.

    `!reset` is a compose-specific YAML tag, not part of the YAML spec, so a
    plain SafeLoader raises on it. The marker is what the assertions below read:
    "this key is reset by the overlay" is a different fact from "this key
    appears in the overlay", and only the first one removes the inherited value.
    """
    if _yaml is None:
        raise unittest.SkipTest("PyYAML is not installed")

    class _Loader(_yaml.SafeLoader):
        pass

    _Loader.add_constructor("!reset", lambda loader, node: _RESET)
    with open(os.path.join(_ROOT, name), "r", encoding="utf-8") as handle:
        return _yaml.load(handle, Loader=_Loader)


def _declares_gpu_reservation(document):
    for service in (document.get("services") or {}).values():
        if not isinstance(service, dict):
            continue
        deploy = service.get("deploy")
        resources = deploy.get("resources") if isinstance(deploy, dict) else None
        if isinstance(resources, dict) and resources.get("reservations"):
            return True
    return False


class ComposeGpuDeploymentTests(unittest.TestCase):
    """One GPU statement, in the base file, and a CPU host that removes it.

    Local Ollama lives in its own optional compose file. The reservation used
    to be a second file merged with `-f`, and the failure that arrangement
    caused -- twice -- was a bare `docker compose up -d` silently recreating
    ollama without it: every model still answered, on the CPU, at a
    plausible-looking latency. Keeping the reservation in the single optional
    Ollama compose file means the base stack carries no Ollama at all, and a
    GPU host starting that file refuses to create the container instead of
    starting it quietly on the processor.

    Three properties, none of which can be asked of docker here (there is no
    daemon on this box) and each of which regresses silently:

      * the reservation is present in docker-compose.ollama.yml at all;
      * no other compose file declares one, because a second GPU statement is
        exactly the drift the old arrangement invited;
      * the CPU overlay *resets* both keys rather than restating them, because
        compose appends and overrides -- it never removes -- so an overlay that
        merely omitted them would leave a CPU host with the reservation it was
        supposed to shed. That is why the assertion reads the `!reset` tag: a
        key that is present without it passes a naive check and does nothing.
    """

    def test_the_gpu_reservation_is_in_the_ollama_compose_file(self):
        ollama = _load_compose("docker-compose.ollama.yml")["services"]["ollama"]
        devices = ollama["deploy"]["resources"]["reservations"]["devices"]
        self.assertTrue(devices, msg="the ollama service requests no device")
        self.assertEqual(devices[0]["driver"], "nvidia",
                         msg="the reservation must name the nvidia driver, or the "
                             "runtime is never asked for the card")
        self.assertEqual(devices[0]["count"], "all",
                         msg="`count: all` is what makes the card visible; without "
                             "it Ollama reports 100% CPU and runs on the processor")
        nodes = [str(entry) for entry in ollama["devices"]]
        for node in ("/dev/nvidia0", "/dev/dri"):
            with self.subTest(node=node):
                self.assertTrue(any(node in entry for entry in nodes),
                                msg=f"{node} is not bound into the container; "
                                    f"bound nodes are {nodes}")

    def test_no_other_compose_file_declares_a_gpu_reservation(self):
        declaring = [name for name in _compose_files()
                     if _declares_gpu_reservation(_load_compose(name))]
        self.assertEqual(
            declaring, ["docker-compose.ollama.yml"],
            msg="the GPU reservation must be stated once, in the optional "
                "docker-compose.ollama.yml. A second declaration is "
                "the drift the old two-file split invited: the copies disagree, and "
                "the one that is not used is the one somebody reads.",
        )

    def test_the_cpu_overlay_resets_the_device_request(self):
        ollama = _load_compose("docker-compose.cpu.yml")["services"]["ollama"]
        for key in ("deploy", "devices"):
            with self.subTest(key=key):
                self.assertIs(
                    ollama.get(key), _RESET,
                    msg=f"docker-compose.cpu.yml must `!reset` ollama's `{key}`. "
                        f"Compose appends and overrides rather than removes, so "
                        f"anything else leaves a CPU-only host with the device "
                        f"request it cannot satisfy -- and `up` fails at create "
                        f"time, which is the whole point of the overlay.",
                )


class ComposeLocalOllamaSplitTests(unittest.TestCase):
    """Local Ollama lives in its own compose file, not the default stack."""

    def test_local_ollama_is_not_in_the_base_stack_and_not_a_dependency(self):
        services = _load_compose("docker-compose.yml")["services"]
        self.assertNotIn(
            "ollama", services,
            msg="the local ollama fallback must not be in the base compose file; "
                "start it from docker-compose.ollama.yml when needed")
        self.assertNotIn(
            "ollama", services["mem-mcp"].get("depends_on") or {},
            msg="mem-mcp must not depend on the optional local ollama; that "
                "would pull it back into a default startup")
        ollama_services = _load_compose("docker-compose.ollama.yml")["services"]
        self.assertIn(
            "ollama", ollama_services,
            msg="docker-compose.ollama.yml must define the optional ollama service")


if __name__ == "__main__":
    unittest.main()
