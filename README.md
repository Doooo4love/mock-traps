# mock-traps

The test was green. That was the problem: it was green no
matter what the code did.

It patched `app.mailer.send_email`, but the module under test
had done `from app.mailer import send_email` at import time and
held its own reference, so the mock sat there recording nothing
while the real mailer ran. Or the assertion was a typo:
`mock_send.was_called()` on an unspec'd mock just creates
another mock attribute and returns it, truthy, forever. Or the
parentheses were missing, `mock_send.assert_called_once` on its
own line, which checks that a method object exists. It does.
Or the patcher was created and never started. Or the exception
went into `return_value` instead of `side_effect`, so the code
under test received a `ValueError` instance as a perfectly
ordinary result and the error path never ran. Or the assertion
came after `reset_mock()`, proving with great confidence that a
freshly reset mock had not been called since the reset.

None of these look wrong in review. They read like tests. They
just don't test anything, and they stay green through the
refactor that breaks the feature.

mock-traps parses Python source with the standard library `ast`
module and flags the shapes that produce those tests,
explaining in plain English what `unittest.mock` actually does
and what to write instead: patch where the name is looked up,
not where it was defined; give mocks a `spec` (or `spec_set`,
or `autospec=True`) so typos raise instead of auto-creating
attributes; assert on `call_count` or `assert_called_once_with`
rather than the truthiness of an auto-created attribute;
`start()` what you create and `stop()` what you start; use
`AsyncMock` for coroutines; put exceptions in `side_effect`.
Point it at files, a directory, or stdin. Standard-library
Python 3.9+, no dependencies, and it never imports or executes
the code it scans.

It is a focused trap-finder, not a type checker or a linter.
It does not know your types, follows no imports into other
files, and tracks mock variables by name within one file: a
variable called `mock_client`, assigned from `MagicMock()`, or
bound by a `@patch` decorator is treated as a mock, and a mock
hiding behind a name like `fake` with no assignment in the file
is invisible. The alternative, flagging every attribute access
that starts with `assert_`, would make the tool useless on
ordinary test code, so the narrowing is deliberate and
documented rather than hidden. `mock.assert_called_once()`,
`assert mock.called`, `patch(..., autospec=True)` and
`Mock(spec=Client)` are left alone because all four are fine.

It's not on PyPI. Install it from a checkout:

```bash
git clone <this repo>
cd mock-traps
pip install .
mock-traps tests/
```

Or run it straight from the checkout, no install:

```bash
python3 -m mock_traps tests/
```

## What it looks like

There's a deliberately trap-laden checkout test suite in
`examples/`. Checking it (output trimmed) gives:

```console
$ mock-traps examples/test_checkout.py
examples/test_checkout.py:23:14: error MT002: patch-target-locally-bound: this file did 'from app.mailer import send_email' and calls the bare name, but patch('app.mailer.send_email') only replaces the attribute on the app.mailer module; the already-bound local reference still points at the real function, so the mock is never called and the real code runs. Patch where the name is looked up: the module that imported it, not where it is defined
...
examples/test_checkout.py:26:13: error MT004: assert-method-typo: was_called() is not a mock assertion method (the real ones are assert_called, assert_called_once_with, assert_any_call, assert_has_calls, assert_not_called, assert_awaited...); on an unspec'd or unsafe mock this auto-creates an attribute and passes without checking anything, and on a modern Mock it raises AttributeError instead of asserting. Fix the spelling, and give the mock a spec so the next typo fails at setup
...
examples/test_checkout.py:61:9: warning MT016: side-effect-string-or-dict: side_effect is iterated one item per call, so a string yields its characters ('o', then 'k', then StopIteration) and a dict yields its keys; if the intent was 'return this value', that is return_value=, and for a sequence of results wrap it in a list
...
mock-traps: 1 file(s), 5 error(s), 13 warning(s), 11 info
```

## Usage

```bash
mock-traps test_checkout.py        # one file
mock-traps test_a.py test_b.py     # several
mock-traps tests/                  # a directory: *.py, recursively
mock-traps - < test_checkout.py    # stdin
mock-traps --json tests/           # machine-readable findings
mock-traps --format json tests/    # same thing
```

Findings print as `file:line:col: severity MT0xx: explanation`,
followed by a one-line summary. Exit codes: 0 if everything is
clean (info findings don't count), 1 if any warning or error
trap was found, 2 for usage problems and unreadable files.
That makes it easy to drop into CI or a pre-commit hook. A
file that does not parse is reported as an `MT001` finding
rather than silently skipped, because a test file that does
not parse collects zero tests. Directory scans skip `.git`,
`__pycache__`, `venv`/`.venv` and friends.

## What it checks

| Code | Severity | What it catches |
| --- | --- | --- |
| `MT001` | error | syntax-error: the file does not parse, so nothing in it was scanned and it collects zero tests; reported instead of skipped |
| `MT002` | error | patch-target-locally-bound: the file did `from app.mailer import send_email`, calls the bare name, and patches `app.mailer.send_email`; the already-bound local reference still points at the real function. Patch where the name is looked up, not where it is defined |
| `MT003` | info | mock-without-spec: `Mock()`/`MagicMock()` with no `spec`/`spec_set`, or `patch()` without `autospec=True`, accepts any attribute and any call signature, so renamed methods and typo'd assertions auto-create child mocks instead of failing |
| `MT004` | error | assert-method-typo: `was_called()`, `assert_called_once_withh()`, `assert_call_count()` and friends are not mock assertion methods; on an unspec'd or unsafe mock they auto-create and pass, on a modern Mock they raise `AttributeError` instead of asserting |
| `MT005` | error | assert-method-not-called: `mock.assert_called_once` referenced but never called (missing parentheses); a bound method object is always truthy, so nothing is asserted |
| `MT006` | warning | mock-truthiness-assert: `assert mock.sent_ok`, `assert mock()`, `assertTrue(mock.result)`; an auto-created attribute or mock return value is always truthy, called or not. `assert mock.called` and `call_count` comparisons are fine |
| `MT007` | error | patcher-never-started: `patcher = patch(...)` with no `start()`, context manager or decorator use; the real object stays in place for the whole test |
| `MT008` | warning | patcher-started-never-stopped: `start()` with no matching `stop()`, `addCleanup(patcher.stop)` or `patch.stopall()` in the file (including anonymous `patch(...).start()`), so the patch leaks into later tests and failures depend on run order |
| `MT009` | error | patch-decorator-too-many-mocks: more injecting `@patch` decorators than parameters to receive them; the test errors with `TypeError` before its body runs |
| `MT010` | warning | patch-decorator-order-mismatch: decorator mocks arrive bottom-first, but the parameter names are in top-down order, so each mock is configured and asserted as the other one |
| `MT011` | warning | patch-create-true: `create=True` patches an attribute that does not exist, hiding exactly the typo or rename `patch()` would otherwise catch with `AttributeError` |
| `MT012` | warning | patch-builtins-global: patching `builtins.open`/`print`/etc. replaces it process-wide, including the test framework; patch where it is looked up when you can |
| `MT013` | warning | tautological-mock-assert: comparing a mock call's result to that same mock's `return_value`, or a mock attribute to itself; it can only pass |
| `MT014` | warning | return-value-is-exception: an exception assigned to `return_value` is returned as an ordinary result, not raised; the error path is never taken. `side_effect=` raises |
| `MT015` | error | side-effect-invalid-literal: `side_effect=42`/`True`; side_effect must be a callable, an exception, or an iterable, and a number raises `TypeError` when the mock is called |
| `MT016` | warning | side-effect-string-or-dict: `side_effect="ok"` yields `'o'`, then `'k'`, then `StopIteration`; a dict yields its keys. A plain result is `return_value=`, a sequence goes in a list |
| `MT017` | warning | return-value-and-side-effect: both configured; side_effect decides the outcome and return_value is only used if it returns `DEFAULT`, so one assignment is dead configuration |
| `MT018` | error | await-plain-mock: awaiting a plain `Mock`/`MagicMock` result, which is not awaitable. Coroutine functions need `AsyncMock` (or `patch(..., new_callable=AsyncMock)`) |
| `MT019` | error | assert-awaited-on-sync-mock: `assert_awaited*` on a plain Mock/MagicMock, which has no await tracking; the attribute is not a real assertion on that mock type |
| `MT020` | warning | assert-called-on-async-mock: `assert_called*` on an `AsyncMock` proves the call, not the await; code that forgets the await still passes. Use `assert_awaited*` |
| `MT021` | warning | mock-open-wrong-level: configuring `mock_open_obj.read.return_value`; the handle code receives is `mock_open_obj.return_value`, so the configuration never reaches it. Use `read_data=` or configure the handle level |
| `MT022` | error | mock-open-read-data-type: `mock_open(read_data=42)`; read_data is a str (or bytes), anything else makes `read()` return a value no real file produces |
| `MT023` | warning | mock-open-read-exhausted: the second `read()` on a mock_open handle returns `""` because read_data is consumed like a real file; `seek(0)` between reads or open again |
| `MT024` | info | patch-dict-environ-without-clear: `patch.dict(os.environ, {...})` layers over the real environment, so the test still sees the developer's shell or CI variables. `clear=True` when only these should exist |
| `MT025` | warning | environ-mutation-not-restored: writing `os.environ[...]`/`update`/`putenv` directly leaks into later tests and subprocesses; `patch.dict` or `monkeypatch.setenv` restore the old value |
| `MT026` | warning | patch-datetime-class: patching `datetime.datetime` itself (isinstance checks and construction everywhere get a MagicMock), or `now.return_value` set to a string. Patch where used with a subclass, return a real datetime, or freeze time |
| `MT027` | error | mock-kwarg-typo: `Mock(autospec=True)`, `Mock(return_valu=5)`; unknown Mock constructor kwargs just set an attribute of that name and configure nothing |
| `MT028` | error | configure-mock-class-not-instance: `Mock.return_value = 5`, or assigning to `patch(...).return_value`; that configures the class/patcher, not any instance the test creates |
| `MT029` | warning | patched-class-instance-level: patching a class and configuring `MockClient.fetch.return_value`; instances are `MockClient.return_value`, so instance calls never consult it |
| `MT030` | warning | assert-after-reset-mock: asserting right after `reset_mock()` with nothing called in between only proves the reset worked |
| `MT031` | error | unreachable-mock-assert: a mock assertion after `return`/`raise` or inside `if False:` can never run |
| `MT032` | error | patch-target-malformed: `patch("open")` with no dot, `patch(obj.attr)` instead of a string, `patch()` with no target, `patch.object("os", ...)` with a string, `patch.object(obj)` missing the attribute |
| `MT033` | error | patch-conflicting-options: `new` with `new_callable`/`autospec`, or `spec`/`spec_set` with `autospec`, or `spec` with `spec_set`; all raise when the patcher starts |
| `MT034` | warning | wraps-with-return-value: `wraps=` plus `return_value=`/`side_effect=`; the configured result wins and the wrapped function's result is discarded, so it is not the spy it looks like |
| `MT035` | warning | local-rebind-does-not-patch: `open = MagicMock()` or rebinding an imported module name locally; the code under test looks the name up in its own module and still gets the real object |
| `MT036` | info | patch-private-internal: patching a `_private` name couples the test to an implementation detail and leaves the public path untested |
| `MT037` | warning | unsafe-mock: `unsafe=True` re-enables auto-creating `assert_*` attributes, disabling the guard that catches misspelled assertions |
| `MT038` | warning | always-true-call-count: `mock.call_count >= 0` and friends are true whether or not the mock was called |
| `MT039` | warning | configure-after-assert: reconfiguring a mock after the assertions on it, with nothing running afterwards; dead setup, usually arrange/act/assert drift |
| `MT040` | error | magic-method-config-type: `__len__.return_value = "3"` or `-1`, `__iter__.return_value = 42`, `__bool__.return_value = 1`; values the real magic method cannot return |
| `MT041` | info | spec-allows-attribute-assignment: `spec=` restricts reading attributes but still allows setting new ones, so a typo'd assignment succeeds; `spec_set=` raises on assignment too |
| `MT042` | warning | side-effect-list-exhausted: a side_effect list shorter than the number of direct calls in the function; the extra call raises `StopIteration`, which production code can swallow as end-of-iteration |
| `MT043` | warning | iterating-unconfigured-magicmock: iterating a `MagicMock` with no `__iter__` configured yields nothing (and `len()` is 0), so the loop body never runs and the test passes by skipping the code |

## Why not just use a linter?

General linters check that your code is well-formed. These
tests are well-formed; they're just not testing anything. The
bugs here live in what `unittest.mock` does at runtime with a
shape that looks right: attribute auto-creation, name lookup
at call time, decorator injection order, side_effect
iteration. mock-traps encodes those specific behaviors, with a
message that says what actually happens and what to write
instead, rather than a generic "suspicious code" warning.

## Limitations

Honest ones, so you know where the edges are:

- Detection is name- and shape-based only. It never imports
  or executes scanned code, has no types and no dataflow
  beyond simple name tracking within one file, and follows no
  imports into other files. A mock assigned in `setUp` and
  used as `self.mock_client` is recognized by name; a mock
  returned from a helper and stored in `fake` is not. The
  literal names `Mock`, `MagicMock`, `patch` and friends are
  recognized even without the import, which is convenient for
  snippets and occasionally wrong for a local class that
  shadows them (a same-file class or function definition with
  that name turns the recognition off).
- Patch-where-used (MT002) only fires on the shape it can
  prove from one file: a from-import in the test file, a bare
  call of that name, and a patch of the defining module. The
  more common version, where the module under test did the
  from-import, is invisible without reading that module, and
  guessing would flag the correct `patch("app.service.send")`
  form. Patch targets built from variables or f-strings are
  accepted as deliberate.
- Several rules are deliberately narrow to stay quiet on
  legitimate code. MT030 only fires when nothing at all is
  called between the reset and the assertion, because any
  intervening call might be the code under test. MT039 only
  fires when nothing runs after the reconfiguration. MT042
  only counts direct calls in the same function. The flip
  side is that the same bug with one more line in between is
  missed.
- `MT003`, `MT024`, `MT036` and `MT041` are heuristics at
  info severity: an unspec'd mock for a throwaway stub,
  layering over the real environment on purpose, patching a
  private name you own, and setting attributes on a spec'd
  mock are all sometimes right, and the rules cannot know.
  Info findings don't affect the exit code.
- pytest-mock's `mocker` fixture and `monkeypatch` are only
  understood where they share shapes with `unittest.mock`
  (monkeypatch use suppresses the environ rule). `mocker.patch`
  targets, `spy` assertions and `AsyncMock` detection through
  fixtures are not modeled.
- Only `*.py` files are picked up when scanning a directory.
  Notebooks have to be extracted first, or piped in through
  stdin.

## Contributing

Issues and pull requests are welcome. A new rule needs a
positive and a negative test, a stable `MT0xx` code (codes are
never reused or renumbered), and a message that explains the
actual behavior, what the mock does at runtime and why the
test passes anyway, plus the fix. Rules that would fire on
ordinary, correct mock usage will be asked to narrow
themselves by name or shape first; keeping false positives low
is the whole point, because a scanner people learn to ignore
catches nothing.

## Development

```bash
python3 -m unittest discover -s tests -v
# or, if you have pytest:
python3 -m pytest tests/
```

MIT licensed.
