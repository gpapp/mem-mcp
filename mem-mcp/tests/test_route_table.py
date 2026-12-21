"""The HTTP surface is a dictionary: every route path survives the split.

Two guards:
- equivalence: the multiset of (method, path) declared by the api modules
  equals the snapshot taken before the split;
- no shadowing: in registration order, no earlier pattern can match a
  later route's path (Starlette matches first-registered).
"""
import os
import re
import unittest

import source_lookup

PINNED_ROUTES = [  # (method, path), captured from gui.py before the split
    ('get', '/'),
    ('get', '/api/action-items'),
    ('post', '/api/action-items'),
    ('post', '/api/action-items/{item_id}'),
    ('get', '/api/admin/consistency'),
    ('post', '/api/admin/repair'),
    ('get', '/api/admin/users'),
    ('delete', '/api/admin/users/{user_id}'),
    ('post', '/api/admin/users/{user_id}/disable'),
    ('post', '/api/admin/users/{user_id}/enable'),
    ('get', '/api/audit'),
    ('get', '/api/auth/google/callback'),
    ('get', '/api/auth/google/start'),
    ('post', '/api/auth/login'),
    ('post', '/api/auth/logout'),
    ('post', '/api/auth/register'),
    ('get', '/api/auth/verify'),
    ('post', '/api/backup/restore/{savepoint_id}'),
    ('post', '/api/backup/run'),
    ('get', '/api/backup/savepoints'),
    ('get', '/api/backup/status'),
    ('get', '/api/categories'),
    ('get', '/api/clients'),
    ('post', '/api/clients'),
    ('delete', '/api/clients/{client_id}'),
    ('put', '/api/clients/{client_id}'),
    ('get', '/api/clients/{client_id}/brief'),
    ('post', '/api/clients/{client_id}/brief'),
    ('get', '/api/clients/{client_id}/decisions'),
    ('get', '/api/clients/{client_id}/items'),
    ('get', '/api/clients/{client_id}/roster'),
    ('get', '/api/clients/{client_id}/timeline'),
    ('post', '/api/contexts'),
    ('delete', '/api/contexts/{context_id}'),
    ('put', '/api/contexts/{context_id}'),
    ('get', '/api/contexts/{context_id}/brief'),
    ('post', '/api/contexts/{context_id}/brief'),
    ('get', '/api/contexts/{context_id}/items'),
    ('get', '/api/contexts/{context_id}/roster'),
    ('get', '/api/contexts/{context_id}/timeline'),
    ('get', '/api/decisions'),
    ('post', '/api/decisions'),
    ('post', '/api/decisions/{item_id}'),
    ('post', '/api/decisions/{item_id}/supersede'),
    ('get', '/api/deliverables'),
    ('post', '/api/deliverables'),
    ('post', '/api/deliverables/{item_id}'),
    ('get', '/api/diary'),
    ('post', '/api/diary'),
    ('get', '/api/diary/search'),
    ('delete', '/api/diary/{entry_id}'),
    ('get', '/api/diary/{entry_id}'),
    ('put', '/api/diary/{entry_id}'),
    ('get', '/api/diary/{entry_id}/extract-people'),
    ('post', '/api/diary/{entry_id}/extract-people'),
    ('post', '/api/diary/{entry_id}/link'),
    ('delete', '/api/diary/{entry_id}/link/{fact_id}'),
    ('post', '/api/diary/{entry_id}/reclassify'),
    ('post', '/api/diary/{entry_id}/relevant'),
    ('delete', '/api/diary/{entry_id}/relevant/{client_id}'),
    ('put', '/api/diary/{entry_id}/scope'),
    ('get', '/api/duplicates'),
    ('post', '/api/duplicates/draft'),
    ('post', '/api/duplicates/merge'),
    ('get', '/api/events'),
    ('get', '/api/graph'),
    ('get', '/api/graph/connections/{fact_id}'),
    ('get', '/api/graph/focus/{fact_id}'),
    ('get', '/api/graph/neighbors/{fact_id}'),
    ('get', '/api/insights'),
    ('get', '/api/live/corrections'),
    ('post', '/api/live/corrections'),
    ('post', '/api/live/corrections/apply'),
    ('post', '/api/live/corrections/preview'),
    ('delete', '/api/live/corrections/{correction_id}'),
    ('patch', '/api/live/corrections/{correction_id}'),
    ('get', '/api/live/languages'),
    ('get', '/api/live/stream/{transcription_id}'),
    ('websocket', '/api/live/stream/{transcription_id}'),
    ('get', '/api/live/transcriptions'),
    ('post', '/api/live/transcriptions'),
    ('delete', '/api/live/transcriptions/{transcription_id}'),
    ('get', '/api/live/transcriptions/{transcription_id}'),
    ('patch', '/api/live/transcriptions/{transcription_id}'),
    ('post', '/api/live/transcriptions/{transcription_id}/regenerate'),
    ('post', '/api/live/transcriptions/{transcription_id}/reprocess'),
    ('delete', '/api/live/transcriptions/{transcription_id}/segments/{segment_id}'),
    ('patch', '/api/live/transcriptions/{transcription_id}/segments/{segment_id}'),
    ('get', '/api/live/transcriptions/{transcription_id}/status'),
    ('post', '/api/live/transcriptions/{transcription_id}/summarize'),
    ('get', '/api/live/worklet.js'),
    ('get', '/api/maintenance/reclassify'),
    ('post', '/api/maintenance/reclassify'),
    ('get', '/api/memories'),
    ('post', '/api/memories'),
    ('delete', '/api/memories/link'),
    ('post', '/api/memories/link'),
    ('delete', '/api/memories/{memory_id}'),
    ('get', '/api/memories/{memory_id}'),
    ('put', '/api/memories/{memory_id}'),
    ('post', '/api/memories/{memory_id}/reclassify'),
    ('post', '/api/memories/{memory_id}/relevant'),
    ('delete', '/api/memories/{memory_id}/relevant/{client_id}'),
    ('put', '/api/memories/{memory_id}/scope'),
    ('get', '/api/psks'),
    ('post', '/api/psks'),
    ('delete', '/api/psks/{psk_id}'),
    ('delete', '/api/settings/asr-token'),
    ('get', '/api/settings/asr-token'),
    ('put', '/api/settings/asr-token'),
    ('post', '/api/settings/asr-token/test'),
    ('post', '/api/share/accept/{token}'),
    ('get', '/api/share/grants'),
    ('post', '/api/share/grants'),
    ('delete', '/api/share/grants/{grant_id}'),
    ('put', '/api/share/grants/{grant_id}'),
    ('get', '/api/share/links'),
    ('post', '/api/share/links'),
    ('delete', '/api/share/links/{link_id}'),
    ('get', '/api/share/mine'),
    ('get', '/api/skills'),
    ('get', '/api/status'),
    ('post', '/api/status/models/unload'),
    ('get', '/api/status/stream'),
    ('get', '/api/whoami'),
    ('get', '/favicon.svg'),
    ('get', '/gui'),
    ('get', '/gui/dashboard.css'),
    ('get', '/gui/js/{name}'),
    ('get', '/share/{token}'),
]

DECL = re.compile(r'@(?:router|web_app)\.(get|post|put|patch|delete|websocket)\(\s*"([^"]*)"')
INCLUDE = re.compile(r"include_router\((\w+)")
FROM = re.compile(r"from (\w+) import .*router as (\w+)")
# One pass over the whole source keeps decorators and includes in file order;
# matching line by line would miss a decorator whose path is on the next line.
ROUTE_EVENT = re.compile(DECL.pattern + "|" + INCLUDE.pattern)


def _api_dir():
    return os.path.join(source_lookup.HERE, "..", "src", "mem_mcp", "api")


def _decls(path):
    with open(path, encoding="utf-8") as handle:
        return DECL.findall(handle.read())


def declared_routes():
    """(module, method, path) in actual registration order.

    Walk gui.py top to bottom: a decorator registers in place; an
    include_router(alias) splices that router file's routes in file order,
    at the point of the call.
    """
    gui_path = os.path.join(_api_dir(), "gui.py")
    with open(gui_path, encoding="utf-8") as handle:
        text = handle.read()
    aliases = {}
    for match in FROM.finditer(text):
        aliases[match.group(2)] = match.group(1)
    out = []
    for match in ROUTE_EVENT.finditer(text):
        method, path, alias = match.groups()
        if method:
            out.append(("gui", method, path))
        elif alias in aliases:
            module = aliases[alias]
            for route_method, route_path in _decls(os.path.join(_api_dir(), module + ".py")):
                out.append((module, route_method, route_path))
    return out


def _pattern(path):
    return re.compile("^" + re.sub(r"\{[^}]+\}", "[^/]+", path) + "/?$")


def _shadows(earlier, later):
    """Whether an earlier (method, path) can serve a later route's request.

    Starlette matches method and path together: a path match with a
    different method is only a partial match and the router keeps
    looking, so disjoint methods do not shadow. The same (method, path)
    registered twice does shadow: the later registration is unreachable.
    """
    emethod, epath = earlier
    lmethod, lpath = later
    if emethod != lmethod:
        return False
    probe = re.sub(r"\{[^}]+\}", "x", lpath)
    return bool(_pattern(epath).match(probe))


class RouteTableTest(unittest.TestCase):
    def test_every_route_survives_the_split(self):
        declared = sorted(((m, p) for _, m, p in declared_routes()),
                          key=lambda r: (r[1], r[0]))
        pinned = sorted(PINNED_ROUTES, key=lambda r: (r[1], r[0]))
        self.assertEqual(pinned, declared)

    def test_no_route_shadows_a_later_one(self):
        seen = []
        for module, method, path in declared_routes():
            for earlier in seen:
                self.assertFalse(_shadows(earlier, (method, path)),
                                 f"{earlier} shadows later {path} ({module})")
            seen.append((method, path))


class ShadowRuleTest(unittest.TestCase):
    def test_parameterized_route_shadows_a_later_static_one(self):
        self.assertTrue(_shadows(("get", "/api/things/{thing_id}"),
                                 ("get", "/api/things/search")))

    def test_disjoint_methods_do_not_shadow(self):
        self.assertFalse(_shadows(("put", "/api/things/{thing_id}"),
                                  ("get", "/api/things/search")))

    def test_duplicate_registration_shadows(self):
        self.assertTrue(_shadows(("get", "/api/things"),
                                 ("get", "/api/things")))
