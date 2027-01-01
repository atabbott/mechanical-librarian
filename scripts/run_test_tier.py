#!/usr/bin/env python3
"""Run one explicit, non-overlapping public test cohort."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, TracebackType

import pytest

_STALL_DIAGNOSTIC_SECONDS = 30
_SAFE_TEST_ID = re.compile(r"[A-Za-z0-9_.]{1,512}")
_UNSAFE_IDENTITY_CHARACTER = re.compile(r"[^A-Za-z0-9_]")
# The bound `_SAFE_TEST_ID` already enforces, applied where an identity can
# actually grow: a parameter set is arbitrary text, while the module, class,
# and function names before it are Python identifiers.
_MAX_IDENTITY_CHARACTERS = 512
_PARAMETER_DIGEST_CHARACTERS = 16
# Every variable pytest documents under `Environment variables` in `--help`
# that can reach collection, execution, plugin loading, or the diagnostic
# streams. `PYTEST_THEME` and `PYTEST_THEME_MODE` are deliberately absent:
# they only colour the terminal stream, which every tier already discards to
# `os.devnull`, and cannot change what runs or what either schema reports.
_REJECTED_PYTEST_ENVIRONMENT = (
    "PYTEST_ADDOPTS",
    "PYTEST_DEBUG",
    "PYTEST_DEBUG_TEMPROOT",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    "PYTEST_PLUGINS",
)
# Ceilings for the failure-diagnostic stream. An over-long traceback keeps two
# windows -- one anchored on the exception line, one on the end of the text --
# and declares every byte it drops between them. Neither the literal head nor
# the tail alone is sufficient, and the literal head is the weakest of the
# three, because of what `--tb=native` actually produces.
#
# `report.longreprtext` does not open with the error. It opens with the frame
# block, and the frames a tier reports are pytest's own runner internals before
# they are the test's. The error identity is the exception line, which sits
# after that whole block, and anything the exception message carries -- a
# Playwright `Call log:` runs to kilobytes -- follows it. So for the failure
# this bound exists for, the identity is in the middle of the text: measured at
# byte 4,738 of 15,862 for a `Route.fetch: socket hang up` raised through a
# realistic call chain. Tail-only retention elided it as leading bytes, and
# three sightings of #730 were recorded as "the tooling lost the traceback"
# because of it. A literal head would have elided it too, as trailing bytes,
# and would have spent the whole window on `_pytest/runner.py`.
#
# Anchoring the first window on the exception line is what keeps it. The
# anchored window is sized for an error identity and the opening of its
# message, not for a whole traceback; the frame block ahead of it is dropped at
# that structural boundary rather than mid-line. The tail keeps the larger
# share because it holds the assertion and the innermost frame, which is what
# `--tb=native` guarantees a truncated traceback still ends at, and because a
# long exception message pushes its own end out of the anchored window.
#
# The aggregate ceiling bounds every emitted byte, framing included, so a broad
# failure stays readable in a hosted log and well inside the exact-artifact
# qualifier's one-mebibyte per-stream capture bound -- being terminated at that
# bound would cost the result schema line itself.
_MAX_TEST_TRACEBACK_BYTES = 4_096
_TEST_TRACEBACK_HEAD_BYTES = 1_024
_TEST_TRACEBACK_TAIL_BYTES = _MAX_TEST_TRACEBACK_BYTES - _TEST_TRACEBACK_HEAD_BYTES
# The line CPython writes above every frame block, which `--tb=native` inherits.
_NATIVE_TRACEBACK_HEADER = b"Traceback (most recent call last):"
_MAX_TRACEBACK_STREAM_BYTES = 262_144

# pytest is the execution engine; these arguments carry the properties the
# `unittest` runner used to supply directly.
#
# `--capture=sys` replaces only `sys.stdout`/`sys.stderr`, exactly as the
# `redirect_*` context managers below already do, so file descriptor 2 keeps
# pointing at the real stream and the stall diagnostic still reaches an
# observer while the cohort's own output stays discarded. Descriptor-level
# capture would swallow it.
#
# `--tb=native` emits the interpreter's own traceback format rather than
# pytest's annotated one, so a traceback truncated to its retained tail still
# ends with the assertion and the innermost frame.
#
# `-p no:cacheprovider` leaves no `.pytest_cache` behind, so a qualified source
# snapshot stays byte-identical to the commit it was taken from.
#
# `--disable-plugin-autoload` keeps the cohort out of reach of whatever happens
# to be installed. Every distribution exposing a `pytest11` entry point is
# loaded automatically, so a `pytest-randomly` or `pytest-xdist` in a
# contributor's environment could reorder, shard, or drop cases with no
# environment variable set and nothing rejected. A tier loads pytest's builtins
# and the runner's own plugin, and nothing else.
_PYTEST_ARGUMENTS = (
    "--capture=sys",
    "--tb=native",
    "-q",
    "--no-header",
    "--disable-plugin-autoload",
    "-p",
    "no:cacheprovider",
)
# The tiers `--workers` may divide. The others either already run as bounded
# partitions of their own or execute through the installed distribution.
_PARALLEL_TIERS = ("fast", "browser", "shipped-sqlite")
# The tiers `--test-timeout-seconds` may bound with a per-test deadline.
_DEADLINE_TIERS = ("fast", "browser", "other-engines")
# Each fast-tier file's recorded wall time, which `--shard` balances on.
_FAST_TIMINGS = Path(__file__).with_name("fast_tier_timings.json")
# The recorded seconds fast shard 1 starts with before any file is dealt. In
# the gate, the job running shard 1 runs the source and frontend checks first,
# four to five minutes the other shard jobs do not spend, and a hosted runner
# spends about 0.45 of a second per recorded second, so shard 1 is dealt that
# much less recorded work and every fast job ends near the same time.
# Calibrate it again when the table is recorded on another machine.
_FAST_SHARD_ONE_HEAD_START = 600.0
# Each browser-tier test function's recorded time, every parameter set and its
# share of any module fixture included, which a browser `--shard` balances on.
_BROWSER_TIMINGS = Path(__file__).with_name("browser_tier_timings.json")
_RUN_EXIT_CODES = frozenset((pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED))
# The shape `unittest.TestResult` is handed a failure in, spelled out
# because typeshed keeps its own alias private.
_ExceptionInfo = (
    tuple[type[BaseException], BaseException, TracebackType | None]
    | tuple[None, None, None]
)
_SubTestInfo = (
    tuple[type[BaseException], BaseException, TracebackType]
    | tuple[None, None, None]
    | None
)


@dataclass(frozen=True, slots=True)
class TestCohort:
    discoveries: tuple[tuple[str, str], ...]
    # How `--workers` divides the cohort between processes. A file is the
    # natural unit: module and class fixtures stay inside one process, exactly
    # as a serial run scopes them. The browser cohort is four files, one of
    # which holds most of its time, so it divides each file's test functions
    # into at most one unit per worker instead. Every parameter set of one
    # function stays in one process, and a module fixture, such as the
    # Chromium payload verification, runs at most once per worker per file.
    parallel_unit: str = "file"


COHORTS = {
    "fast": TestCohort(
        discoveries=(
            ("tests/unit", "test_*.py"),
            ("tests/integration", "test_*.py"),
            ("tests/architecture", "test_*.py"),
        )
    ),
    "browser": TestCohort(
        discoveries=(("tests/browser", "test_*.py"),), parallel_unit="function"
    ),
    # The main journeys in Firefox and WebKit. They stay out of `browser`, whose
    # required check names and records one Chromium payload.
    "other-engines": TestCohort(discoveries=(("tests/engines", "test_*.py"),)),
    "slow": TestCohort(discoveries=(("tests/slow", "test_*.py"),)),
    # The hosted `container-image` job runs exactly the probe cases against
    # the binary extracted from the image it just built (#929). The file stays
    # a member of `slow`, the same way `required-installed` re-runs files that
    # `fast` owns: the slow tier remains the complete maintainer-local cohort.
    "probe": TestCohort(discoveries=(("tests/slow", "test_audio_probe.py"),)),
    # The same job reruns every file that asserts a query plan or a VM-step read
    # budget on the SQLite library extracted from that image (#1211): the runner's
    # newer SQLite plans some reads differently from the one the image ships.
    # Each file stays a member of `fast` or `slow`.
    "shipped-sqlite": TestCohort(
        discoveries=(
            ("tests/integration", "test_reviewer_spending_held.py"),
            ("tests/unit", "test_activity_reprojection.py"),
            ("tests/unit", "test_cover_download_store.py"),
            ("tests/unit", "test_cover_taste_judge_persistence.py"),
            ("tests/unit", "test_cover_taste_persistence.py"),
            ("tests/unit", "test_cover_taste_suggestions.py"),
            ("tests/unit", "test_library_edit_plans.py"),
            ("tests/unit", "test_pending_field_effect_lookup.py"),
            ("tests/unit", "test_preparation_presentation.py"),
            ("tests/unit", "test_preparation_scan_takeover.py"),
            ("tests/unit", "test_provider_recovery.py"),
            ("tests/unit", "test_provider_response_store.py"),
            ("tests/unit", "test_question_check_chain.py"),
            ("tests/unit", "test_regenerate_derived.py"),
            ("tests/unit", "test_review_attention_facts.py"),
            ("tests/unit", "test_review_covers.py"),
            ("tests/unit", "test_review_pipeline.py"),
            ("tests/unit", "test_review_read_indexes.py"),
            ("tests/unit", "test_reviewer_answer_store.py"),
            ("tests/slow", "test_review_read_indexes.py"),
        )
    ),
    "required-installed": TestCohort(
        discoveries=(
            ("tests/unit", "test_package.py"),
            ("tests/architecture", "test_import_boundaries.py"),
            ("tests/architecture", "test_epub_fixture_distribution.py"),
            ("tests/integration", "test_review_case_lifecycle.py"),
            ("tests/installed", "test_continuous_review_scale.py"),
        )
    ),
}


def _leaf_tests(suite: unittest.TestSuite) -> tuple[unittest.TestCase, ...]:
    tests: list[unittest.TestCase] = []
    for value in suite:
        if isinstance(value, unittest.TestSuite):
            tests.extend(_leaf_tests(value))
        else:
            tests.append(value)
    return tuple(tests)


def cohort_targets(root: Path, name: str) -> tuple[str, ...]:
    """Resolve one cohort's discoveries to the exact files pytest is given.

    Naming the files rather than the directories keeps the tier contract in
    `COHORTS`: a cohort admits exactly the paths its declared patterns match,
    and never a sibling that a directory-wide collection would sweep in.
    """

    if name in ("slow-remaining", "slow-owner-browser"):
        slow_targets = cohort_targets(root, "slow")
        return tuple(
            target
            for target in slow_targets
            if (Path(target).name == "test_owner_browser_responsiveness.py")
            == (name == "slow-owner-browser")
        )
    try:
        cohort = COHORTS[name]
    except KeyError:
        raise ValueError("unknown test cohort") from None
    targets: list[str] = []
    for relative, pattern in cohort.discoveries:
        targets.extend(sorted(str(path) for path in (root / relative).glob(pattern)))
    return tuple(targets)


def _verify_pytest_environment() -> None:
    """Refuse to run a tier under ambient pytest configuration.

    pytest incorporates these variables on its own. The runner supplies the
    exact arguments a tier's contract needs, so anything that adds options,
    loads or suppresses plugins, or writes to the diagnostic streams can change
    what runs or what is reported: `PYTEST_ADDOPTS='-k passing'` alone reduces a
    cohort to its passing subset, returns success, and reports the tier passed,
    while `PYTEST_ADDOPTS='--capture=fd'` silences the stall diagnostic. A tier
    fails closed rather than proceeding under rules it did not choose.

    Only the variable names are reported. They come from the closed list below,
    so naming them stays path-free; the values are arbitrary and may carry
    paths, so they are not echoed.
    """

    present = tuple(
        name for name in _REJECTED_PYTEST_ENVIRONMENT if os.environ.get(name)
    )
    if present:
        raise RuntimeError(f"pytest_environment_override:{','.join(present)}")


def _reduced_parameters(parameters: str, available: int) -> str:
    """Reduce one parameter set to a bounded component of the safe alphabet.

    Reduction alone leaves the identity as long as the parameters, so a long
    one still fails `_SAFE_TEST_ID` and still costs the stall diagnostic.
    Truncating alone would map distinct parameter sets onto one identity, which
    the collision guard would then refuse -- correctly, but on a legitimate
    cohort. The retained head is therefore paired with a digest of the exact
    parameters, so distinct parameters keep distinct identities and the guard
    stays a backstop rather than a tripwire.
    """

    reduced = _UNSAFE_IDENTITY_CHARACTER.sub("_", parameters)
    if len(reduced) <= available:
        return reduced
    digest = hashlib.sha256(parameters.encode("utf-8")).hexdigest()
    digest = digest[:_PARAMETER_DIGEST_CHARACTERS]
    head = reduced[: max(0, available - _PARAMETER_DIGEST_CHARACTERS - 1)]
    return f"{head}_{digest}"


def _case_identity(item: pytest.Item) -> str:
    """Name a collected case as a dotted, path-free identity.

    A `unittest.TestCase` case keeps exactly the name `TestCase.id()` produces,
    so a cohort digest is comparable across the engine change.

    A native pytest case has only a node id, which carries the file path and,
    when parameterized, its bracketed parameters. Neither may reach a cohort
    manifest, a reported failure identity, or the stall diagnostic, whose
    `_SAFE_TEST_ID` guard would withhold it entirely. It is rebuilt from the
    same parts a unittest identity uses, with the parameters as one further
    dotted component reduced to the safe alphabet.

    A case the `load_tests` protocol added carries unittest's own identity,
    which it was constructed with and this runner cannot rebuild from a node
    id it never had.
    """

    added = getattr(item, "unittest_identity", None)
    if added is not None:
        return added
    cls = getattr(item, "cls", None)
    if isinstance(cls, type):
        prefix = f"{cls.__module__}.{cls.__qualname__}"
    else:
        module = getattr(item, "module", None)
        prefix = getattr(module, "__name__", None) or item.nodeid.split("::")[0]
    name, bracket, parameters = item.name.partition("[")
    stem = f"{prefix}.{name}"
    if not bracket:
        return stem
    available = _MAX_IDENTITY_CHARACTERS - len(stem) - 1
    return f"{stem}.{_reduced_parameters(parameters.removesuffix(']'), available)}"


def _shared_fixture_identity(
    owner: str | None,
    phase: str,
    shared_setup: bool,
) -> str | None:
    """Name a class-scoped setup or teardown failure once, as unittest does.

    pytest injects `setUpClass`/`tearDownClass` as class-scoped fixtures and
    reports their outcome against every method of the class, so an unexecuted
    two-method class would otherwise report two tests run and two errors where
    unittest reports none run and one class-level error. A `TestCase` runs its
    instance `setUp` inside the call phase, so a call-phase failure belongs to
    the method rather than to the class.

    Not every setup phase a `TestCase` reports is that shared fixture, though,
    and `shared_setup` is what the caller has established about the one that
    actually raised. It is positive rather than an absence: a setup phase no
    fixture at all stands behind -- a `skip` mark, which pytest evaluates
    before any fixture runs -- is per-case, and reading it as shared would
    charge a per-method skip to `setUpClass` and drop that case from the run
    count. A function-scoped fixture is the instance `setUp` of a
    pytest-native suite: it runs once per case, so unittest's accounting for it
    is one error per case, not one for the class. A class carrying
    `__unittest_skip__` is likewise per-case, because unittest never reaches
    `setUpClass` for it and records one skip against each method it did not
    run -- where a `SkipTest` raised inside `setUpClass` is one class-level
    skip with nothing run.

    The teardown phase stays class-level unconditionally. Its unittest-parity
    edge is the mirror of the setup one -- a function-scoped fixture's
    finalizer raising is per-case -- but pytest reports a finalizer failure
    with no hook that names the fixture behind it, and #701 bounds this to the
    three setup-side and collection-side cases it names.
    """

    if owner is None or phase == "call":
        return None
    if phase == "setup" and not shared_setup:
        return None
    return f"{owner}.{'setUpClass' if phase == 'setup' else 'tearDownClass'}"


class _AddedCaseResult(unittest.TestResult):
    """Capture one added case's outcome without unittest's own reporting.

    `TestResult` keeps formatted text, not the exception, and the tier's
    failure-versus-error rule needs the exception itself. Retaining it lets the
    item re-raise the original, so an `AssertionError` stays a failure and
    everything else stays an error on the same rule every other case uses.
    """

    def __init__(self) -> None:
        super().__init__()
        self.raised: BaseException | None = None
        self.skip_reason: str | None = None

    def addError(self, test: unittest.TestCase, err: _ExceptionInfo) -> None:
        self.raised = err[1]

    def addFailure(self, test: unittest.TestCase, err: _ExceptionInfo) -> None:
        self.raised = err[1]

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        self.skip_reason = reason

    def addSubTest(
        self,
        test: unittest.TestCase,
        subtest: unittest.TestCase,
        # Narrower than `_ExceptionInfo` and optional, because a passing
        # subtest is reported through the same call with no exception.
        outcome: _SubTestInfo,
    ) -> None:
        # `TestResult` records a failed subtest directly, without passing it
        # through `addFailure`, so the first one is retained here too. Without
        # this the case still refuses the tier, but under the unexpected-
        # success message rather than the exception that actually raised.
        super().addSubTest(test, subtest, outcome)
        if outcome is not None and self.raised is None:
            self.raised = outcome[1]


class _AddedCaseItem(pytest.Item):
    """Run one case a module's `load_tests` added that pytest cannot collect.

    A `FunctionTestCase`, a case built inside `load_tests`, or one imported
    from a namespace pytest never sees has no node for pytest to collect, so
    the cohort would otherwise run everything else in the module and report a
    count that silently omits it. This item is the node the session needs to
    schedule that case and report its phases like any other.

    The case runs inside a one-case `unittest.TestSuite` rather than being
    called directly. `TestCase.__call__` runs the case body and its instance
    fixtures; `setUpClass`, `tearDownClass`, and the module-level pair belong
    to `TestSuite`, which is what actually orders and brackets them. Calling
    the leaf directly would run a case whose class setup never happened --
    reporting a failure unittest does not report. Delegating keeps that
    orchestration where unittest implements it instead of restating it here.
    """

    def __init__(self, *, name: str, parent: pytest.Module, case: unittest.TestCase):
        super().__init__(name=name, parent=parent)
        self._case = case
        self._raised: BaseException | None = None
        self.unittest_identity = case.id()

    def runtest(self) -> None:
        result = _AddedCaseResult()
        unittest.TestSuite((self._case,)).run(result)
        # A case can skip and still raise, from a cleanup or a `tearDown` that
        # runs anyway: unittest records one skip *and* one error and refuses
        # the run. Reporting only the skip here would let the tier pass, and
        # reporting only the error would lose a skip unittest counted, so the
        # error is held for the teardown phase -- the phase unittest raised it
        # in -- and both reach the accounting.
        self._raised = result.raised
        if result.skip_reason is not None:
            pytest.skip(result.skip_reason)
        if result.raised is not None:
            self._raised = None
            raise result.raised
        if not result.wasSuccessful():
            # Everything `wasSuccessful` refuses beyond the two branches above
            # is an unexpected success, which pytest reports through `xfail`
            # marks an added case has no node to carry. Refusing the tier is
            # the accounting that matters; the field it lands in is not.
            raise AssertionError("added_case_unexpected_success")

    def teardown(self) -> None:
        raised, self._raised = self._raised, None
        if raised is not None:
            raise raised

    def reportinfo(self) -> tuple[Path, None, str]:
        return self.path, None, self.unittest_identity


class _CohortRefusal(RuntimeError):
    """A refusal raised from a collection hook, carrying its own reason.

    pytest owns the exception: a hook that raises leaves the engine reporting
    an internal error and an exit code that says only "not OK", which the
    caller would otherwise flatten onto whichever generic reason it checks
    first. The reason is recorded on the session so the caller can state the
    one that actually happened.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _load_tests_reconciliation(
    modules: list[pytest.Module],
    items: list[pytest.Item],
) -> tuple[list[pytest.Item], list[pytest.Item], dict[ModuleType, list[pytest.Item]]]:
    """Reconcile a `load_tests` module's cohort with unittest's own case set.

    pytest does not implement `load_tests`, so a module that uses it to select
    a subset of its own namespace would otherwise contribute every `TestCase`
    reachable from that namespace -- including imported bases, whose cases
    already belong to another tier. Ask unittest for the module's authoritative
    case set and drop anything outside it.

    The protocol adds as well as selects, and the authoritative set is the one
    unittest returns, not the intersection with what pytest happened to
    collect. A case the protocol constructed, or imported from somewhere
    pytest cannot reach, is admitted as an item of its own rather than
    silently dropped.

    The suite is a sequence, not a set: `load_tests` chooses the order its
    cases run in, and a case it lists twice runs twice. The reconciled module
    keeps that order, and a repeated identity is refused rather than silently
    collapsed -- the cohort cannot account for two cases under one name, which
    is the same reason the collision guard exists.
    """

    loader = unittest.TestLoader()
    collected: dict[ModuleType, dict[str, pytest.Item]] = {}
    for item in items:
        module = getattr(item, "module", None)
        if module is not None:
            collected.setdefault(module, {})[_case_identity(item)] = item
    excluded: list[pytest.Item] = []
    added: list[pytest.Item] = []
    ordered: dict[ModuleType, list[pytest.Item]] = {}
    for collector in modules:
        try:
            module = collector.obj
        except (pytest.skip.Exception, unittest.SkipTest):
            # A module that skipped at import reports a skipped collection
            # rather than a failed one, and pytest caches no object for it, so
            # asking again re-imports and re-raises. It contributed no case to
            # reconcile.
            #
            # Both exceptions are load-bearing: pytest's `Skipped` and
            # `unittest.SkipTest` are unrelated classes, neither a subclass of
            # the other, and a module written against `unittest` reaches for
            # the latter -- which is the whole point of a tier that runs an
            # unconverted file unchanged.
            continue
        if not hasattr(module, "load_tests"):
            continue
        cases = _leaf_tests(loader.loadTestsFromModule(module))
        if loader.errors:
            raise _CohortRefusal("test_cohort_import_failed")
        identities = [case.id() for case in cases]
        if len(set(identities)) != len(identities):
            # unittest runs two cases that share an `id()` -- two
            # `FunctionTestCase`s over one function, say -- and reports them
            # separately. The manifest is keyed by identity and cannot, so
            # admitting them would run one and account for one where unittest
            # ran two. The cohort refuses instead of silently halving itself.
            raise _CohortRefusal("test_cohort_identity_collision")
        admitted = frozenset(identities)
        already = collected.get(module, {})
        excluded.extend(
            item for identity, item in already.items() if identity not in admitted
        )
        sequence: list[pytest.Item] = []
        for identity, case in zip(identities, cases, strict=True):
            existing = already.get(identity)
            if existing is not None:
                sequence.append(existing)
                continue
            item = _AddedCaseItem.from_parent(collector, name=identity, case=case)
            added.append(item)
            sequence.append(item)
        ordered[module] = sequence
    return excluded, added, ordered


def _in_load_tests_order(
    items: list[pytest.Item],
    ordered: dict[ModuleType, list[pytest.Item]],
) -> list[pytest.Item]:
    """Rebuild the session's items with each reconciled module in suite order.

    `load_tests` chooses the order its cases run in, and unittest honours it.
    Appending the added cases after everything pytest collected would run a
    module's own cases first and the protocol's additions last, so a suite
    whose order carries meaning would execute in an order unittest never
    produces. Each reconciled module's block is replaced in place, which also
    keeps the modules themselves in collection order.
    """

    if not ordered:
        return items
    emitted: set[int] = set()
    rebuilt: list[pytest.Item] = []
    for item in items:
        module = getattr(item, "module", None)
        sequence = ordered.get(module) if module is not None else None
        if sequence is None:
            rebuilt.append(item)
            continue
        if id(module) in emitted:
            continue
        emitted.add(id(module))
        rebuilt.extend(sequence)
    # A module whose protocol added every case it owns collected nothing to
    # anchor its block to, so its sequence has not been emitted yet.
    for module, sequence in ordered.items():
        if id(module) not in emitted:
            emitted.add(id(module))
            rebuilt.extend(sequence)
    return rebuilt


@dataclass(frozen=True, slots=True)
class _PhaseRecord:
    """One reported phase of one case, kept until the session can be accounted.

    `pytest_runtest_logreport` fires before `pytest_exception_interact`, so the
    exception type that separates a failure from an error is not known when a
    report arrives. Nothing is counted until the session ends.
    """

    nodeid: str
    identity: str
    shared: str | None
    phase: str
    outcome: str
    expected_failure: bool
    detail: str


class _CohortSession:
    """Observe one pytest session and account for it as a test tier.

    Failure and error accounting follows unittest's rule exactly: a case that
    raises `AssertionError` is a failure and anything else is an error,
    whichever phase raised it; a class-scoped setup or teardown failure is one
    class-level error and runs no tests.
    """

    def __init__(self) -> None:
        self._progress_lock = threading.Lock()
        self._current_test_id: str | None = None
        self._current_started_at = 0.0
        self._identities: dict[str, str] = {}
        self._owners: dict[str, str] = {}
        self._modules: list[pytest.Module] = []
        self._shared_setup_nodes: set[str] = set()
        self._decorator_skipped: set[str] = set()
        self._records: list[_PhaseRecord] = []
        self._assertions: dict[tuple[str, str], bool] = {}
        self.identifiers: tuple[str, ...] = ()
        self.node_targets: dict[str, str] = {}
        self.import_failed = False
        self.identity_collision = False
        self.refused: str | None = None
        self.tests_run = 0
        self.failures = 0
        self.errors = 0
        self.unexpected_successes = 0
        self.skipped: set[str] = set()
        self.failed_test_ids: set[str] = set()
        self.tracebacks: list[tuple[str, str]] = []
        # Every phase's duration per collected node, for recording timings.
        self.seconds: dict[str, float] = {}

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.import_failed = True

    def pytest_collectstart(self, collector: pytest.Collector) -> None:
        # A module whose `load_tests` adds every case it owns contributes no
        # collected item to reach it through, so the modules are recorded as
        # they are collected rather than recovered from the items afterwards.
        if isinstance(collector, pytest.Module):
            self._modules.append(collector)

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(
        self,
        fixturedef: pytest.FixtureDef[object],
        request: pytest.FixtureRequest,
    ) -> object:
        """Record which node owns a shared fixture that failed or skipped.

        This is the only point that names the fixture behind a setup phase:
        the report carries the phase and the outcome, never the fixture. What
        is recorded is the *node the fixture belongs to* -- the class for a
        class-scoped fixture, the module for a module-scoped one -- because a
        broader-scoped fixture raises once and pytest replays the cached
        exception for every later case in its scope, so there is no per-item
        call to observe.

        Recording shared ownership positively is what keeps the class-level
        rule off setup phases no fixture is behind at all. pytest evaluates a
        `skip` mark during setup without running any fixture, so treating an
        unexplained setup skip as shared would charge a per-method
        `@pytest.mark.skip` to `setUpClass` and drop that case from the run
        count.
        """

        try:
            return (yield)
        except BaseException:
            if fixturedef.scope != "function":
                self._shared_setup_nodes.add(request.node.nodeid)
            raise

    def _shared_setup(self, nodeid: str) -> bool:
        """Whether a shared fixture owning this case failed or skipped.

        A class-scoped fixture is recorded against its class node and a
        module-scoped one against its module node, so ownership is a node-id
        prefix rather than an equality. A `__unittest_skip__` class is excluded
        because unittest attributes that skip to each method it did not run,
        not to the class.
        """

        if nodeid in self._decorator_skipped:
            return False
        return any(
            not owner or nodeid == owner or nodeid.startswith(f"{owner}::")
            for owner in self._shared_setup_nodes
        )

    def pytest_collection_modifyitems(
        self,
        config: pytest.Config,
        items: list[pytest.Item],
    ) -> None:
        if self.import_failed:
            # A module that failed to collect has no imported object to ask
            # about `load_tests`, and asking raises rather than answering. The
            # cohort is already refused on the collection failure alone, so
            # leaving the identities empty reports that and nothing else.
            return
        try:
            excluded, added, ordered = _load_tests_reconciliation(self._modules, items)
        except _CohortRefusal as refusal:
            self.refused = refusal.reason
            raise
        # Every other identity is built path-free from a module, class, and
        # function name. An added one is whatever `TestCase.id()` returned, so
        # a case reached through a path-named module or an overridden `id()`
        # would carry that text into the manifest digest and into the reported
        # failure identity. The cohort refuses rather than reporting it, and
        # the flag carries the reason past the engine's own exit code.
        if any(
            _SAFE_TEST_ID.fullmatch(item.unittest_identity) is None for item in added
        ):
            self.refused = "test_cohort_identity_unsafe"
            raise _CohortRefusal(self.refused)
        if excluded:
            dropped = {item.nodeid for item in excluded}
            items[:] = [item for item in items if item.nodeid not in dropped]
            config.hook.pytest_deselected(items=excluded)
        items[:] = _in_load_tests_order(items, ordered)
        self._identities = {item.nodeid: _case_identity(item) for item in items}
        # A node id is relative to the rootdir pytest inferred, which a worker
        # started elsewhere need not share, so a unit names its cases through
        # the collected file's own absolute path instead.
        self.node_targets = {
            item.nodeid: f"{item.path}::{item.nodeid.partition('::')[2]}"
            for item in items
        }
        # unittest never runs `setUpClass` for a class it was told to skip; it
        # records one skip against each method instead, so the class-level rule
        # must not claim those the way it claims a `SkipTest` raised inside a
        # `setUpClass` that did run. pytest reports both through the same
        # class-scoped fixture, so the class itself is the only thing that
        # separates them.
        self._decorator_skipped.update(
            item.nodeid
            for item in items
            if getattr(getattr(item, "cls", None), "__unittest_skip__", False)
        )
        self._owners = {
            item.nodeid: f"{item.cls.__module__}.{item.cls.__qualname__}"
            for item in items
            if isinstance(getattr(item, "cls", None), type)
            and issubclass(item.cls, unittest.TestCase)
        }
        self.identifiers = tuple(sorted(self._identities.values()))
        # Reducing a parameter set to the safe alphabet could map two distinct
        # cases onto one name, which would silently shrink the manifest. A
        # cohort whose identities are not unique is not accountable.
        self.identity_collision = len(set(self.identifiers)) != len(self.identifiers)

    def identity(self, nodeid: str) -> str:
        """The reported identity of one collected case."""

        return self._identities[nodeid]

    def pytest_runtest_logstart(self, nodeid: str, location: object) -> None:
        identifier = self._identities.get(nodeid, nodeid)
        with self._progress_lock:
            self._current_test_id = (
                identifier if _SAFE_TEST_ID.fullmatch(identifier) is not None else None
            )
            self._current_started_at = time.monotonic()

    def pytest_runtest_logfinish(self, nodeid: str, location: object) -> None:
        with self._progress_lock:
            self._current_test_id = None
            self._current_started_at = 0.0

    def pytest_exception_interact(
        self,
        node: pytest.Item | pytest.Collector,
        call: pytest.CallInfo[object],
        report: pytest.CollectReport | pytest.TestReport,
    ) -> None:
        if not isinstance(report, pytest.TestReport) or call.excinfo is None:
            return
        self._assertions[(report.nodeid, call.when)] = isinstance(
            call.excinfo.value, AssertionError
        )

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        phase = report.when or "call"
        self.seconds[report.nodeid] = (
            self.seconds.get(report.nodeid, 0.0) + report.duration
        )
        self._records.append(
            _PhaseRecord(
                nodeid=report.nodeid,
                identity=self._identities.get(report.nodeid, report.nodeid),
                shared=_shared_fixture_identity(
                    self._owners.get(report.nodeid),
                    phase,
                    self._shared_setup(report.nodeid),
                ),
                phase=phase,
                outcome=report.outcome,
                expected_failure=hasattr(report, "wasxfail"),
                detail=report.longreprtext,
            )
        )

    def account(self) -> None:
        """Reduce the recorded phases to the tier's reported counts."""

        shared_seen: set[str] = set()
        for record in self._records:
            # A case whose setup ran started, whether that setup then passed,
            # skipped, or failed for that case alone -- exactly what unittest
            # counts for an instance `setUp` that raises. Shared setup is the
            # one that runs nothing: unittest reports no tests run for a
            # `setUpClass` that failed and for one that raised `SkipTest`.
            if record.phase == "setup" and (
                record.outcome == "passed" or record.shared is None
            ):
                self.tests_run += 1
            if record.outcome == "skipped":
                if not record.expected_failure:
                    # Only shared *setup* collapses onto one identity, and only
                    # because nothing ran. A teardown-phase skip follows a case
                    # that already ran, so it stays that case's own.
                    shared_skip = record.shared if record.phase == "setup" else None
                    self.skipped.add(shared_skip or record.identity)
                continue
            if record.outcome == "passed":
                if record.expected_failure:
                    # A non-strict `xfail` that passes. unittest counts this
                    # separately and still refuses to call the run successful.
                    self.unexpected_successes += 1
                    self.failed_test_ids.add(record.identity)
                continue
            if record.shared is not None:
                if record.shared in shared_seen:
                    continue
                shared_seen.add(record.shared)
                self.errors += 1
                self.failed_test_ids.add(record.shared)
                self.tracebacks.append((record.shared, record.detail))
                continue
            if self._assertions.get((record.nodeid, record.phase), False):
                self.failures += 1
            else:
                self.errors += 1
            self.failed_test_ids.add(record.identity)
            self.tracebacks.append((record.identity, record.detail))

    def stalled_test(self, now: float) -> str | None:
        with self._progress_lock:
            if (
                self._current_test_id is None
                or now - self._current_started_at < _STALL_DIAGNOSTIC_SECONDS
            ):
                return None
            return self._current_test_id


def _drive_pytest(
    root: Path,
    name: str,
    session: _CohortSession,
    *,
    collect_only: bool,
    targets: tuple[str, ...] | None = None,
) -> pytest.ExitCode | int:
    _verify_pytest_environment()
    if targets is None:
        targets = cohort_targets(root, name)
    if not targets:
        raise RuntimeError("empty test cohort")
    arguments = [*_PYTEST_ARGUMENTS, *targets]
    if collect_only:
        arguments.insert(0, "--collect-only")
    with Path(os.devnull).open("w", encoding="utf-8") as discarded:
        with redirect_stdout(discarded), redirect_stderr(discarded):
            return pytest.main(arguments, plugins=[session])


def _collected(root: Path, name: str) -> _CohortSession:
    """Collect a whole cohort, refusing it as a run of it would be refused."""

    session = _CohortSession()
    outcome = _drive_pytest(root, name, session, collect_only=True)
    if session.refused is not None:
        raise RuntimeError(session.refused)
    if session.import_failed or outcome != pytest.ExitCode.OK:
        raise RuntimeError("test_cohort_import_failed")
    if session.identity_collision:
        raise RuntimeError("test_cohort_identity_collision")
    if not session.identifiers:
        raise RuntimeError("empty test cohort")
    return session


def collect_cohort(root: Path, name: str) -> tuple[str, ...]:
    return _collected(root, name).identifiers


def _verify_slow_partition(root: Path) -> None:
    """Both bounded executions must cover the complete current slow inventory."""
    full = set(collect_cohort(root, "slow"))
    remaining = set(collect_cohort(root, "slow-remaining"))
    owner = set(collect_cohort(root, "slow-owner-browser"))
    if not remaining or not owner or remaining & owner or remaining | owner != full:
        raise RuntimeError("slow_partition_invalid")


def cohort_manifest(root: Path, name: str) -> dict[str, object]:
    identifiers = collect_cohort(root, name)
    digest = hashlib.sha256("\n".join(identifiers).encode("utf-8")).hexdigest()
    return {
        "schema": "test-cohort-v1",
        "tier": name,
        "test_count": len(identifiers),
        "test_ids_sha256": digest,
    }


@dataclass(frozen=True, slots=True)
class _CohortResult:
    """What one execution found, before it is reported as a tier verdict.

    A serial tier produces exactly one. A parallel tier produces one per work
    unit inside each worker and merges them, so both modes reach the same
    reporting through the same fields.
    """

    identifiers: tuple[str, ...]
    engine_ok: bool
    tests_run: int
    failures: int
    errors: int
    unexpected_successes: int
    skipped: frozenset[str]
    failed_test_ids: frozenset[str]
    tracebacks: tuple[tuple[str, str], ...]
    # Each case's time, every phase included, by its absolute node target. Only
    # an in-process run records it; a merged parallel run leaves it empty.
    seconds: tuple[tuple[str, float], ...] = ()


def _execute_cohort(
    root: Path,
    name: str,
    test_timeout_seconds: int | None = None,
    *,
    targets: tuple[str, ...] | None = None,
) -> _CohortResult:
    """Run a cohort, or the explicit `targets` of one work unit, in-process.

    A work unit is a slice, so it may legitimately hold no case -- a file whose
    only module skips at import, say. Emptiness is the whole cohort's property
    and is refused by whoever sees the whole cohort.
    """

    session = _CohortSession()
    stopped = threading.Event()
    reporter = threading.Thread(
        target=_report_stalled_test,
        args=(session, stopped, test_timeout_seconds),
        kwargs={"tier": name},
        daemon=True,
    )
    reporter.start()
    try:
        outcome = _drive_pytest(
            root, name, session, collect_only=False, targets=targets
        )
    finally:
        stopped.set()
        reporter.join(timeout=2)
    partial = targets is not None
    if session.refused is not None:
        raise RuntimeError(session.refused)
    if session.import_failed:
        raise RuntimeError("test_cohort_import_failed")
    if session.identity_collision:
        raise RuntimeError("test_cohort_identity_collision")
    if not session.identifiers and not partial:
        raise RuntimeError("empty test cohort")
    completed: tuple[pytest.ExitCode, ...] = (pytest.ExitCode.OK,)
    if partial:
        completed += (pytest.ExitCode.NO_TESTS_COLLECTED,)
    if outcome not in _RUN_EXIT_CODES and outcome not in completed:
        raise RuntimeError("test_cohort_run_failed")
    session.account()
    return _CohortResult(
        identifiers=session.identifiers,
        engine_ok=outcome in completed,
        tests_run=session.tests_run,
        failures=session.failures,
        errors=session.errors,
        unexpected_successes=session.unexpected_successes,
        skipped=frozenset(session.skipped),
        failed_test_ids=frozenset(session.failed_test_ids),
        tracebacks=tuple(session.tracebacks),
        seconds=tuple(
            (session.node_targets[nodeid], value)
            for nodeid, value in session.seconds.items()
            if nodeid in session.node_targets
        ),
    )


def _report_cohort(name: str, result: _CohortResult) -> bool:
    # pytest's exit code alone is not the tier's verdict. A non-strict `xfail`
    # that passes leaves it `OK` while the run holds an unexpected success, and
    # unittest refused to call such a run successful. The tier passes only when
    # the engine and the runner's own accounting both find nothing.
    if (
        result.engine_ok
        and not result.failed_test_ids
        and not result.unexpected_successes
    ):
        print(
            json.dumps(
                {
                    "schema": "test-tier-result-v1",
                    "skipped": len(result.skipped),
                    "status": "passed",
                    "tests_run": result.tests_run,
                    "tier": name,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return True
    tracebacks = tuple(sorted(result.tracebacks))
    _report_failure_tracebacks(name, tracebacks)
    print(
        json.dumps(
            {
                "errors": result.errors,
                "failed_test_ids": sorted(result.failed_test_ids),
                "failures": result.failures,
                "reason": "test_tier_failed",
                "schema": "test-tier-result-v1",
                "status": "failed",
                "tests_run": result.tests_run,
                "tier": name,
                "unexpected_successes": result.unexpected_successes,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        file=sys.stderr,
    )
    return False


def run_cohort(root: Path, name: str, test_timeout_seconds: int | None = None) -> bool:
    return _report_cohort(name, _execute_cohort(root, name, test_timeout_seconds))


def _parallel_units(
    root: Path, name: str, workers: int = 1
) -> tuple[tuple[tuple[str, ...], ...], tuple[str, ...] | None]:
    """Divide a cohort into work units, largest expected first.

    A file unit is complete by construction: every file `cohort_targets`
    names is exactly one unit. A function unit is a slice of a collected
    file, so the identities collection found are returned beside the units,
    and the merged run must account for exactly those.

    Units start in descending expected size because a free worker takes the
    next unit as soon as it finishes one, so a large unit started last would
    run alone at the end. File units are put in recorded-time order later,
    by `_shard_units`. A function unit holds whole test functions of one
    file, dealt largest first to the smallest of at most `workers` units for
    that file, and is sized by its parameter sets.
    """

    targets = cohort_targets(root, name)
    if not targets:
        raise RuntimeError("empty test cohort")
    if COHORTS[name].parallel_unit == "file":
        ordered = sorted(
            targets, key=lambda target: (-Path(target).stat().st_size, target)
        )
        return tuple((target,) for target in ordered), None
    session = _collected(root, name)
    functions = _function_targets(session)
    files: dict[str, list[list[str]]] = {}
    for function, members in functions.items():
        files.setdefault(function.partition("::")[0], []).append(members)
    units: list[list[str]] = []
    for members_by_function in files.values():
        chunks: list[list[str]] = [
            [] for _ in range(min(workers, len(members_by_function)))
        ]
        for members in sorted(members_by_function, key=lambda m: (-len(m), m[0])):
            min(chunks, key=len).extend(members)
        units.extend(chunks)
    units.sort(key=lambda unit: (-len(unit), unit[0]))
    return tuple(tuple(unit) for unit in units), session.identifiers


def _function_targets(session: _CohortSession) -> dict[str, list[str]]:
    """Group a collected cohort's node targets by test function, in run order.

    A function's key is its absolute file path and its name, so every
    parameter set of one function belongs to one group.
    """

    functions: dict[str, list[str]] = {}
    for target in session.node_targets.values():
        functions.setdefault(target.partition("[")[0], []).append(target)
    return functions


def _recorded_seconds(root: Path, tier: str = "fast") -> dict[str, float]:
    """Read a tier's recorded run times, keyed by absolute file or function.

    `fast` records each file and `browser` each test function, so each key is
    the absolute path of the file, followed for `browser` by `::` and the
    function's name.
    """

    path = _FAST_TIMINGS if tier == "fast" else _BROWSER_TIMINGS
    try:
        table = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(table, dict) or table.get("schema") != f"{tier}-tier-timings-v1":
        return {}
    seconds = table.get("seconds")
    if not isinstance(seconds, dict):
        return {}
    return {
        str(root / path): float(value)
        for path, value in seconds.items()
        if isinstance(value, int | float) and not isinstance(value, bool)
    }


def _shard_units(
    root: Path, units: tuple[tuple[str, ...], ...], index: int, count: int
) -> tuple[tuple[str, ...], ...]:
    """Return the file units shard `index` of `count` runs.

    Each unit, longest expected first, goes to the shard expecting the least
    time so far, the lowest-numbered on a tie. Every shard computes the same
    split from the same tree, so the shards together run every unit exactly
    once. A file's expected time is its recorded run time; a file with none
    is estimated from its size at the recorded files' rate. The record only
    balances the shards: a stale one makes them uneven, never incomplete.
    Shard 1 starts `_FAST_SHARD_ONE_HEAD_START` ahead, so it is dealt less,
    unless that would leave it no file. A file `slow` owns comes first: the
    table never holds one, and its size says nothing about its cost.
    """

    recorded = _recorded_seconds(root)
    slow = root / "tests" / "slow"
    sizes = {target: Path(target).stat().st_size for unit in units for target in unit}
    known = [target for target in sizes if target in recorded]
    known_bytes = sum(sizes[target] for target in known)
    rate = sum(recorded[target] for target in known) / known_bytes if known_bytes else 1
    expected = {
        unit: sum(
            math.inf
            if Path(target).parent == slow
            else recorded.get(target, sizes[target] * rate)
            for target in unit
        )
        for unit in units
    }
    # The allowance is sized for the gate's four shards. Where it would leave
    # shard 1 nothing, as with many more shards, every shard drops it alike.
    allowance = _FAST_SHARD_ONE_HEAD_START
    if not _balanced_share(expected, 1, count, allowance):
        allowance = 0.0
    return _balanced_share(expected, index, count, allowance)


def _balanced_share(
    expected: dict[tuple[str, ...], float],
    index: int,
    count: int,
    head_start: float = 0.0,
) -> tuple[tuple[str, ...], ...]:
    """Deal units, longest expected first, to the least-loaded of `count` shares.

    Share 1 starts loaded with `head_start`. A tie goes to the lowest-numbered
    share and equal times are dealt in unit order, so every shard computes the
    same split from the same expectations.
    """

    loads = [head_start] + [0.0] * (count - 1)
    owned: list[list[tuple[str, ...]]] = [[] for _ in range(count)]
    for unit in sorted(expected, key=lambda unit: (-expected[unit], unit)):
        shard = loads.index(min(loads))
        loads[shard] += expected[unit]
        owned[shard].append(unit)
    return tuple(owned[index - 1])


def _browser_shard(
    root: Path, index: int, count: int
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return the node targets shard `index` of `count` runs, and their identities.

    The unit is a test function with every parameter set, so a function never
    spans two shards. Its expected time is its recorded time; a function with
    none is estimated per parameter set at the recorded functions' rate. The
    targets come back in the cohort's own run order, so a shard runs its cases
    in the order the serial tier would.
    """

    session = _collected(root, "browser")
    functions = _function_targets(session)
    recorded = _recorded_seconds(root, "browser")
    known = [function for function in functions if function in recorded]
    known_cases = sum(len(functions[function]) for function in known)
    rate = sum(recorded[function] for function in known) / known_cases if known else 1
    expected = {
        tuple(members): recorded.get(function, len(members) * rate)
        for function, members in functions.items()
    }
    owned = {
        target for unit in _balanced_share(expected, index, count) for target in unit
    }
    return (
        tuple(target for target in session.node_targets.values() if target in owned),
        tuple(
            sorted(
                session.identity(nodeid)
                for nodeid, target in session.node_targets.items()
                if target in owned
            )
        ),
    )


def _write_recorded_seconds(root: Path, tier: str, seconds: dict[str, float]) -> None:
    """Record a tier's times, by file or function, as the table shards balance on."""

    table = {
        "schema": f"{tier}-tier-timings-v1",
        "seconds": {
            Path(key).relative_to(root).as_posix(): round(elapsed, 1)
            for key, elapsed in sorted(seconds.items())
        },
    }
    (_FAST_TIMINGS if tier == "fast" else _BROWSER_TIMINGS).write_text(
        json.dumps(table, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )


def _run_worker_unit(
    root: Path,
    name: str,
    targets: tuple[str, ...],
    result_path: Path,
    test_timeout_seconds: int | None,
) -> None:
    """Run one work unit and record what it found for the coordinating tier.

    A refusal is recorded rather than raised, so the coordinator reports the
    reason the unit actually hit instead of only that a worker failed.
    """

    record: dict[str, object]
    try:
        result = _execute_cohort(root, name, test_timeout_seconds, targets=targets)
    except RuntimeError as error:
        record = {"reason": str(error)}
    else:
        record = {
            "engine_ok": result.engine_ok,
            "errors": result.errors,
            "failed_test_ids": sorted(result.failed_test_ids),
            "failures": result.failures,
            "identifiers": list(result.identifiers),
            "skipped": sorted(result.skipped),
            "tests_run": result.tests_run,
            "tracebacks": [list(pair) for pair in result.tracebacks],
            "unexpected_successes": result.unexpected_successes,
        }
    record["schema"] = "test-tier-worker-v1"
    result_path.write_text(
        json.dumps(record, sort_keys=True, separators=(",", ":")), encoding="utf-8"
    )


def _spawn_worker_unit(
    root: Path,
    name: str,
    targets: tuple[str, ...],
    result_path: Path,
    test_timeout_seconds: int | None,
) -> dict[str, object]:
    """Run one unit in a fresh interpreter and read back its record.

    Each unit gets its own process, so no module, fixture or global a unit
    leaves behind can reach another, and the unit's own stall and deadline
    diagnostics reach this tier's standard error unchanged. A worker that
    leaves no record -- a deadline hard-exit, a crash -- refuses the tier.
    """

    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        name,
        "--worker-result",
        str(result_path),
    ]
    if test_timeout_seconds is not None:
        command.extend(("--test-timeout-seconds", str(test_timeout_seconds)))
    for target in targets:
        command.extend(("--worker-target", target))
    subprocess.run(
        command,
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        check=False,
    )
    try:
        record = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"reason": "test_tier_worker_exited"}
    if not isinstance(record, dict) or record.get("schema") != "test-tier-worker-v1":
        return {"reason": "test_tier_worker_exited"}
    return record


def _merge_worker_records(
    records: list[dict[str, object]],
    expected: tuple[str, ...] | None,
) -> _CohortResult:
    """Combine every unit's record into the one result a serial run reports.

    A refusal in any unit refuses the tier, first unit first so the reason is
    deterministic. Identities must stay unique across units, the cohort must
    be non-empty as a whole, and a function split must account for exactly
    the cases its collection found -- otherwise a unit dropped or duplicated
    cases and the counts would describe some other cohort.
    """

    for record in records:
        if "reason" in record:
            raise RuntimeError(str(record["reason"]))
    identifiers = [
        str(identifier)
        for record in records
        for identifier in _sequence(record["identifiers"])
    ]
    if len(set(identifiers)) != len(identifiers):
        raise RuntimeError("test_cohort_identity_collision")
    if not identifiers:
        raise RuntimeError("empty test cohort")
    if expected is not None and sorted(identifiers) != sorted(expected):
        raise RuntimeError("test_cohort_partition_invalid")
    return _CohortResult(
        identifiers=tuple(sorted(identifiers)),
        engine_ok=all(record["engine_ok"] is True for record in records),
        tests_run=sum(_count(record["tests_run"]) for record in records),
        failures=sum(_count(record["failures"]) for record in records),
        errors=sum(_count(record["errors"]) for record in records),
        unexpected_successes=sum(
            _count(record["unexpected_successes"]) for record in records
        ),
        skipped=frozenset(
            str(value) for record in records for value in _sequence(record["skipped"])
        ),
        failed_test_ids=frozenset(
            str(value)
            for record in records
            for value in _sequence(record["failed_test_ids"])
        ),
        tracebacks=tuple(
            (str(pair[0]), str(pair[1]))
            for record in records
            for pair in (_sequence(value) for value in _sequence(record["tracebacks"]))
        ),
    )


def _sequence(value: object) -> list[object]:
    if not isinstance(value, list):
        raise RuntimeError("test_tier_worker_exited")
    return value


def _count(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise RuntimeError("test_tier_worker_exited")
    return value


def run_cohort_in_parallel(
    root: Path,
    name: str,
    workers: int,
    test_timeout_seconds: int | None = None,
    shard: tuple[int, int] | None = None,
    record_timings: bool = False,
) -> bool:
    """Run a cohort across `workers` processes and report it as one tier.

    The verdict, counts and failure diagnostics are the ones a serial run of
    the same cohort reports; only the wall-clock time differs. With `shard`,
    only that shard's file units run, and the report covers just those. With
    `record_timings`, each unit's wall time replaces the recorded table once the run passes.
    """

    _verify_pytest_environment()
    units, expected = _parallel_units(root, name, workers)
    if COHORTS[name].parallel_unit == "file":
        units = _shard_units(root, units, *(shard or (1, 1)))
    seconds = [0.0] * len(units)

    def timed(position: int, directory: Path) -> dict[str, object]:
        started = time.monotonic()
        record = _spawn_worker_unit(
            root,
            name,
            units[position],
            directory / f"unit-{position}.json",
            test_timeout_seconds,
        )
        seconds[position] = time.monotonic() - started
        return record

    with tempfile.TemporaryDirectory(prefix="ml-tier-") as scratch:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            records = list(
                pool.map(
                    lambda position: timed(position, Path(scratch)), range(len(units))
                )
            )
    passed = _report_cohort(name, _merge_worker_records(records, expected))
    # Only a complete, passing run is representative: a crashed, refused or
    # failing unit would leave a partial time that unbalances later shards.
    if record_timings and passed:
        _write_recorded_seconds(
            root,
            name,
            {unit[0]: elapsed for unit, elapsed in zip(units, seconds, strict=True)},
        )
    return passed


def run_browser_shard(
    root: Path, index: int, count: int, test_timeout_seconds: int | None = None
) -> bool:
    """Run shard `index` of `count` of the browser tier, serially, in-process.

    Each shard collects the whole cohort and computes the same split, so the
    shards together run every case exactly once, each on a runner of its own
    with one Chromium at a time, as the serial tier runs them. The report
    covers just this shard, and the shard is refused unless it ran exactly the
    cases its split names.
    """

    targets, identifiers = _browser_shard(root, index, count)
    if not targets:
        raise RuntimeError("empty test cohort")
    result = _execute_cohort(root, "browser", test_timeout_seconds, targets=targets)
    if result.identifiers != identifiers:
        raise RuntimeError("test_cohort_partition_invalid")
    return _report_cohort("browser", result)


def record_browser_timings(root: Path, test_timeout_seconds: int | None = None) -> bool:
    """Run the whole browser tier serially and, if it passes, record its times.

    Each function's time is the sum of its cases' setup, call and teardown, so
    a module fixture is charged to the function that first needs it, which is
    where a shard pays for it too.
    """

    result = _execute_cohort(root, "browser", test_timeout_seconds)
    passed = _report_cohort("browser", result)
    if passed:
        functions: dict[str, float] = {}
        for target, elapsed in result.seconds:
            function = target.partition("[")[0]
            functions[function] = functions.get(function, 0.0) + elapsed
        _write_recorded_seconds(root, "browser", functions)
    return passed


def _exception_line_offset(encoded: bytes) -> int | None:
    """Byte offset of the last raised exception's own line, or `None`.

    A `--tb=native` report is a frame block introduced by
    `Traceback (most recent call last):`, then the exception line, then
    whatever the exception message itself carries. Every frame line is
    indented, so the exception line is the first unindented non-empty line
    after the block -- which is also what stops this at the identity rather
    than at an unindented line inside the message, such as Playwright's
    `Call log:`.

    The *last* block wins. A chained failure prints the original, then
    `During handling of the above exception, another exception occurred:`,
    then the exception that actually reached the runner. That final one is the
    identity; the earlier ones are context and are the first thing worth
    dropping.

    `None` means the detail is not a native traceback at all -- pytest reports
    a collection error or an internal failure as prose -- and the caller falls
    back to retaining the literal head.
    """

    block_end: int | None = None
    offset = 0
    for line in encoded.split(b"\n"):
        if line == _NATIVE_TRACEBACK_HEADER:
            block_end = offset + len(line) + 1
        offset += len(line) + 1
    if block_end is None:
        return None
    offset = block_end
    for line in encoded[block_end:].split(b"\n"):
        if line.strip() and not line[:1].isspace():
            return offset
        offset += len(line) + 1
    return None


def _retained_traceback(encoded: bytes) -> str:
    """Reduce an over-long traceback to two windows and declare what it drops.

    The first window is anchored on the exception line so the error identity
    survives; it falls back to the literal head when there is no frame block
    to anchor on, and when the exception line already sits inside the tail,
    where anchoring would only narrow what is kept.

    The windows never overlap and never run backwards: the tail is clamped to
    start no earlier than the first window ends. A detail only slightly over
    budget therefore yields windows that meet, and two windows that meet are
    merged into one before anything is emitted -- otherwise the separator
    would fabricate a line break in the middle of bytes that are contiguous in
    the report, which is the same class of lie as a wrong elision count. Each
    declared count is the length of the gap it stands in, so the arithmetic
    stays true whichever way the windows were clamped.
    """

    total = len(encoded)
    anchor = _exception_line_offset(encoded)
    head_start = 0
    if anchor is not None and anchor < total - _TEST_TRACEBACK_TAIL_BYTES:
        head_start = anchor
    head_end = min(head_start + _TEST_TRACEBACK_HEAD_BYTES, total)
    tail_start = max(
        total - (_MAX_TEST_TRACEBACK_BYTES - (head_end - head_start)), head_end
    )

    regions: list[list[int]] = []
    for start, end in ((head_start, head_end), (tail_start, total)):
        if end <= start:
            continue
        if regions and regions[-1][1] == start:
            regions[-1][1] = end
        else:
            regions.append([start, end])

    pieces: list[str] = []
    cursor = 0
    for start, end in regions:
        if start > cursor:
            pieces.append(f"[elided {start - cursor} bytes]")
        pieces.append(encoded[start:end].decode("utf-8", "replace"))
        cursor = end
    return "\n".join(pieces)


def _report_failure_tracebacks(
    tier: str,
    tracebacks: tuple[tuple[str, str], ...],
) -> None:
    """Emit bounded per-test tracebacks on the narrative diagnostic stream.

    The machine-readable ``test-tier-result-v1`` and ``test-tier-stall-v1``
    lines stay on standard error. This stream stays on standard output so no
    consumer of either schema sees narrative text on its stream. Raw cohort
    output remains discarded; only the formatted traceback of a failing test
    is reported.

    Every emitted byte is charged against the aggregate ceiling, framing
    included: many short failures carrying long test identifiers would
    otherwise be bounded by nothing. Room for the closing omission notice is
    reserved up front so truncation is always declared.
    """
    reserved = len(f"==== {tier} tracebacks omitted: {len(tracebacks)} ====\n".encode())
    remaining = _MAX_TRACEBACK_STREAM_BYTES - reserved
    omitted = 0
    for index, (identifier, detail) in enumerate(tracebacks):
        encoded = detail.encode("utf-8", "replace")
        if len(encoded) > _MAX_TEST_TRACEBACK_BYTES:
            body = _retained_traceback(encoded)
        else:
            body = encoded.decode("utf-8", "replace")
        block = f"==== {tier} failure: {identifier} ====\n"
        block += body if body.endswith("\n") else f"{body}\n"
        charged = len(block.encode("utf-8"))
        if charged > remaining:
            omitted = len(tracebacks) - index
            break
        remaining -= charged
        sys.stdout.write(block)
    if omitted:
        sys.stdout.write(f"==== {tier} tracebacks omitted: {omitted} ====\n")
    sys.stdout.flush()


def _report_stalled_test(
    session: _CohortSession,
    stopped: threading.Event,
    test_timeout_seconds: int | None = None,
    *,
    tier: str,
) -> None:
    reported: str | None = None
    while not stopped.wait(timeout=1):
        if test_timeout_seconds is not None:
            # Identity, start and finish are one atomic lifecycle. Never act on
            # a snapshot after releasing this lock: the test may have finished.
            with session._progress_lock:
                if (
                    session._current_test_id is not None
                    and time.monotonic() - session._current_started_at
                    >= test_timeout_seconds
                ):
                    try:
                        payload = (
                            json.dumps(
                                {
                                    "schema": "test-tier-timeout-v1",
                                    "tier": tier,
                                    "test_id": session._current_test_id,
                                    "timeout_seconds": test_timeout_seconds,
                                },
                                sort_keys=True,
                                separators=(",", ":"),
                            )
                            + "\n"
                        ).encode("ascii")

                        def write_timeout(record: bytes = payload) -> None:
                            # One terminal attempt can block in the OS, but it
                            # must never hold up termination or take this lock.
                            try:
                                os.write(2, record)
                            except OSError:
                                pass

                        writer = threading.Thread(target=write_timeout, daemon=True)
                        writer.start()
                        writer.join(timeout=0.1)
                    finally:
                        # Exception handlers in the test cannot absorb this.
                        os._exit(1)
            # Timeout mode has no early writes that could block its watchdog.
            continue
        identifier = session.stalled_test(time.monotonic())
        if identifier is None or identifier == reported:
            continue
        diagnostic = json.dumps(
            {
                "schema": "test-tier-stall-v1",
                "status": "running",
                "test_id": identifier,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        print(diagnostic, file=sys.__stderr__, flush=True)
        reported = identifier


def _verify_exact_source(root: Path, expected_sha: str) -> None:
    if len(expected_sha) != 40 or any(
        value not in "0123456789abcdef" for value in expected_sha
    ):
        raise RuntimeError("source_identity_invalid")
    try:
        actual = subprocess.run(
            ("git", "-C", str(root), "rev-parse", "HEAD"),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        dirty = subprocess.run(
            (
                "git",
                "-C",
                str(root),
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
            ),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise RuntimeError("source_provenance_unavailable") from None
    if actual != expected_sha:
        raise RuntimeError("source_identity_mismatch")
    if dirty:
        raise RuntimeError("source_not_clean")


def _run_complete(root: Path, source_sha: str) -> bool:
    _verify_exact_source(root, source_sha)
    if not run_cohort(root, "fast"):
        return False
    browser_verified = subprocess.run(
        (sys.executable, str(root / "scripts" / "verify_playwright_browser.py")),
        cwd=root,
        check=False,
    )
    if browser_verified.returncode != 0:
        return False
    if not run_cohort(root, "browser"):
        return False
    completed = subprocess.run(
        (
            sys.executable,
            str(root / "scripts" / "qualify_exact_artifact.py"),
            "--source-sha",
            source_sha,
            "--test-tier",
            "complete",
        ),
        cwd=root,
        check=False,
    )
    return completed.returncode == 0


def tier_inventory() -> dict[str, object]:
    """Name every tier this runner accepts, so the documented set is checkable.

    `scripts/run_test_tier.py --list` is the whole inventory and
    `scripts/run_test_tier.py <tier> --list` is one cohort's manifest. Names
    only: a cohort's count and digest cost an import of every module it owns,
    which the inventory has no reason to pay.
    """

    return {
        "schema": "test-tier-inventory-v1",
        "tiers": sorted((*COHORTS, "complete-installed", "complete")),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "tier",
        nargs="?",
        choices=(*COHORTS, "complete-installed", "complete"),
    )
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--source-sha")
    parser.add_argument("--slow-part", choices=("remaining", "owner-browser"))
    parser.add_argument("--test-timeout-seconds", type=int)
    parser.add_argument("--workers", type=int)
    parser.add_argument("--shard", metavar="K/N")
    parser.add_argument("--record-timings", action="store_true")
    # Internal: one work unit of a `--workers` run, spawned by the runner.
    parser.add_argument("--worker-result", help=argparse.SUPPRESS)
    parser.add_argument("--worker-target", action="append", help=argparse.SUPPRESS)
    arguments = parser.parse_args(argv)
    if arguments.workers is not None and (
        arguments.workers < 2 or arguments.tier not in _PARALLEL_TIERS or arguments.list
    ):
        parser.error(
            "--workers requires fast, browser or shipped-sqlite execution and at "
            "least two workers"
        )
    # `fast` divides between worker processes before it shards; `browser`
    # shards and records serially, one Chromium at a time.
    divisible = (arguments.tier == "fast" and arguments.workers is not None) or (
        arguments.tier == "browser"
        and arguments.workers is None
        and arguments.worker_result is None
        and not arguments.list
    )
    shard: tuple[int, int] | None = None
    if arguments.shard is not None:
        index, _, count = arguments.shard.partition("/")
        if not (index.isdigit() and count.isdigit()) or not (
            1 <= int(index) <= int(count) and int(count) >= 2
        ):
            parser.error("--shard takes K/N with 1 <= K <= N and N at least two")
        if not divisible:
            parser.error(
                "--shard requires fast execution with --workers, or serial "
                "browser execution"
            )
        shard = (int(index), int(count))
    if arguments.record_timings and (not divisible or shard is not None):
        parser.error(
            "--record-timings requires an unsharded fast run with --workers, or "
            "an unsharded serial browser run"
        )
    if (arguments.worker_result is None) != (arguments.worker_target is None) or (
        arguments.worker_result is not None
        and (
            arguments.tier not in _PARALLEL_TIERS
            or arguments.list
            or arguments.workers is not None
        )
    ):
        parser.error("worker execution is internal to --workers")
    if arguments.test_timeout_seconds is not None and (
        arguments.test_timeout_seconds <= 0
        or arguments.tier not in _DEADLINE_TIERS
        or arguments.list
    ):
        parser.error(
            "--test-timeout-seconds requires fast, browser or other-engines "
            "execution and a positive integer"
        )
    if arguments.slow_part is not None and (arguments.tier != "slow" or arguments.list):
        parser.error("--slow-part requires slow execution")
    root = Path(__file__).resolve().parents[1]
    if arguments.tier is None:
        if not arguments.list:
            parser.error("a tier is required unless --list names the inventory")
        print(json.dumps(tier_inventory(), sort_keys=True, separators=(",", ":")))
        return 0
    if arguments.worker_result is not None:
        _run_worker_unit(
            root,
            arguments.tier,
            tuple(arguments.worker_target),
            Path(arguments.worker_result),
            arguments.test_timeout_seconds,
        )
        return 0
    try:
        if arguments.tier == "browser" and shard is not None:
            passed = run_browser_shard(
                root, *shard, test_timeout_seconds=arguments.test_timeout_seconds
            )
        elif arguments.tier == "browser" and arguments.record_timings:
            passed = record_browser_timings(root, arguments.test_timeout_seconds)
        elif arguments.workers is not None:
            passed = run_cohort_in_parallel(
                root,
                arguments.tier,
                arguments.workers,
                arguments.test_timeout_seconds,
                shard,
                arguments.record_timings,
            )
        elif arguments.slow_part is not None:
            _verify_slow_partition(root)
            passed = run_cohort(root, f"slow-{arguments.slow_part}")
        elif arguments.tier == "complete":
            if arguments.list or arguments.source_sha is None:
                parser.error("complete requires --source-sha and cannot be listed")
            passed = _run_complete(root, arguments.source_sha)
        elif arguments.tier == "complete-installed":
            if arguments.list:
                manifests = tuple(
                    cohort_manifest(root, name)
                    for name in ("required-installed", "slow")
                )
                print(json.dumps(manifests, sort_keys=True, separators=(",", ":")))
                return 0
            passed = run_cohort(root, "required-installed") and run_cohort(root, "slow")
        elif arguments.list:
            print(
                json.dumps(
                    cohort_manifest(root, arguments.tier),
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            return 0
        else:
            if arguments.test_timeout_seconds is None:
                passed = run_cohort(root, arguments.tier)
            else:
                passed = run_cohort(
                    root, arguments.tier, arguments.test_timeout_seconds
                )
    except RuntimeError as error:
        print(
            json.dumps(
                {
                    "reason": str(error),
                    "schema": "test-tier-result-v1",
                    "status": "failed",
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return 1
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
