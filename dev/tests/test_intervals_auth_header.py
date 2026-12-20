"""
Intervals.icu auth header: one build site in sync.py v3.177, no netrc override in
v3.178 (and push.py v0.9).

Up to v3.176 eight request sites in IntervalsSync wrote the Authorization header
inline. v3.177 moves it into IntervalsSync._intervals_headers() so a future auth
change happens in one place. requests could still replace that header: when a
call has no auth, it applies a ~/.netrc (or $NETRC) entry for the host. v3.178
sets a no-op auth in IntervalsSync._intervals_request, the only place auth is set,
so requests skips netrc and sends the helper's header unchanged. push.py v0.9 does
the same in IntervalsPush._intervals_request. This module guards three things:

  1. Nothing on the wire changed. For a known synthetic key, the helper returns the
     same header value as before, and every one of the eight request sites sends
     exactly that header pair through the real request path, with an auth that
     changes nothing. The per-site test does not call the helper itself.
  2. No request site builds its own Authorization header or sets its own auth. An
     AST checker walks the real sync.py; negative controls mutate a copy of the
     real source and prove the same checker catches each regression.
  3. A netrc entry cannot replace the key. A temporary NETRC file (never a real
     home file) names intervals.icu. requests prepares every sync.py read site, an
     attachment download and every push.py send site for real, down to a patched
     Session.send. The key's Authorization value is sent and attachments stay
     anonymous. Without a netrc entry each prepared request equals the
     headers-only request of sync.py 3.177 / push.py 0.8. A control shows the same
     fixture does replace the header when a call has no auth.

Standard library only. Synthetic keys, no athlete data, no network: requests verbs
and push.py's transport are guarded for the whole module and every HTTP call is
patched.

Run from the repository root:

    python3 -m unittest discover dev/tests -p test_intervals_auth_header.py
"""

import ast
import contextlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from _harness import (PUSH_PATH, SYNC_PATH, RefuseEverything, install_verb_guard,
                      load_module_by_path, restore_verb_guard)

sync_mod = load_module_by_path("s11_intervals_auth_header", SYNC_PATH)
push_mod = load_module_by_path("s11_intervals_auth_header_push", PUSH_PATH)
IntervalsSync = sync_mod.IntervalsSync
requests = sync_mod.requests

_ORIGINAL_VERBS = {}
_ORIGINAL_PUSH_REQUESTS = push_mod._requests


def setUpModule():
    global _ORIGINAL_VERBS
    _ORIGINAL_VERBS = install_verb_guard(sync_mod.requests)
    try:
        push_mod._requests = RefuseEverything()
    except BaseException:
        restore_verb_guard(sync_mod.requests, _ORIGINAL_VERBS)
        push_mod._requests = _ORIGINAL_PUSH_REQUESTS
        raise


def tearDownModule():
    restore_verb_guard(sync_mod.requests, _ORIGINAL_VERBS)
    push_mod._requests = _ORIGINAL_PUSH_REQUESTS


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
# v3.178: the one place sync.py hands requests an auth (the no-op netrc guard).
REQUEST_PATH = "IntervalsSync._intervals_request"
AUTH_SCOPES = {REQUEST_PATH}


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


def wire(prepared):
    """What reaches the transport adapter: method, URL, ordered headers and body."""
    return (prepared.method, prepared.url, list(prepared.headers.items()), prepared.body)


def assert_no_op_auth(test, auth, label):
    """
    The auth that reaches requests must be a callable that leaves the request alone.
    Any auth stops requests from applying netrc; a no-op one also keeps the helper
    the only place the credential is decided. A ("API_KEY", key) tuple would be a
    second build site and fails here.
    """
    test.assertTrue(callable(auth), f"{label}: no auth callable, so requests may apply netrc")
    prepared = requests.Request("GET", "https://intervals.icu/api/v1/athlete/i000000",
                                headers=EXPECTED_HEADERS).prepare()
    before = wire(prepared)
    test.assertIs(auth(prepared), prepared, f"{label}: auth replaced the prepared request")
    test.assertEqual(wire(prepared), before, f"{label}: auth changed the request it was given")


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
                    assert_no_op_auth(self, kwargs.get("auth"), name)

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


def _sets_auth(node):
    """An auth= keyword or an ["auth"] subscript store."""
    if isinstance(node, ast.keyword):
        return node.arg == "auth"
    return isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) \
        and isinstance(node.slice, ast.Constant) and node.slice.value == "auth"


def find_auth_header_violations(source_text):
    """
    Every place sync.py builds or bypasses the Intervals.icu Authorization header
    outside IntervalsSync._intervals_headers, or sets a requests auth outside
    IntervalsSync._intervals_request. Returns sorted [(lineno, scope, rule)].

      A  an "Authorization" key (dict literal, subscript store or keyword) outside the
         helper and the separate GitHub credential scope
      B  self.intervals_auth read outside the helper, or assigned outside __init__
      C  an _intervals_request call that is not an anonymous attachment and does not
         take its headers from the helper, or that passes its own auth=
      D  any other requests auth (an auth= keyword on another call, or an ["auth"]
         store) outside _intervals_request. No other client in sync.py sets auth
         today; one that needs it is a deliberate change to AUTH_SCOPES.
    """
    tree = ast.parse(source_text)
    nodes = list(_scoped_nodes(tree))
    allowed_a = {HELPER} | OTHER_CREDENTIAL_SCOPES
    offenders = []
    helper_names = _helper_names(nodes)
    request_keywords = {id(k) for node, _ in nodes if _is_intervals_request(node)
                        for k in node.keywords}

    for node, scope in nodes:
        if _sets_auth(node) and scope not in AUTH_SCOPES and id(node) not in request_keywords:
            offenders.append((node.lineno, scope, "D"))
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


def _is_no_op_auth_store(stmt):
    """kwargs["auth"] = lambda x: x"""
    if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
            and _sets_auth(stmt.targets[0])):
        return False
    target, value = stmt.targets[0], stmt.value
    return isinstance(target.value, ast.Name) and target.value.id == "kwargs" \
        and isinstance(value, ast.Lambda) and len(value.args.args) == 1 \
        and isinstance(value.body, ast.Name) and value.body.id == value.args.args[0].arg


def netrc_guard_problems(source_text):
    """
    How _intervals_request fails to keep netrc away from every send, as a set:

      missing  no top-level kwargs["auth"] = <no-op> statement, so some sends (all
               but attachments, in the 3.177 placement under `if attachment:`)
               reach requests without auth
      extra    any other auth set in _intervals_request, which could replace the
               no-op on some path
    """
    nodes = list(_scoped_nodes(ast.parse(source_text)))
    body = next((node.body for node, scope in nodes if isinstance(node, ast.FunctionDef)
                 and f"{scope}.{node.name}" == REQUEST_PATH), [])
    guards = [stmt.lineno for stmt in body if _is_no_op_auth_store(stmt)]
    settings = [node.lineno for node, scope in nodes if scope == REQUEST_PATH and _sets_auth(node)]
    problems = set()
    if not guards:
        problems.add("missing")
    if len(guards) > 1 or sorted(settings) != guards:
        problems.add("extra")
    return problems


# The pre-3.177 inline form, used to rebuild a regression in a copy of the source.
OLD_INLINE = ('headers = {\n'
              '            "Authorization": f"Basic {self.intervals_auth}",\n'
              '            "Accept": "application/json"\n'
              '        }')
HELPER_LINE = "headers = self._intervals_headers()"
BARE_REQUEST = "self._intervals_request(url, headers=headers, timeout=30)"
# v3.178 netrc guard (a whole line at method-body indent, so the 3.177 nested line
# never matches) and the attachment-only placement it replaced.
NETRC_GUARD = '\n        kwargs["auth"] = lambda prepared: prepared\n'
ATTACHMENT_COOKIES = '            kwargs.pop("cookies", None)\n'
NESTED_GUARD = '            kwargs["auth"] = lambda prepared: prepared\n'
BUDGET_REDIRECTS = ('# No automatic redirects: a second send must never escape admission.\n'
                    '        kwargs["allow_redirects"] = False')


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

    def test_checker_catches_auth_passed_to_requests_directly(self):
        found = find_auth_header_violations(self.mutated(
            BARE_REQUEST, 'requests.get(url, headers=headers, auth=("API_KEY", "x"), timeout=30)'))
        self.assertEqual([rule for _, _, rule in found], ["D"], found)

    def test_checker_catches_auth_set_in_the_shared_budget(self):
        found = find_auth_header_violations(self.mutated(
            BUDGET_REDIRECTS, BUDGET_REDIRECTS + '\n        kwargs["auth"] = None'))
        self.assertEqual([(rule, scope) for _, scope, rule in found],
                         [("D", "RequestBudget.request")], found)

    # v3.178: one unconditional no-op auth in the request path keeps netrc away.

    def test_request_path_sets_one_no_op_auth_for_every_send(self):
        self.assertEqual(netrc_guard_problems(self.source), set(),
                         "_intervals_request no longer sets one no-op auth for every send, "
                         "so a ~/.netrc entry can replace the Intervals.icu API key")

    def test_guard_checker_catches_the_3177_attachment_only_placement(self):
        self.assertEqual(self.source.count(ATTACHMENT_COOKIES), 1, "the mutation anchor moved")
        moved = self.mutated(NETRC_GUARD, "\n").replace(
            ATTACHMENT_COOKIES, ATTACHMENT_COOKIES + NESTED_GUARD, 1)
        self.assertEqual(netrc_guard_problems(moved), {"missing", "extra"})

    def test_guard_checker_catches_a_credential_tuple(self):
        found = netrc_guard_problems(self.mutated(
            NETRC_GUARD, '\n        kwargs["auth"] = ("API_KEY", "x")\n'))
        self.assertEqual(found, {"missing", "extra"})

    def test_guard_checker_catches_a_later_override(self):
        found = netrc_guard_problems(self.mutated(
            NETRC_GUARD, NETRC_GUARD + '        if attachment:\n'
                                       '            kwargs["auth"] = ("API_KEY", "x")\n'))
        self.assertEqual(found, {"extra"})


# ── 3. a netrc entry cannot replace the key ──────────────────────────────────

# Synthetic netrc credential and its pinned header, base64("netrc-user:netrc-secret").
NETRC_HEADER = "Basic bmV0cmMtdXNlcjpuZXRyYy1zZWNyZXQ="
ATTACHMENT_HOST = "files.example.invalid"
NETRC_TEXT = (f"machine intervals.icu login netrc-user password netrc-secret\n"
              f"machine {ATTACHMENT_HOST} login netrc-user password netrc-secret\n")

PUSH_URL = "https://intervals.icu/api/v1/athlete/i000000"
PUSH_HEADERS = {"Authorization": KNOWN_KEYS[KEY], "Content-Type": "application/json",
                "Accept": "application/json"}
PUSH_PAYLOAD = {"name": "synthetic"}
# Every IntervalsPush method that sends: (method, call, JSON body).
PUSH_CALLS = {
    "_get": ("GET", lambda p: p._get("events", {"oldest": "2026-01-01"}), None),
    "_get_raw": ("GET", lambda p: p._get_raw(PUSH_URL), None),
    "_post": ("POST", lambda p: p._post("events", PUSH_PAYLOAD), PUSH_PAYLOAD),
    "_post_raw": ("POST", lambda p: p._post_raw(PUSH_URL + "/events", PUSH_PAYLOAD), PUSH_PAYLOAD),
    "_put": ("PUT", lambda p: p._put("events/1", PUSH_PAYLOAD), PUSH_PAYLOAD),
    "_put_raw": ("PUT", lambda p: p._put_raw(PUSH_URL + "/events/1", PUSH_PAYLOAD), PUSH_PAYLOAD),
    "_delete": ("DELETE", lambda p: p._delete("events/1"), None),
}


def wire_response(status=200, body=b"[]", headers=None):
    out = requests.Response()
    out.status_code = status
    out._content = body
    out._content_consumed = True
    out.headers.update(headers or {})
    return out


@contextlib.contextmanager
def real_requests(netrc_text, replies=()):
    """
    Real requests verbs and request preparation, netrc lookup included, down to
    Session.send, which records each prepared request and sends nothing.

    NETRC always points into a temporary directory, so a real ~/.netrc is never
    read. netrc_text=None leaves that file missing: no netrc entry at all.
    """
    sent, replies = [], list(replies)

    def boundary(session, prepared, **kwargs):
        sent.append(prepared)
        return replies.pop(0) if replies else wire_response()

    with tempfile.TemporaryDirectory() as tmpdir, contextlib.ExitStack() as stack:
        netrc_path = Path(tmpdir) / "netrc"
        if netrc_text is not None:
            netrc_path.write_text(netrc_text, encoding="utf-8")
            netrc_path.chmod(0o600)
        stack.enter_context(mock.patch.dict(os.environ, {"NETRC": str(netrc_path)}))
        stack.enter_context(mock.patch.object(requests.sessions.Session, "send", boundary))
        for verb in ("get", "post", "put", "delete"):
            stack.enter_context(mock.patch.object(requests, verb, getattr(requests.api, verb)))
        stack.enter_context(mock.patch.object(push_mod, "_requests", requests))
        yield sent


def headers_only_reference(prepared, headers, payload=None):
    """
    The same request prepared the 3.177 / push.py 0.8 way: headers=, no auth, and
    no netrc entry (NETRC names a missing temporary file, never a real home file).
    """
    with tempfile.TemporaryDirectory() as tmpdir, \
            mock.patch.dict(os.environ, {"NETRC": str(Path(tmpdir) / "netrc")}), \
            requests.Session() as session:
        return session.prepare_request(requests.Request(
            prepared.method, prepared.url, headers=headers, json=payload))


class TestNetrcCannotReplaceTheKey(unittest.TestCase):
    def sync_sends(self, call, netrc_text):
        with tempfile.TemporaryDirectory() as tmpdir, real_requests(netrc_text) as sent:
            s = make_sync(tmpdir)
            with mock.patch.object(sync_mod.time, "sleep"):
                try:
                    call(s)
                except requests.exceptions.RequestException:
                    pass  # only the requests that were prepared matter here
        return sent

    def push_sends(self, method, call, netrc_text):
        with tempfile.TemporaryDirectory() as tmpdir, real_requests(netrc_text) as sent:
            p = push_mod.IntervalsPush("i000000", KEY, data_dir=tmpdir)
            reserve = p.request_budget.reserve_write() if method != "GET" else contextlib.nullcontext()
            with reserve:
                call(p)
        return sent

    def test_control_the_fixture_replaces_a_header_sent_without_auth(self):
        # The 3.177 call shape under the same fixture sends the netrc credential, so
        # the tests below cannot pass because the netrc file was never read.
        with real_requests(NETRC_TEXT) as sent:
            requests.get(PUSH_URL, headers=EXPECTED_HEADERS, timeout=30, allow_redirects=False)
        self.assertEqual([p.headers["Authorization"] for p in sent], [NETRC_HEADER])

    def test_every_sync_read_site_sends_the_api_key_despite_netrc(self):
        for name, call in TestEverySiteSendsTheSameHeaders.SITE_CALLS.items():
            with self.subTest(site=name):
                sent = self.sync_sends(call, NETRC_TEXT)
                self.assertGreaterEqual(len(sent), 1, f"{name} sent no request")
                for prepared in sent:
                    self.assertEqual(prepared.headers.get("Authorization"), KNOWN_KEYS[KEY],
                                     f"{name}: a netrc entry replaced the Intervals.icu API key")

    def test_without_netrc_every_sync_read_site_sends_the_3177_request(self):
        for name, call in TestEverySiteSendsTheSameHeaders.SITE_CALLS.items():
            with self.subTest(site=name):
                sent = self.sync_sends(call, None)
                self.assertGreaterEqual(len(sent), 1, f"{name} sent no request")
                for prepared in sent:
                    self.assertEqual(wire(prepared),
                                     wire(headers_only_reference(prepared, EXPECTED_HEADERS)),
                                     f"{name}: the request on the wire changed without netrc")

    def test_attachment_hops_stay_anonymous_despite_netrc(self):
        replies = [wire_response(302, b"", {"Location": f"https://{ATTACHMENT_HOST}/route.gpx"}),
                   wire_response(200, b"synthetic, not a route")]
        with tempfile.TemporaryDirectory() as tmpdir, real_requests(NETRC_TEXT, replies) as sent:
            make_sync(tmpdir)._download_and_parse_route("https://intervals.icu/route.gpx", "route.gpx")
        self.assertEqual([urlsplit(p.url).hostname for p in sent], ["intervals.icu", ATTACHMENT_HOST])
        for prepared in sent:
            self.assertNotIn("Authorization", prepared.headers,
                             "a netrc entry added credentials to an attachment hop")

    def test_push_table_covers_every_send_site(self):
        tree = ast.parse(Path(PUSH_PATH).read_text(encoding="utf-8"))
        scopes = {scope for node, scope in _scoped_nodes(tree) if _is_intervals_request(node)}
        self.assertEqual(scopes, {"IntervalsPush." + name for name in PUSH_CALLS})

    def test_every_push_send_site_sends_the_api_key_despite_netrc(self):
        for name, (method, call, _) in PUSH_CALLS.items():
            with self.subTest(site=name):
                sent = self.push_sends(method, call, NETRC_TEXT)
                self.assertEqual([p.method for p in sent], [method], f"{name} sent other requests")
                self.assertEqual(sent[0].headers.get("Authorization"), KNOWN_KEYS[KEY],
                                 f"push.py {name}: a netrc entry replaced the Intervals.icu API key")

    def test_without_netrc_every_push_send_site_sends_the_08_request(self):
        for name, (method, call, payload) in PUSH_CALLS.items():
            with self.subTest(site=name):
                sent = self.push_sends(method, call, None)
                self.assertEqual([p.method for p in sent], [method], f"{name} sent other requests")
                self.assertEqual(wire(sent[0]),
                                 wire(headers_only_reference(sent[0], PUSH_HEADERS, payload)),
                                 f"push.py {name}: the request on the wire changed without netrc")


if __name__ == "__main__":
    unittest.main()
