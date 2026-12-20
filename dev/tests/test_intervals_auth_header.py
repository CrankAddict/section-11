"""
Intervals.icu auth header: one build site in sync.py v3.177.

Up to v3.176 eight request sites in IntervalsSync wrote the Authorization header
inline. v3.177 moves it into IntervalsSync._intervals_headers() so a future auth
change happens in one place. This module guards two things:

  1. Nothing on the wire changed. For a known synthetic key, the helper returns the
     same header value as before, and every one of the eight request sites sends
     exactly that header pair through the real request path. The per-site test does
     not call the helper itself, so it runs unchanged against pre-3.177 sync.py.
  2. No request site builds its own Authorization header again. An AST checker walks
     the real sync.py; negative controls mutate a copy of the real source and prove
     the same checker catches each regression.

Standard library only. Synthetic keys, no athlete data, no network: requests verbs
are guarded for the whole module and every HTTP call is patched.

Run from the repository root:

    python3 -m unittest discover dev/tests -p test_intervals_auth_header.py
"""

import ast
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _harness import (SYNC_PATH, install_verb_guard, load_module_by_path,
                      restore_verb_guard)

sync_mod = load_module_by_path("s11_intervals_auth_header", SYNC_PATH)
IntervalsSync = sync_mod.IntervalsSync
requests = sync_mod.requests

_ORIGINAL_VERBS = {}


def setUpModule():
    global _ORIGINAL_VERBS
    _ORIGINAL_VERBS = install_verb_guard(sync_mod.requests)


def tearDownModule():
    restore_verb_guard(sync_mod.requests, _ORIGINAL_VERBS)


# Literal values, computed once from base64("API_KEY:" + key) and pinned here so the
# expectation never derives from the code under test. "synthetic" also pins padding.
KNOWN_KEYS = {
    "synthetic-key": "Basic QVBJX0tFWTpzeW50aGV0aWMta2V5",
    "synthetic": "Basic QVBJX0tFWTpzeW50aGV0aWM=",
    "synthetic-k": "Basic QVBJX0tFWTpzeW50aGV0aWMtaw==",
}
KEY = "synthetic-key"
EXPECTED_HEADERS = {"Authorization": KNOWN_KEYS[KEY], "Accept": "application/json"}

# The eight request sites that wrote the header inline up to v3.176.
SITE_METHODS = (
    "_fetch_intervals_json",
    "_read_activity_messages",
    "_fetch_activity_intervals",
    "_request_activity_streams",
    "_fetch_terrain_streams",
    "_fetch_activity_power_curve",
    "_fetch_activity_power_vs_hr",
    "_fetch_saved_workouts",
)

HELPER = "IntervalsSync._intervals_headers"
# Other places sync.py may name an Authorization header. The GitHub contents API
# uses a different credential (github_token) and is outside this guard.
OTHER_CREDENTIAL_SCOPES = {"IntervalsSync.publish_to_github"}


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = [] if payload is None else payload
        self.headers = {}
        self.content = b""
        self.text = ""

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code), response=self)

    def close(self):
        pass


def make_sync(tmpdir, key=KEY):
    s = IntervalsSync(athlete_id="i000000", intervals_api_key=key)
    s.data_dir = Path(tmpdir)
    return s


# ── 1. nothing on the wire changed ───────────────────────────────────────────

class TestHeaderValue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_known_keys_give_the_pre_3177_header(self):
        for key, value in KNOWN_KEYS.items():
            with self.subTest(key=key):
                headers = make_sync(self.tmp.name, key)._intervals_headers()
                self.assertEqual(headers, {"Authorization": value, "Accept": "application/json"},
                                 "the Intervals.icu Authorization value changed for a known key")
                self.assertEqual(list(headers), ["Authorization", "Accept"],
                                 "header order changed from the former inline literals")

    def test_each_call_returns_a_fresh_dict(self):
        s = make_sync(self.tmp.name)
        first = s._intervals_headers()
        first["Authorization"] = "mutated"
        self.assertEqual(s._intervals_headers(), EXPECTED_HEADERS,
                         "a caller's edit leaked into the next request's headers")


class TestEverySiteSendsTheSameHeaders(unittest.TestCase):
    """
    Each site is driven through the real _intervals_request and request budget down
    to a patched requests.get, with a fresh instance per site so no budget or
    breaker carries over. Only the headers that reached the transport are asserted.
    """

    SITE_CALLS = {
        "_fetch_intervals_json": lambda s: s._fetch_intervals_json(""),
        "_read_activity_messages": lambda s: s._read_activity_messages("a1"),
        "_fetch_activity_intervals": lambda s: s._fetch_activity_intervals("a1"),
        "_request_activity_streams": lambda s: s._request_activity_streams("a1"),
        "_fetch_terrain_streams": lambda s: s._fetch_terrain_streams("a1"),
        "_fetch_activity_power_curve": lambda s: s._fetch_activity_power_curve("a1"),
        "_fetch_activity_power_vs_hr": lambda s: s._fetch_activity_power_vs_hr("a1"),
        "_fetch_saved_workouts": lambda s: s._fetch_saved_workouts(),
    }

    def test_site_table_covers_every_former_inline_site(self):
        self.assertEqual(set(self.SITE_CALLS), set(SITE_METHODS))

    def test_every_site_sends_exactly_the_pre_3177_headers(self):
        for name, call in self.SITE_CALLS.items():
            with self.subTest(site=name), tempfile.TemporaryDirectory() as tmpdir:
                s = make_sync(tmpdir)
                with mock.patch.object(sync_mod.time, "sleep"), \
                        mock.patch.object(sync_mod.requests, "get",
                                          return_value=FakeResponse(200, [])) as get:
                    try:
                        call(s)
                    except requests.exceptions.RequestException:
                        pass  # only the request that was sent matters here
                self.assertGreaterEqual(get.call_count, 1, f"{name} sent no request")
                for _, kwargs in get.call_args_list:
                    self.assertEqual(kwargs.get("headers"), EXPECTED_HEADERS,
                                     f"{name} sent different Intervals.icu headers")
                    self.assertEqual(list(kwargs["headers"]), ["Authorization", "Accept"])
                    self.assertNotIn("auth", kwargs, f"{name} added a requests auth= override")

    def test_saved_workouts_sends_the_same_headers_to_both_endpoints(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s = make_sync(tmpdir)
            with mock.patch.object(sync_mod.requests, "get",
                                   return_value=FakeResponse(200, [])) as get:
                ok = s._fetch_saved_workouts()[0]
        self.assertTrue(ok)
        self.assertEqual([c.args[0].rsplit("/", 1)[-1] for c in get.call_args_list],
                         ["folders", "workouts"])
        self.assertEqual([c.kwargs["headers"] for c in get.call_args_list],
                         [EXPECTED_HEADERS, EXPECTED_HEADERS])


# ── 2. one build site, structurally ──────────────────────────────────────────

def _scoped_nodes(tree):
    """Yield (node, qualname) where qualname is the enclosing class/def path."""
    stack = [(tree, ())]
    while stack:
        node, scope = stack.pop()
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = scope + (child.name,)
            yield child, ".".join(scope)
            stack.append((child, inner))


def _is_helper_call(node):
    return (isinstance(node, ast.Call) and not node.args and not node.keywords
            and isinstance(node.func, ast.Attribute) and node.func.attr == "_intervals_headers"
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "self")


def _is_auth_key(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str) \
        and node.value.lower() == "authorization"


def _helper_names(nodes):
    """scope -> local names that are only ever assigned self._intervals_headers()."""
    assigned = {}
    for node, scope in nodes:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned.setdefault((scope, target.id), []).append(_is_helper_call(node.value))
    names = {}
    for (scope, name), flags in assigned.items():
        if all(flags):
            names.setdefault(scope, set()).add(name)
    return names


def _headers_from_helper(call, scope, helper_names):
    headers = next((k.value for k in call.keywords if k.arg == "headers"), None)
    return headers is not None and (
        _is_helper_call(headers)
        or (isinstance(headers, ast.Name) and headers.id in helper_names.get(scope, ())))


def _is_intervals_request(node):
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
        and node.func.attr == "_intervals_request"


def find_auth_header_violations(source_text):
    """
    Every place sync.py builds or bypasses the Intervals.icu Authorization header
    outside IntervalsSync._intervals_headers. Returns sorted [(lineno, scope, rule)].

      A  an "Authorization" key (dict literal, subscript store or keyword) outside the
         helper and the separate GitHub credential scope
      B  self.intervals_auth read outside the helper, or assigned outside __init__
      C  an _intervals_request call that is not an anonymous attachment and does not
         take its headers from the helper, or that passes its own auth=
    """
    tree = ast.parse(source_text)
    nodes = list(_scoped_nodes(tree))
    allowed_a = {HELPER} | OTHER_CREDENTIAL_SCOPES
    offenders = []
    helper_names = _helper_names(nodes)

    for node, scope in nodes:
        if scope not in allowed_a:
            if isinstance(node, ast.Dict) and any(k is not None and _is_auth_key(k) for k in node.keys):
                offenders.append((node.lineno, scope, "A"))
            elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) \
                    and _is_auth_key(node.slice):
                offenders.append((node.lineno, scope, "A"))
            elif isinstance(node, ast.keyword) and node.arg and node.arg.lower() == "authorization":
                offenders.append((node.value.lineno, scope, "A"))
        if isinstance(node, ast.Attribute) and node.attr == "intervals_auth":
            ok = (scope == HELPER if isinstance(node.ctx, ast.Load)
                  else scope == "IntervalsSync.__init__")
            if not ok:
                offenders.append((node.lineno, scope, "B"))
        if _is_intervals_request(node):
            kw = {k.arg: k.value for k in node.keywords}
            attachment = isinstance(kw.get("budget_attachment"), ast.Constant) \
                and kw["budget_attachment"].value is True
            from_helper = _headers_from_helper(node, scope, helper_names)
            if "auth" in kw or not (attachment or from_helper):
                offenders.append((node.lineno, scope, "C"))
    return sorted(offenders)


def helper_request_scopes(source_text):
    """Scopes with an _intervals_request call whose headers come from the helper."""
    nodes = list(_scoped_nodes(ast.parse(source_text)))
    helper_names = _helper_names(nodes)
    return {scope for node, scope in nodes
            if _is_intervals_request(node) and _headers_from_helper(node, scope, helper_names)}


# The pre-3.177 inline form, used to rebuild a regression in a copy of the source.
OLD_INLINE = ('headers = {\n'
              '            "Authorization": f"Basic {self.intervals_auth}",\n'
              '            "Accept": "application/json"\n'
              '        }')
HELPER_LINE = "headers = self._intervals_headers()"
BARE_REQUEST = "self._intervals_request(url, headers=headers, timeout=30)"


class TestSingleBuildSite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = Path(SYNC_PATH).read_text(encoding="utf-8")

    def mutated(self, old, new):
        self.assertIn(old, self.source, "the mutation anchor moved; fix this test")
        return self.source.replace(old, new, 1)

    def test_sync_has_one_intervals_auth_build_site(self):
        self.assertEqual(find_auth_header_violations(self.source), [],
                         "an Intervals.icu request site builds or bypasses its own "
                         "Authorization header; use IntervalsSync._intervals_headers()")

    def test_helper_is_defined_once_on_intervals_sync(self):
        tree = ast.parse(self.source)
        defs = [scope for node, scope in _scoped_nodes(tree)
                if isinstance(node, ast.FunctionDef) and node.name == "_intervals_headers"]
        self.assertEqual(defs, ["IntervalsSync"])

    def test_every_former_inline_site_now_uses_the_helper(self):
        scopes = helper_request_scopes(self.source)
        missing = {"IntervalsSync." + m for m in SITE_METHODS} - scopes
        self.assertEqual(missing, set(), "a former inline site no longer sends helper headers")

    def test_checker_catches_a_reinstated_inline_header(self):
        # Negative control on a copy of the real source: the old literal at one site.
        found = find_auth_header_violations(self.mutated(HELPER_LINE, OLD_INLINE))
        self.assertEqual({rule for _, _, rule in found}, {"A", "B", "C"}, found)
        self.assertEqual({scope for _, scope, _ in found}, {"IntervalsSync._fetch_intervals_json"})

    def test_checker_catches_an_added_subscript_header(self):
        found = find_auth_header_violations(self.mutated(
            HELPER_LINE, HELPER_LINE + '\n        headers["Authorization"] = "Bearer synthetic"'))
        self.assertEqual([rule for _, _, rule in found], ["A"], found)

    def test_checker_catches_a_request_without_helper_headers(self):
        found = find_auth_header_violations(self.mutated(
            BARE_REQUEST, "self._intervals_request(url, timeout=30)"))
        self.assertEqual([rule for _, _, rule in found], ["C"], found)

    def test_checker_catches_a_request_with_its_own_auth(self):
        found = find_auth_header_violations(self.mutated(
            BARE_REQUEST,
            'self._intervals_request(url, headers=headers, auth=("API_KEY", "x"), timeout=30)'))
        self.assertEqual([rule for _, _, rule in found], ["C"], found)


if __name__ == "__main__":
    unittest.main()
