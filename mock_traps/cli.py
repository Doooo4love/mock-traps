"""Scan Python tests for mock mistakes that test nothing.

The test was green. That was the problem: it was green no
matter what the code did. It patched ``app.mailer.send_email``
while the module under test had already bound its own reference
with ``from app.mailer import send_email``, so the real function
ran (or nothing ran) and the mock recorded a call that never
happened. Or it asserted with a typo -- ``mock.was_called()`` --
which on an unspec'd mock just creates another mock attribute
and returns it, truthy, forever. Or ``assert mock.send.called``
was missing its parentheses in spirit: ``assert mock.assert_called``
checks that a method object exists, which it always does. Or the
patcher was created and never started, the ``AsyncMock`` was a
plain ``Mock`` whose return value cannot be awaited, the
exception was assigned to ``return_value`` instead of
``side_effect`` so the code under test received a ``ValueError``
instance as a perfectly ordinary result, and the assertion after
``reset_mock()`` proved, with great confidence, that a freshly
reset mock had not been called since the reset.

mock-traps parses Python source with the standard library
``ast`` module and flags the shapes that produce those tests,
explaining in plain English what ``unittest.mock`` actually
does and what to write instead: patch where the name is looked
up, not where it was defined; give mocks a ``spec`` (or
``spec_set``, or ``autospec=True``) so typos raise instead of
auto-creating attributes; assert on ``call_count``/``called``
comparisons rather than the truthiness of an auto-created
attribute; ``start()`` what you create and ``stop()`` what you
start; use ``AsyncMock`` for coroutines; put exceptions in
``side_effect``. Point it at files, a directory, or stdin.
Standard-library Python 3.9+, no dependencies, and it never
imports or executes the code it scans.

It is a focused trap-finder, not a type checker or a linter.
It does not know your types, follows no imports into other
files, and tracks mock variables by name within one file. That
is a heuristic, stated plainly in the README: a variable called
``mock_client``, assigned from ``MagicMock()``, or bound by a
``@patch`` decorator is treated as a mock, and a mock hiding
behind a name like ``fake`` with no assignment in the file is
invisible. The alternative, flagging every attribute access
that starts with ``assert_``, would make the tool useless on
ordinary test code, so the narrowing is deliberate.
"""

import argparse
import ast
import json
import os
import sys
from typing import Dict, List, NamedTuple, Optional, Set

__version__ = "0.1.0"

SEVERITY_RANK = {"error": 0, "warning": 1, "info": 2}


class Finding(NamedTuple):
    file: str
    line: int
    col: int
    severity: str  # "error", "warning" or "info"
    code: str  # stable rule code, e.g. "MT004"
    message: str

    def __str__(self):
        return "%s:%d:%d: %s %s: %s" % (
            self.file, self.line, self.col, self.severity,
            self.code, self.message)

    def as_dict(self):
        return {"file": self.file, "line": self.line,
                "col": self.col, "severity": self.severity,
                "code": self.code, "message": self.message}


# ------------------------------------------------------------------
# Name classification. Detection is name- and shape-based only:
# the tool has no types and follows no imports into other files,
# so it leans on the names mock code conventionally uses.
# ------------------------------------------------------------------

MOCK_CLASSES = {
    "Mock", "MagicMock", "AsyncMock", "NonCallableMock",
    "NonCallableMagicMock", "PropertyMock",
}
PLAIN_MOCK_CLASSES = {"Mock", "NonCallableMock", "PropertyMock"}
MAGIC_MOCK_CLASSES = {"MagicMock", "NonCallableMagicMock"}
KNOWN_ASSERTS = {
    "assert_called", "assert_called_once", "assert_called_with",
    "assert_called_once_with", "assert_any_call",
    "assert_has_calls", "assert_not_called",
    "assert_awaited", "assert_awaited_once",
    "assert_awaited_with", "assert_awaited_once_with",
    "assert_any_await", "assert_has_awaits",
    "assert_not_awaited",
}
AWAIT_ASSERTS = {a for a in KNOWN_ASSERTS if "await" in a}
CALL_ASSERTS = KNOWN_ASSERTS - AWAIT_ASSERTS
# Spellings that look like assertions but are not; on an
# unspec'd mock several of these silently auto-create.
BAD_ASSERT_ALIASES = {
    "was_called", "verify_called", "expect_called",
    "check_called", "called_once", "called_times",
    "assert_call_count", "assert_called_times",
    "assert_was_called", "assert_called_with_once",
    "called_once_with", "called_with",
}
# Attributes whose truthiness is a real check, not auto-created.
SAFE_TRUTHY_ATTRS = {"called", "call_count", "await_count"}
EXCEPTION_NAMES = {
    "Exception", "ValueError", "TypeError", "KeyError",
    "IndexError", "RuntimeError", "OSError", "IOError",
    "FileNotFoundError", "PermissionError", "TimeoutError",
    "ConnectionError", "AttributeError", "AssertionError",
    "NotImplementedError", "StopIteration", "ImportError",
    "LookupError", "ArithmeticError", "ZeroDivisionError",
}
TYPO_KWARGS = {
    "autospec", "return_values", "returnvalue", "side_effects",
    "sideeffects", "specs", "spec_sets", "wrap", "unsafee",
    "return_val", "side_effec",
}
BUILTIN_NAMES = {
    "open", "print", "input", "len", "range", "list", "dict",
    "set", "str", "int", "float", "bool", "type", "id",
    "sorted", "sum", "min", "max", "abs", "repr", "hash",
}
SKIP_DIRS = {".git", "__pycache__", "venv", ".venv", ".tox",
             "node_modules", ".mypy_cache", ".pytest_cache",
             ".eggs", "build", "dist"}


def _str_literal(node):
    if isinstance(node, ast.Constant) and \
            isinstance(node.value, str):
        return node.value
    return None


def _dotted(node):
    """Dotted name of an expression: 'mock_client.send'."""
    parts = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _root_name(node):
    cur = node
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def _keyword(node, name):
    for kw in node.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _has_keyword(node, name):
    return any(kw.arg == name for kw in node.keywords)


def _is_true_literal(node):
    return isinstance(node, ast.Constant) and node.value is True


def _is_none_literal(node):
    return isinstance(node, ast.Constant) and node.value is None


class _Scanner:
    def __init__(self, text, filename):
        self.text = text
        self.filename = filename
        self.findings = []
        self._seen = set()
        self.tree = None
        self.parents = {}
        self.functions = []
        # local name -> (module, original name)
        self.from_imports = {}
        # local name -> dotted module
        self.imported_modules = {}
        # local constructor name -> canonical mock name
        self.mock_names = {}
        self.defined_names = set()
        # variable name -> kind: mock/magic/async/patch/mock_open
        self.var_kind = {}
        self.spec_vars = set()       # Mock(spec=...) variables
        self.side_effect_len = {}    # dotted -> list length
        self.mock_result_vars = set()
        self.decorator_params = set()
        self.patch_context_vars = {}  # name -> patch target str

    # -- plumbing --------------------------------------------------

    def add(self, node, severity, code, message):
        line = getattr(node, "lineno", 1) or 1
        col = (getattr(node, "col_offset", 0) or 0) + 1
        key = (line, col, code)
        if key in self._seen:
            return
        self._seen.add(key)
        self.findings.append(Finding(self.filename, line, col,
                                     severity, code, message))

    def run(self):
        try:
            self.tree = ast.parse(self.text)
        except SyntaxError as exc:
            self.findings.append(Finding(
                self.filename, exc.lineno or 1,
                exc.offset or 1, "error", "MT001",
                "syntax-error: the file does not parse (%s), "
                "so nothing in it was scanned; a test file "
                "that does not parse collects zero tests and "
                "can still look green in a summary that only "
                "counts failures" % (exc.msg or "invalid syntax")))
            return self.findings
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
            if isinstance(node, (ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
                self.functions.append(node)
                self.defined_names.add(node.name)
            elif isinstance(node, ast.ClassDef):
                self.defined_names.add(node.name)
        self._collect_imports()
        self._collect_variables()
        self._check_calls_and_assignments()
        self._check_asserts()
        self._check_patchers()
        self._check_decorators()
        self._check_sequences()
        self._check_unreachable()
        self.findings.sort(
            key=lambda f: (f.line, f.col,
                           SEVERITY_RANK.get(f.severity, 3),
                           f.code))
        return self.findings

    def enclosing_function(self, node):
        cur = self.parents.get(node)
        while cur is not None:
            if isinstance(cur, (ast.FunctionDef,
                                ast.AsyncFunctionDef)):
                return cur
            cur = self.parents.get(cur)
        return None

    # -- collection ------------------------------------------------

    def _collect_imports(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or \
                        alias.name.split(".")[0]
                    self.imported_modules[local] = alias.name
                    if alias.name in ("unittest.mock", "mock"):
                        self.imported_modules[local] = \
                            "unittest.mock"
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                for alias in node.names:
                    local = alias.asname or alias.name
                    self.from_imports[local] = (module, alias.name)
                    if module in ("unittest.mock", "mock",
                                  "pytest_mock") or \
                            alias.name in MOCK_CLASSES or \
                            alias.name in ("patch", "mock_open",
                                           "create_autospec",
                                           "call", "ANY", "spy"):
                        self.mock_names[local] = alias.name

    def canonical(self, node):
        """Canonical mock name for a call's function, or None.

        Recognizes Mock()/patch() by literal name (handy for
        snippets), imported aliases, and mock.Mock() /
        unittest.mock.patch() attribute forms.
        """
        func = node.func if isinstance(node, ast.Call) else node
        if isinstance(func, ast.Name):
            if func.id in self.mock_names:
                return self.mock_names[func.id]
            if func.id in MOCK_CLASSES or func.id in (
                    "patch", "mock_open", "create_autospec"):
                if func.id not in self.defined_names:
                    return func.id
            return None
        if isinstance(func, ast.Attribute):
            dotted = _dotted(func)
            if dotted:
                parts = dotted.split(".")
                if parts[-1] in MOCK_CLASSES or parts[-1] in (
                        "patch", "mock_open", "create_autospec"):
                    root = parts[0]
                    if root in ("mock", "unittest") or \
                            self.imported_modules.get(root) == \
                            "unittest.mock" or \
                            "mock" in root:
                        return parts[-1]
                if len(parts) >= 2 and parts[-2] == "patch" and \
                        parts[-1] in ("object", "dict", "multiple"):
                    return "patch." + parts[-1]
            # patch.object(...) where patch is imported/aliased
            if isinstance(func.value, ast.Name) and \
                    self.canonical(func.value) == "patch" and \
                    func.attr in ("object", "dict", "multiple"):
                return "patch." + func.attr
        return None

    def is_patch_call(self, node):
        return isinstance(node, ast.Call) and \
            self.canonical(node) in (
                "patch", "patch.object", "patch.dict",
                "patch.multiple")

    def patch_target(self, node):
        """String target of patch('a.b.c'), else None."""
        if self.canonical(node) == "patch" and node.args:
            return _str_literal(node.args[0])
        return None

    def _kind_of_value(self, value):
        if not isinstance(value, ast.Call):
            return None
        canon = self.canonical(value)
        if canon in PLAIN_MOCK_CLASSES:
            return "mock"
        if canon in MAGIC_MOCK_CLASSES:
            return "magic"
        if canon == "AsyncMock":
            return "async"
        if canon == "mock_open":
            return "mock_open"
        if canon == "create_autospec":
            return "mock"
        if self.is_patch_call(value):
            return "patcher"
        return None

    def _collect_variables(self):
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                if value is None:
                    continue
                targets = node.targets if isinstance(
                    node, ast.Assign) else [node.target]
                kind = self._kind_of_value(value)
                for target in targets:
                    if isinstance(target, ast.Name):
                        if kind:
                            self.var_kind[target.id] = kind
                            if isinstance(value, ast.Call) and \
                                    _has_keyword(value, "spec") and \
                                    not _has_keyword(
                                        value, "spec_set"):
                                self.spec_vars.add(target.id)
                            self._record_side_effect_len(
                                target.id, value)
                        elif isinstance(value, ast.Call) and \
                                self._is_mockish_expr(value.func):
                            self.mock_result_vars.add(target.id)
                    elif isinstance(target, ast.Attribute):
                        dotted = _dotted(target)
                        if dotted and target.attr == "side_effect":
                            self._record_side_effect_len(
                                dotted.rsplit(".side_effect", 1)[0],
                                value, direct=True)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is None or \
                            not isinstance(item.context_expr,
                                           ast.Call):
                        continue
                    if not isinstance(item.optional_vars,
                                      ast.Name):
                        continue
                    name = item.optional_vars.id
                    call = item.context_expr
                    if self.is_patch_call(call):
                        self.var_kind[name] = \
                            self._patch_context_kind(call)
                        target = self.patch_target(call)
                        if target:
                            self.patch_context_vars[name] = target
                    elif self.canonical(call) == "mock_open":
                        self.var_kind[name] = "mock_open"
            elif isinstance(node, (ast.FunctionDef,
                                   ast.AsyncFunctionDef)):
                patches = [d for d in node.decorator_list
                           if isinstance(d, ast.Call)
                           and self.is_patch_call(d)
                           and not _has_keyword(d, "new")]
                if patches:
                    params = self._params(node)
                    for param in params[-len(patches):] \
                            if len(params) >= len(patches) \
                            else params:
                        self.decorator_params.add(param)
                        self.var_kind.setdefault(param, "patch")

    def _record_side_effect_len(self, dotted, value, direct=False):
        seq = None
        if direct and isinstance(value, (ast.List, ast.Tuple)):
            seq = value
        elif isinstance(value, ast.Call):
            kw = _keyword(value, "side_effect")
            if isinstance(kw, (ast.List, ast.Tuple)):
                seq = kw
        if seq is not None:
            self.side_effect_len[dotted] = len(seq.elts)

    def _patch_context_kind(self, call):
        new_callable = _keyword(call, "new_callable")
        if new_callable is not None:
            name = _dotted(new_callable) or ""
            last = name.rsplit(".", 1)[-1]
            if last == "AsyncMock":
                return "async"
            if last in MAGIC_MOCK_CLASSES:
                return "magic"
            if last in PLAIN_MOCK_CLASSES:
                return "mock"
        new = _keyword(call, "new")
        if isinstance(new, ast.Call):
            return self._kind_of_value(new) or "patch"
        return "patch"

    def _params(self, func):
        args = func.args
        names = [a.arg for a in
                 list(getattr(args, "posonlyargs", [])) +
                 list(args.args)]
        if names and names[0] in ("self", "cls"):
            names = names[1:]
        names += [a.arg for a in args.kwonlyargs]
        return names

    def _is_mockish_expr(self, node):
        dotted = _dotted(node)
        if dotted:
            root = dotted.split(".")[0]
            if root in self.var_kind or \
                    root in self.decorator_params:
                return True
            return any("mock" in part.lower()
                       for part in dotted.split("."))
        if isinstance(node, ast.Call):
            return self._is_mockish_expr(node.func)
        return False

    def _known_kind(self, node):
        root = _root_name(node)
        return self.var_kind.get(root) if root else None

    # -- main call / assignment checks -----------------------------

    def _check_calls_and_assignments(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                self._check_call(node)
            elif isinstance(node, (ast.Assign, ast.AnnAssign,
                                   ast.AugAssign)):
                self._check_assignment(node)
            elif isinstance(node, ast.Await):
                self._check_await(node)
            elif isinstance(node, ast.Compare):
                self._check_compare(node)
            elif isinstance(node, ast.For):
                self._check_iteration(node.iter, node)
            elif isinstance(node, ast.Delete):
                for target in node.targets:
                    if self._is_environ_subscript(target):
                        self._environ_mutation(node)

    def _check_call(self, node):
        canon = self.canonical(node)
        func = node.func
        attr = func.attr if isinstance(func, ast.Attribute) \
            else None

        # MT004 / MT019 / MT020: assertion method spellings.
        if attr and isinstance(func, ast.Attribute):
            receiver = func.value
            if self._is_mockish_expr(receiver):
                if attr in BAD_ASSERT_ALIASES or (
                        attr.startswith("assert_") and
                        attr not in KNOWN_ASSERTS):
                    self.add(
                        node, "error", "MT004",
                        "assert-method-typo: %s() is not a mock "
                        "assertion method (the real ones are "
                        "assert_called, assert_called_once_with, "
                        "assert_any_call, assert_has_calls, "
                        "assert_not_called, assert_awaited...); "
                        "on an unspec'd or unsafe mock this "
                        "auto-creates an attribute and passes "
                        "without checking anything, and on a "
                        "modern Mock it raises AttributeError "
                        "instead of asserting. Fix the spelling, "
                        "and give the mock a spec so the next "
                        "typo fails at setup" % attr)
                elif attr in AWAIT_ASSERTS and \
                        self._known_kind(receiver) in (
                            "mock", "magic"):
                    self.add(
                        node, "error", "MT019",
                        "assert-awaited-on-sync-mock: %s() on a "
                        "plain Mock/MagicMock, which records "
                        "calls but has no await tracking; the "
                        "attribute is not a real assertion on "
                        "this mock type. Use AsyncMock for "
                        "coroutine functions, then assert_awaited "
                        "actually proves the await happened"
                        % attr)
                elif attr in CALL_ASSERTS and \
                        self._known_kind(receiver) == "async":
                    self.add(
                        node, "warning", "MT020",
                        "assert-called-on-async-mock: %s() on an "
                        "AsyncMock proves the function was "
                        "called, not that the coroutine it "
                        "returned was ever awaited; code that "
                        "forgets the await still passes. Use "
                        "the assert_awaited* family"
                        % attr)

        # MT003: no spec / autospec.
        if canon in MOCK_CLASSES:
            if not _has_keyword(node, "spec") and \
                    not _has_keyword(node, "spec_set"):
                self.add(
                    node, "info", "MT003",
                    "mock-without-spec: %s() with no spec, "
                    "spec_set or autospec accepts any attribute, "
                    "so a typo'd method name in the code under "
                    "test (or in an assertion) auto-creates a "
                    "child mock instead of failing. Pass "
                    "spec=TheRealClass, spec_set= for the "
                    "stricter version, or create_autospec(...)"
                    % canon)
            self._check_mock_kwargs(node, canon)
        elif canon in ("patch", "patch.object"):
            if not any(_has_keyword(node, k) for k in
                       ("autospec", "spec", "spec_set", "new",
                        "new_callable")):
                self.add(
                    node, "info", "MT003",
                    "mock-without-spec: patch() without "
                    "autospec=True (or spec/spec_set) replaces "
                    "the target with a MagicMock that accepts "
                    "any attribute and any call signature, so "
                    "renamed methods and wrong arguments pass. "
                    "autospec=True checks the signature too")
            self._check_patch_call(node, canon)
        elif canon == "patch.dict":
            self._check_patch_dict(node)
        elif canon == "mock_open":
            read_data = _keyword(node, "read_data")
            if isinstance(read_data, (ast.List, ast.Dict)) or \
                    (isinstance(read_data, ast.Constant) and
                     isinstance(read_data.value,
                                (int, float, bool))):
                self.add(
                    node, "error", "MT022",
                    "mock-open-read-data-type: mock_open("
                    "read_data=...) takes a str (or bytes); a "
                    "number/list/dict makes read() return that "
                    "object, so code doing text processing on "
                    "the 'file contents' is tested against a "
                    "value no real file produces")

        # side_effect / return_value in constructor kwargs.
        if canon in MOCK_CLASSES or canon in (
                "patch", "patch.object"):
            self._check_config_kwargs(node)

        # MT043: list()/tuple()/sorted() over a MagicMock.
        if isinstance(func, ast.Name) and func.id in (
                "list", "tuple", "set", "sorted", "frozenset") \
                and node.args:
            self._check_iteration(node.args[0], node)

        # MT025: os.environ.update/setdefault/pop, os.putenv.
        dotted = _dotted(func)
        if dotted in ("os.environ.update",
                      "os.environ.setdefault",
                      "os.environ.pop", "os.putenv",
                      "environ.update", "environ.setdefault"):
            self._environ_mutation(node)

        # assertTrue/assertFalse on a mock attribute (MT006),
        # assertEqual tautology (MT013).
        if attr in ("assertTrue", "assertFalse") and node.args:
            self._check_truthiness(node.args[0], node)
        if attr in ("assertEqual", "assertEquals") and \
                len(node.args) >= 2:
            self._check_tautology_pair(node.args[0],
                                       node.args[1], node)

    def _check_mock_kwargs(self, node, canon):
        for kw in node.keywords:
            if kw.arg is None:
                continue
            if kw.arg in TYPO_KWARGS or (
                    kw.arg.startswith(("return_", "side_",
                                        "spec_")) and
                    kw.arg not in ("return_value",
                                   "side_effect", "spec_set")):
                self.add(
                    node, "error", "MT027",
                    "mock-kwarg-typo: %s(%s=...) does not "
                    "configure the mock; unknown keyword "
                    "arguments to a Mock constructor just set "
                    "an attribute of that name, so this looks "
                    "like configuration and does nothing "
                    "(autospec belongs to patch()/create_"
                    "autospec, not Mock()). The real names are "
                    "return_value, side_effect, spec, "
                    "spec_set, wraps, name, unsafe"
                    % (canon, kw.arg))
            if kw.arg == "unsafe" and _is_true_literal(kw.value):
                self.add(
                    node, "warning", "MT037",
                    "unsafe-mock: unsafe=True re-enables "
                    "auto-creating assert_* attributes, which "
                    "is exactly the guard that catches "
                    "assert_called_once_withh() typos; a "
                    "misspelled assertion on this mock passes "
                    "silently. Drop unsafe unless the object "
                    "being mocked really has assert_* methods, "
                    "and then use a spec")
        if _has_keyword(node, "wraps") and (
                _has_keyword(node, "return_value") or
                _has_keyword(node, "side_effect")):
            self.add(
                node, "warning", "MT034",
                "wraps-with-return-value: wraps= and "
                "return_value=/side_effect= are both set; the "
                "configured return value wins and the wrapped "
                "function's result is discarded, so the test "
                "is not exercising the real function it looks "
                "like it wraps. Keep one: wraps alone for a "
                "spy, return_value/side_effect alone for a "
                "stub")

    def _check_config_kwargs(self, node):
        return_value = _keyword(node, "return_value")
        side_effect = _keyword(node, "side_effect")
        if return_value is not None:
            self._check_return_value_exception(return_value, node)
        if side_effect is not None:
            self._check_side_effect_literal(side_effect, node)
        if return_value is not None and \
                side_effect is not None and \
                not _is_none_literal(side_effect):
            self.add(
                node, "warning", "MT017",
                "return-value-and-side-effect: both are "
                "configured; when side_effect is set it "
                "decides the outcome and return_value is "
                "only used if side_effect returns DEFAULT, "
                "so one of these two lines is dead "
                "configuration that will mislead the next "
                "reader. Keep the one that runs")

    def _is_exception_expr(self, node):
        if isinstance(node, ast.Name):
            return node.id in EXCEPTION_NAMES or \
                node.id.endswith(("Error", "Exception"))
        if isinstance(node, ast.Call):
            name = _dotted(node.func) or ""
            last = name.rsplit(".", 1)[-1]
            return last in EXCEPTION_NAMES or \
                last.endswith(("Error", "Exception"))
        return False

    def _check_return_value_exception(self, value, node):
        if self._is_exception_expr(value):
            self.add(
                node, "warning", "MT014",
                "return-value-is-exception: an exception "
                "assigned to return_value is returned as an "
                "ordinary result, not raised; the code under "
                "test happily processes a ValueError instance "
                "and the error path is never taken. Use "
                "side_effect=TheError(...) to raise")

    def _check_side_effect_literal(self, value, node):
        if isinstance(value, ast.Constant) and \
                isinstance(value.value, (int, float, bool)):
            self.add(
                node, "error", "MT015",
                "side-effect-invalid-literal: side_effect "
                "must be a callable, an exception, or an "
                "iterable of results; a number/bool raises "
                "TypeError ('object is not an iterator') when "
                "the mock is called, far from the setup line "
                "that caused it. For a plain result use "
                "return_value=")
        elif isinstance(value, ast.Constant) and \
                isinstance(value.value, (str, bytes)) or \
                isinstance(value, ast.Dict):
            self.add(
                node, "warning", "MT016",
                "side-effect-string-or-dict: side_effect is "
                "iterated one item per call, so a string "
                "yields its characters ('o', then 'k', then "
                "StopIteration) and a dict yields its keys; "
                "if the intent was 'return this value', that "
                "is return_value=, and for a sequence of "
                "results wrap it in a list")

    def _check_patch_call(self, node, canon):
        # MT033: conflicting options (all raise at patch time).
        conflicts = []
        if _has_keyword(node, "new") and \
                _has_keyword(node, "new_callable"):
            conflicts.append("new and new_callable")
        if _has_keyword(node, "new") and \
                _has_keyword(node, "autospec"):
            conflicts.append("new and autospec")
        if _has_keyword(node, "autospec") and (
                _has_keyword(node, "spec") or
                _has_keyword(node, "spec_set")):
            conflicts.append("autospec and spec/spec_set")
        if _has_keyword(node, "spec") and \
                _has_keyword(node, "spec_set"):
            conflicts.append("spec and spec_set")
        if conflicts:
            self.add(
                node, "error", "MT033",
                "patch-conflicting-options: patch() got %s "
                "together, which raises TypeError/ValueError "
                "when the patcher starts; the test errors in "
                "setup rather than testing anything. Pick "
                "one way to build the replacement"
                % " and ".join(conflicts))
        # MT011: create=True.
        create = _keyword(node, "create")
        if create is not None and _is_true_literal(create):
            self.add(
                node, "warning", "MT011",
                "patch-create-true: create=True patches an "
                "attribute that does not exist, which hides "
                "exactly the typo or rename patch() would "
                "otherwise catch with AttributeError; after "
                "the test the invented attribute is deleted "
                "and the code under test never saw it. Only "
                "keep create=True for attributes genuinely "
                "created at runtime, and say so in a comment")
        if canon == "patch":
            self._check_patch_target(node)
        else:  # patch.object
            if node.args and isinstance(node.args[0],
                                        ast.Constant) and \
                    isinstance(node.args[0].value, str):
                self.add(
                    node, "error", "MT032",
                    "patch-target-malformed: patch.object() "
                    "takes the actual object, not a string; "
                    "patch.object(%r, ...) raises TypeError. "
                    "Use patch('module.attr') for a string "
                    "target, or import the object and pass it"
                    % node.args[0].value)
            elif len(node.args) < 2 and \
                    not _has_keyword(node, "attribute"):
                self.add(
                    node, "error", "MT032",
                    "patch-target-malformed: patch.object() "
                    "needs the object and the attribute name; "
                    "with one argument it raises TypeError "
                    "instead of patching anything")
            elif len(node.args) >= 2:
                attr_name = _str_literal(node.args[1])
                if attr_name and attr_name.startswith("_") \
                        and not attr_name.startswith("__"):
                    self._private_internal(node, attr_name)

    def _check_patch_target(self, node):
        if not node.args:
            self.add(
                node, "error", "MT032",
                "patch-target-malformed: patch() with no "
                "target patches nothing and raises TypeError; "
                "give it the dotted path where the name is "
                "looked up, e.g. patch('app.service.send')")
            return
        first = node.args[0]
        target = _str_literal(first)
        if target is None:
            if isinstance(first, (ast.Attribute, ast.Constant,
                                  ast.List, ast.Tuple,
                                  ast.Dict)):
                self.add(
                    node, "error", "MT032",
                    "patch-target-malformed: patch() takes a "
                    "dotted string like 'app.service.send', "
                    "not the object itself; passing the object "
                    "raises TypeError ('Need a valid target "
                    "to patch'). For an object you already "
                    "have, use patch.object(obj, 'attr')")
            return
        if "." not in target:
            self.add(
                node, "error", "MT032",
                "patch-target-malformed: patch(%r) has no "
                "dot, so there is no module to look the "
                "attribute up on and patch raises TypeError. "
                "Patch where it is used: patch('app.service."
                "%s') or patch('builtins.%s')"
                % (target, target, target))
            return
        module_part, _, last = target.rpartition(".")
        # MT012: builtins.
        if module_part in ("builtins", "__builtin__"):
            self.add(
                node, "warning", "MT012",
                "patch-builtins-global: patching "
                "builtins.%s replaces it for the whole "
                "process, including the test framework and "
                "every library that happens to run during "
                "the test, which makes failures appear in "
                "unrelated code. Patch it where it is looked "
                "up (patch('app.service.%s') if that module "
                "imported it, or monkeypatch) when you can"
                % (last, last))
        # MT026: patching the datetime class itself.
        if target in ("datetime.datetime", "datetime.date"):
            self.add(
                node, "warning", "MT026",
                "patch-datetime-class: patching %s replaces "
                "the class everywhere, so isinstance checks "
                "and datetime(...) construction in unrelated "
                "code get a MagicMock too, and now() returns "
                "whatever the mock was told rather than a "
                "real datetime. Patch it where it is used "
                "(patch('app.service.datetime') with a "
                "subclass), or freeze time with freezegun"
                % target)
        # MT036: private internals.
        if last.startswith("_") and not last.startswith("__"):
            self._private_internal(node, last)
        # MT002: patched where defined, but this file already
        # bound the name with a from-import and uses it bare.
        if last in self.from_imports:
            src_module, orig = self.from_imports[last]
            if src_module == module_part and orig == last and \
                    self._name_used_bare(last):
                self.add(
                    node, "error", "MT002",
                    "patch-target-locally-bound: this file did "
                    "'from %s import %s' and calls the bare "
                    "name, but patch(%r) only replaces the "
                    "attribute on the %s module; the already-"
                    "bound local reference still points at the "
                    "real function, so the mock is never "
                    "called and the real code runs. Patch "
                    "where the name is looked up: the module "
                    "that imported it, not where it is defined"
                    % (src_module, last, target, module_part))

    def _private_internal(self, node, name):
        self.add(
            node, "info", "MT036",
            "patch-private-internal: patching %r couples "
            "the test to a private implementation detail; "
            "the next refactor that renames it breaks the "
            "test even though behavior did not change, and "
            "the public path that calls it stays untested. "
            "Prefer patching the public dependency it wraps"
            % name)

    def _name_used_bare(self, name):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Name) and node.id == name \
                    and isinstance(node.ctx, ast.Load):
                return True
        return False

    def _check_patch_dict(self, node):
        if not node.args:
            return
        first = node.args[0]
        dotted = _dotted(first) or _str_literal(first) or ""
        if dotted.endswith("environ") and \
                not _has_keyword(node, "clear"):
            self.add(
                node, "info", "MT024",
                "patch-dict-environ-without-clear: "
                "patch.dict(os.environ, {...}) layers the "
                "given variables over the real environment, "
                "so the test still sees whatever the "
                "developer's shell or CI set (and passes or "
                "fails depending on it). clear=True starts "
                "from an empty environment when the test "
                "means 'only these variables exist'")

    def _is_environ_subscript(self, node):
        if not isinstance(node, ast.Subscript):
            return False
        dotted = _dotted(node.value) or ""
        return dotted in ("os.environ", "environ")

    def _environ_mutation(self, node):
        func = self.enclosing_function(node)
        if func is not None:
            if any(word in func.name.lower() for word in
                   ("teardown", "tear_down", "restore",
                    "cleanup")):
                return
            for sub in ast.walk(func):
                if isinstance(sub, ast.Call) and (
                        self.canonical(sub) == "patch.dict" or
                        (_dotted(sub.func) or "").startswith(
                            "monkeypatch.")):
                    return
        self.add(
            node, "warning", "MT025",
            "environ-mutation-not-restored: writing to "
            "os.environ directly leaks into every later test "
            "in the process (and into subprocesses), so "
            "tests pass or fail depending on run order. Use "
            "patch.dict(os.environ, {...}) or "
            "monkeypatch.setenv, both of which restore the "
            "old value")

    def _check_assignment(self, node):
        value = node.value
        if value is None:
            return
        targets = node.targets if isinstance(node, ast.Assign) \
            else [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                # MT035: rebinding a builtin / imported module.
                if self._kind_of_value(value) and (
                        target.id in BUILTIN_NAMES or
                        target.id in self.imported_modules):
                    self.add(
                        node, "warning", "MT035",
                        "local-rebind-does-not-patch: assigning "
                        "a mock to the local name %r only "
                        "rebinds it in this module; the code "
                        "under test looks the name up in its "
                        "own module (or in builtins) and still "
                        "gets the real object, so nothing is "
                        "mocked. Use patch() on the place the "
                        "name is looked up" % target.id)
                continue
            if self._is_environ_subscript(target):
                self._environ_mutation(node)
                continue
            if not isinstance(target, ast.Attribute):
                continue
            dotted = _dotted(target)
            root = _root_name(target)
            # MT028: configuring the Mock class itself, or a
            # patcher object, instead of an instance.
            if root in MOCK_CLASSES and \
                    root not in self.var_kind:
                self.add(
                    node, "error", "MT028",
                    "configure-mock-class-not-instance: "
                    "assigning to %s.%s configures the class, "
                    "not any mock instance the test creates; "
                    "instances keep their own auto-created "
                    "attributes, so this setup is silently "
                    "ignored. Create the mock first, then "
                    "configure the instance"
                    % (root, target.attr))
                continue
            if isinstance(target.value, ast.Call) and \
                    self.is_patch_call(target.value):
                self.add(
                    node, "error", "MT028",
                    "configure-mock-class-not-instance: "
                    "assigning to patch(...).%s configures "
                    "the patcher object, not the mock it will "
                    "install; the patched attribute never "
                    "sees this value. Use 'with patch(...) as "
                    "mock:' and configure mock, or pass it as "
                    "a patch() keyword" % target.attr)
                continue
            if dotted is None:
                continue
            parts = dotted.split(".")
            # MT014/MT015/MT016 via attribute assignment.
            if target.attr == "return_value":
                self._check_return_value_exception(value, node)
                # MT026: now.return_value = "2024-01-01".
                if len(parts) >= 3 and parts[-2] == "now" and \
                        isinstance(value, ast.Constant) and \
                        isinstance(value.value, str):
                    self.add(
                        node, "warning", "MT026",
                        "patch-datetime-class: now."
                        "return_value is a string, so code "
                        "doing arithmetic or .strftime() on "
                        "'now' is tested against a value the "
                        "real datetime.now() never returns and "
                        "the type error is hidden. Return a "
                        "real datetime(2024, 1, 1, ...) or "
                        "freeze time")
                # MT021: mock_open().read.return_value = ...
                if len(parts) == 3 and parts[-2] in (
                        "read", "readline", "readlines",
                        "write") and \
                        self.var_kind.get(parts[0]) == \
                        "mock_open":
                    self.add(
                        node, "warning", "MT021",
                        "mock-open-wrong-level: %s is the "
                        "mock_open object; the file handle "
                        "code receives is %s.return_value (or "
                        "the __enter__() result), so configuring "
                        "%s.%s.return_value never reaches the "
                        "handle. Configure %s.return_value.%s."
                        "return_value, or pass read_data= to "
                        "mock_open" % (parts[0], parts[0],
                                       parts[0], parts[-2],
                                       parts[0], parts[-2]))
                # MT029: MockClient.fetch.return_value where
                # MockClient patches a class.
                if len(parts) == 3 and parts[0] in \
                        self.patch_context_vars:
                    patched = self.patch_context_vars[parts[0]]
                    last = patched.rpartition(".")[2]
                    if last[:1].isupper() and parts[1] not in (
                            "return_value", "side_effect") and \
                            not parts[1].startswith("assert"):
                        self.add(
                            node, "warning", "MT029",
                            "patched-class-instance-level: %s "
                            "patches the class %s, so instances "
                            "the code creates are %s.return_value; "
                            "configuring %s.%s.return_value sets "
                            "it on the class mock, which instance "
                            "method calls never consult. Use "
                            "%s.return_value.%s.return_value"
                            % (parts[0], last, parts[0],
                               parts[0], parts[1], parts[0],
                               parts[1]))
                # MT040: magic-method return types.
                if len(parts) >= 3 and parts[-2] in (
                        "__len__", "__iter__", "__bool__",
                        "__contains__"):
                    self._check_magic_config(parts[-2], value,
                                             node)
            if target.attr == "side_effect":
                self._check_side_effect_literal(value, node)
            # MT041: spec= still allows attribute assignment.
            if len(parts) == 2 and parts[0] in self.spec_vars \
                    and parts[1] not in ("return_value",
                                         "side_effect"):
                self.add(
                    node, "info", "MT041",
                    "spec-allows-attribute-assignment: %s was "
                    "created with spec=, which restricts "
                    "reading attributes but still allows "
                    "setting new ones, so %s.%s = ... succeeds "
                    "even if the real object has no %r. "
                    "spec_set= raises on assignment too"
                    % (parts[0], parts[0], parts[1], parts[1]))

    def _check_magic_config(self, magic, value, node):
        bad = False
        if magic == "__len__":
            bad = isinstance(value, ast.Constant) and (
                isinstance(value.value, (str, float, bool)) or
                value.value is None or
                (isinstance(value.value, int) and
                 value.value < 0))
            if isinstance(value, ast.UnaryOp) and \
                    isinstance(value.op, ast.USub) and \
                    isinstance(value.operand, ast.Constant) and \
                    isinstance(value.operand.value, int):
                bad = True
        elif magic == "__iter__":
            bad = isinstance(value, ast.Constant) and \
                isinstance(value.value,
                           (int, float, bool, type(None)))
        elif magic in ("__bool__", "__contains__"):
            bad = isinstance(value, ast.Constant) and \
                not isinstance(value.value, bool)
        if bad:
            self.add(
                node, "error", "MT040",
                "magic-method-config-type: %s.return_value "
                "is set to a value the real magic method "
                "cannot return (%s must return %s); Python "
                "raises TypeError when the mock is used that "
                "way, or the code under test is exercised "
                "against an impossible value"
                % (magic, magic,
                   {"__len__": "a non-negative int",
                    "__iter__": "an iterator",
                    "__bool__": "a bool",
                    "__contains__": "a bool"}[magic]))

    def _check_await(self, node):
        value = node.value
        bad = False
        if isinstance(value, ast.Call):
            if self._known_kind(value.func) in ("mock",
                                                "magic"):
                bad = True
            canon = self.canonical(value.func) \
                if isinstance(value.func, ast.Call) else None
            if canon in PLAIN_MOCK_CLASSES | MAGIC_MOCK_CLASSES:
                bad = True
        elif isinstance(value, ast.Name) and \
                value.id in self.mock_result_vars:
            bad = True
        if bad:
            self.add(
                node, "error", "MT018",
                "await-plain-mock: awaiting the result of a "
                "plain Mock/MagicMock, whose return value is "
                "another Mock and not awaitable; this raises "
                "TypeError, or, if the await is missing in "
                "the code under test, the coroutine is never "
                "run and the test still passes. Use "
                "AsyncMock (or patch(..., "
                "new_callable=AsyncMock)) for async functions")

    def _check_compare(self, node):
        # MT013 tautology and MT038 always-true call_count.
        operands = [node.left] + list(node.comparators)
        for op, left, right in zip(node.ops, operands,
                                   operands[1:]):
            if isinstance(op, ast.Eq):
                self._check_tautology_pair(left, right, node)
            dotted = _dotted(left)
            if dotted and dotted.endswith(".call_count") and \
                    self._is_mockish_expr(left):
                value = right.value if isinstance(
                    right, ast.Constant) else None
                if isinstance(value, int) and (
                        (isinstance(op, ast.GtE) and value <= 0) or
                        (isinstance(op, ast.Gt) and value < 0) or
                        (isinstance(op, ast.NotEq) and
                         value < 0)):
                    self.add(
                        node, "warning", "MT038",
                        "always-true-call-count: call_count is "
                        "never negative, so this comparison is "
                        "true whether or not the mock was ever "
                        "called; it asserts nothing. Compare "
                        "against the exact count, or use "
                        "assert_called_once()")

    def _check_tautology_pair(self, left, right, node):
        def call_chain(expr):
            if isinstance(expr, ast.Call):
                return _dotted(expr.func)
            return None

        def return_of(expr):
            dotted = _dotted(expr)
            if dotted and dotted.endswith(".return_value"):
                return dotted[:-len(".return_value")]
            return None

        pairs = [(call_chain(left), return_of(right)),
                 (call_chain(right), return_of(left))]
        for chain, base in pairs:
            if chain and base and chain == base and \
                    self._is_mockish_expr(left if chain ==
                                          call_chain(left)
                                          else right):
                self.add(
                    node, "warning", "MT013",
                    "tautological-mock-assert: comparing a "
                    "mock call's result to that same mock's "
                    "return_value can only pass, because the "
                    "mock returns exactly what it was "
                    "configured to return; the code under "
                    "test could do anything (or nothing) and "
                    "this still holds. Assert on what the "
                    "real code produced, or on how the mock "
                    "was called")
                return
        left_d, right_d = _dotted(left), _dotted(right)
        if left_d and left_d == right_d and \
                self._is_mockish_expr(left):
            self.add(
                node, "warning", "MT013",
                "tautological-mock-assert: comparing %s to "
                "itself is always true and tests nothing "
                "about the code under test" % left_d)

    def _check_iteration(self, expr, node):
        if isinstance(expr, ast.Name) and \
                self.var_kind.get(expr.id) == "magic":
            configured = any(
                isinstance(sub, ast.Attribute) and
                sub.attr == "__iter__" and
                _root_name(sub) == expr.id
                for sub in ast.walk(self.tree))
            if not configured:
                self.add(
                    node, "warning", "MT043",
                    "iterating-unconfigured-magicmock: "
                    "iterating %s, a MagicMock with no "
                    "__iter__ configured, yields nothing at "
                    "all (len() is 0 too), so the loop body "
                    "never runs and the test passes by "
                    "skipping the code it meant to exercise. "
                    "Set %s.__iter__.return_value = [...] or "
                    "use a real list" % (expr.id, expr.id))

    # -- assertions ------------------------------------------------

    def _check_asserts(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Assert):
                self._check_truthiness(node.test, node)
            elif isinstance(node, ast.Expr):
                self._check_bare_assert_method(node.value, node)

    def _check_bare_assert_method(self, expr, node):
        # MT005: mock.assert_called as a statement, no call.
        if isinstance(expr, ast.Attribute) and \
                expr.attr in KNOWN_ASSERTS and \
                self._is_mockish_expr(expr.value):
            self.add(
                node, "error", "MT005",
                "assert-method-not-called: %s is referenced "
                "but never called (missing parentheses), so "
                "nothing is asserted; a bound method object "
                "is always truthy. Write %s(...)"
                % (expr.attr, expr.attr))

    def _check_truthiness(self, expr, node):
        # MT005 inside assert: assert mock.assert_called
        if isinstance(expr, ast.Attribute) and \
                expr.attr in KNOWN_ASSERTS and \
                self._is_mockish_expr(expr.value):
            self._check_bare_assert_method(expr, node)
            return
        if isinstance(expr, ast.BoolOp):
            for value in expr.values:
                self._check_truthiness(value, node)
            return
        if isinstance(expr, ast.UnaryOp) and \
                isinstance(expr.op, ast.Not):
            self._check_truthiness(expr.operand, node)
            return
        bad = False
        if isinstance(expr, ast.Name):
            bad = expr.id in self.mock_result_vars or \
                expr.id in self.var_kind
        elif isinstance(expr, ast.Attribute):
            bad = self._is_mockish_expr(expr) and \
                expr.attr not in SAFE_TRUTHY_ATTRS and \
                expr.attr not in KNOWN_ASSERTS
        elif isinstance(expr, ast.Call):
            bad = self._is_mockish_expr(expr.func)
        if bad:
            self.add(
                node, "warning", "MT006",
                "mock-truthiness-assert: asserting the "
                "truthiness of a mock attribute or mock call "
                "result, which is an auto-created child mock "
                "and therefore always truthy, called or not, "
                "configured or not. Assert the specific "
                "thing: mock.called, mock.call_count == n, "
                "assert_called_once_with(...), or compare "
                "the result to the expected value")

    # -- patchers --------------------------------------------------

    def _check_patchers(self):
        started = {}   # name -> [call nodes]
        stopped = set()
        stopall = False
        used_elsewhere = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call) and \
                    isinstance(node.func, ast.Attribute):
                receiver = node.func.value
                if node.func.attr == "start":
                    if isinstance(receiver, ast.Name):
                        started.setdefault(receiver.id,
                                           []).append(node)
                    elif isinstance(receiver, ast.Call) and \
                            self.is_patch_call(receiver):
                        self.add(
                            node, "warning", "MT008",
                            "patcher-started-never-stopped: "
                            "patch(...).start() with no name "
                            "kept for the patcher, so there is "
                            "nothing to call stop() on and the "
                            "patch leaks into later tests. "
                            "Keep the patcher, use addCleanup, "
                            "or use a with block")
                elif node.func.attr == "stop" and \
                        isinstance(receiver, ast.Name):
                    stopped.add(receiver.id)
                elif node.func.attr == "stopall":
                    stopall = True
                elif node.func.attr == "addCleanup":
                    for arg in node.args:
                        dotted = _dotted(arg) or ""
                        if dotted.endswith(".stop"):
                            stopped.add(
                                dotted.rsplit(".stop", 1)[0])
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if isinstance(item.context_expr, ast.Name):
                        used_elsewhere.add(item.context_expr.id)
            elif isinstance(node, ast.Return) and node.value:
                for sub in ast.walk(node.value):
                    if isinstance(sub, ast.Name):
                        used_elsewhere.add(sub.id)
            elif isinstance(node, ast.Call):
                for arg in list(node.args) + \
                        [kw.value for kw in node.keywords]:
                    if isinstance(arg, ast.Name):
                        used_elsewhere.add(arg.id)
        for node in ast.walk(self.tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            value = node.value
            if value is None or not self.is_patch_call(value):
                continue
            targets = node.targets if isinstance(node, ast.Assign) \
                else [node.target]
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                name = target.id
                if name not in started and \
                        name not in used_elsewhere:
                    self.add(
                        node, "error", "MT007",
                        "patcher-never-started: %s = patch(...) "
                        "creates a patcher but nothing ever "
                        "calls %s.start(), uses it as a context "
                        "manager, or as a decorator, so the "
                        "real object stays in place for the "
                        "whole test. Start it (and stop it), "
                        "or use 'with patch(...) as mock:'"
                        % (name, name))
        if not stopall:
            for name, calls in started.items():
                if name not in stopped and \
                        self.var_kind.get(name) == "patcher":
                    for call in calls:
                        self.add(
                            call, "warning", "MT008",
                            "patcher-started-never-stopped: "
                            "%s.start() with no matching "
                            "%s.stop(), addCleanup(%s.stop) or "
                            "patch.stopall() in this file, so "
                            "the patch leaks into every later "
                            "test in the process and failures "
                            "depend on run order" % (name, name,
                                                     name))

    # -- decorators ------------------------------------------------

    def _check_decorators(self):
        for func in self.functions:
            patches = [d for d in func.decorator_list
                       if isinstance(d, ast.Call)
                       and self.canonical(d) in (
                           "patch", "patch.object")]
            injecting = [d for d in patches
                         if not _has_keyword(d, "new")]
            if not injecting:
                continue
            params = self._params(func)
            if len(params) < len(injecting) and \
                    func.args.vararg is None:
                self.add(
                    func, "error", "MT009",
                    "patch-decorator-too-many-mocks: %d "
                    "@patch decorators each pass a mock into "
                    "%s, but it only accepts %d argument(s) "
                    "after self; the test errors with "
                    "TypeError before its body runs. Add a "
                    "parameter per patch, remembering they "
                    "arrive bottom decorator first"
                    % (len(injecting), func.name, len(params)))
                continue
            targets = []
            for dec in injecting:
                target = self.patch_target(dec)
                targets.append(target.rpartition(".")[2]
                               if target else None)
            if None in targets or len(set(targets)) != \
                    len(targets):
                continue
            injected_params = params[len(params) -
                                     len(injecting):] \
                if len(params) > len(injecting) else params
            normalized = []
            for param in injected_params:
                name = param.lower()
                for prefix in ("mock_", "mock"):
                    if name.startswith(prefix) and \
                            len(name) > len(prefix):
                        name = name[len(prefix):].lstrip("_")
                        break
                if name.endswith("_mock"):
                    name = name[:-len("_mock")]
                normalized.append(name)
            lowered = [t.lower() for t in targets]
            if normalized == lowered and \
                    normalized != list(reversed(lowered)):
                self.add(
                    func, "warning", "MT010",
                    "patch-decorator-order-mismatch: @patch "
                    "decorators pass their mocks bottom-first, "
                    "so the first parameter receives the "
                    "bottom decorator's mock (%s), but the "
                    "parameter names are in top-down order; "
                    "each mock is configured and asserted as "
                    "the other one. Swap the parameter names "
                    "or the decorators" % targets[-1])

    # -- sequences within a function -------------------------------

    def _check_sequences(self):
        for func in self.functions:
            nodes = [n for n in ast.walk(func)
                     if hasattr(n, "lineno")]
            calls = sorted(
                (n for n in nodes if isinstance(n, ast.Call)),
                key=lambda n: (n.lineno, n.col_offset))
            self._check_reset_then_assert(func, calls)
            self._check_configure_after_assert(func, calls)
            self._check_both_return_and_side_effect(func)
            self._check_mock_open_reads(func, calls)
            self._check_side_effect_exhausted(func, calls)

    def _check_reset_then_assert(self, func, calls):
        resets = []  # (line, root)
        for call in calls:
            if isinstance(call.func, ast.Attribute) and \
                    call.func.attr == "reset_mock":
                root = _root_name(call.func.value)
                if root:
                    resets.append((call.lineno, root))
        if not resets:
            return
        for call in calls:
            if not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr not in KNOWN_ASSERTS:
                continue
            root = _root_name(call.func.value)
            for line, reset_root in resets:
                if reset_root != root or line >= call.lineno:
                    continue
                intervening = [c for c in calls
                               if line < c.lineno < call.lineno]
                if not intervening:
                    self.add(
                        call, "warning", "MT030",
                        "assert-after-reset-mock: asserting on "
                        "%s right after %s.reset_mock() with "
                        "nothing called in between; reset "
                        "clears call history, so this only "
                        "proves the reset worked, not that the "
                        "code under test called (or did not "
                        "call) anything. Assert before "
                        "resetting, or run the code again "
                        "after the reset" % (root, root))

    def _check_configure_after_assert(self, func, calls):
        assert_lines = {}
        for call in calls:
            if isinstance(call.func, ast.Attribute) and \
                    call.func.attr in KNOWN_ASSERTS:
                root = _root_name(call.func.value)
                if root:
                    assert_lines.setdefault(root,
                                            call.lineno)
        if not assert_lines:
            return
        for node in ast.walk(func):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if not isinstance(target, ast.Attribute) or \
                        target.attr not in ("return_value",
                                            "side_effect"):
                    continue
                root = _root_name(target)
                if root in assert_lines and \
                        node.lineno > assert_lines[root] and \
                        not any(c.lineno > node.lineno
                                for c in calls):
                    self.add(
                        node, "warning", "MT039",
                        "configure-after-assert: %s is "
                        "reconfigured after the assertions on "
                        "it and nothing runs afterwards, so "
                        "this setup is dead code, usually a "
                        "sign the arrange/act/assert order "
                        "drifted. Move the configuration "
                        "before the code under test runs"
                        % root)

    def _check_both_return_and_side_effect(self, func):
        seen = {}
        assigns = sorted(
            (n for n in ast.walk(func)
             if isinstance(n, ast.Assign)),
            key=lambda n: (n.lineno, n.col_offset))
        for node in assigns:
            for target in node.targets:
                if not isinstance(target, ast.Attribute) or \
                        target.attr not in ("return_value",
                                            "side_effect"):
                    continue
                if _is_none_literal(node.value):
                    continue
                dotted = _dotted(target)
                if not dotted:
                    continue
                base = dotted.rsplit(".", 1)[0]
                other = "side_effect" if target.attr == \
                    "return_value" else "return_value"
                if (base, other) in seen:
                    self.add(
                        node, "warning", "MT017",
                        "return-value-and-side-effect: both "
                        "are configured on %s; side_effect "
                        "decides the outcome and return_value "
                        "is only used if side_effect returns "
                        "DEFAULT, so one of these assignments "
                        "is dead configuration. Keep the one "
                        "that runs" % base)
                seen[(base, target.attr)] = node

    def _check_mock_open_reads(self, func, calls):
        has_mock_open = any(
            isinstance(n, ast.Call) and
            self.canonical(n) == "mock_open" and
            _has_keyword(n, "read_data")
            for n in ast.walk(self.tree))
        if not has_mock_open:
            return
        handles = set()
        for node in ast.walk(func):
            if isinstance(node, ast.Assign) and \
                    isinstance(node.value, ast.Call):
                dotted = _dotted(node.value.func) or ""
                if dotted in ("open", "builtins.open"):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            handles.add(target.id)
        if not handles:
            return
        read_count = {}
        for call in calls:
            if not isinstance(call.func, ast.Attribute):
                continue
            root = _root_name(call.func.value)
            if root not in handles:
                continue
            if call.func.attr == "seek":
                read_count[root] = 0
            elif call.func.attr == "read":
                read_count[root] = read_count.get(root, 0) + 1
                if read_count[root] >= 2:
                    self.add(
                        call, "warning", "MT023",
                        "mock-open-read-exhausted: the second "
                        "read() on a mock_open handle returns "
                        "'' because read_data is consumed like "
                        "a real file; code (or an assertion) "
                        "expecting the contents again sees an "
                        "empty string. seek(0) between reads, "
                        "or open the file again")

    def _check_side_effect_exhausted(self, func, calls):
        if not self.side_effect_len:
            return
        counts = {}
        for call in calls:
            dotted = _dotted(call.func)
            if dotted in self.side_effect_len:
                counts[dotted] = counts.get(dotted, 0) + 1
                if counts[dotted] == \
                        self.side_effect_len[dotted] + 1:
                    self.add(
                        call, "warning", "MT042",
                        "side-effect-list-exhausted: %s has a "
                        "side_effect list of %d result(s) but "
                        "is called more times than that in "
                        "this function; the extra call raises "
                        "StopIteration, which in production "
                        "code paths can be swallowed as 'end "
                        "of iteration'. Add results, or use a "
                        "function side_effect"
                        % (dotted,
                           self.side_effect_len[dotted]))

    # -- unreachable assertions ------------------------------------

    def _check_unreachable(self):
        for node in ast.walk(self.tree):
            body = getattr(node, "body", None)
            if isinstance(node, ast.If) and \
                    isinstance(node.test, ast.Constant) and \
                    node.test.value is False:
                for stmt in node.body:
                    self._flag_asserts_in(stmt)
                continue
            if not isinstance(body, list):
                continue
            terminated = False
            for stmt in body:
                if terminated:
                    self._flag_asserts_in(stmt)
                if isinstance(stmt, (ast.Return, ast.Raise)):
                    terminated = True

    def _flag_asserts_in(self, stmt):
        for sub in ast.walk(stmt):
            if isinstance(sub, ast.Call) and \
                    isinstance(sub.func, ast.Attribute) and \
                    sub.func.attr in KNOWN_ASSERTS and \
                    self._is_mockish_expr(sub.func.value):
                self.add(
                    sub, "error", "MT031",
                    "unreachable-mock-assert: this assertion "
                    "can never run (it is after a return/raise "
                    "or inside 'if False:'), so the test "
                    "passes without checking the mock at all. "
                    "Move it before the return, or delete the "
                    "dead code so the gap is visible")


def scan_text(text, filename="<stdin>"):
    """Scan Python source *text* and return a list of Finding.

    A file that does not parse yields one ``MT001`` finding
    rather than an exception or a silent skip.
    """
    return _Scanner(text, filename).run()


def scan_file(path):
    """Read and scan one file. Raises OSError if unreadable."""
    with open(path, "rb") as fh:
        raw = fh.read()
    return scan_text(raw.decode("utf-8", errors="replace"),
                     filename=path)


def _collect_paths(paths):
    """Expand directories to their *.py files, recursively."""
    files = []
    errors = []
    for path in paths:
        if path == "-":
            files.append(path)
        elif os.path.isdir(path):
            found = []
            for root, dirs, names in os.walk(path):
                dirs[:] = sorted(d for d in dirs
                                 if d not in SKIP_DIRS)
                for name in sorted(names):
                    if name.endswith(".py"):
                        found.append(os.path.join(root, name))
            if not found:
                errors.append("mock-traps: no *.py files "
                              "under %s" % path)
            files.extend(found)
        elif os.path.isfile(path):
            files.append(path)
        else:
            errors.append(
                "mock-traps: %s: no such file or directory"
                % path)
    return files, errors


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="mock-traps",
        description="Scan Python tests for mock mistakes "
                    "that pass while testing nothing: patching "
                    "where a name is defined instead of where "
                    "it is looked up, unspec'd mocks that "
                    "auto-create typo'd attributes, assertion "
                    "methods misspelled or never called, "
                    "truthiness asserts on auto-created "
                    "attributes, patchers never started or "
                    "never stopped, @patch argument order, "
                    "create=True, patching builtins, "
                    "exceptions in return_value instead of "
                    "side_effect, plain Mock where AsyncMock "
                    "is needed, mock_open read_data "
                    "exhaustion, environ leaks, and more. "
                    "Exit code: 0 clean (info findings don't "
                    "count), 1 findings, 2 usage problems or "
                    "unreadable files.")
    parser.add_argument("paths", nargs="*", metavar="PATH",
                        help="Python files to scan; a directory "
                             "is scanned recursively for *.py, "
                             "and - reads standard input")
    parser.add_argument("--format", choices=("text", "json"),
                        default="text", help="output format")
    parser.add_argument("--json", action="store_true",
                        help="machine-readable findings "
                             "(same as --format json)")
    parser.add_argument("--version", action="version",
                        version="mock-traps " + __version__)
    args = parser.parse_args(argv)
    if not args.paths:
        parser.error("give at least one Python file, directory, "
                     "or - for stdin")

    files, errors = _collect_paths(args.paths)
    for message in errors:
        print(message, file=sys.stderr)
    unreadable = bool(errors)

    all_findings = []
    scanned = 0
    for path in files:
        try:
            if path == "-":
                found = scan_text(sys.stdin.read(),
                                  filename="<stdin>")
            else:
                found = scan_file(path)
        except OSError as exc:
            print("mock-traps: %s: %s"
                  % (path, exc.strerror or exc), file=sys.stderr)
            unreadable = True
            continue
        scanned += 1
        all_findings.extend(found)

    counts = {"error": 0, "warning": 0, "info": 0}
    for finding in all_findings:
        counts[finding.severity] += 1

    if args.json or args.format == "json":
        print(json.dumps({
            "files": scanned,
            "findings": [f.as_dict() for f in all_findings],
            "summary": counts,
        }, indent=2, ensure_ascii=True))
    else:
        for finding in all_findings:
            print(finding)
        print("mock-traps: %d file(s), %d error(s), %d "
              "warning(s), %d info"
              % (scanned, counts["error"], counts["warning"],
                 counts["info"]))

    if unreadable:
        return 2
    if counts["error"] or counts["warning"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
